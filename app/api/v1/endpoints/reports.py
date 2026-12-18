from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.api.deps import get_active_class_id, get_current_teacher
from app.models.teacher    import TeacherMaster
from app.models.student    import StudentMaster
import re

from app.models.assessment import Assessment, AssessmentResult
from app.models.exam       import ExamMaster
from app.schemas.report    import ReportMark, ReportResponse, ReportTest, StudentReportRow
from app.services import student_service, teacher_class_service

router = APIRouter(prefix="/reports", tags=["reports"])


def _group(exam_name: Optional[str]) -> str:
    """Which filter chip a test sits under on the Reports grid."""
    name = (exam_name or "").strip().lower()
    if re.match(r"^p\.?\s*t\b|^pt\s*-?\s*\d|^periodic", name):
        return "pt"
    if re.search(r"term|half|annual|final|quarterly|summative", name):
        return "term"
    if not name or re.search(r"weekly|class\s*test|^ct\b|unit|slip", name):
        return "weekly"
    return "other"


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
        student_service.roll_query(db, class_id, teacher_class_service.sections_for(db, teacher, class_id))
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
            section=student.section,
            total_assessed=len(marks_list),
            average_marks=avg_raw,
            average_percent=avg_pct,
            highest_marks=max(marks_list) if marks_list else None,
            lowest_marks=min(marks_list) if marks_list else None,
            rank=0,
        ))

    # The marks grid: every test of this teacher that a student on this roll
    # sat, and each student's mark in it. One query, not one per student.
    ids = [s.student_id for s in students]
    tests: dict[int, ReportTest] = {}
    marks_by_student: dict[int, list[ReportMark]] = {}
    if ids:
        hits = (
            db.query(AssessmentResult, Assessment, ExamMaster.exam_name)
            .join(Assessment, Assessment.assessment_id == AssessmentResult.assessment_id)
            .outerjoin(ExamMaster, ExamMaster.exam_id == Assessment.exam_id)
            .filter(AssessmentResult.student_id.in_(ids), Assessment.teacher_id == tid)
            .all()
        )
        for r, a, exam_name in hits:
            mx = float(a.max_marks or 0)
            if a.assessment_id not in tests:
                tests[a.assessment_id] = ReportTest(
                    assessment_id=a.assessment_id, title=a.title or "",
                    exam_name=exam_name, group=_group(exam_name),
                    subject=a.subject, max_marks=mx, date=a.assessment_date,
                )
            absent = bool(r.is_absent)
            m = None if absent or r.marks_obtained is None else float(r.marks_obtained)
            marks_by_student.setdefault(r.student_id, []).append(ReportMark(
                assessment_id=a.assessment_id, marks=m, absent=absent,
                percent=round(m / mx * 100, 1) if m is not None and mx else None,
            ))
    for row in rows:
        row.marks = marks_by_student.get(row.student_id, [])

    rows.sort(key=lambda r: (-(r.average_percent or 0), r.roll_number))
    for i, row in enumerate(rows, start=1):
        row.rank = i

    # The header follows the class being reported on, not the teacher's primary
    # one.
    option = next(
        (o for o in teacher_class_service.class_options(db, teacher) if o.class_id == class_id),
        None,
    )
    sections = ", ".join(option.sections) if option and option.sections else None

    return ReportResponse(
        teacher_id=tid,
        class_name=(option.class_name if option and option.class_name else str(class_id) if class_id else "8"),
        section=sections or teacher.section_1 or "A",
        total_students=len(students),
        total_assessments=total_assessments,
        students=rows,
        tests=sorted(tests.values(), key=lambda t: (t.date is None, t.date, t.exam_name or "", t.title)),
    )
