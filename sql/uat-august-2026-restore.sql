-- ============================================================================
-- Undo for uat-august-2026-class7-sss.sql
--
-- Run this from inside the backup folder created before the seed, e.g.
--   cd ~/saraswati-backup-20261130-2206
--   psql "$SARASWATI_URL" -X -v ON_ERROR_STOP=1 -f <this file>
--
-- It reads the CSVs in the current directory, so the folder matters.
--
-- This is a targeted undo, not a wholesale reload. The seed touched four
-- shared platform tables that SGS also uses, so those are reconciled row by
-- row from the CSVs rather than emptied and refilled — emptying them would
-- take SGS's calendar with it.
--
-- One transaction. If anything fails, nothing changes.
-- ============================================================================

\set ON_ERROR_STOP on

BEGIN;

SET LOCAL app.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';

-- ─────────────────────────────────────────────────────────────────────────────
-- Load the backup into temp tables
-- ─────────────────────────────────────────────────────────────────────────────

CREATE TEMP TABLE r_calendar       (LIKE platform.calendar)       ON COMMIT DROP;
CREATE TEMP TABLE r_calendar_block (LIKE platform.calendar_block) ON COMMIT DROP;
CREATE TEMP TABLE r_school_year    (LIKE school_year)             ON COMMIT DROP;
CREATE TEMP TABLE r_syl_item       (LIKE platform.syllabus_item)       ON COMMIT DROP;
CREATE TEMP TABLE r_syl_item_block (LIKE platform.syllabus_item_block) ON COMMIT DROP;
CREATE TEMP TABLE r_plan           (LIKE syllabus_plan)           ON COMMIT DROP;
CREATE TEMP TABLE r_plan_segment   (LIKE syllabus_plan_segment)   ON COMMIT DROP;
CREATE TEMP TABLE r_teaching_log   (LIKE teaching_log)            ON COMMIT DROP;
CREATE TEMP TABLE r_holiday        (LIKE school_holiday)          ON COMMIT DROP;
CREATE TEMP TABLE r_subject        (LIKE subject_master)          ON COMMIT DROP;
CREATE TEMP TABLE r_timetable      (LIKE timetable)               ON COMMIT DROP;
CREATE TEMP TABLE r_period_master  (LIKE period_master)           ON COMMIT DROP;

\copy r_calendar       FROM 'platform_calendar.csv'            WITH CSV HEADER
\copy r_calendar_block FROM 'platform_calendar_block.csv'      WITH CSV HEADER
\copy r_school_year    FROM 'school_year.csv'                  WITH CSV HEADER
\copy r_syl_item       FROM 'platform_syllabus_item.csv'       WITH CSV HEADER
\copy r_syl_item_block FROM 'platform_syllabus_item_block.csv' WITH CSV HEADER
\copy r_plan           FROM 'syllabus_plan.csv'                WITH CSV HEADER
\copy r_plan_segment   FROM 'syllabus_plan_segment.csv'        WITH CSV HEADER
\copy r_teaching_log   FROM 'teaching_log.csv'                 WITH CSV HEADER
\copy r_holiday        FROM 'school_holiday.csv'               WITH CSV HEADER
\copy r_subject        FROM 'subject_master.csv'               WITH CSV HEADER
\copy r_timetable      FROM 'timetable.csv'                    WITH CSV HEADER
\copy r_period_master  FROM 'period_master.csv'                WITH CSV HEADER

-- Refuse to run against the wrong folder. An empty backup would otherwise
-- delete the seeded rows and restore nothing in their place.
DO $$
BEGIN
  IF (SELECT count(*) FROM r_school_year) = 0
     OR (SELECT count(*) FROM r_subject) = 0 THEN
    RAISE EXCEPTION 'Backup CSVs look empty — run this from inside the backup folder.';
  END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- 1. Remove what the seed inserted
--
--    Child tables first: three tables reference syllabus_plan and none of
--    them cascades.
-- ─────────────────────────────────────────────────────────────────────────────

DELETE FROM teaching_log
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND created_by = 'uat-seed');

DELETE FROM syllabus_plan_audit
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND created_by = 'uat-seed');

DELETE FROM syllabus_plan_segment
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND created_by = 'uat-seed');

DELETE FROM syllabus_plan
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND created_by = 'uat-seed';

-- Timetable and period_master: emptied for this tenant, then refilled from the
-- backup. The backup held 3 timetable rows and 0 periods.
DELETE FROM timetable
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';

DELETE FROM period_master
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';

-- The four August holidays the seed added. Anything else the school had is
-- left alone.
DELETE FROM school_holiday
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND holiday_date IN (DATE '2026-08-08', DATE '2026-08-15',
                        DATE '2026-08-21', DATE '2026-08-25')
   AND NOT EXISTS (SELECT 1 FROM r_holiday b
                    WHERE b.holiday_date = school_holiday.holiday_date
                      AND b.tenant_id = school_holiday.tenant_id);

-- The nine subjects the seed added for class 32: any class-32 subject that was
-- not in the backup.
DELETE FROM subject_master
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND class_id = 32
   AND subject_id NOT IN (SELECT subject_id FROM r_subject);

-- ─────────────────────────────────────────────────────────────────────────────
-- 2. Put back what the seed removed or changed
-- ─────────────────────────────────────────────────────────────────────────────

-- school_year first: it references board and calendar, so its FKs have to
-- point somewhere valid before the SCERT-AP board can go.
UPDATE school_year s
   SET board_id    = b.board_id,
       calendar_id = b.calendar_id,
       academic_year = b.academic_year
  FROM r_school_year b
 WHERE s.tenant_id = b.tenant_id
   AND s.school_year_id = b.school_year_id;

-- The board the seed created. Only removed if nothing points at it any more.
DELETE FROM platform.board
 WHERE board_code = 'SCERT-AP'
   AND NOT EXISTS (SELECT 1 FROM school_year WHERE board_id = platform.board.board_id);

-- Calendar 1's original name, and calendar 2, which the seed deleted.
UPDATE platform.calendar c
   SET calendar_code = b.calendar_code,
       calendar_name = b.calendar_name,
       academic_year = b.academic_year
  FROM r_calendar b
 WHERE c.calendar_id = b.calendar_id;

INSERT INTO platform.calendar
SELECT * FROM r_calendar b
 WHERE NOT EXISTS (SELECT 1 FROM platform.calendar c WHERE c.calendar_id = b.calendar_id);

-- Block 1 back to whatever it said before August 2026.
UPDATE platform.calendar_block cb
   SET block_name    = b.block_name,
       academic_year = b.academic_year,
       block_seq     = b.block_seq,
       start_date    = b.start_date,
       end_date      = b.end_date,
       working_days  = b.working_days
  FROM r_calendar_block b
 WHERE cb.block_id = b.block_id;

-- The TEST placeholder rows, restored for completeness. They were throwaway
-- coverage fixtures, so if these three statements are the only thing that
-- fails, they are safe to comment out.
INSERT INTO platform.syllabus_item
SELECT * FROM r_syl_item b
 WHERE NOT EXISTS (SELECT 1 FROM platform.syllabus_item x WHERE x.item_id = b.item_id);

INSERT INTO platform.syllabus_item_block
SELECT * FROM r_syl_item_block b
 WHERE NOT EXISTS (SELECT 1 FROM platform.syllabus_item_block x WHERE x.item_block_id = b.item_block_id);

INSERT INTO syllabus_plan
SELECT * FROM r_plan b
 WHERE NOT EXISTS (SELECT 1 FROM syllabus_plan x WHERE x.plan_id = b.plan_id);

INSERT INTO syllabus_plan_segment
SELECT * FROM r_plan_segment b
 WHERE NOT EXISTS (SELECT 1 FROM syllabus_plan_segment x WHERE x.segment_id = b.segment_id);

INSERT INTO teaching_log
SELECT * FROM r_teaching_log b
 WHERE NOT EXISTS (SELECT 1 FROM teaching_log x WHERE x.log_id = b.log_id);

-- The original timetable and period rows. The period_master backup was empty
-- (SSS had no periods before the seed), so that INSERT is a no-op — written
-- out anyway so this script still works if it is ever re-used on a school
-- that did have them.
INSERT INTO timetable SELECT * FROM r_timetable;
INSERT INTO period_master SELECT * FROM r_period_master;

-- ─────────────────────────────────────────────────────────────────────────────
-- 3. Sequences: nothing to do
--
--    This script re-inserts the original ids, which are all LOWER than the
--    ones the seed consumed — the seed took plan_ids up to 69, this puts back
--    1 to 14. Every identity counter is therefore already past what is being
--    restored, and the next application insert is safe.
--
--    An earlier version called setval here. It failed with "permission denied
--    for sequence syllabus_plan_plan_id_seq": saas_app cannot write sequences.
--    It was not needed in the first place, so it is gone rather than worked
--    around. If this script is ever re-used in a case where the restored ids
--    are HIGHER than the current counter, the sequences would need advancing
--    by a role that owns them.
-- ─────────────────────────────────────────────────────────────────────────────

COMMIT;

-- What it looks like afterwards. Expect: plans 14, segments 14, timetable 3,
-- periods 0, uat-seed rows 0, SCERT-AP boards 0.
SET app.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
SELECT (SELECT count(*) FROM syllabus_plan)                                   AS plans,
       (SELECT count(*) FROM syllabus_plan_segment)                           AS segments,
       (SELECT count(*) FROM timetable)                                       AS timetable,
       (SELECT count(*) FROM period_master)                                   AS periods,
       (SELECT count(*) FROM syllabus_plan WHERE created_by = 'uat-seed')      AS seeded_left,
       (SELECT count(*) FROM platform.board WHERE board_code = 'SCERT-AP')     AS scert_board;
