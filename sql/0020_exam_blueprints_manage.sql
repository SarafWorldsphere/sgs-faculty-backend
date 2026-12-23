-- 0020: exam blueprints designed by the Principal Admin.
--
-- 0012 created the per-school tables and the read API Auto Test uses. Nothing
-- could change them except SQL. This adds what the Principal Admin's
-- Exam Blueprints screen needs:
--
--   exam_blueprint.class_ids       which classes the format applies to.
--                                  NULL = every class. A JSON array of
--                                  class_master ids otherwise.
--   exam_blueprint.created_by /
--   exam_blueprint.modified_by     who designed / last changed it (users_masters
--                                  user_id as text).
--   question_papers.blueprint_snapshot
--                                  the format a paper was generated with, copied
--                                  at save time, so editing a blueprint never
--                                  changes a paper or the marks entered for it.
--   question_papers.created_by_user_id
--                                  papers made in the Principal Admin's Auto
--                                  Test; teacher_id becomes nullable for them.
--
-- One active blueprint per exam type per class is checked in the API, not
-- here: "every class" (NULL) against a list cannot be a plain constraint.
--
-- Additive only, safe to run twice. Run as the table owner (swaispostgres) on
-- the saas database before deploying the faculty backend that reads these.

BEGIN;

ALTER TABLE public.exam_blueprint
    ADD COLUMN IF NOT EXISTS class_ids   JSONB,
    ADD COLUMN IF NOT EXISTS created_by  TEXT,
    ADD COLUMN IF NOT EXISTS modified_by TEXT;

-- A list, or nothing. Stops a stray object or string being saved by hand.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'exam_blueprint_class_ids_array') THEN
        ALTER TABLE public.exam_blueprint
            ADD CONSTRAINT exam_blueprint_class_ids_array
            CHECK (class_ids IS NULL OR jsonb_typeof(class_ids) = 'array');
    END IF;
END $$;

ALTER TABLE public.question_papers
    ADD COLUMN IF NOT EXISTS blueprint_snapshot JSONB,
    -- A paper the Principal Admin generated has no teacher. It records the
    -- users_masters user instead, and exactly one of the two is set.
    ADD COLUMN IF NOT EXISTS created_by_user_id BIGINT;

ALTER TABLE public.question_papers
    ALTER COLUMN teacher_id DROP NOT NULL;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'question_papers_owner_check') THEN
        ALTER TABLE public.question_papers
            ADD CONSTRAINT question_papers_owner_check
            CHECK ((teacher_id IS NOT NULL) <> (created_by_user_id IS NOT NULL));
    END IF;
END $$;

COMMIT;

-- Check:
--   SELECT column_name FROM information_schema.columns
--    WHERE table_name = 'exam_blueprint' AND column_name IN ('class_ids','created_by','modified_by');
--   SELECT column_name FROM information_schema.columns
--    WHERE table_name = 'question_papers' AND column_name = 'blueprint_snapshot';
