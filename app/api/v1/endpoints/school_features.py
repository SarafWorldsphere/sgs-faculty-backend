"""
Per-school switches the faculty app reads to show or hide a screen.

Kept to this backend's own keys (deps.FEATURE_DEFAULTS), read straight from
platform.tenant_features. The faculty app hides the menu item; the endpoints
behind it refuse on their own as well, so hiding is not the only guard.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import FEATURE_DEFAULTS, get_current_teacher, school_feature_enabled
from app.db.session import get_db
from app.models.teacher import TeacherMaster

router = APIRouter(prefix="/school-features", tags=["school-features"])


@router.get("")
def list_school_features(
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """{"faculty_auto_test": true, ...} for the signed-in teacher's school."""
    features = {key: school_feature_enabled(db, key) for key in FEATURE_DEFAULTS}
    db.rollback()
    return features
