# LR-027: observe-mode threshold report

Design: `LR-027_OPERATIONAL_ALERTS.md`, section 8, step 2: "Observe for 48 h, compare
the proposed thresholds with real traffic, and adjust; **[JERRY] approves the values.**"

This page is how that comparison is made. The numbers come from production, which only
Jerry can read. His 120-hour run is written up under **Results**.

## Run it (Jerry)

From a machine that already has production database access:

```
DATABASE_URL=<production, read-only role if you have one> \
  python3 scripts/ops_threshold_report.py --hours 48
```

- **Read only.** The connection is opened `read_only`, every statement has a 30 s timeout, and
  the transaction is rolled back. It writes nothing.
- **Counts only.** No account IDs, incident members, addresses or phone numbers are printed. The
  output is safe to paste into the PR or to Claude Code. The URL is read from the environment
  and never printed. **Do not paste the URL.**
- **Cost:** 48 h at the monitor's 5-minute cadence is 576 replay instants, about 4,000 small
  queries, each over a one-hour window. It took about a second on the local database; expect a
  minute or two on production. `--step-minutes 15` cuts that by two thirds.

## What it reports

**A. What the monitor actually recorded**, from `ops_alerts`, which observe mode has written
since migration 0069. For each signal it lists:
- incidents opened, still open, and re-opened within 30 minutes (flapping);
- median and longest time open;
- the most members;
- the **emails and texts the same incidents would have sent** with alerts switched on: the
  open, member updates, a renotify every 6 h, and the recovery, with the flap rule applied;
- the most texts proposed in any **rolling** 60 minutes, and how many the cap would have held
  back. The sender's cap is a rolling hour (`ops_notify._sms_allowed`), not a clock hour, so
  the report uses the same rule.

Section A is the **record**: the monitor wrote these rows at the time, using the statuses it
saw then.

**B. An estimate of headroom on the three count/share thresholds.** For `report_failures`,
`provider_refusals` and `send_not_attempted`, the report re-runs the monitor's **own queries**
(`worker/ops_signals.py`, with a past `at=`) every 5 minutes across the window.
- Its predicates cannot drift from the monitor's: it is the same code.
- **It is an estimate, not a reconstruction.** `report_generations` and `email_log` record no
  time for a status change. So each row's **current** status is counted from its **creation**
  time. A report created at 10:00 that failed at 10:30 counts as failed in a 10:05 replay (the
  failure appears early, by its processing time), and a row whose status later changed is
  counted in its current state. Only `send_not_attempted`'s `schedule_runs` part uses a
  transition time (`finished_at`).
- For each one it reports how often it would have tripped, the near misses (at least half the
  count threshold), the highest count, and the 95th percentile.

## How to read it (proposed decision rules)

| Finding | Suggested decision |
|---|---|
| A signal never opened, and section B shows no near misses | Keep the proposed value. |
| An "any" signal (`schedule_overdue`, `report_stuck`, `dispatch_stranded`, `send_needs_review`, `consumer_delivery_stuck`) opened, and each incident was a real problem | Keep it. That is the alert working. |
| An "any" signal opened for something that was not a problem | Fix the signal's definition (a code change and review), not the number. |
| A signal re-opened within 30 minutes more than once | It flaps. Discuss a longer window before switching texts on. |
| Section B shows frequent near misses on a count threshold | Keep the count. Note that the margin is thin, and look again after the first week. Section B is an estimate, so a trip there that section A never recorded is a reason to look, not proof that an alert would have fired. |
| The estimated texts are more than a few a day, or any hour is near the cap of 10 | Too noisy to text. Consider making that signal email-only. |

The thresholds stay proposals until Jerry records his approval in `DECISIONS_AND_LANES.md`.
Then come the destinations, the test alert, the pinger, and `OPS_ALERTS_ENABLED=1`.

## The uptime pinger's URL (design section 8, step 4)

**Point it at `https://reportscompany.onrender.com/ready`, method GET.**

Checked by Claude Code on 2026-11-24 at about 13:50 UTC, from outside the platform, with
unauthenticated requests:

| Request | Result |
|---|---|
| `GET https://reportscompany.onrender.com/ready` | **200** `application/json`, about 0.2–0.7 s: `{"ready":true,"schema":"0070_billing_webhook_events.sql","checks":{"database":{"status":"ok"},"redis":{"status":"ok"},"ticker":{"status":"ok","age_s":43},"worker":{"status":"ok","age_s":43}}}` |
| The same GET with the curl, python-requests, UptimeRobot, Better Stack, browser and empty user agents | **200** every time. No Cloudflare challenge (`cf-mitigated`) was seen. |
| `HEAD https://reportscompany.onrender.com/ready` | **405** (`allow: GET`). A pinger left on HEAD alerts on every check. |
| `http://reportscompany.onrender.com/ready` | 301 to https |
| `GET https://reportscompany.onrender.com/health` | 200 `{"ok":true,...}`. This is Render's own health check; leave it there (design step 5). |
| `https://reportscompany-api.onrender.com/ready` | 404 `x-render-routing: no-server`. No service runs there, although older notes name it. |
| `https://www.trendyreports.io/ready`, via `https://trendyreports.io` | Vercel, the web app: 404 page. It is not the API. |
| `https://api.trendyreports.io/ready` | The host does not resolve. |

All `onrender.com` traffic passes through Cloudflare (`server: cloudflare`, `cf-ray`). Codex's
"Cloudflare blocked it" could not be reproduced from here. A challenge depends on the caller's
IP and its reputation, so it may have come from Codex's sandbox network. The pinger settings
below fail **closed** if a challenge ever happens, so it would show up as an alert rather than
being missed.

Pinger settings:
- **URL:** `https://reportscompany.onrender.com/ready`. Use https; http only redirects.
- **Method:** **GET.** Do not use HEAD (405).
- **Success:** status 200 **and** the body contains `"ready":true`, a keyword monitor if the
  service offers one. A Cloudflare challenge page or a 503 ("ready": false) then counts as down.
- **Schedule:** every 5 minutes; alert after 2 consecutive failures (design step 4).

## Results (Jerry's run, 120 h, production)

| Signal | Recorded in 120 h | Recommendation |
|---|---|---|
| Every signal except `report_stuck` | Quiet: no incidents, no flapping, no near misses reported | **Keep the proposed values.** |
| `report_stuck` | **1 incident, open 267 h, 18 members.** With alerts on it would have sent about 45 emails and 45 texts: the open, then a renotify every 6 h for 11 days. | **Keep 45 min.** Close the 18 old rows **before** `OPS_ALERTS_ENABLED=1` (**done 2026-11-30, `UPDATE 18`**, below). Fix the sweeps (D-408, D-409). |

### What the 18 `report_stuck` members are

**Measured by Jerry's query (2026-11-30): stale leftovers, not live failures.**
- All 18 members were **created on 2026-04-12**. That is seven months old, not September as first
  guessed.
- All 18 schedule runs were already `failed`.
- None is recent.

**Closed 2026-11-30** on Jerry's authorization of those 18 IDs: Cursor ran the correction, and it
reported `UPDATE 18`.

**Their identity with D-062's 18 is not confirmed.** D-062 counted 18 `processing` rows on
2026-09-09 but recorded no IDs, so the same count is consistent with D-062, not proof. What the
query does establish for these 18 is the measured part: their age, and that their schedule runs
had already failed. The explanation below is the most likely mechanism, not a confirmed history.

- **D-062** (the likely origin, unconfirmed) recorded "the 18 at `report_generations.status='processing'`": tasks that were
  running when something killed the worker (a 300 s `task_time_limit` kill, an OOM, a restart).
- The stale-run sweep built for D-062 (`schedules_tick.py`, the legacy path) marks the
  **`schedule_runs`** row failed ("died while running …"). It **never touches the
  `report_generations` row**. So those reports have stayed at `processing` ever since.
- `report_stuck` counts every `processing` report older than 45 minutes and has **no
  lookback**. It saw the 18 on its first run and has held them ever since. That is why the
  incident has been open, without a break, since the monitor started (267 h) rather than a series
  of trips.
- The newer, recovery-tracked path (`scheduled_runs.write_terminal`, LR-023) closes the report
  row for every terminal status **except `needs_review`** (Codex #335):
  - A tracked send whose outcome is uncertain is held **on purpose**. The run is `needs_review`,
    and its report row is left as it was, which can be `processing`.
  - `report_stuck` counts such a row too.
  - It is not abandoned work. It is resolved through the needs-review procedure, never by the
    correction below.
- Otherwise, only legacy rows and manual reports can be stranded this way.

The 18 had failed schedule runs and were seven months old, so they were not live work and not
needs-review holds. The signal is
reporting real stale data correctly, so the fix is **to the data and the sweep, not to the
threshold.**

### Confirm it (Jerry, read only)

```
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/readonly/lr027_report_stuck_members.sql
```

- **Read only.** It runs in one `READ ONLY` transaction with a 30 s statement timeout, and it
  ends with `ROLLBACK`.
- **What it prints:** report IDs, statuses, dates and ages only. It prints no account, recipient,
  address or report content. The output is safe to paste here.
- **Row-level security.** `report_generations` and `schedule_runs` have it. The script sets the
  admin read setting for its own transaction (`SET LOCAL`), so a role that is not the table owner
  still sees the rows. Tested locally both ways: a non-owner role saw **0** report rows without
  the setting and all of them with it.
- **Query 0 is a check:** members against report rows found. If the two numbers differ, rows are
  missing or hidden, and the rest of the output is incomplete.

What to look for:

| Output | Meaning |
|---|---|
| Query 1: all 18 created around 2026-09 or earlier (**actual: all 2026-04-12**), `age_days` in the tens or more, `schedule_run_status` = `failed` | **The D-062 leftovers.** Close them (below). |
| Any member created in the last few days | A **new** stuck report. That is the alert working: investigate it before closing anything. |
| `schedule_run_status` empty (NULL) | A manual (unscheduled) report. Nothing sweeps those at all (D-409). |
| `schedule_run_status` = `needs_review` | **An intentional hold** (LR-023): a send whose outcome is uncertain. **Never close it with the correction below.** Resolve it through the needs-review procedure. |
| Query 2 shows `processing` rows in recent months | Rows are still being stranded today. The sweep fix below is needed before launch, not after. |

### Close the 18 (a production write, Jerry authorizes it)

**This must happen while alerts are still in observe mode.** Then the incident resolves silently.

Why the order matters:
- `ops_notify` sends nothing in observe mode, so the resolution sends nothing either.
- `enqueue_renotifications` numbers each renotify from the incident's `opened_at`. If alerts
  were switched on while this incident is still open, the first monitor run would immediately
  **text "Still failing (264 h)"**, and text again every 6 h after that.

**What ran on 2026-11-30:** Jerry authorized the 18 IDs from query 1, and Cursor ran the
correction, which reported `UPDATE 18`.

**For any future correction, use this form** (Codex #335 P1).
- In the earlier draft the count check was only a comment, followed by an unconditional `COMMIT`.
  Pasted as written, a partial match would have committed a partial repair.
- Here the check runs in the database. On any mismatch it raises an exception, the transaction is
  aborted, and the `COMMIT` that follows only rolls back. Nothing is changed.
- It refuses all of these:
  - a list whose length is not the expected count;
  - duplicate IDs;
  - any row that no longer matches (already moved on, too recent, or a `needs_review` hold);
  - and so, any updated count other than the expected one.

Put the confirmed IDs and their number on the two marked lines:

```sql
BEGIN;
SET LOCAL app.current_user_role = 'ADMIN';
DO $$
DECLARE
  ids      uuid[] := '{<ids from query 1>}';   -- the confirmed IDs, no others
  expected int    := 0;                       -- how many there are
  updated  int;
BEGIN
  IF cardinality(ids) <> expected
     OR (SELECT count(DISTINCT x) FROM unnest(ids) x) <> expected THEN
    RAISE EXCEPTION 'expected % distinct ids, got % (% distinct): nothing changed',
      expected, cardinality(ids), (SELECT count(DISTINCT x) FROM unnest(ids) x);
  END IF;
  UPDATE report_generations g
  SET status = 'failed',
      error = 'closed by operator: left processing by a worker kill (LR-027)'
  WHERE g.id = ANY (ids)
    AND g.status = 'processing'                     -- never a row that has moved on
    AND g.generated_at < now() - interval '7 days'  -- never a recent report
    AND NOT EXISTS (SELECT 1 FROM schedule_runs r   -- never an intentional needs-review hold
                    WHERE r.report_run_id = g.id AND r.status = 'needs_review');
  GET DIAGNOSTICS updated = ROW_COUNT;
  IF updated <> expected THEN
    RAISE EXCEPTION 'expected % rows, matched %: nothing changed', expected, updated;
  END IF;
END $$;
COMMIT;   -- after an exception psql reports ROLLBACK here; nothing was written
```

Tested locally, pasted as written:
- Three IDs: one old `processing`, one recent `processing`, one old `needs_review` hold.
  - With `expected` = 3: the exception is raised, psql reports `ROLLBACK`, and all three rows are
    unchanged.
  - With 2 given but 3 expected: refused before any update.
  - With a duplicate ID: refused.
- One matching ID with `expected` = 1: committed, and the row is `failed`.

The monitor's next run reads zero members, and the incident resolves. No message is sent, because
alerts are still in observe mode.

Side effects, checked in code:
- `report_generations` has no triggers.
- Usage counts include `processing` rows (`usage.py:242`, `limit_checker.py:77`), but only for
  the **current month** and only for **manual** reports. Rows from April do not change any
  current allowance.
- The rows' `schedule_runs` rows are already `failed`, so schedule history is unchanged.

### Stop new ones (code; Codex is filing D-408 and D-409)

1. **D-408: the legacy stale-run sweep should close the paired report row.** It already marks the
   `schedule_runs` row failed. It should mark the `report_generations` row failed in the same
   statement, with the same reason, for rows still `queued` or `processing`. LR-023's
   `write_terminal` already does exactly this for tracked runs.
2. **D-409: manual reports have no sweep.** A manual report whose worker is killed is closed only by the
   task itself.
   - A row it leaves at `processing` stays there.
   - It also counts against the account's manual allowance for that month, because usage counts
     `processing`. The customer loses a report they never received.
   - `report_stuck` will catch it, but nothing will close it.
   - Suggested fix: the same sweep closes unscheduled `processing` rows older than a margin past
     `task_time_limit`, for example the signal's own 45 minutes.

**Not recommended: a lookback on `report_stuck`.** A lookback would have hidden the 18, but it
would also hide any genuinely stuck report once it aged past the window: the incident would
"resolve" with the report still broken. Excluding rows whose schedule run is already terminal is
the narrower alternative, but it hides only the scheduled half, and only if the data is never
fixed. Fixing the data and the sweep is better than either.

### How an incident like this ends, today and proposed

**Today an incident ends only one way.** A monitor run reads **zero members**, so its cause has to
be fixed. Then it resolves and sends one recovery message.
- There is **no acknowledge, mute or snooze**.
- Every open incident renotifies every 6 h for as long as it is open: an email, plus a text on
  the SMS signals. `report_stuck` is an SMS signal.
- The cap of 10 texts a rolling hour limits bursts, not a slow drip. Eleven days of this incident
  is 44 texts, none of them held by the cap.

That is acceptable for a real outage, which someone is fixing. It is wrong for an incident like
this one, where the cause is understood and the repair needs a decision and a scheduled write.

**Options** (Jerry chose **B** on 2026-11-30; see below):

| Option | What it does | Cost |
|---|---|---|
| **A. Acknowledge** (recommended) | A button on `/app/admin/ops`. Renotifies stop for that incident. A **new member** (a new stuck report) or a growth announcement still notifies and clears the acknowledgement. Resolution still sends the recovery message. | A migration (`ops_alerts.acknowledged_at`, `acknowledged_by`), so it waits for the one-migration-at-a-time slot. The admin action plus tests. |
| **B. Slower renotify after the first day** | Text at 6 h. After 24 h, an email every 24 h and no further texts. | Code and tests only, no migration. Applies to every incident, real outages included. |
| **C. Both** | B as the default. A covers the cases where an operator knows more. | Both of the above. |

**Recommendation (before the decision): C, with A first.** A long-open incident with an owner is exactly the case
alerting should go quiet for. Never re-alerting on known members, while still alerting on new
ones, keeps the alert's real value. B stops a forgotten incident from texting for days if no one
acknowledges it.

**Neither A nor B is needed before launch if the 18 are closed in observe mode.** No incident would
then be open when alerts switch on. They are needed before the next one like it.

### Jerry's decisions (2026-11-30)

1. **Thresholds: approved unchanged.** To be recorded in `DECISIONS_AND_LANES.md` (Codex).
2. **Option B is chosen. A is deferred until after the pilot.** It is built in this PR (`ops_notify.renotify_mark`, `renotify_texts`).
   - Renotifies come every 6 h for the first 24 h, as before.
   - From 24 h: one email a day (24, 48, 72 h …) and **no texts**.
   - The daily email says reminders are now daily and email only.
   - New members and the recovery notify as before.
   - The threshold report's message estimate uses the same rule.
   - Effect on this incident: switching alerts on while it was still open would now send **one email ("Still failing (264 h)") and no text**. Under the old rule, the first run sent a text and kept texting every 6 h. Over 267 h, the same incident now comes to **15 emails and 4 texts**, against 45 and 45 before. Both figures are covered by tests.
3. **The `report_stuck` query: done.**
   - All 18 were created 2026-04-12, all their schedule runs were `failed`, and none is recent.
   - Jerry authorized the close of those 18 IDs, and Cursor ran it on 2026-11-30, in observe mode: `UPDATE 18`.
   - The next monitor run should read zero members and resolve the incident with no message sent.
   - To be confirmed from production (Claude Code has no production access) with the check below.

### Confirming the resolution (Jerry, read only)

```sql
BEGIN TRANSACTION READ ONLY;
SET LOCAL app.current_user_role = 'ADMIN';
-- Expect: the incident has resolved_at set, a few minutes after the close.
SELECT opened_at, resolved_at, member_count FROM ops_alerts
WHERE key = 'report_stuck' ORDER BY opened_at DESC LIMIT 3;
-- Expect 0: observe mode queues no notifications.
SELECT count(*) AS notifications FROM ops_alert_notifications n
JOIN ops_alerts a ON a.id = n.alert_id WHERE a.key = 'report_stuck';
-- Expect 0: nothing report_stuck would still count.
SELECT count(*) AS still_stuck FROM report_generations
WHERE status = 'processing' AND generated_at < LOCALTIMESTAMP - interval '45 minutes';
ROLLBACK;
```

- The monitor runs every 5 minutes, so `resolved_at` should be set within about 5 minutes of
  the close.
- If `still_stuck` is not 0, something else is stuck: run `lr027_report_stuck_members.sql` again.
- If no row has `resolved_at` set and `still_stuck` is 0, the monitor is not running. Check
  `/ready` (`ticker`, `worker`).
