-- ============================================================================
-- UAT seed: Class 7 (SSS), August 2026 — AP SCERT Academic Calendar 2026-27
--
-- Target  : tenant bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb (SSS), school_year_id 1
-- Class   : class_id 32 ("7th Grade", section A)
-- Goal    : GET /api/v1/teaching-log/today?log_date=2026-08-10 returns real
--           scheduled periods with real topic names.
--
-- Idempotent: re-running replaces the seeded rows rather than duplicating them.
-- One transaction. Nothing outside tenant bbbb… and the platform rows named below.
-- ============================================================================

BEGIN;

SET LOCAL app.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';

-- ─────────────────────────────────────────────────────────────────────────────
-- 1. Board and calendar
-- ─────────────────────────────────────────────────────────────────────────────

-- The board this syllabus actually comes from. The existing row is CBSE, and
-- AP content filed under it would be wrong in a way nothing would flag.
INSERT INTO platform.board (board_code, board_name, description, region, record_status)
SELECT 'SCERT-AP', 'SCERT Andhra Pradesh', 'State Council of Educational Research and Training, AP', 'AP', 'A'
WHERE NOT EXISTS (SELECT 1 FROM platform.board WHERE board_code = 'SCERT-AP');

-- Calendar 1 is renamed, not deleted: school_year.calendar_id points at it.
UPDATE platform.calendar
   SET calendar_code = 'AP-SCERT-2026-27',
       calendar_name = 'AP SCERT Academic Calendar 2026-27',
       academic_year = '2026-2027'
 WHERE calendar_id = 1;

-- Calendar 2 is a Swagger artefact: code 'string', academic_year 'string'.
DELETE FROM platform.calendar WHERE calendar_id = 2;

-- Point the school's year at the AP board.
--
-- school_year.board_id is NOT NULL with an FK to platform.board, so it already
-- holds something — the CBSE row. Leaving it there files AP SCERT content under
-- CBSE, which nothing in the app would flag but every board-filtered query
-- would get wrong.
UPDATE school_year
   SET board_id = (SELECT board_id FROM platform.board WHERE board_code = 'SCERT-AP')
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND school_year_id = 1;

-- Block 1 becomes August 2026. 22 working days per the calendar's own table.
UPDATE platform.calendar_block
   SET block_name    = 'August 2026',
       academic_year = '2026-2027',
       block_seq     = 1,
       start_date    = DATE '2026-08-01',
       end_date      = DATE '2026-08-31',
       working_days  = 22
 WHERE block_id = 1;

-- ─────────────────────────────────────────────────────────────────────────────
-- 2. Remove the placeholder rows
--
--    Order matters: teaching_log and segments reference plans, and
--    syllabus_item_block references syllabus_item.
-- ─────────────────────────────────────────────────────────────────────────────

DELETE FROM teaching_log
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND (remarks LIKE 'TEST_DATA%'
        OR plan_id IN (SELECT plan_id FROM syllabus_plan
                        WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                          AND topic_name LIKE 'TEST%'));

DELETE FROM syllabus_plan_segment
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND topic_name LIKE 'TEST%');

-- syllabus_plan_audit holds one row per write of a plan, with a NOT NULL FK to
-- syllabus_plan. Nothing cascades, so the plan delete below fails on it:
--   violates foreign key constraint "syllabus_plan_audit_plan_id_fkey"
-- The audit trail for rows that are themselves placeholders is of no value, so
-- it goes with them.
DELETE FROM syllabus_plan_audit
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND topic_name LIKE 'TEST%');

DELETE FROM syllabus_plan
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND topic_name LIKE 'TEST%';

DELETE FROM school_holiday
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND holiday_date = DATE '2027-04-30';

DELETE FROM platform.syllabus_item_block
 WHERE item_id IN (SELECT item_id FROM platform.syllabus_item WHERE topic_name LIKE 'TEST%');

DELETE FROM platform.syllabus_item WHERE topic_name LIKE 'TEST%';

-- Re-running this script replaces its own seed rather than duplicating it.
--
-- Three tables reference syllabus_plan and none of them cascades, so all three
-- have to be cleared first. teaching_log matters in particular: once UAT
-- starts, a teacher marking a lesson taught writes a row against one of these
-- plans, and a second run of this script would fail on it.
DELETE FROM teaching_log
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND class_id = 32 AND school_year_id = 1 AND created_by = 'uat-seed');

DELETE FROM syllabus_plan_audit
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND class_id = 32 AND school_year_id = 1 AND created_by = 'uat-seed');

DELETE FROM syllabus_plan_segment
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND plan_id IN (SELECT plan_id FROM syllabus_plan
                    WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
                      AND class_id = 32 AND school_year_id = 1 AND created_by = 'uat-seed');

DELETE FROM syllabus_plan
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND class_id = 32 AND school_year_id = 1 AND created_by = 'uat-seed';

-- ─────────────────────────────────────────────────────────────────────────────
-- 3. Subjects for Class 7
--
--    class_id 32 has only Mathematics, Hindi, English, Science, Social Science.
--    The August syllabus needs nine more. syllabus_plan.subject_id is NOT NULL,
--    so without these the Telugu, Urdu, Sanskrit, Yoga and Games rows have
--    nothing to attach to.
--
--    "GEN. SCIENCE / BIOLOGY" maps to the existing "Science" — no new row.
-- ─────────────────────────────────────────────────────────────────────────────

INSERT INTO subject_master (tenant_id, class_id, subject_name, record_status)
SELECT 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 32, s.name, 'Active'
  FROM (VALUES
          ('Telugu'),
          ('Oriental Sanskrit'),
          ('Composite Sanskrit'),
          ('Urdu'),
          ('Env. Edn'),
          ('Art - Cultural Education'),
          ('H.E. & Phy. Edn'),
          ('Yoga'),
          ('Games')
       ) AS s(name)
 WHERE NOT EXISTS (
         SELECT 1 FROM subject_master m
          WHERE m.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
            AND m.class_id = 32
            AND m.subject_name = s.name);

-- ─────────────────────────────────────────────────────────────────────────────
-- 4. The August syllabus plan
--
--    Seeded directly into the school's plan. CurrentLessonService picks "the
--    first active plan row, in plan_seq, that is not yet fully taught", so
--    plan_seq is what decides which topic a teacher sees — not the dates.
-- ─────────────────────────────────────────────────────────────────────────────

INSERT INTO syllabus_plan (
    tenant_id, school_year_id, class_id, subject_id,
    planned_periods, plan_seq, is_active, source, topic_name,
    version_no, created_by, updated_by, created_at, updated_at)
SELECT 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 1, 32, m.subject_id,
       t.periods, t.seq, true, 'board', t.topic,
       1, 'uat-seed', 'uat-seed', now(), now()
  FROM (VALUES
    -- subject                     , topic                                                                              , periods, seq
    ('Telugu'                       , 'మాయకంబళి'                                                                        ,  4,  1),
    ('Telugu'                       , 'చిన్ని శిశువు'                                                                     ,  4,  2),
    ('Telugu'                       , 'కోటప్పకొండ ప్రభల తిరునాళ్లు'                                                          ,  4,  3),
    ('Telugu'                       , 'రొట్టెల పండుగ'                                                                     ,  4,  4),
    ('Hindi'                        , 'चिड़िया घर की सैर'                                                                 , 12,  5),
    ('English'                      , 'Animals, Birds and Dr. Dolittle (Chapter-2)'                                      ,  9,  6),
    ('English'                      , 'A Funny Man (Poem) (Chapter-2)'                                                   ,  6,  7),
    ('Mathematics'                  , 'A Peek Beyond the Point'                                                          ,  7,  8),
    ('Mathematics'                  , 'Expressions using Letter - Numbers'                                               ,  7,  9),
    ('Mathematics'                  , 'Parallel and Intersecting Lines'                                                  ,  6, 10),
    ('Science'                      , 'Electric circuits and their Components'                                           ,  9, 11),
    ('Science'                      , 'Metals and Non-Metals'                                                            ,  9, 12),
    ('Social Science'               , 'The Rise of Empires'                                                              ,  8, 13),
    ('Social Science'               , 'The Age of Reorganisation'                                                        ,  7, 14),
    ('Oriental Sanskrit'            , 'साहसम् सुभाषितम् - विभक्तयः'                                                        ,  6, 15),
    ('Composite Sanskrit'           , 'అమృతవాణి'                                                                         ,  6, 16),
    ('Urdu'                         , 'نظم: حمد، سبق: سچا انصاف (ایف اے-1)'                                              , 12, 17),
    ('Env. Edn'                     , 'Study of migratory birds'                                                         ,  2, 18),
    ('Env. Edn'                     , 'Cyclone and its impact'                                                           ,  2, 19),
    ('Env. Edn'                     , 'Pottery as a craft'                                                               ,  2, 20),
    ('Art - Cultural Education'     , 'Different types of clothes, Paper cuttings, Stick puppets, Decoration, Slokas, Pushpanjali', 5, 21),
    ('H.E. & Phy. Edn'              , 'Physical and Motor Fitness'                                                       ,  3, 22),
    ('Yoga'                         , 'నటరాజాసనం, పాద హస్తాసనం, ఉత్థిత హస్త పాదాంగుష్ఠాసనం'                                  ,  3, 23),
    ('Games'                        , 'Kho - Kho / Carroms'                                                              ,  5, 24)
  ) AS t(subject, topic, periods, seq)
  JOIN subject_master m
    ON m.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND m.class_id = 32
   AND m.subject_name = t.subject;

-- Each plan row sits in the August block. uq_plan_block makes this safe to repeat.
INSERT INTO syllabus_plan_segment (
    tenant_id, plan_id, block_id, planned_periods, segment_seq, period_capacity, placement)
SELECT p.tenant_id, p.plan_id, 1, p.planned_periods, 1, p.planned_periods, 'planned'
  FROM syllabus_plan p
 WHERE p.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND p.class_id = 32
   AND p.school_year_id = 1
   AND p.created_by = 'uat-seed'
ON CONFLICT (plan_id, block_id) DO NOTHING;

-- ─────────────────────────────────────────────────────────────────────────────
-- 5. Holidays, periods, timetable
-- ─────────────────────────────────────────────────────────────────────────────

-- August 2026. Sundays (2, 9, 16, 23, 30) are handled in code, so only the
-- listed closures go here. No-Bag Saturdays (1, 22, 29) are working days.
INSERT INTO school_holiday (tenant_id, school_year_id, holiday_date, reason)
SELECT 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 1, h.d, h.reason
  FROM (VALUES
          (DATE '2026-08-08', 'Second Saturday'),
          (DATE '2026-08-15', 'Independence Day / Parsi New Year''s Day'),
          (DATE '2026-08-21', 'Varalakshmi Vratam'),
          (DATE '2026-08-25', 'Milad-Un-Nabi')
       ) AS h(d, reason)
 WHERE NOT EXISTS (
         SELECT 1 FROM school_holiday x
          WHERE x.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
            AND x.school_year_id = 1
            AND x.holiday_date = h.d);

-- SSS has no periods at all; SGS has the full 21-row structure from the
-- calendar's timings table. Copied rather than retyped so the two schools agree.
--
-- The copy needs two tenant contexts. period_master has forced row-level
-- security, so a SELECT running as bbbb… cannot see aaaa…'s rows — a plain
-- `INSERT … SELECT … WHERE tenant_id = 'aaaa…'` returns zero rows and inserts
-- nothing, silently, leaving SSS with no periods and the whole timetable blank.
-- So: read under SGS's context into a temp table, switch back, then insert.
SET LOCAL app.tenant_id = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';

CREATE TEMP TABLE _sgs_periods ON COMMIT DROP AS
SELECT schedule_type, period_no, period_label, start_time, end_time, is_teaching
  FROM period_master;

SET LOCAL app.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';

-- Fail loudly rather than commit a school with an empty day.
DO $$
BEGIN
  IF (SELECT count(*) FROM _sgs_periods) = 0 THEN
    RAISE EXCEPTION 'No period_master rows readable for SGS — refusing to seed SSS with no periods.';
  END IF;
END $$;

-- academic_year is pinned to '2026-27', not copied: the admin timetable API
-- defaults to exactly that string (DEFAULT_ACADEMIC_YEAR in
-- app/api/timetable/route.js), so anything else is invisible to the admin grid.
INSERT INTO period_master (tenant_id, academic_year, schedule_type, period_no, period_label, start_time, end_time, is_teaching)
SELECT 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', '2026-27', p.schedule_type,
       p.period_no, p.period_label, p.start_time, p.end_time, p.is_teaching
  FROM _sgs_periods p
 WHERE NOT EXISTS (
         SELECT 1 FROM period_master x
          WHERE x.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
            AND x.academic_year = '2026-27'
            AND x.schedule_type = p.schedule_type
            AND x.period_no = p.period_no);

-- A clean Class 7 timetable, Monday to Friday, eight teaching periods a day
-- (period_no 1, 2, 4, 5, 7, 9, 11, 12 — the gaps are breaks and lunch).
--
-- teacher_class_subject_map is deliberately ignored: it has fourteen teachers
-- against every subject, which is everyone who ever opened the screen rather
-- than an allocation. These two accounts are the UAT ones.
--
--   Visala    (139) — Telugu, Hindi
--   Bhuvan K  (104) — everything else
--
-- subject_name must match subject_master exactly: the planner resolves the
-- subject by name, per class.

-- The three stray rows (timetable_id 2, 3, 4) are class 32 under this tenant,
-- days 4/5/6 period 1, all "Social Science", teacher '100' — a teacher id that
-- is not 104 or 139. They were left by someone trying the screen.
--
-- This DELETE is scoped to the tenant and to class_id 32 with no academic_year
-- filter, which is what catches them: they carry '2026-2027'. Scoping it this
-- way also means it cannot touch another class or another school even if the
-- ids differ from what was inspected — under RLS this statement cannot see
-- rows outside bbbb… at all.
DELETE FROM timetable
 WHERE tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
   AND class_id = 32;

-- '2026-27' to match period_master above and the admin API's default. The old
-- rows said '2026-2027', which is why the admin grid showed nothing: the
-- column is String(9) so both fit, and nothing ever errored.
INSERT INTO timetable (tenant_id, academic_year, class_id, section, day_of_week, period_no, subject_name, teacher_id)
SELECT 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', '2026-27', 32, 'A', t.dow, t.period, t.subject,
       CASE WHEN t.subject IN ('Telugu', 'Hindi') THEN '139' ELSE '104' END
  FROM (VALUES
    -- Monday
    (1,  1, 'Telugu'), (1,  2, 'Mathematics'), (1,  4, 'English'), (1,  5, 'Science'),
    (1,  7, 'Social Science'), (1,  9, 'Hindi'), (1, 11, 'Games'), (1, 12, 'Yoga'),
    -- Tuesday
    (2,  1, 'Mathematics'), (2,  2, 'Telugu'), (2,  4, 'Science'), (2,  5, 'English'),
    (2,  7, 'Hindi'), (2,  9, 'Social Science'), (2, 11, 'Art - Cultural Education'), (2, 12, 'Games'),
    -- Wednesday
    (3,  1, 'English'), (3,  2, 'Mathematics'), (3,  4, 'Telugu'), (3,  5, 'Social Science'),
    (3,  7, 'Science'), (3,  9, 'Hindi'), (3, 11, 'Env. Edn'), (3, 12, 'H.E. & Phy. Edn'),
    -- Thursday
    (4,  1, 'Science'), (4,  2, 'English'), (4,  4, 'Mathematics'), (4,  5, 'Telugu'),
    (4,  7, 'Social Science'), (4,  9, 'Oriental Sanskrit'), (4, 11, 'Hindi'), (4, 12, 'Games'),
    -- Friday
    (5,  1, 'Social Science'), (5,  2, 'Science'), (5,  4, 'Hindi'), (5,  5, 'Mathematics'),
    (5,  7, 'English'), (5,  9, 'Telugu'), (5, 11, 'Composite Sanskrit'), (5, 12, 'Urdu')
  ) AS t(dow, period, subject);

COMMIT;
