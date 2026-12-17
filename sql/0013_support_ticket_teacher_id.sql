-- 0013: identify the teacher on a Communication Center conversation by id.
--
-- sgs_support_tickets only knew the teacher as recipient_user_id (an
-- sgs_users_masters id, which no SGS teacher has: a users row there means
-- Admin/Headmaster access) or as recipient_name (a name, not identity).
-- recipient_teacher_id is sgs_teacher_master.teacher_id (varchar, e.g. '16',
-- 'T001'). Written by the parent app when a parent picks a teacher, and by
-- faculty when a teacher uses Inform Parent. Read by both.
--
-- Additive and nullable: existing rows keep working through the old columns.
-- MUST run before the parent and faculty code that reads it is deployed,
-- because both declare the column in their models.
-- Run as the table owner (swaispostgres on production).

ALTER TABLE sgs_support_tickets
    ADD COLUMN IF NOT EXISTS recipient_teacher_id varchar(50);

CREATE INDEX IF NOT EXISTS ix_sgs_support_tickets_recipient_teacher_id
    ON sgs_support_tickets (recipient_teacher_id);

-- Backfill: tickets saved before this column existed, matched to a teacher by
-- the name the parent picked, only where that name belongs to exactly one
-- active teacher. Ambiguous names are left NULL (faculty still matches those
-- by name plus class).
UPDATE sgs_support_tickets t
   SET recipient_teacher_id = m.teacher_id
  FROM (
        SELECT LOWER(TRIM(full_name)) AS name_key, MIN(teacher_id::text) AS teacher_id
          FROM sgs_teacher_master
         WHERE COALESCE(record_status, 'Active') = 'Active'
         GROUP BY LOWER(TRIM(full_name))
        HAVING COUNT(*) = 1
       ) m
 WHERE t.recipient_teacher_id IS NULL
   AND LOWER(TRIM(t.recipient_name)) = m.name_key;

SELECT ticket_id, recipient_name, recipient_teacher_id
  FROM sgs_support_tickets ORDER BY ticket_id;
