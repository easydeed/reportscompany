-- Jerry classifies comp/test. Read-only; account ID and name only. No repair.
BEGIN READ ONLY;
SELECT id, name
FROM accounts
WHERE plan_slug = 'pro' AND stripe_subscription_id IS NULL
ORDER BY name, id;
COMMIT;
