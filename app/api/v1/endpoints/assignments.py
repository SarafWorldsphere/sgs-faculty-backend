import mimetypes
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.api.deps import get_active_class_id, get_current_teacher
from app.models.teacher import TeacherMaster
from app.schemas.assignment import (
    AssignmentListResponse, AssignmentCreate, AssignmentOut, AssignmentStudentRow,
    AssignmentStudentsResponse, SubmissionReview,
)
from app.services import assignment_service

router = APIRouter(prefix="/assignments", tags=["assignments"])


GENERIC_TYPES = {"", "application/octet-stream", "binary/octet-stream"}


def _media_type(stored: Optional[str], name: str) -> str:
    """
    The type to serve a submission under.

    The stored type is used when it says something. When it is missing or
    the generic octet-stream, it is guessed from the file name: served as
    octet-stream with nosniff, a PDF or photo cannot be shown in the tab at
    all — the browser can only download it, as a file with no extension that
    the teacher then cannot open.
    """
    stored = (stored or "").strip().lower()
    if stored not in GENERIC_TYPES and "/" in stored:
        return stored
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def _inline_disposition(name: str) -> str:
    """
    inline; filename="..." — with filename* for names that are not ASCII.

    HTTP headers are latin-1. A student's file named in Telugu or Hindi, or
    with a curly quote from a phone keyboard, put straight into filename=
    fails to encode and the request ends in a 500 instead of the file. The
    plain filename= gets an ASCII stand-in; filename* carries the real name
    for every browser that reads it.

    Quotes and line breaks are stripped: the name came from an upload, and a
    crafted one could otherwise inject a second header.
    """
    clean = name.replace('"', "").replace("\r", "").replace("\n", "")
    ascii_name = clean.encode("ascii", "ignore").decode().strip() or "submission"
    return f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean, safe="")}'


@router.get("", response_model=AssignmentListResponse)
def list_assignments(
    teacher: TeacherMaster = Depends(get_current_teacher),
    class_id: Optional[int] = Depends(get_active_class_id),
    db: Session = Depends(get_db),
):
    """Assignments for the selected class that this teacher takes, with target
    and submission counts.

    `class_id` defaults to the teacher's primary class and is refused if they
    are not assigned to it.
    """
    items = assignment_service.get_assignments(db, class_id, teacher)
    return AssignmentListResponse(assignments=items, total=len(items))


@router.post("", response_model=AssignmentOut, status_code=status.HTTP_201_CREATED)
def create_assignment(
    payload: AssignmentCreate,
    teacher: TeacherMaster = Depends(get_current_teacher),
    class_id: Optional[int] = Depends(get_active_class_id),
    db: Session = Depends(get_db),
):
    """
    Create an assignment (Assign-work modal). `student_ids` picks the
    recipients; leave it out to assign to the whole class. The work is created
    against the selected class.
    """
    try:
        return assignment_service.create_assignment(db, teacher, class_id, payload)
    except assignment_service.TargetError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.get("/{assignment_id}/students", response_model=AssignmentStudentsResponse)
def assignment_students(
    assignment_id: int,
    class_id: Optional[int] = Depends(get_active_class_id),
    db: Session = Depends(get_db),
):
    """Who the assignment went to, with each student's status."""
    result = assignment_service.get_assignment_students(db, class_id, assignment_id)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assignment not found")
    return result


@router.get("/{assignment_id}/submissions/{student_id}/file")
def submission_file(
    assignment_id: int,
    student_id: int,
    class_id: Optional[int] = Depends(get_active_class_id),
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """
    Download what one student turned in.

    Declared per student rather than per assignment on purpose: the file is a
    bytea blob, and an endpoint that returned a whole class's submissions
    would load every one of them into memory at once.

    inline, not attachment — a teacher marking thirty papers wants them to
    open in the browser, not land thirty times in Downloads.
    """
    found = assignment_service.get_submission_file(db, class_id, assignment_id, student_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Submission not found")

    content, row = found
    if content is None:
        # The row exists but holds no file — they submitted text or a link.
        # Saying "no file" is more use than a 404 that reads as "no student".
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This submission has no file attached")

    name = row.submitted_file_name or f"submission-{student_id}"
    return Response(
        content=content,
        media_type=_media_type(row.submitted_file_type, name),
        headers={
            "Content-Disposition": _inline_disposition(name),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.patch("/{assignment_id}/submissions/{student_id}", response_model=AssignmentStudentRow)
def review_submission(
    assignment_id: int,
    student_id: int,
    body: SubmissionReview,
    class_id: Optional[int] = Depends(get_active_class_id),
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """Record marks and feedback for one student's submission."""
    try:
        row = assignment_service.save_submission_review(
            db, class_id, assignment_id, student_id,
            body.marks_obtained, body.remark,
        )
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))

    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Submission not found")

    return AssignmentStudentRow(
        student_id=row.student_id,
        status=row.status,
        submitted_at=row.submitted_at,
        submission_text=row.submission_text,
        submission_link=row.submission_link,
        submitted_file_name=row.submitted_file_name,
        submitted_file_size=row.submitted_file_size,
        marks_obtained=float(row.marks_obtained) if row.marks_obtained is not None else None,
        total_marks=float(row.total_marks) if row.total_marks is not None else None,
        remark=row.remark,
    )
