-- Allow 'extra' lesson plan items: extra periods (workbook, homework, review,
-- exam…) planned in the Lesson Planner and ticked in Daily Marking.
--
-- 0016 created the column with an unnamed CHECK, which Postgres names
-- lesson_plan_items_item_type_check. Dropped IF EXISTS and re-added, so the
-- script is safe to run twice. Run as the table owner (swaispostgres).

BEGIN;

ALTER TABLE public.lesson_plan_items
    DROP CONSTRAINT IF EXISTS lesson_plan_items_item_type_check;

ALTER TABLE public.lesson_plan_items
    ADD CONSTRAINT lesson_plan_items_item_type_check
    CHECK (item_type IN ('subtopic', 'activity', 'extra'));

COMMIT;
