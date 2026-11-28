-- 0014: give every assessment a number.
--
-- Two tests set on the same day for the same class and subject are shown as
-- two identical cards — same title, same date, same subject — with nothing
-- to tell them apart. The title does not help: it is free text on the Marks
-- Entry screen, pre-filled with a suggestion most teachers accept, so two
-- weekly English tests are called the same thing by default. And comparing
-- titles cannot find duplicates either, because "Weekly Test — English" and
-- "Weekly test - English" are the same test to a person and different
-- strings to a database.
--
-- So the number does not come from the name. It is the nth assessment of
-- that type, for that class and subject, in that academic year — worked out
-- from what the system already knows and stored with the row.
--
-- Stored rather than computed on read, because a number that moves is not an
-- identifier: deleting test 2 must not turn test 3 into test 2 after it has
-- been printed on a paper and told to a class.
--
-- Nullable: existing assessments keep no number and display exactly as they
-- do today. Only new ones are numbered.
--
-- Must run as the table owner (swaispostgres). Safe to run more than once.
--
--   psql "$DATABASE_URL" -f sql/0014_assessment_seq_no.sql

BEGIN;

ALTER TABLE assessments ADD COLUMN IF NOT EXISTS seq_no INTEGER;

-- The lookup the service runs on every create: the highest number so far for
-- this class, subject and type.
CREATE INDEX IF NOT EXISTS ix_assessments_seq_scope
    ON assessments (tenant_id, class_id, subject, assessment_type, seq_no DESC);

COMMIT;

-- Existing rows stay unnumbered on purpose. To number the history instead —
-- only if the school wants it, and knowing it renames tests already sat:
--
--   WITH ranked AS (
--     SELECT assessment_id,
--            row_number() OVER (PARTITION BY tenant_id, class_id, subject,
--                                            assessment_type
--                               ORDER BY assessment_date, assessment_id) AS n
--     FROM assessments WHERE seq_no IS NULL
--   )
--   UPDATE assessments a SET seq_no = r.n FROM ranked r
--    WHERE a.assessment_id = r.assessment_id;
