from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.api.deps import get_active_class_id
from app.models.class_master import ClassMaster
from app.models.student import StudentMaster
from app.schemas.student import StudentListResponse, StudentOut
from app.services import student_service
from app.services.teacher_class_service import class_display_name

router = APIRouter(prefix="/students", tags=["students"])


@router.get("", response_model=StudentListResponse)
def list_students(
    class_id: Optional[int] = Depends(get_active_class_id),
    db: Session = Depends(get_db),
):
    # Students linked to a class via class_id (no direct teacher_id FK in sgs
    # schema). class_id comes from get_active_class_id, which defaults to the
    # teacher's primary class and refuses any class they are not assigned to.
    # Uses the same filter as the dashboard headcount — see student_service — so
    # the two numbers cannot disagree.
    students = (
        student_service.roll_query(db, class_id)
        .order_by(StudentMaster.roll_no)
        .all()
    )

    # One lookup for the class name, not one per student: the roll is already
    # filtered to a single class, so there is at most one name to find. Falls
    # back to class_display_name for a class with no name of its own, the same
    # as every other service.
    class_names = {}
    ids = {s.class_id for s in students if s.class_id is not None}
    if ids:
        class_names = {
            c.class_id: c.class_name
            for c in db.query(ClassMaster).filter(ClassMaster.class_id.in_(ids)).all()
            if c.class_name
        }

    rows = []
    for s in students:
        row = StudentOut.model_validate(s)
        if s.class_id is not None:
            row.class_name = class_names.get(s.class_id) or class_display_name(s.class_id)
        rows.append(row)

    return StudentListResponse(students=rows, total=len(students))
