-- 0017: give Marks Entry the exams the school actually runs.
--
-- Faculty > Marks Entry reads /api/v1/assessments/exams, which lists
-- exam_master. That table holds two undated 2025-26 rows, so the teacher's
-- dropdown offers "Unit Test 1" and "Quarterly Exam" and nothing else, while
-- the Headmaster screen and Auto Test both list the full set from
-- exam_blueprint.
--
-- The fix is data, not code. assessments.exam_id and student_marks.exam_id
-- are both foreign keys into exam_master, so an exam the teacher picks has to
-- be a real row here; serving blueprint rows from that endpoint would fill the
-- dropdown with ids that fail on save.
--
-- Names are read out of exam_blueprint rather than typed, and the `numbered`
-- arrays are expanded, so PT-1..PT-4, FA1..FA4 and SA1..SA2 come from the same
-- definition the other two screens read. Nothing here is invented.
--
-- start_date and end_date are left NULL on purpose. They are nullable, and
-- both rows working in production today have them null. The school has not
-- given this year's exam calendar yet; a date guessed now would be shown to a
-- teacher as fact. Fill them in with an UPDATE when the calendar arrives.
--
-- Competitive test is excluded: it is not part of the school's own schedule.
--
-- Idempotent. Re-running inserts nothing, so it is safe after a partial run.

SET app.tenant_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';  -- sss-test

WITH wanted AS (
    -- One row per plain blueprint entry.
    SELECT b.label       AS exam_name,
           UPPER(b.code) AS exam_type,
           b.display_seq
      FROM public.exam_blueprint b
     WHERE b.is_active
       AND b.numbered IS NULL
       AND b.code <> 'competitive'

    UNION ALL

    -- One row per entry inside a numbered set. LATERAL rather than a plain
    -- call so a NULL `numbered` contributes nothing instead of a null row.
    SELECT n.val,
           UPPER(b.code),
           b.display_seq
      FROM public.exam_blueprint b
      CROSS JOIN LATERAL jsonb_array_elements_text(b.numbered) AS n(val)
     WHERE b.is_active
       AND b.numbered IS NOT NULL
       AND b.code <> 'competitive'
)
INSERT INTO public.exam_master
    (exam_name, exam_type, academic_year, start_date, end_date,
     record_status, version_no, created_datetime)
SELECT w.exam_name, w.exam_type, '2026-27', NULL, NULL,
       'Active', 1, now()::timestamp
  FROM wanted w
 -- Case-insensitive so a differently-cased row already present is matched
 -- rather than duplicated. tenant_id is not compared: RLS already confines
 -- both sides to this tenant.
 WHERE NOT EXISTS (
     SELECT 1 FROM public.exam_master m
      WHERE LOWER(m.exam_name) = LOWER(w.exam_name)
 );

-- tenant_id is deliberately absent from the column list. The stamp_tenant
-- trigger sets it from app.tenant_id above, which is one less uuid to mistype.

-- What the teacher's dropdown will show afterwards.
SELECT exam_id, exam_name, exam_type, academic_year, start_date, record_status
  FROM public.exam_master
 ORDER BY start_date NULLS LAST, exam_id;
