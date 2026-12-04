from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.api.deps import get_active_class_id, get_current_teacher
from app.models.teacher    import TeacherMaster
from app.models.student    import StudentMaster
from app.models.assessment import Assessment, AssessmentResult
from app.schemas.report    import ReportResponse, StudentReportRow
from app.services import student_service, teacher_class_service

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("", response_model=ReportResponse)
def get_report(
    teacher: TeacherMaster = Depends(get_current_teacher),
    class_id: Optional[int] = Depends(get_active_class_id),
    db: Session = Depends(get_db),
):
    tid = teacher.teacher_id
    # Same roll as the Dashboard headcount and the Students tab — see
    # student_service. This used to filter on class_id alone, so inactive and
    # deleted students were counted here but nowhere else.
    students = (
        student_service.roll_query(db, class_id)
        .order_by(StudentMaster.roll_no)
        .all()
    )
    # Teacher-wide, not per class: sgs_assessments has no class_id, only a free
    # text class_name, so there is nothing reliable to scope on. For a teacher
    # with several classes this count therefore covers all of them. The per
    # student rows below are correct — they come from the selected class's roll.
    assessments = db.query(Assessment).filter(Assessment.teacher_id == tid).all()
    total_assessments = len(assessments)

    rows: list[StudentReportRow] = []
    for student in students:
        marks_list = [
            float(r.marks_obtained)
            for r in student.results
            if not r.is_absent and r.marks_obtained is not None
            and r.assessment.teacher_id == tid
        ]
        pct_list = [
            float(r.marks_obtained) / float(r.assessment.max_marks) * 100
            for r in student.results
            if not r.is_absent and r.marks_obtained is not None
            and r.assessment.teacher_id == tid
        ]

        avg_pct = round(sum(pct_list) / len(pct_list), 1) if pct_list else None
        avg_raw = round(sum(marks_list) / len(marks_list), 1) if marks_list else None

        rows.append(StudentReportRow(
            student_id=student.student_id,
            name=student.full_name or "",
            roll_number=student.roll_no or "",
            total_assessed=len(marks_list),
            average_marks=avg_raw,
            average_percent=avg_pct,
            highest_marks=max(marks_list) if marks_list else None,
            lowest_marks=min(marks_list) if marks_list else None,
            rank=0,
        ))

    # Only students who actually sat something are ranked. Ranking everyone
    # meant that with no marks in the class every average_percent was 0, the
    # sort fell through to roll_number, and the three students with a blank
    # roll — the test users — collected rank 1, 2 and 3. The faculty screen
    # put gold, silver and bronze medals on them above a table reading "0
    # assessed" and "—" for every average.
    #
    # rank 0 is "not ranked", which the client already understands: it shows
    # "—" for the rank and suppresses the medal when total_assessed is 0.
    rows.sort(key=lambda r: (-(r.average_percent or 0), r.roll_number))
    position = 0
    for row in rows:
        if row.total_assessed > 0:
            position += 1
            row.rank = position
        else:
            row.rank = 0

    # The header follows the class being reported on, not the teacher's primary
    # one.
    option = next(
        (o for o in teacher_class_service.class_options(db, teacher) if o.class_id == class_id),
        None,
    )
    sections = ", ".join(option.sections) if option and option.sections else None

    return ReportResponse(
        teacher_id=tid,
        # The class's real name, not its id. This returned str(class_id), so
        # the screen read "Class 34" for 8th Grade A — the internal key shown
        # where a name belongs, and unrecognisable to a teacher. class_options
        # above has already resolved the name from class_master; it was simply
        # never used. class_display_name turns a bare number into "8th Grade"
        # when a class has no name of its own.
        class_name=(
            option.class_name
            if option and option.class_name
            else teacher_class_service.class_display_name(class_id) if class_id
            else ""
        ),
        section=sections or teacher.section_1 or "A",
        total_students=len(students),
        total_assessments=total_assessments,
        students=rows,
    )
