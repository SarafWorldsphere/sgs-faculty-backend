-- 0013: let colleagues read each other's lesson plans.
--
-- teacher_lesson_plans is keyed on teacher_id and nothing else, so every
-- endpoint filters on "plans I saved". A teacher covering a colleague's
-- class cannot see the plan that already exists for it, and neither can the
-- class teacher — the restriction is per author, not per class.
--
-- Sharing needs to know which class and subject a plan is for, and the row
-- does not record either. They exist only as text inside the plan_data JSON
-- blob, which is not something to filter on.
--
-- So: two columns, nullable, backfilled where the JSON makes it possible.
-- A plan whose scope cannot be resolved stays visible to its author alone,
-- which is exactly how every plan behaves today — nothing becomes less
-- private than it is now.
--
-- Must run as the table owner (swaispostgres). Safe to run more than once.
--
--   psql "$DATABASE_URL" -f sql/0013_lesson_plan_scope.sql

BEGIN;

ALTER TABLE teacher_lesson_plans ADD COLUMN IF NOT EXISTS class_id   BIGINT;
ALTER TABLE teacher_lesson_plans ADD COLUMN IF NOT EXISTS subject_id BIGINT;

-- The list query is "plans for these class/subject pairs, newest first".
CREATE INDEX IF NOT EXISTS ix_lesson_plans_scope
    ON teacher_lesson_plans (tenant_id, class_id, subject_id, created_at DESC);

-- Backfill the subject from the plan's own header, matched by name against
-- that school's subjects. The header is what the teacher saw printed, so it
-- is the most reliable thing in the blob.
--
-- Only rows where exactly one subject matches are filled: a name matching
-- two subjects in different classes cannot be resolved without guessing,
-- and a wrong class here would show a plan to the wrong staff.
--
-- The join is scoped to the plan's own school explicitly. This runs as
-- swaispostgres, which is a superuser and so ignores row-level security
-- even where it is FORCEd — the policies give no protection here. Without
-- the tenant predicate, a subject name that exists only in the *other*
-- school matches exactly one row, passes the HAVING, and writes that
-- school's class_id onto this school's plan.
--
-- And one school at a time, because `stamp_tenant` is BEFORE INSERT OR
-- UPDATE: it reads app.tenant_id and raises when the row it is stamping
-- belongs to a different school. A single statement spanning both tenants
-- therefore aborts — correctly, but it aborts. Setting the GUC per school
-- and restricting the UPDATE to that school makes the stamp a no-op.
DO $backfill$
DECLARE
    t uuid;
BEGIN
    FOR t IN SELECT DISTINCT tenant_id
               FROM teacher_lesson_plans
              WHERE subject_id IS NULL
    LOOP
        -- true = transaction-local, so it does not leak past this migration.
        PERFORM set_config('app.tenant_id', t::text, true);

        UPDATE teacher_lesson_plans p
           SET subject_id = m.subject_id,
               class_id   = m.class_id
          FROM (
                SELECT lp.lesson_plan_id,
                       min(s.subject_id) AS subject_id,
                       min(s.class_id)   AS class_id
                  FROM teacher_lesson_plans lp
                  JOIN subject_master s
                    ON s.tenant_id = lp.tenant_id
                   AND lower(btrim(s.subject_name)) =
                       lower(btrim(lp.plan_data::json -> 'header' ->> 'subject'))
                 WHERE lp.subject_id IS NULL
                   AND lp.tenant_id = t
                 GROUP BY lp.lesson_plan_id
                HAVING count(*) = 1
               ) AS m
         WHERE p.lesson_plan_id = m.lesson_plan_id
           AND p.tenant_id = t;
    END LOOP;
END
$backfill$;

COMMIT;

-- How many resolved:
--   SET app.tenant_id = '<uuid>';
--   SELECT count(*) FILTER (WHERE subject_id IS NOT NULL) AS shared,
--          count(*) FILTER (WHERE subject_id IS NULL)     AS author_only,
--          count(*) AS total
--   FROM teacher_lesson_plans;
