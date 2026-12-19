"""
Assignment service — list, create, and who each assignment went to.

An assignment row in sgs_assignment_master says which *class* it belongs to.
Which *students* actually received it lives in sgs_assignment_results: one row
per target, written at creation with status "assigned" and filled in as they
submit. Every assignment gets those rows — a class-wide one simply targets the
whole roll — so consumers (student and parent dashboards) can read a student's
assignments by joining results on student_id rather than guessing from class_id.
"""

from datetime import datetime
from typing import List
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from app.models.assignment import AssignmentMaster, AssignmentResult
from app.models.chapter_master import ChapterMaster
from app.models.subject import SubjectMaster
from app.models.student import StudentMaster
from app.models.teacher import TeacherMaster
from app.models.user import UserMaster
from app.schemas.assignment import (
    AssignmentOut, AssignmentCreate, AssignmentStudentRow, AssignmentStudentsResponse,
)
from app.services import s3_service, student_service, teacher_class_service

STATUS_ASSIGNED = "assigned"


class TargetError(ValueError):
    """A requested student is not on the teacher's roll."""


def _subject_name(db: Session, subject_id) -> str | None:
    if not subject_id:
        return None
    s = db.query(SubjectMaster).filter(SubjectMaster.subject_id == subject_id).first()
    return s.subject_name if s else None


def _chapter_name(db: Session, chapter_id) -> str | None:
    if not chapter_id:
        return None
    c = db.query(ChapterMaster).filter(ChapterMaster.chapter_id == chapter_id).first()
    return c.chapter_name if c else None


def _to_out(db: Session, a: AssignmentMaster) -> AssignmentOut:
    # One aggregate rather than a query per number: the Assignments page lists
    # every assignment of the class, and each count was its own round trip.
    #
    # Reviewed = a submission the teacher has marked or written feedback on.
    # Counted among submissions only — marks on a row nobody submitted are not
    # a review of anything.
    submitted_flag = AssignmentResult.submitted_at.isnot(None)
    reviewed_flag = submitted_flag & (
        AssignmentResult.marks_obtained.isnot(None)
        | (func.coalesce(func.trim(AssignmentResult.remark), "") != "")
    )
    # Per student, not per row: the student app adds its own row on submit
    # next to the one created on assign, so a row count shows one student twice.
    total, submitted, reviewed = (
        db.query(
            func.count(func.distinct(AssignmentResult.student_id)),
            func.count(func.distinct(AssignmentResult.student_id)).filter(submitted_flag),
            func.count(func.distinct(AssignmentResult.student_id)).filter(reviewed_flag),
        )
        .filter(AssignmentResult.assignment_id == a.assignment_id)
        .one()
    )
    return AssignmentOut(
        assignment_id=a.assignment_id,
        title=a.assignment_title,
        subject=_subject_name(db, a.subject_id),
        chapter_id=a.chapter_id,
        chapter_name=_chapter_name(db, a.chapter_id),
        due_date=a.due_date,
        submitted_count=submitted or 0,
        reviewed_count=reviewed or 0,
        total_students=total or 0,
        sections=_sections_of(db, a.assignment_id),
    )


def _sections_of(db: Session, assignment_id) -> list[str]:
    """Sections of the students an assignment was given to, upper-cased."""
    rows = (
        db.query(func.upper(func.trim(StudentMaster.section)))
        .join(AssignmentResult, AssignmentResult.student_id == StudentMaster.student_id)
        .filter(
            AssignmentResult.assignment_id == assignment_id,
            func.coalesce(func.trim(StudentMaster.section), "") != "",
            # Only students on the roll, the same rule as Marks Entry and the
            # Students page — a Deleted/Inactive student must not add a section.
            StudentMaster.is_active.is_(True),
            or_(StudentMaster.record_status == "Active", StudentMaster.record_status.is_(None)),
        )
        .distinct()
        .all()
    )
    return sorted(s for (s,) in rows)


def get_assignments(db: Session, class_id, teacher: TeacherMaster | None = None) -> List[AssignmentOut]:
    """The class's assignments this teacher should see, with per-assignment counts.

    The caller resolves class_id through get_active_class_id, so it is always a
    class the teacher is assigned to. A class holds several sections and every
    subject, so the class alone showed each teacher everyone's work: a Maths
    teacher saw Social Science homework, and its overdue counts. Narrowed here:

      subject teacher  their subjects, in the sections they teach them
      class teacher    every subject, for their own section
      either           anything they assigned themselves

    A teacher with nothing recorded about what they teach keeps the old view.
    """
    if not class_id:
        return []
    rows = (
        db.query(AssignmentMaster)
        .filter(AssignmentMaster.class_id == class_id)
        .order_by(AssignmentMaster.due_date.asc().nullslast())
        .all()
    )
    items = [_to_out(db, a) for a in rows]
    if teacher is None:
        return items

    scope = teacher_class_service.assignment_scope(db, teacher, class_id)
    if scope is None:
        return items
    own = _resolve_user_id(db, teacher)
    return [
        out for a, out in zip(rows, items)
        if (own is not None and a.assigned_by == own) or scope.sees(out.subject, out.sections)
    ]


def _resolve_user_id(db: Session, teacher: TeacherMaster):
    """
    assigned_by has a FK to sgs_users_masters(user_id) — a different id space
    from teacher_id, so writing the teacher_id straight in violates the
    constraint. Match the teacher to their user row by email and fall back to
    NULL (the column is nullable) rather than failing the whole insert.
    """
    if not teacher.email_id:
        return None
    user = (
        db.query(UserMaster)
        .filter(func.lower(UserMaster.email_id) == teacher.email_id.lower())
        .first()
    )
    if not user:
        user = (
            db.query(UserMaster)
            .filter(func.lower(UserMaster.login_id) == teacher.email_id.lower())
            .first()
        )
    return user.user_id if user else None


def _resolve_targets(db: Session, class_id, requested: list[int] | None, sections: list[str] | None = None) -> list[int]:
    """
    The student ids this assignment goes to. Empty request = the whole roll of
    the class being assigned. Any requested id not on that roll is rejected
    outright — a teacher can only assign work to a class they are assigned to,
    and only to children in it.
    """
    roll = {sid for (sid,) in student_service.roll_query(db, class_id, sections)
                                            .with_entities(StudentMaster.student_id).all()}
    if not requested:
        return sorted(roll)
    strangers = [sid for sid in requested if sid not in roll]
    if strangers:
        raise TargetError(f"Students not in your class: {strangers}")
    return list(requested)


def create_assignment(
    db: Session, teacher: TeacherMaster, class_id, payload: AssignmentCreate
) -> AssignmentOut:
    """Create an assignment and record who it went to (Assign-work modal)."""
    own_sections = teacher_class_service.sections_for(db, teacher, class_id)
    sections = own_sections
    if payload.sections:
        picked = sorted({s.strip().upper() for s in payload.sections if s and s.strip()})
        if own_sections is not None:
            strangers = [s for s in picked if s not in own_sections]
            if strangers:
                raise TargetError(f"Sections not in your class: {strangers}")
        sections = picked or own_sections
    targets = _resolve_targets(db, class_id, payload.student_ids, sections)
    if not targets:
        raise TargetError("No students on the roll for this class and section.")
    assigned_by = _resolve_user_id(db, teacher)
    now = datetime.utcnow()

    a = AssignmentMaster(
        assignment_title=payload.title,
        assignment_text=payload.text,
        subject_id=payload.subject_id,
        chapter_id=payload.chapter_id,
        due_date=payload.due_date,
        class_id=class_id,
        assigned_by=assigned_by,
        created_datetime=now,
        record_status="Active",
        version_no=1,
    )
    db.add(a)
    db.flush()   # need assignment_id for the result rows, same transaction

    # The results table denormalises title/subject/due date so the student
    # apps can list without joining back; keep those in step with the master.
    db.add_all([
        AssignmentResult(
            assignment_id=a.assignment_id,
            student_id=sid,
            subject_id=payload.subject_id,
            assignment_title=payload.title,
            due_date=payload.due_date,
            status=STATUS_ASSIGNED,
            created_datetime=now,
            record_status="Active",
            version_no=1,
        )
        for sid in targets
    ])
    db.commit()
    db.refresh(a)
    return _to_out(db, a)


def get_assignment_students(db: Session, class_id, assignment_id: int) -> AssignmentStudentsResponse | None:
    """Who an assignment went to and where each of them stands.

    Scoped to the class being viewed, so an assignment belonging to another
    class is not found rather than exposed.
    """
    a = (
        db.query(AssignmentMaster)
        .filter(AssignmentMaster.assignment_id == assignment_id,
                AssignmentMaster.class_id == class_id)
        .first()
    )
    if not a:
        return None
    rows = (
        db.query(AssignmentResult, StudentMaster)
        .join(StudentMaster, StudentMaster.student_id == AssignmentResult.student_id)
        .filter(AssignmentResult.assignment_id == assignment_id)
        .order_by(StudentMaster.roll_no, *_BEST_ROW_FIRST)
        .all()
    )
    # A student can have two rows (see _BEST_ROW_FIRST); keep the first, the
    # submitted one.
    seen = set()
    rows = [(r, s) for r, s in rows if not (s.student_id in seen or seen.add(s.student_id))]
    students = [
        AssignmentStudentRow(
            student_id=s.student_id, full_name=s.full_name, roll_no=s.roll_no,
            section=(s.section or "").strip() or None,
            status=r.status, submitted_at=r.submitted_at,
            submission_text=r.submission_text,
            submission_link=r.submission_link,
            submitted_file_name=r.submitted_file_name,
            submitted_file_size=r.submitted_file_size,
            marks_obtained=float(r.marks_obtained) if r.marks_obtained is not None else None,
            total_marks=float(r.total_marks) if r.total_marks is not None else None,
            remark=r.remark,
        )
        for r, s in rows
    ]
    return AssignmentStudentsResponse(
        assignment_id=assignment_id,
        title=a.assignment_title,
        students=students,
        total=len(students),
        submitted_count=sum(1 for x in students if x.submitted_at is not None),
    )


# The student app does not update the row created on assign: it inserts a
# second row for the same student when they submit (seen on prod, 18 Dec 2026).
# Wherever one row per student is needed, take the submitted one, newest first.
_BEST_ROW_FIRST = (
    AssignmentResult.submitted_at.desc().nullslast(),
    AssignmentResult.assignment_result_id.desc(),
)


def _submission_row(db: Session, class_id, assignment_id: int, student_id: int):
    """
    One student's submission, confirmed to belong to the class being viewed.

    The class check is on the assignment, not the result: a result row alone
    says nothing about who may see it, so without joining back to the
    assignment a teacher could read another class's submission by changing the
    id in the URL.
    """
    return (
        db.query(AssignmentResult)
        .join(AssignmentMaster,
              AssignmentMaster.assignment_id == AssignmentResult.assignment_id)
        .filter(
            AssignmentResult.assignment_id == assignment_id,
            AssignmentResult.student_id == student_id,
            AssignmentMaster.class_id == class_id,
        )
        .order_by(*_BEST_ROW_FIRST)
        .first()
    )


def get_submission_file(db: Session, class_id, assignment_id: int, student_id: int):
    """
    The bytes a student turned in, with the name and type to serve them under.

    Returns None when there is no such submission, and (None, row) when the
    row exists but holds no file — the caller tells those apart, because "no
    such student" and "that student submitted text, not a file" are different
    answers to give a teacher.

    The blob is read here and only here. It is deliberately not mapped on the
    model, so listing a class of submissions can never drag forty files into
    memory; this fetches exactly one, by column, for one row.
    """
    row = _submission_row(db, class_id, assignment_id, student_id)
    if row is None:
        return None

    content = db.execute(
        text("""
            SELECT submitted_file_content
              FROM public.sgs_assignment_results
             WHERE assignment_result_id = :rid
        """),
        {"rid": row.assignment_result_id},
    ).scalar()

    if content is not None:
        return (bytes(content), row)

    # The student dashboard now uploads to S3 and keeps only an s3:// link in
    # submitted_file_s3_url (the blob stays NULL). Read through to_jsonb so a
    # database that has not got that column yet answers NULL instead of erroring;
    # the blob is NULL on this path, so the row is small.
    s3_url = db.execute(
        text("""
            SELECT to_jsonb(r) ->> 'submitted_file_s3_url'
              FROM public.sgs_assignment_results r
             WHERE assignment_result_id = :rid
        """),
        {"rid": row.assignment_result_id},
    ).scalar()
    if s3_url:
        data = s3_service.read_object(s3_url)
        if data is not None:
            return (data, row)
    return (None, row)


def save_submission_review(db: Session, class_id, assignment_id: int,
                           student_id: int, marks, remark):
    """
    Record the teacher's marks and feedback against one submission.

    Both are optional and set independently: clearing the marks box should not
    wipe feedback that was written earlier, and vice versa. A field is only
    written when the caller actually sent it.
    """
    row = _submission_row(db, class_id, assignment_id, student_id)
    if row is None:
        return None

    if marks is not None:
        # The assignment's own total is the ceiling. Without this a slip of
        # the keyboard — 95 instead of 9.5 — is stored and then shown to the
        # student as their result.
        if row.total_marks is not None and marks > float(row.total_marks):
            raise ValueError(
                f"Marks cannot exceed the total of {float(row.total_marks):g}"
            )
        row.marks_obtained = marks

    if remark is not None:
        cleaned = remark.strip()
        row.remark = cleaned or None

    db.commit()
    db.refresh(row)
    return row
