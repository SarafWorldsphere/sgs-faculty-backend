"""
Shared FastAPI dependencies.

get_current_teacher — verifies JWT and returns the authenticated teacher's ID.
get_active_class_id  — resolves which class the request is about, and checks the
                       teacher is actually assigned to it.
"""

from typing import Optional

from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from saraswati_tenant import current_school
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import get_db
from app.core.security import decode_token
from app.models.teacher import TeacherMaster
from app.models.user import UserMaster
from app.services import teacher_class_service

bearer_scheme = HTTPBearer()


def _require_this_school(claims: dict) -> None:
    """Reject a token that was issued by a different school.

    Without this, a teacher signed in at one school could point the same token
    at another school's host and be served that school's data: the policy would
    scope the queries to the host's school quite happily, because the policy
    answers "whose rows" and not "may this person be here at all".

    A token minted before the school was stamped into it carries no tenant_id
    and is refused for the same reason. That logs every teacher out once, on
    the deploy that turns this on.
    """
    if claims.get("tenant_id") != current_school().tenant_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session belongs to a different school. Please sign in again.",
        )

_DEV_TEACHER = TeacherMaster(
    teacher_id=1,
    full_name="Dev Teacher",
    email_id="dev@swais.edu",
    subject_name="Social Studies",
    class_id=8,
    section_1="A",
    is_active=True,
)


def get_current_teacher(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> TeacherMaster:
    token = credentials.credentials

    if settings.APP_ENV == "development" and token == "dev":
        return _DEV_TEACHER

    payload = decode_token(token)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )

    _require_this_school(payload)

    teacher_id: int = payload.get("teacher_id")
    if not teacher_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing teacher_id")

    teacher = db.query(TeacherMaster).filter(TeacherMaster.teacher_id == teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Teacher not found")

    # This query opens a transaction that would otherwise stay open for the whole
    # request. The AI endpoints then wait up to 60s on the upstream service, and
    # the database kills any session idle *inside a transaction* for 30s
    # (idle_in_transaction_session_timeout) — which made the session teardown
    # raise and turned completed requests into 500s.
    #
    # Detaching the teacher first, then ending the transaction, leaves the session
    # merely idle. idle_session_timeout is 0, so that is never killed, and the next
    # query on this session starts a fresh transaction on its own.
    db.expunge(teacher)
    db.rollback()

    return teacher


def get_active_class_id(
    class_id: Optional[int] = Query(
        default=None,
        description="Which of the teacher's classes this request is about. "
                    "Omitted means their primary class, as before.",
    ),
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
) -> Optional[int]:
    """
    The class a class-scoped endpoint should work on.

    No class_id means the teacher's primary assignment — the behaviour every
    endpoint had before multiple classes existed, so old clients are unaffected.

    A class_id the teacher is not assigned to is refused. This is the whole
    authorisation check for the feature: the parameter comes from the client, so
    without it a teacher could read any class in the school by editing a URL.
    """
    if class_id is None:
        return teacher.class_id

    allowed = teacher_class_service.allowed_class_ids(db, teacher)
    # Same reason as above: leave the session idle rather than idle-in-transaction,
    # so a slow AI call downstream cannot have its session killed at teardown.
    db.rollback()

    if class_id not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not assigned to this class",
        )
    return class_id


# ── Principal Admin ──────────────────────────────────────────────────────────

PRINCIPAL_ADMIN_ROLE = "principal admin"


class PrincipalAdmin:
    """Who is calling from the Principal Admin app. Not a teacher.

    Carries email_id, mobile_no and full_name because the AI service logs every
    call against the email, or the phone when there is no email.
    """

    teacher_id = None
    role = "Principal Admin"
    subject_name = None
    class_id = None
    section_1 = None

    def __init__(
        self,
        user_id: int,
        full_name: Optional[str],
        email_id: Optional[str] = None,
        mobile_no: Optional[str] = None,
    ):
        self.user_id = user_id
        self.full_name = full_name
        self.email_id = email_id
        self.mobile_no = mobile_no


def get_current_principal_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> PrincipalAdmin:
    """Verify a token minted by the Principal Admin app for this backend.

    The Principal Admin app's server signs a short-lived token with this
    backend's SECRET_KEY, carrying user_id, role and tenant_id. The role in the
    token is not trusted on its own: the user must still exist in this school's
    users_masters, be active, and have the stored role 'principal admin'. So a
    token for a user who was demoted or switched off stops working at once.
    """
    payload = decode_token(credentials.credentials)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

    _require_this_school(payload)

    if str(payload.get("role") or "").strip().lower() != PRINCIPAL_ADMIN_ROLE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Principal Admin only")

    try:
        user_id = int(payload.get("user_id") or payload.get("sub"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing user_id")

    # role is a text column on saas users_masters that the model does not map.
    row = db.execute(
        text(
            "SELECT user_id, full_name, email_id, mobile_no FROM users_masters "
            "WHERE user_id = :uid AND COALESCE(is_active, true) "
            "AND LOWER(TRIM(COALESCE(role::text, ''))) = :role"
        ),
        {"uid": user_id, "role": PRINCIPAL_ADMIN_ROLE},
    ).first()
    db.rollback()  # leave the session idle, as get_current_teacher does

    if row is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a Principal Admin of this school")

    return PrincipalAdmin(
        user_id=row.user_id, full_name=row.full_name,
        email_id=row.email_id, mobile_no=row.mobile_no,
    )


# ── Per-school feature switches ──────────────────────────────────────────────

# Features this backend switches per school, and their default when the school
# has no platform.tenant_features row. Read straight from the table: the tenant
# kit's catalog drops keys it does not list, and adding one there means a kit
# release for every service.
FEATURE_DEFAULTS = {
    "faculty_auto_test": True,
}


def school_feature_enabled(db: Session, feature_key: str) -> bool:
    default = FEATURE_DEFAULTS.get(feature_key, True)
    row = db.execute(
        text(
            "SELECT enabled FROM platform.tenant_features "
            "WHERE tenant_id = CAST(:tid AS uuid) AND feature_key = :key"
        ),
        {"tid": current_school().tenant_id, "key": feature_key},
    ).first()
    return default if row is None else bool(row.enabled)


def require_faculty_auto_test(
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
) -> TeacherMaster:
    """Teacher endpoints of Auto Test refuse when the school switched it off."""
    enabled = school_feature_enabled(db, "faculty_auto_test")
    db.rollback()
    if not enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Auto Test is not enabled for teachers at this school.",
        )
    return teacher
