-- LR-027: what the open `report_stuck` incident is holding open.
-- READ ONLY. One read-only transaction, rolled back; it writes nothing.
-- Prints report IDs, statuses and ages only: no account, recipient, address or
-- report content.
--
-- Why: the 120 h observe-mode report showed one `report_stuck` incident open
-- for 267 h with 18 members. DEFECT_LIST (D-062's investigation, 2026-09-09)
-- recorded exactly 18 report_generations rows left at 'processing' by worker
-- kills before the stale-run sweep existed. That sweep marks the SCHEDULE RUN
-- failed but never touches the report row, so those rows stay 'processing'
-- for ever, and report_stuck (no lookback) counts them on every run.
-- That is a likely explanation, not a confirmed identity: D-062 recorded no IDs. This query
-- shows the members' real ages and schedule-run statuses. A run at `needs_review` is an
-- intentional LR-023 hold (uncertain send), not abandoned work: never close it as a leftover.
-- 2026-11-30 run: all 18 created 2026-04-12, schedule runs failed; closed on Jerry's
-- authorization (UPDATE 18).
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/readonly/lr027_report_stuck_members.sql

BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '30s';
-- report_generations and schedule_runs have row-level security. The table owner bypasses it;
-- any other role (a read-only one, say) sees no rows unless this is set, and every member below
-- would come back blank. It only widens what this read-only transaction can SEE.
SET LOCAL app.current_user_role = 'ADMIN';

-- 0. Sanity: members whose report row cannot be seen. Expect 0. Not 0 means rows were deleted,
--    or this role cannot see them, and the answers below are incomplete.
SELECT count(*) AS members, count(g.id) AS report_rows_found
FROM ops_alerts a
JOIN ops_alert_members m ON m.alert_id = a.id
LEFT JOIN report_generations g ON m.identity LIKE 'report:%' AND g.id = substring(m.identity FROM 8)::uuid
WHERE a.key = 'report_stuck' AND a.resolved_at IS NULL;

-- 1. Every member of the OPEN report_stuck incident: the report's current
--    status, its schedule run's status (NULL = not a scheduled report), and age.
SELECT m.identity                                   AS member,
       g.status                                     AS report_status,
       r.status                                     AS schedule_run_status,
       g.generated_at::date                         AS created_on,
       round((extract(epoch FROM LOCALTIMESTAMP - g.generated_at) / 86400)::numeric, 1)
                                                    AS age_days,
       m.first_seen_at::date                        AS first_seen_by_monitor
FROM ops_alerts a
JOIN ops_alert_members m ON m.alert_id = a.id
LEFT JOIN report_generations g
       ON m.identity LIKE 'report:%'
      AND g.id = substring(m.identity FROM 8)::uuid
LEFT JOIN schedule_runs r ON r.report_run_id = g.id
WHERE a.key = 'report_stuck' AND a.resolved_at IS NULL
ORDER BY g.generated_at NULLS FIRST, m.identity;

-- 2. Everything report_stuck would count right now, by the month it was created.
--    Rows from September or earlier are D-062's leftovers; anything recent is new.
SELECT date_trunc('month', g.generated_at)::date     AS created_month,
       count(*)                                      AS processing_reports,
       count(*) FILTER (WHERE r.status IN ('failed', 'completed', 'cancelled'))
                                                     AS schedule_run_already_terminal,
       count(*) FILTER (WHERE r.report_run_id IS NULL) AS not_scheduled,
       min(g.generated_at)::date                     AS oldest,
       max(g.generated_at)::date                     AS newest
FROM report_generations g
LEFT JOIN schedule_runs r ON r.report_run_id = g.id
WHERE g.status = 'processing'
  AND g.generated_at < LOCALTIMESTAMP - interval '45 minutes'
GROUP BY 1
ORDER BY 1;

ROLLBACK;
