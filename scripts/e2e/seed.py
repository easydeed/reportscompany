"""LR-026 §5: the e2e seed, run by stack.py inside the fence after migrations.

It reuses `scripts/seed_test_accounts.py` (fixed UUIDs, @test-tenant.example.com
addresses, Company B as the isolation target) and then:

  * replaces EVERY seeded password with one generated for this run, so the
    literal in seed_test_accounts.py does not log in here;
  * adds this run's platform admin (its own address, a generated password);
  * disables every other platform admin row, including the legacy one created
    by an old migration, by ID and without naming it;
  * adds fixed-ID objects owned by Company B's rep (a report, a schedule, a
    lead) so J10 can try to read them by ID from another tenant.

Identities go to a JSON file (mode 0600) in the run directory, never the repo.
"""
import contextlib
import io
import json
import os
import secrets
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import targets  # noqa: E402
import seed_test_accounts as base  # noqa: E402

ADMIN = "eeeeeeee-0000-4000-8000-000000000001"
ADMIN_EMAIL = "e2e-admin@test-tenant.example.com"
B_REPORT = "bbbbbbbb-1000-4000-8000-000000000001"
B_SCHEDULE = "bbbbbbbb-2000-4000-8000-000000000001"
B_LEAD = "bbbbbbbb-3000-4000-8000-000000000001"
B_PROPERTY = "bbbbbbbb-4000-4000-8000-000000000001"
# J5: public property pages (/p/{code}) for the visitor's lead form. One belongs to
# an agent with SMS credits, one to an agent with none; both agents have a phone, so
# credits are the only difference. The numbers are in the reserved 555-01xx range
# and only ever reach the Twilio double.
J5_PAGES = {  # short code -> (property report id, account/user id, sms credits, agent phone)
    "e2e-j5-credits": ("cccccccc-5000-4000-8000-000000000001", base.REG, 3, "(213) 555-0142"),
    "e2e-j5-no-credits": ("aaaaaaaa-5000-4000-8000-000000000001", base.A_SPON, 0, "(213) 555-0143"),
}
# J5: the home-value page /cma/{agent_code} for the same two agents (codes are
# VARCHAR(10)).
J5_CMA_CODES = {"e2ecma1": base.REG, "e2ecma0": base.A_SPON}

ROLES = {  # role name -> (account/user id, email)
    "regular": (base.REG, "regular@test-tenant.example.com"),
    "affiliate": (base.AFF, "affiliate@test-tenant.example.com"),
    "company_a": (base.A_CO, "company-a@test-tenant.example.com"),
    "rep_a": (base.A_REP, "rep-a@test-tenant.example.com"),
    "sponsored_a": (base.A_SPON, "sponsored-a@test-tenant.example.com"),
    "company_b": (base.B_CO, "company-b@test-tenant.example.com"),
    "rep_b": (base.B_REP, "rep-b@test-tenant.example.com"),
    "admin": (ADMIN, ADMIN_EMAIL),
}


def seed(cur):
    # base.up prints its local-dev password; it is replaced below and must not
    # appear in run logs that CI uploads.
    with contextlib.redirect_stdout(io.StringIO()):
        base.up(cur)
    cur.execute(
        "INSERT INTO accounts (id, name, slug, account_type, plan_slug, status, is_active, created_at, updated_at) "
        "VALUES (%s, 'E2E Platform Admin', 'e2e-platform-admin', 'REGULAR', 'free', 'active', true, now(), now()) "
        "ON CONFLICT (id) DO NOTHING", (ADMIN,))
    cur.execute(
        "INSERT INTO users (id, account_id, email, password_hash, role, email_verified, is_active, "
        "is_platform_admin, created_at, updated_at) "
        "VALUES (%s, %s, %s, 'x', 'OWNER', true, true, true, now(), now()) ON CONFLICT (id) DO NOTHING",
        (ADMIN, ADMIN, ADMIN_EMAIL))
    cur.execute("INSERT INTO account_users (account_id, user_id, role, created_at) VALUES (%s, %s, 'OWNER', now()) "
                "ON CONFLICT (account_id, user_id) DO NOTHING", (ADMIN, ADMIN))
    # Only this run's admin may be a platform admin here.
    cur.execute("UPDATE users SET is_platform_admin = false, is_active = false "
                "WHERE is_platform_admin AND id <> %s", (ADMIN,))
    disabled = cur.rowcount

    identities = {}
    for role, (uid, email) in ROLES.items():
        password = "e2e-" + secrets.token_urlsafe(18)
        cur.execute("UPDATE users SET password_hash = crypt(%s, gen_salt('bf')) WHERE id = %s", (password, uid))
        if cur.rowcount != 1:
            raise RuntimeError(f"seed: no user row for role {role}")
        identities[role] = {"email": email, "password": password, "account_id": uid}

    cur.execute("INSERT INTO report_generations (id, account_id, report_type, cities, status, generated_at) "
                "VALUES (%s, %s, 'market_snapshot', ARRAY['Irvine'], 'completed', now())", (B_REPORT, base.B_REP))
    cur.execute("INSERT INTO schedules (id, account_id, name, report_type, city, cadence, recipients, active, created_at) "
                "VALUES (%s, %s, 'B fixed-id schedule', 'market_snapshot', 'Irvine', 'weekly', "
                "ARRAY['b-fixed@test-tenant.example.com'], false, now())", (B_SCHEDULE, base.B_REP))
    cur.execute("INSERT INTO property_reports (id, account_id, report_type, property_address, property_city, "
                "property_state, property_zip, status, created_at, updated_at) "
                "VALUES (%s, %s, 'seller', '2 Fixture Way', 'Irvine', 'CA', '92602', 'complete', now(), now())",
                (B_PROPERTY, base.B_REP))
    cur.execute("INSERT INTO leads (id, account_id, property_report_id, name, email, consent_given, source) "
                "VALUES (%s, %s, %s, 'B Fixture Lead', 'b-lead@test-tenant.example.com', true, 'direct_link')",
                (B_LEAD, base.B_REP, B_PROPERTY))
    # The base seed's schedules are isolation fixtures (J10), weekly with no day and
    # no next run, so the ticker finds them due and fails on every tick. Give them a
    # day and a next run a week out: present, readable, never firing during a run.
    cur.execute("UPDATE schedules SET weekly_dow = COALESCE(weekly_dow, 1), "
                "next_run_at = now() + interval '7 days' "
                "WHERE cadence = 'weekly' AND (weekly_dow IS NULL OR next_run_at IS NULL)")
    for code, (pid, owner, credits, phone) in J5_PAGES.items():
        cur.execute("UPDATE accounts SET sms_credits = %s WHERE id = %s", (credits, owner))
        cur.execute("UPDATE users SET phone = %s WHERE id = %s", (phone, owner))
        cur.execute("INSERT INTO property_reports (id, account_id, user_id, report_type, property_address, "
                    "property_city, property_state, property_zip, status, short_code, is_active, "
                    "created_at, updated_at) "
                    "VALUES (%s, %s, %s, 'seller', '5 Fixture Lane', 'Irvine', 'CA', '92602', 'complete', "
                    "%s, true, now(), now())", (pid, owner, owner, code))
    for code, owner in J5_CMA_CODES.items():
        cur.execute("UPDATE users SET agent_code = %s, landing_page_enabled = true, first_name = "
                    "COALESCE(first_name, 'Fixture'), last_name = COALESCE(last_name, 'Agent') "
                    "WHERE id = %s", (code, owner))
    return identities, disabled


def main():
    run = targets.Run(os.environ["E2E_RUN_ID"], int(os.environ["E2E_PG_PORT"]), int(os.environ["E2E_REDIS_PORT"]))
    dsn = os.environ["DATABASE_URL"]
    targets.verify_db(run, dsn)
    import psycopg
    with psycopg.connect(dsn, autocommit=False) as conn:
        with conn.cursor() as cur:
            identities, disabled = seed(cur)
        conn.commit()
    out = Path(os.environ["E2E_IDENTITIES"])
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"roles": identities, "objects": {
            "b_report": B_REPORT, "b_schedule": B_SCHEDULE, "b_lead": B_LEAD,
            "j5_pages": {code: {"property_report_id": pid, "account_id": owner, "sms_credits": credits,
                                "agent_phone": phone}
                         for code, (pid, owner, credits, phone) in J5_PAGES.items()},
            "j5_cma": {code: owner for code, owner in J5_CMA_CODES.items()}}}, f, indent=2)
    print(f"[e2e seed] {len(identities)} identities, {disabled} other platform admin row(s) disabled")


if __name__ == "__main__":
    main()
