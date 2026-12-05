from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_teacher
from app.db.session import get_db
from app.models.class_master import ClassMaster
from app.models.subject import SubjectMaster
from app.models.teacher import TeacherMaster
from app.services import teacher_class_service

router = APIRouter(prefix="/classes", tags=["classes"])


def _wide_list(db: Session) -> list[dict]:
    """
    Every class in the school that has at least one subject.

    The fallback for a teacher with no map row and no primary class. Kept
    because that is what this endpoint always returned: a teacher whose
    assignment was never entered would otherwise get an empty selector and no
    way to reach anything.
    """
    subject_classes = db.query(SubjectMaster.class_id).filter(SubjectMaster.class_id.isnot(None))

    rows = (
        db.query(ClassMaster)
        .filter(
            ClassMaster.class_name.isnot(None),
            ClassMaster.class_name != "",
            ~ClassMaster.class_name.ilike("TEST_%"),
            ClassMaster.class_id.in_(subject_classes),
        )
        .order_by(ClassMaster.class_name)
        .all()
    )

    return [
        {
            "class_id":   row.class_id,
            "class_name": row.class_name,
            "section":    row.section_name,
            "label":      f"{row.class_name}{' - ' + row.section_name if row.section_name else ''}",
        }
        for row in rows
    ]


@router.get("")
def list_classes(
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """
    The classes this teacher actually takes, with the sections they take in them.

    This used to return every class in the school, labelled with
    sgs_class_master.section_name — a property of the class record, not of the
    teacher. The two disagree: a teacher assigned to 9th B was shown "9 - A",
    because the class row carries 'A' (and one row carries the literal string
    'A,B,C'). Her own section, in sgs_teacher_class_map.section, was never read.

    Worse, the list was filtered to classes holding a subject, which silently
    dropped the teacher's real class when its subjects had not been entered
    yet — so the one class she needed was the one class missing, and a
    same-numbered class she does not teach stood in for it.

    Scoping to the teacher's own map fixes both, and makes this endpoint agree
    with /chapters, which has always scoped to the teacher. When the three
    dropdowns disagree the teacher is led to pick a class and subject that the
    chapter call then rejects as not hers, which reads as "chapters won't load".

    Sections are joined rather than split into separate entries: class_id is
    what every downstream call takes, so two entries sharing one class_id would
    be indistinguishable once picked.
    """
    options = teacher_class_service.class_options(db, teacher)

    classes = [
        {
            "class_id":   o.class_id,
            "class_name": o.class_name,
            "section":    ", ".join(o.sections) if o.sections else None,
            "label":      o.class_name + (f" - {', '.join(o.sections)}" if o.sections else ""),
        }
        for o in options
    ]

    # No assignment we can resolve. Falling back to the school-wide list keeps
    # the pre-existing behaviour for unmapped teachers rather than handing them
    # a blank selector.
    return {"classes": classes or _wide_list(db)}
