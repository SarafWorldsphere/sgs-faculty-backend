"""
The exam types and competitive patterns the Auto Test screen offers.

One call returns everything the Configure step needs, because it needs all of
it before it can draw anything and three round trips would only show the
teacher a half-built form.

The response is deliberately shaped like the constants it replaces
(Swais-faculty/src/lib/testBlueprints.js), so the screen can read it with no
change to how it uses the data — `blueprint` is still a map of
questionType -> [count, marksEach].
"""

from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.deps import (
    PrincipalAdmin,
    get_current_principal_admin,
    get_current_teacher,
)
from app.db.session import get_db
from app.models.exam_blueprint import ExamBlueprint, ExamBlueprintRow, ExamPattern
from app.models.teacher import TeacherMaster
from app.services import exam_blueprint_service as svc

router = APIRouter(prefix="/exam-blueprints", tags=["exam-blueprints"])

_LIVE_STATUS = ("Active", None)


def _num(value):
    """Numeric(6,2) comes back as Decimal; JSON wants a plain number.

    12.50 is returned as 12.5 and 10.00 as 10, because the screen prints
    these straight into labels and "10.00 marks" reads wrong.
    """
    if value is None:
        return None
    f = float(value)
    return int(f) if f.is_integer() else f


def _read_blueprints(db: Session, class_id: Optional[int]):
    """Every active test type and pattern for this school, for one class.

    Shared by the teacher's Auto Test and the Principal Admin's Auto Test, so
    both generate from exactly the same formats.
    """
    every = (
        db.query(ExamBlueprint)
        .filter(
            ExamBlueprint.is_active.is_(True),
            ExamBlueprint.record_status.in_(_LIVE_STATUS),
        )
        .order_by(ExamBlueprint.display_seq, ExamBlueprint.code)
        .all()
    )
    # A blueprint with no classes is for every class.
    blueprints = [b for b in every if svc.applies_to(b, class_id)]

    # One query for every row rather than one per blueprint.
    rows_by_blueprint: dict[int, list[ExamBlueprintRow]] = {}
    if blueprints:
        ids = [b.blueprint_id for b in blueprints]
        for row in (
            db.query(ExamBlueprintRow)
            .filter(ExamBlueprintRow.blueprint_id.in_(ids))
            .order_by(ExamBlueprintRow.display_seq, ExamBlueprintRow.row_id)
            .all()
        ):
            rows_by_blueprint.setdefault(row.blueprint_id, []).append(row)

    test_types = [
        {
            "id":          b.code,
            "label":       b.label,
            "shortLabel":  b.short_label,
            "note":        b.note,
            "totalMarks":  _num(b.total_marks),
            "minutes":     b.minutes,
            "group":       b.group_name,
            "examType":    b.exam_type,
            "numbered":    b.numbered,
            "classIds":    b.class_ids,
            # Set by the Principal Admin; Auto Test must not let anyone change it.
            "locked":      True,
            # questionType -> [count, marksEach], the shape the screen reads.
            "blueprint": {
                r.question_type: [r.question_count, _num(r.marks_each)]
                for r in rows_by_blueprint.get(b.blueprint_id, [])
            },
        }
        for b in blueprints
    ]

    patterns = (
        db.query(ExamPattern)
        .filter(
            ExamPattern.is_active.is_(True),
            ExamPattern.record_status.in_(_LIVE_STATUS),
        )
        .order_by(ExamPattern.display_seq, ExamPattern.code)
        .all()
    )

    exam_patterns = [
        {
            "id":        p.code,
            "label":     p.label,
            "target":    p.target,
            "questions": p.question_count,
            "marks":     _num(p.marks_each),
            "minutes":   p.minutes,
        }
        for p in patterns
    ]

    return {
        "testTypes": test_types,
        "examPatterns": exam_patterns,
        # Says plainly that this school has nothing configured, so the screen
        # can fall back to its built-in defaults rather than drawing an empty
        # Configure step that a teacher cannot get past.
        "configured": bool(test_types),
        # The school has formats, just none for this class. The screen says
        # so instead of falling back to defaults a teacher could edit.
        "schoolConfigured": bool(every),
        # Formats are set by the Principal Admin; teachers cannot change them.
        "locked": True,
    }


@router.get("")
def list_blueprints(
    class_id: Optional[int] = Query(default=None, description="Only formats for this class."),
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """Every test type and competitive pattern configured for this school."""
    return _read_blueprints(db, class_id)


# ── Principal Admin: design the formats ─────────────────────────────────────
#
# Under /manage so the teacher route above keeps its shape. Every route here
# needs a Principal Admin token; a teacher token is refused.

def _fail(err: Exception):
    if isinstance(err, LookupError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(err))


@router.get("/manage")
def manage_list(
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    """Every blueprint, switched-off ones included, for the design screen."""
    return {"items": svc.list_for_admin(db), "question_types": list(svc.QUESTION_TYPES)}


@router.get("/manage/for-class")
def manage_for_class(
    class_id: Optional[int] = Query(default=None),
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    """What Auto Test offers for a class, read by the Principal Admin's Auto Test."""
    return _read_blueprints(db, class_id)


@router.post("/manage", status_code=status.HTTP_201_CREATED)
def manage_create(
    payload: dict = Body(...),
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    try:
        return svc.create(db, payload, admin.user_id)
    except (svc.BlueprintError, LookupError) as err:
        db.rollback()
        _fail(err)


@router.put("/manage/order")
def manage_reorder(
    payload: dict = Body(...),
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    """Body: {"ids": [3, 1, 2]} — the order teachers see the formats in."""
    try:
        return {"items": svc.reorder(db, payload.get("ids") or [], admin.user_id)}
    except svc.BlueprintError as err:
        db.rollback()
        _fail(err)


@router.get("/manage/{blueprint_id}")
def manage_get(
    blueprint_id: int,
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    try:
        return svc.get_one(db, blueprint_id)
    except LookupError as err:
        _fail(err)


@router.put("/manage/{blueprint_id}")
def manage_update(
    blueprint_id: int,
    payload: dict = Body(...),
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    """Changes apply to new papers only; saved papers keep their snapshot."""
    try:
        return svc.update(db, blueprint_id, payload, admin.user_id)
    except (svc.BlueprintError, LookupError) as err:
        db.rollback()
        _fail(err)


@router.patch("/manage/{blueprint_id}/active")
def manage_set_active(
    blueprint_id: int,
    payload: dict = Body(...),
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    """Body: {"is_active": false}. There is no delete: papers point at these."""
    try:
        return svc.set_active(db, blueprint_id, bool(payload.get("is_active")), admin.user_id)
    except (svc.BlueprintError, LookupError) as err:
        db.rollback()
        _fail(err)
