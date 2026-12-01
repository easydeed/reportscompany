-- LR-013: nullable persisted delinquency evidence and read-only payment projection.
-- No backfill, plan/price update or subscription mutation. Apply after code PASS.
SET LOCAL lock_timeout = '5s';
ALTER TABLE accounts ADD COLUMN billing_past_due_since timestamptz,
                     ADD COLUMN billing_past_due_invoice text;
CREATE FUNCTION effective_account_plan(a accounts)
RETURNS text LANGUAGE sql STABLE PARALLEL SAFE SECURITY INVOKER
AS $$ SELECT CASE
    WHEN a.stripe_customer_id IS NULL AND a.stripe_subscription_id IS NULL
      THEN effective_account_plan(a.plan_slug,a.plan_downgrade_at,a.plan_downgrade_to)
    WHEN a.billing_status IN ('incomplete','unpaid','paused','incomplete_expired') THEN 'free'
    WHEN a.billing_status = 'past_due' AND
         (a.billing_past_due_since IS NULL OR a.billing_past_due_since + interval '168 hours' <= now())
      THEN 'free'
    WHEN a.billing_status = 'canceled' AND
         (a.plan_downgrade_at IS NULL OR a.plan_downgrade_at <= now()) THEN 'free'
    ELSE effective_account_plan(a.plan_slug,a.plan_downgrade_at,a.plan_downgrade_to)
  END $$;
