-- ============================================================================
-- Pre-seed backup for uat-august-2026-class7-sss.sql
--
-- Why this exists rather than pg_dump: the app role (saas_app) is not a
-- superuser, and the public tables have forced row-level security. pg_dump
-- under that role dumps only the rows the policy makes visible, and with no
-- app.tenant_id set that is none of them — producing a dump file that looks
-- healthy and restores nothing.
--
-- This sets the tenant context first, then copies every row the seed script
-- can touch out to CSV. Read-only: it writes files, never the database.
--
-- Run from the directory you want the CSVs in:
--   mkdir -p ~/saraswati-backup && cd ~/saraswati-backup
--   psql "$SARASWATI_URL" -X -v ON_ERROR_STOP=1 -f <this file>
-- ============================================================================

\set ON_ERROR_STOP on

-- platform.* has RLS off by design (the resolver must read it before it knows
-- which school is asking), so these need no context. Taken whole — they are
-- small and shared, and the seed script edits them.
\copy (SELECT * FROM platform.board) TO 'platform_board.csv' WITH CSV HEADER
\copy (SELECT * FROM platform.calendar) TO 'platform_calendar.csv' WITH CSV HEADER
\copy (SELECT * FROM platform.calendar_block) TO 'platform_calendar_block.csv' WITH CSV HEADER
\copy (SELECT * FROM platform.syllabus_item) TO 'platform_syllabus_item.csv' WITH CSV HEADER
\copy (SELECT * FROM platform.syllabus_item_block) TO 'platform_syllabus_item_block.csv' WITH CSV HEADER

-- Everything below is RLS-protected. Without this line the copies are empty.
SET app.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';

-- Not SET LOCAL: there is no transaction here, and SET LOCAL outside one is
-- discarded with a warning, which would leave every copy below empty.

\copy (SELECT * FROM school_year WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'school_year.csv' WITH CSV HEADER
\copy (SELECT * FROM subject_master WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'subject_master.csv' WITH CSV HEADER
\copy (SELECT * FROM syllabus_plan WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'syllabus_plan.csv' WITH CSV HEADER
\copy (SELECT * FROM syllabus_plan_segment WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'syllabus_plan_segment.csv' WITH CSV HEADER
-- Added after the first run: syllabus_plan_audit has a NOT NULL FK to
-- syllabus_plan, so any cleanup of plans deletes audit rows too. The first
-- backup missed this table, and those rows are not recoverable.
\copy (SELECT * FROM syllabus_plan_audit WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'syllabus_plan_audit.csv' WITH CSV HEADER
\copy (SELECT * FROM teaching_log WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'teaching_log.csv' WITH CSV HEADER
\copy (SELECT * FROM school_holiday WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'school_holiday.csv' WITH CSV HEADER
\copy (SELECT * FROM period_master WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'period_master.csv' WITH CSV HEADER
\copy (SELECT * FROM timetable WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb') TO 'timetable.csv' WITH CSV HEADER

-- A row count per file, so an empty backup is obvious instead of silent.
SELECT 'board'                 AS table_name, count(*) FROM platform.board
UNION ALL SELECT 'calendar',             count(*) FROM platform.calendar
UNION ALL SELECT 'calendar_block',       count(*) FROM platform.calendar_block
UNION ALL SELECT 'syllabus_item',        count(*) FROM platform.syllabus_item
UNION ALL SELECT 'syllabus_item_block',  count(*) FROM platform.syllabus_item_block
UNION ALL SELECT 'school_year',          count(*) FROM school_year
UNION ALL SELECT 'subject_master',       count(*) FROM subject_master
UNION ALL SELECT 'syllabus_plan',        count(*) FROM syllabus_plan
UNION ALL SELECT 'syllabus_plan_segment',count(*) FROM syllabus_plan_segment
UNION ALL SELECT 'teaching_log',         count(*) FROM teaching_log
UNION ALL SELECT 'school_holiday',       count(*) FROM school_holiday
UNION ALL SELECT 'period_master',        count(*) FROM period_master
UNION ALL SELECT 'timetable',            count(*) FROM timetable
ORDER BY 1;
