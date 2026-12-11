-- Migration 0074: the agent's lead notice can go by email (Jerry, 2026-12-11).
--
-- Owner decision: an agent whose account has no SMS credits is told about a new
-- Home Value Page lead by email instead of by text. The notice keeps its own
-- claim, journal row and outcome (LR-021, migration 0064); this adds the email
-- channel's evidence beside the text's (agent_sms_sent_at, agent_sms_sid). The
-- journal row is in email_log, keyed "agent-lead:<report>:<attempt>".
--
-- Additive and nullable, with no defaults: no row is rewritten. The ALTER takes
-- a brief ACCESS EXCLUSIVE lock, bounded so a busy table fails fast and rolls
-- back whole. Re-run it if it times out.
-- `run_migrations.py` executes each file whole in one transaction; no BEGIN.

SET LOCAL lock_timeout = '5s';

ALTER TABLE consumer_reports
  ADD COLUMN IF NOT EXISTS agent_email_sent_at  TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS agent_email_id       TEXT;

COMMENT ON COLUMN consumer_reports.agent_email_sent_at IS
  'When the provider accepted the agent''s lead notice by email (no SMS credits). '
  'Evidence, set once and never cleared; the text''s is agent_sms_sent_at.';
COMMENT ON COLUMN consumer_reports.agent_email_id IS
  'The provider''s id for the emailed agent lead notice.';
