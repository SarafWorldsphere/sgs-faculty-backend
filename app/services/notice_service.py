"""Notice service — read-only school announcements relevant to a teacher."""

import json
from typing import List
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.models.notice import NoticeBoard
from app.models.teacher import TeacherMaster
from app.schemas.notice import NoticeOut
from app.services.auth_service import get_class_context
from app.services.teacher_class_service import allowed_class_ids, assigned_rows

# recipient_role values that mean "this notice is for teachers".
_TEACHER_ROLES = {"teacher", "teachers", "faculty", "staff"}


def _details(raw) -> dict:
    """
    target_details as a dict. The admin dashboard has written it both as a
    JSON object and as a JSON-encoded string ("{\"class_id\":\"18\"}"), so
    both are read.
    """
    for _ in range(2):
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return {}
    return raw if isinstance(raw, dict) else {}


def _as_list(v) -> list[str]:
    if v is None:
        return []
    items = v if isinstance(v, list) else [v]
    return [str(i).strip().lower() for i in items if str(i).strip()]


def _targeting(db: Session, ids: list[int]) -> dict:
    """
    notice_id -> (recipient_role, target_type, target_details).

    Read through to_jsonb(row) rather than as mapped columns, so this works on
    a database that does not have the three targeting columns yet: they just
    come back as NULL and the notice is treated as an untargeted one.
    """
    if not ids:
        return {}
    rows = db.execute(
        text("""
            SELECT n.notice_id,
                   to_jsonb(n) ->> 'recipient_role' AS recipient_role,
                   to_jsonb(n) ->> 'target_type'    AS target_type,
                   to_jsonb(n) ->  'target_details' AS target_details
            FROM sgs_notice_board n
            WHERE n.notice_id = ANY(:ids)
        """),
        {"ids": ids},
    ).all()
    return {
        r.notice_id: (
            (r.recipient_role or "").strip().lower(),
            (r.target_type or "").strip().lower().replace(" ", "_"),
            _details(r.target_details),
        )
        for r in rows
    }


def _is_class_teacher_flag(db: Session, teacher: TeacherMaster) -> bool:
    """sgs_teacher_master.is_class_teacher, read the same column-safe way."""
    v = db.execute(
        text("SELECT to_jsonb(t) ->> 'is_class_teacher' FROM sgs_teacher_master t "
             "WHERE t.teacher_id::text = :tid"),
        {"tid": str(teacher.teacher_id)},
    ).scalar()
    return str(v).lower() == "true"


class _TeacherScope:
    """What a teacher is, for matching a notice's target."""

    def __init__(self, db: Session, teacher: TeacherMaster):
        self.teacher_id = str(teacher.teacher_id)
        self.class_ids = {str(c) for c in allowed_class_ids(db, teacher)}

        rows = assigned_rows(db, teacher)
        # class_id -> sections taught there
        self.sections: dict[str, set[str]] = {}
        if teacher.class_id:
            self.sections[str(teacher.class_id)] = {
                s.strip().lower() for s in (teacher.section_1, teacher.section_2) if s and s.strip()
            }
        for r in rows:
            self.sections.setdefault(str(r.class_id), set()).add((r.section or "").strip().lower())

        self.subjects = {
            s.strip().lower()
            for s in (teacher.subject_name or "").split(",") if s.strip()
        } | {(r.subject_name or "").strip().lower() for r in rows if r.subject_name}

        self.class_teacher_of = {str(r.class_id) for r in rows if r.is_class_teacher}
        if _is_class_teacher_flag(db, teacher) and teacher.class_id:
            self.class_teacher_of.add(str(teacher.class_id))

    def matches(self, target_type: str, d: dict) -> bool:
        class_ids = _as_list(d.get("class_id") or d.get("class_ids"))
        in_class = not class_ids or bool(self.class_ids & set(class_ids))

        if target_type in ("", "all"):
            return True
        if target_type in ("class", "classes"):
            return in_class
        if target_type == "section":
            wanted = set(_as_list(d.get("section") or d.get("sections")))
            return any(
                not wanted or (self.sections.get(c, set()) & wanted)
                for c in (class_ids or self.class_ids)
                if c in self.class_ids
            )
        if target_type == "class_teacher":
            if not self.class_teacher_of:
                return False
            return not class_ids or bool(self.class_teacher_of & set(class_ids))
        if target_type in ("subject", "subject_teacher"):
            wanted = set(_as_list(d.get("subject_name") or d.get("subject_names")
                                  or d.get("subject")))
            return in_class and (not wanted or bool(self.subjects & wanted))
        # The admin dashboard saves one teacher as
        # target_type "individual", target_details {"teacher_id": 20}.
        if target_type in ("individual", "selected"):
            wanted = set(_as_list(d.get("teacher_ids") or d.get("teacher_id")))
            return self.teacher_id.lower() in wanted
        # A target type added later that this does not know yet: show it rather
        # than silently hide a notice the school meant teachers to read.
        return True


def get_notices(db: Session, teacher: TeacherMaster, limit: int = 20) -> List[NoticeOut]:
    """
    Recent notices meant for this teacher.

    Notices posted with the newer targeting columns (recipient_role,
    target_type, target_details) are shown only when recipient_role is a
    teacher role and the target matches this teacher. Without that, every
    student- and parent-only notice with applicable_class 'all' reached the
    faculty bell and pushed it to 9+.

    Older notices with no recipient_role keep the original rule: school-wide
    ('all'), faculty-targeted, unscoped, or matching the teacher's class name.
    """
    class_name, _ = get_class_context(db, teacher)

    rows = (
        db.query(NoticeBoard)
        .filter(
            # Deleting a notice in the admin dashboard is a soft delete — it sets
            # record_status rather than removing the row. NULL is treated as
            # active: older rows predate the column being used.
            or_(
                NoticeBoard.record_status == "Active",
                NoticeBoard.record_status.is_(None),
            ),
        )
        .order_by(NoticeBoard.notice_date.desc().nullslast(),
                  NoticeBoard.notice_id.desc())
        .limit(limit * 10)
        .all()
    )

    targeting = _targeting(db, [r.notice_id for r in rows])
    scope = None
    picked = []
    for r in rows:
        role, target_type, details = targeting.get(r.notice_id, ("", "", {}))
        if role:
            if role not in _TEACHER_ROLES:
                continue
            scope = scope or _TeacherScope(db, teacher)
            if not scope.matches(target_type, details):
                continue
        else:
            audience = (r.applicable_class or "").strip().lower()
            if not (
                audience in ("", "all")
                or "faculty" in audience
                or (class_name and class_name.lower() in audience)
            ):
                continue
        picked.append(r)
        if len(picked) >= limit:
            break

    return [
        NoticeOut(
            notice_id=r.notice_id,
            title=r.notice_title,
            text=r.notice_text,
            notice_date=r.notice_date,
            audience=r.applicable_class,
        )
        for r in picked
    ]
