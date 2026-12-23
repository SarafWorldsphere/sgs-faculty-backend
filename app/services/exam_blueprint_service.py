"""
Exam blueprints: the test formats the Principal Admin designs.

A blueprint is a test type (PT, CT, Term…) with its total marks, duration and
question mix, for some or all classes. Teachers never edit one; Auto Test
generates a paper in exactly this format.

Rules enforced here, so every caller gets them:
  * the question mix adds up to the total marks;
  * only the seven known question types;
  * one active blueprint per exam type per class (an "all classes" blueprint
    clashes with every other one of the same type);
  * codes are unique per school.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app.models.exam_blueprint import ExamBlueprint, ExamBlueprintRow

# The seven question types Auto Test knows, in paper order
# (Swais-faculty src/lib/testBlueprints.js QUESTION_TYPES).
QUESTION_TYPES = ("mcq", "fill", "truefalse", "oneword", "short", "match", "long")

GROUPS = ("school", "competitive")

LIVE_STATUS = ("Active", None)


class BlueprintError(ValueError):
    """A blueprint the Principal Admin asked for that breaks a rule."""


def num(value):
    """Decimal → plain JSON number; 12.50 → 12.5, 10.00 → 10."""
    if value is None:
        return None
    f = float(value)
    return int(f) if f.is_integer() else f


def _now():
    return datetime.now(timezone.utc)


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s[:40] or "test"


def _clean_class_ids(class_ids) -> Optional[list[int]]:
    """None/empty = every class. Otherwise a sorted list of distinct ints."""
    if not class_ids:
        return None
    try:
        out = sorted({int(c) for c in class_ids})
    except (TypeError, ValueError):
        raise BlueprintError("Classes must be a list of class ids.")
    if any(c <= 0 for c in out):
        raise BlueprintError("Classes must be a list of class ids.")
    return out


def _clean_rows(rows) -> list[tuple[str, int, Decimal]]:
    if not rows:
        raise BlueprintError("Add at least one question type.")
    seen = set()
    out = []
    for r in rows:
        qtype = str((r or {}).get("question_type") or "").strip().lower()
        if qtype not in QUESTION_TYPES:
            raise BlueprintError(f"Unknown question type: {qtype or '(empty)'}.")
        if qtype in seen:
            raise BlueprintError(f"{qtype} is listed twice.")
        seen.add(qtype)
        try:
            count = int(r.get("question_count"))
            each = Decimal(str(r.get("marks_each")))
        except Exception:
            raise BlueprintError(f"{qtype}: count and marks must be numbers.")
        if count < 0 or each < 0:
            raise BlueprintError(f"{qtype}: count and marks cannot be negative.")
        if count == 0:
            continue  # a zero row is just "not on this paper"
        out.append((qtype, count, each))
    if not out:
        raise BlueprintError("Add at least one question type.")
    # Keep the paper order, whatever order the screen sent.
    out.sort(key=lambda t: QUESTION_TYPES.index(t[0]))
    return out


def _clash_key(exam_type: Optional[str], code: str) -> str:
    """What "the same exam type" means: the recorded exam type, else the code."""
    return (exam_type or code or "").strip().lower()


def _overlaps(a: Optional[list[int]], b: Optional[list[int]]) -> bool:
    if a is None or b is None:
        return True
    return bool(set(a) & set(b))


def _check_clash(db: Session, *, key: str, class_ids, exclude_id: Optional[int]) -> None:
    q = db.query(ExamBlueprint).filter(
        ExamBlueprint.is_active.is_(True),
        ExamBlueprint.record_status.in_(LIVE_STATUS),
    )
    if exclude_id is not None:
        q = q.filter(ExamBlueprint.blueprint_id != exclude_id)
    for other in q.all():
        if _clash_key(other.exam_type, other.code) != key:
            continue
        if _overlaps(class_ids, other.class_ids):
            where = "all classes" if (class_ids is None or other.class_ids is None) else \
                "classes " + ", ".join(str(c) for c in sorted(set(class_ids) & set(other.class_ids)))
            raise BlueprintError(
                f"'{other.label}' is already the active {key.upper()} format for {where}. "
                "Switch it off or change its classes first."
            )


def validate(payload: dict) -> dict:
    """Clean and check a create/update body. Returns the cleaned values."""
    label = str(payload.get("label") or "").strip()
    if not label:
        raise BlueprintError("Name is required.")
    group = str(payload.get("group") or "school").strip().lower()
    if group not in GROUPS:
        raise BlueprintError("Group must be school or competitive.")
    try:
        total = Decimal(str(payload.get("total_marks")))
    except Exception:
        raise BlueprintError("Total marks must be a number.")
    if total <= 0:
        raise BlueprintError("Total marks must be more than 0.")
    minutes = payload.get("minutes")
    if minutes in ("", None):
        minutes = None
    else:
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            raise BlueprintError("Minutes must be a whole number.")
        if minutes <= 0:
            raise BlueprintError("Minutes must be more than 0.")

    rows = _clean_rows(payload.get("rows"))
    if group == "competitive" and any(q != "mcq" for q, _, _ in rows):
        raise BlueprintError("A competitive test is multiple choice only.")
    mix_total = sum(count * each for _, count, each in rows)
    if mix_total != total:
        diff = total - mix_total
        raise BlueprintError(
            f"Questions add up to {num(mix_total)} marks, not {num(total)} "
            f"({'short by' if diff > 0 else 'over by'} {num(abs(diff))})."
        )

    numbered = payload.get("numbered")
    if numbered:
        if not isinstance(numbered, list) or not all(isinstance(n, str) and n.strip() for n in numbered):
            raise BlueprintError("Numbering must be a list like PT-1, PT-2.")
        numbered = [n.strip() for n in numbered]
    else:
        numbered = None

    return {
        "label": label,
        "short_label": (str(payload.get("short_label") or "").strip() or label.lower()),
        "note": (str(payload.get("note") or "").strip() or None),
        "group_name": group,
        "exam_type": (str(payload.get("exam_type") or "").strip() or None),
        "numbered": numbered,
        "total_marks": total,
        "minutes": minutes,
        "class_ids": _clean_class_ids(payload.get("class_ids")),
        "rows": rows,
    }


def _rows_for(db: Session, ids: Iterable[int]) -> dict[int, list[ExamBlueprintRow]]:
    ids = list(ids)
    out: dict[int, list[ExamBlueprintRow]] = {}
    if not ids:
        return out
    for row in (
        db.query(ExamBlueprintRow)
        .filter(ExamBlueprintRow.blueprint_id.in_(ids))
        .order_by(ExamBlueprintRow.display_seq, ExamBlueprintRow.row_id)
        .all()
    ):
        out.setdefault(row.blueprint_id, []).append(row)
    return out


def to_admin_dict(b: ExamBlueprint, rows: list[ExamBlueprintRow]) -> dict:
    return {
        "blueprint_id": b.blueprint_id,
        "code": b.code,
        "label": b.label,
        "short_label": b.short_label,
        "note": b.note,
        "group": b.group_name,
        "exam_type": b.exam_type,
        "numbered": b.numbered,
        "total_marks": num(b.total_marks),
        "minutes": b.minutes,
        "class_ids": b.class_ids,
        "is_active": bool(b.is_active),
        "display_seq": b.display_seq,
        "version_no": b.version_no,
        "modified_by": b.modified_by,
        "modified_datetime": b.modified_datetime.isoformat() if b.modified_datetime else None,
        "rows": [
            {"question_type": r.question_type, "question_count": r.question_count,
             "marks_each": num(r.marks_each)}
            for r in rows
        ],
    }


def list_for_admin(db: Session) -> list[dict]:
    blueprints = (
        db.query(ExamBlueprint)
        .filter(ExamBlueprint.record_status.in_(LIVE_STATUS))
        .order_by(ExamBlueprint.display_seq, ExamBlueprint.code)
        .all()
    )
    rows = _rows_for(db, (b.blueprint_id for b in blueprints))
    return [to_admin_dict(b, rows.get(b.blueprint_id, [])) for b in blueprints]


def _unique_code(db: Session, wanted: str, exclude_id: Optional[int] = None) -> str:
    taken = {
        c for (c,) in db.query(ExamBlueprint.code)
        .filter(*( [ExamBlueprint.blueprint_id != exclude_id] if exclude_id else []))
        .all()
    }
    code, n = wanted, 2
    while code in taken:
        code = f"{wanted}_{n}"
        n += 1
    return code


def _write_rows(db: Session, blueprint_id: int, rows) -> None:
    db.query(ExamBlueprintRow).filter(ExamBlueprintRow.blueprint_id == blueprint_id).delete(
        synchronize_session=False
    )
    for seq, (qtype, count, each) in enumerate(rows, start=1):
        db.add(ExamBlueprintRow(
            blueprint_id=blueprint_id, question_type=qtype,
            question_count=count, marks_each=each, display_seq=seq,
        ))


def create(db: Session, payload: dict, user_id: int) -> dict:
    v = validate(payload)
    code = _unique_code(db, _slug(payload.get("code") or v["label"]))
    _check_clash(db, key=_clash_key(v["exam_type"], code), class_ids=v["class_ids"], exclude_id=None)
    last = db.query(ExamBlueprint.display_seq).order_by(ExamBlueprint.display_seq.desc()).first()
    b = ExamBlueprint(
        code=code, label=v["label"], short_label=v["short_label"], note=v["note"],
        total_marks=v["total_marks"], minutes=v["minutes"], group_name=v["group_name"],
        exam_type=v["exam_type"], numbered=v["numbered"], class_ids=v["class_ids"],
        display_seq=((last[0] if last else 0) or 0) + 1, is_active=True,
        created_datetime=_now(), created_by=str(user_id),
        modified_datetime=_now(), modified_by=str(user_id),
        record_status="Active", version_no=1,
    )
    db.add(b)
    db.flush()
    _write_rows(db, b.blueprint_id, v["rows"])
    db.commit()
    return get_one(db, b.blueprint_id)


def get_one(db: Session, blueprint_id: int) -> dict:
    b = db.query(ExamBlueprint).filter(
        ExamBlueprint.blueprint_id == blueprint_id,
        ExamBlueprint.record_status.in_(LIVE_STATUS),
    ).first()
    if b is None:
        raise LookupError("Blueprint not found.")
    return to_admin_dict(b, _rows_for(db, [b.blueprint_id]).get(b.blueprint_id, []))


def update(db: Session, blueprint_id: int, payload: dict, user_id: int) -> dict:
    b = db.query(ExamBlueprint).filter(
        ExamBlueprint.blueprint_id == blueprint_id,
        ExamBlueprint.record_status.in_(LIVE_STATUS),
    ).with_for_update().first()
    if b is None:
        raise LookupError("Blueprint not found.")
    # Two people editing at once: the screen sends the version it loaded.
    sent = payload.get("version_no")
    if sent is not None and int(sent) != int(b.version_no or 1):
        raise BlueprintError("Someone else changed this blueprint. Reload and try again.")
    v = validate(payload)
    if b.is_active:
        _check_clash(db, key=_clash_key(v["exam_type"], b.code),
                     class_ids=v["class_ids"], exclude_id=b.blueprint_id)
    for field in ("label", "short_label", "note", "group_name", "exam_type",
                  "numbered", "total_marks", "minutes", "class_ids"):
        setattr(b, field, v[field])
    b.modified_datetime = _now()
    b.modified_by = str(user_id)
    b.version_no = int(b.version_no or 1) + 1
    _write_rows(db, b.blueprint_id, v["rows"])
    db.commit()
    return get_one(db, blueprint_id)


def set_active(db: Session, blueprint_id: int, active: bool, user_id: int) -> dict:
    b = db.query(ExamBlueprint).filter(
        ExamBlueprint.blueprint_id == blueprint_id,
        ExamBlueprint.record_status.in_(LIVE_STATUS),
    ).with_for_update().first()
    if b is None:
        raise LookupError("Blueprint not found.")
    if active and not b.is_active:
        _check_clash(db, key=_clash_key(b.exam_type, b.code),
                     class_ids=b.class_ids, exclude_id=b.blueprint_id)
    b.is_active = bool(active)
    b.modified_datetime = _now()
    b.modified_by = str(user_id)
    b.version_no = int(b.version_no or 1) + 1
    db.commit()
    return get_one(db, blueprint_id)


def reorder(db: Session, ordered_ids: list[int], user_id: int) -> list[dict]:
    try:
        ids = [int(i) for i in ordered_ids]
    except (TypeError, ValueError):
        raise BlueprintError("Order must be a list of blueprint ids.")
    found = {
        b.blueprint_id: b for b in db.query(ExamBlueprint)
        .filter(ExamBlueprint.blueprint_id.in_(ids)).all()
    }
    for seq, bid in enumerate(ids, start=1):
        b = found.get(bid)
        if b is not None:
            b.display_seq = seq
            b.modified_by = str(user_id)
            b.modified_datetime = _now()
    db.commit()
    return list_for_admin(db)


def applies_to(b: ExamBlueprint, class_id: Optional[int]) -> bool:
    """Does this blueprint cover the class? No class asked = show all."""
    if class_id is None or not b.class_ids:
        return True
    try:
        return int(class_id) in {int(c) for c in b.class_ids}
    except (TypeError, ValueError):
        return False


def snapshot(db: Session, code: Optional[str]) -> Optional[dict]:
    """The format a paper is generated with, to store on the paper."""
    if not code:
        return None
    b = db.query(ExamBlueprint).filter(
        ExamBlueprint.code == code,
        ExamBlueprint.record_status.in_(LIVE_STATUS),
    ).first()
    if b is None:
        return None
    d = to_admin_dict(b, _rows_for(db, [b.blueprint_id]).get(b.blueprint_id, []))
    d["captured_at"] = _now().isoformat()
    return d
