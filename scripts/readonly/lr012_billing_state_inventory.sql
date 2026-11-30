-- LR-012 preflight: counts only, no customer/subscription identifiers.
-- This inventory does not change plans, bindings, or deferred downgrades.
-- LR-013: observations require classification; a missing subscription alone proves no defect.
BEGIN READ ONLY;
SELECT billing_status,
       count(*) AS accounts,
       count(*) FILTER (WHERE stripe_customer_id IS NULL) AS missing_customer,
       count(*) FILTER (WHERE stripe_subscription_id IS NULL) AS missing_subscription,
       count(*) FILTER (WHERE plan_downgrade_at IS NOT NULL) AS deferred,
       count(*) FILTER (WHERE plan_downgrade_at <= now()) AS deferred_due
FROM accounts
WHERE stripe_customer_id IS NOT NULL
   OR stripe_subscription_id IS NOT NULL
   OR plan_downgrade_at IS NOT NULL
GROUP BY billing_status
ORDER BY billing_status;

SELECT count(*) AS duplicate_customer_bindings
FROM (
    SELECT stripe_customer_id
    FROM accounts
    WHERE stripe_customer_id IS NOT NULL
    GROUP BY stripe_customer_id
    HAVING count(*) > 1
) duplicates;
-- A catalog price is configuration, not evidence that an account pays Stripe.
-- Only REGULAR accounts use self-serve checkout. External sponsors are separate;
-- actual Stripe identifiers remain visible for EVERY account type.
SELECT count(*) FILTER (WHERE a.account_type = 'REGULAR' AND p.stripe_price_id IS NOT NULL
                           AND a.stripe_subscription_id IS NULL) AS selfserve_plan_without_subscription,
       count(*) FILTER (WHERE a.account_type IN ('INDUSTRY_AFFILIATE','TITLE_COMPANY')
                           AND p.stripe_price_id IS NOT NULL AND a.stripe_customer_id IS NULL
                           AND a.stripe_subscription_id IS NULL) AS external_plan_without_stripe_binding,
       count(*) FILTER (WHERE a.stripe_customer_id IS NOT NULL
                           AND a.stripe_subscription_id IS NULL) AS customer_without_subscription,
       count(*) FILTER (WHERE a.stripe_subscription_id IS NOT NULL
                           AND a.stripe_customer_id IS NULL) AS subscription_without_customer,
       count(*) FILTER (WHERE a.plan_slug IN ('free','sponsored_free')
                           AND a.stripe_subscription_id IS NOT NULL) AS free_with_subscription,
       count(*) FILTER (WHERE a.billing_status = 'active'
                           AND a.plan_downgrade_at <= now()) AS active_with_due_downgrade
FROM accounts a LEFT JOIN plans p ON p.plan_slug = a.plan_slug;

SELECT a.account_type, a.plan_slug, count(*) AS accounts,
       count(*) FILTER (WHERE a.stripe_subscription_id IS NULL) AS without_subscription,
       count(*) FILTER (WHERE a.stripe_customer_id IS NOT NULL
                           OR a.stripe_subscription_id IS NOT NULL) AS with_stripe_binding
FROM accounts a JOIN plans p ON p.plan_slug = a.plan_slug
WHERE p.stripe_price_id IS NOT NULL
GROUP BY a.account_type, a.plan_slug ORDER BY a.account_type, a.plan_slug;

SELECT state, reason, count(*) AS events
FROM billing_webhook_events
GROUP BY state, reason
ORDER BY state, reason;
COMMIT;
