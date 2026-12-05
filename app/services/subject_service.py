"""Subject service — subjects scoped to a teacher's class."""

from typing import List

from sqlalchemy.orm import Session

from app.models.subject import SubjectMaster
from app.models.teacher import TeacherMaster
from app.schemas.subject import SubjectOut
from app.services.teacher_subjects import subject_ids_for


def get_subjects(db: Session, teacher: TeacherMaster, class_id=None) -> List[SubjectOut]:
    """
    The subjects this teacher takes, in the given class.

    This used to return every subject in the class, unfiltered. /chapters, by
    contrast, has always scoped to the teacher — so the subject dropdown
    offered choices the chapter call then refused with
    "subject_not_assigned_to_teacher", and the teacher saw an empty chapter
    list with nothing to explain it. The two now resolve the same set, which
    is the point: a subject that cannot produce chapters should not be
    offered.

    The intersection is taken rather than replacing the query outright. When
    it comes back empty — a teacher whose assignment was never entered, or a
    class that is not theirs — the class's full list is returned as before.
    An empty dropdown tells the teacher nothing; the wide list at least lets
    them work, and that was the behaviour here until now.
    """
    query = db.query(SubjectMaster).filter(
        SubjectMaster.subject_name.isnot(None),
        SubjectMaster.subject_name != "",
        ~SubjectMaster.subject_name.ilike("TEST_%"),
    )
    if class_id is not None:
        query = query.filter(SubjectMaster.class_id == class_id)

    rows = query.order_by(SubjectMaster.subject_name).all()

    mine = set(subject_ids_for(db, teacher))
    if mine:
        scoped = [r for r in rows if r.subject_id in mine]
        if scoped:
            rows = scoped

    return [
        SubjectOut(
            subject_id=r.subject_id,
            subject_name=r.subject_name,
            subject_code=r.subject_code,
        )
        for r in rows
    ]
