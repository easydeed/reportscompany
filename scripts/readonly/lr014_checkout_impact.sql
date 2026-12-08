-- Pre-0073 read-only impact counts. Provider inventory is a separate read-only GET report.
BEGIN READ ONLY;
SET LOCAL app.current_user_role = 'ADMIN';
-- This does not bypass RLS: it makes a restricted role fail instead of printing false zeroes.
SET LOCAL row_security = off;
SELECT account_type,billing_status,count(*) AS accounts,
       count(*) FILTER (WHERE stripe_customer_id IS NOT NULL) AS customer_bound,
       count(*) FILTER (WHERE stripe_subscription_id IS NOT NULL) AS subscription_bound,
       count(*) FILTER (WHERE plan_downgrade_at IS NOT NULL) AS deferred,
       count(*) FILTER (WHERE sponsor_account_id IS NOT NULL) AS sponsored,
       count(*) FILTER (WHERE effective_account_plan(a) <> plan_slug) AS projected_different
FROM accounts a GROUP BY account_type,billing_status ORDER BY account_type,billing_status;
SELECT plan_slug,stripe_price_id,is_active FROM plans WHERE plan_slug IN ('starter','pro');
SELECT count(*) AS ambiguous_customers FROM (
  SELECT stripe_customer_id FROM accounts WHERE stripe_customer_id IS NOT NULL
  GROUP BY stripe_customer_id HAVING count(*) > 1
) duplicated;
SELECT count(*) AS pending_billing_events FROM billing_webhook_events
WHERE state IN ('pending','retryable','quarantined');
COMMIT;
