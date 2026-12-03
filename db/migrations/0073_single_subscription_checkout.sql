-- LR-014: additive purchase journal, authoritative period evidence, legacy aliases.
-- No account changes, backfill or price mappings. Apply only after numbered approval.
SET LOCAL lock_timeout = '5s';
CREATE TABLE billing_checkout_attempts (
  id uuid PRIMARY KEY,
  account_id uuid NOT NULL REFERENCES accounts(id),
  livemode boolean NOT NULL,
  plan_slug text NOT NULL CHECK (plan_slug IN ('starter','pro')),
  price_id text NOT NULL CHECK (price_id LIKE 'price_%'),
  stage text NOT NULL CHECK (stage IN
    ('customer_pending','session_pending','open','expire_pending','complete','expired','needs_review')),
  customer_id text,
  session_id text,
  subscription_id text,
  session_url text,
  expires_at timestamptz,
  customer_params jsonb NOT NULL,
  session_params jsonb,
  operation_started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  reason text,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK (stage NOT IN ('open','expire_pending') OR
         (customer_id IS NOT NULL AND session_id IS NOT NULL AND expires_at IS NOT NULL)),
  UNIQUE (livemode,session_id)
);
CREATE UNIQUE INDEX billing_checkout_one_nonterminal ON billing_checkout_attempts(account_id)
  WHERE stage NOT IN ('complete','expired');
CREATE TABLE billing_subscription_periods (
  livemode boolean NOT NULL,
  subscription_id text NOT NULL,
  account_id uuid NOT NULL REFERENCES accounts(id),
  customer_id text NOT NULL,
  price_id text NOT NULL,
  period_start bigint NOT NULL,
  period_end bigint NOT NULL CHECK (period_end > period_start),
  -- Keep the higher-tier comparison basis while a mid-period decrease is deferred.
  entitled_price_id text NOT NULL,
  entitled_period_start bigint NOT NULL,
  entitled_period_end bigint NOT NULL,
  PRIMARY KEY (livemode,subscription_id)
);
CREATE TABLE billing_price_aliases (
  livemode boolean NOT NULL,
  price_id text NOT NULL CHECK (price_id LIKE 'price_%'),
  plan_slug text NOT NULL REFERENCES plans(plan_slug),
  PRIMARY KEY (livemode,price_id)
);
ALTER TABLE billing_checkout_attempts ENABLE ROW LEVEL SECURITY;
CREATE POLICY checkout_account ON billing_checkout_attempts
  USING (account_id = NULLIF(current_setting('app.current_account_id',true),'')::uuid)
  WITH CHECK (account_id = NULLIF(current_setting('app.current_account_id',true),'')::uuid);
-- Period evidence and aliases are server-only, like the LR-011 subscription cursor.
ALTER TABLE billing_subscription_periods ENABLE ROW LEVEL SECURITY;
ALTER TABLE billing_price_aliases ENABLE ROW LEVEL SECURITY;
