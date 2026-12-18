"""
Teacher → parent notifications.

  POST /parent-notifications        send (and record) a message to a student's parents
  GET  /parent-notifications        what this teacher has sent, newest first

The Faculty UI previously showed "Notification Sent!" without calling
anything — nothing was stored and no parent was told. These endpoints make
the record real.

Delivery: each notification is also posted to the parent's Communication
Center, as a new conversation from this teacher to every parent mapped to the
child (sgs_parent_student_map). The type becomes the conversation's category
and title, and recipient_teacher_id carries the teacher, so the parent sees
who wrote and about what, and a reply comes back to this teacher's Messages.
`sent_via` stays 'manual': no SMS or push leaves the building.
"""

import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.api.deps import get_active_class_id, get_current_teacher
from app.db.session import get_db
from app.models.conversation import Conversation, ConversationMessage
from app.models.parent_notification import (
    ParentNotification, ALLOWED_TYPES, CHANNEL_MANUAL, TYPE_GENERAL,
)
from app.models.student import StudentMaster
from app.models.teacher import TeacherMaster
from app.services import student_service, teacher_class_service

router = APIRouter(prefix="/parent-notifications", tags=["parent-notifications"])

DELETED = "Deleted"
_LIVE = or_(ParentNotification.record_status.is_(None),
            ParentNotification.record_status != DELETED)


class NotificationCreate(BaseModel):
    student_id: int
    notification_type: str = TYPE_GENERAL
    message: str

    @field_validator("message")
    @classmethod
    def _message(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("Message cannot be empty")
        return v

    @field_validator("notification_type")
    @classmethod
    def _type(cls, v: str) -> str:
        v = (v or TYPE_GENERAL).strip().lower()
        if v not in ALLOWED_TYPES:
            # The column is an enum — an unknown value fails at insert with a
            # database error, so reject it here with something readable.
            raise ValueError(f"Unknown notification type: {v}")
        return v


# How each type reads in the parent's Communication Center (its category badge
# and the conversation title).
TYPE_LABELS = {
    "performance": "Performance Update",
    "homework":    "Homework",
    "attendance":  "Attendance Alert",
    "general":     "General Notice",
}


class NotificationOut(BaseModel):
    notification_id: int
    student_id: int
    student_name: Optional[str] = None
    notification_type: str
    message_text: str
    sent_via: str
    sent_at: Optional[datetime] = None
    # Parents it reached in the Communication Center. 0 = no parent account is
    # linked to this child yet, so nobody will see it.
    delivered_to: int = 0


class NotificationListResponse(BaseModel):
    notifications: list[NotificationOut]
    total: int


def _out(n: ParentNotification, student_name: Optional[str] = None,
         delivered_to: int = 0) -> NotificationOut:
    return NotificationOut(
        notification_id=n.notification_id, student_id=n.student_id,
        student_name=student_name, notification_type=n.notification_type,
        message_text=n.message_text, sent_via=n.sent_via, sent_at=n.sent_at,
        delivered_to=delivered_to,
    )


def _post_to_communication_center(db: Session, teacher: TeacherMaster, student: StudentMaster,
                                  notification_type: str, message: str, now: datetime) -> int:
    """
    Open a conversation from this teacher in each linked parent's
    Communication Center. Returns how many parents it reached.

    One conversation per parent, because the parent app lists conversations by
    parent_id. Shaped exactly as the parent app writes its own: CONV- number,
    MEDIUM priority, OPEN status, first message unread.
    """
    parent_ids = [
        r[0] for r in db.execute(
            text("SELECT DISTINCT parent_id FROM sgs_parent_student_map "
                 "WHERE student_id = :sid AND parent_id IS NOT NULL"),
            {"sid": student.student_id},
        ).all()
    ]
    label = TYPE_LABELS.get(notification_type, "General Notice")
    sender = (teacher.full_name or "Teacher").strip()
    for parent_id in parent_ids:
        conv = Conversation(
            ticket_number=f"CONV-{uuid.uuid4().hex[:8].upper()}",
            parent_id=parent_id,
            student_id=student.student_id,
            subject=label,
            category=label,
            priority="MEDIUM",
            status="OPEN",
            recipient_name=sender,
            recipient_teacher_id=str(teacher.teacher_id),
            created_at=now,
            updated_at=now,
        )
        db.add(conv)
        db.flush()   # ticket_id for the message, same transaction
        db.add(ConversationMessage(
            ticket_id=conv.ticket_id,
            sender_type="TEACHER",
            sender_name=sender,
            message=message,
            created_at=now,
            is_read=False,
        ))
    return len(parent_ids)


@router.post("", response_model=NotificationOut, status_code=status.HTTP_201_CREATED)
def send_notification(
    body: NotificationCreate,
    teacher: TeacherMaster = Depends(get_current_teacher),
    class_id: Optional[int] = Depends(get_active_class_id),
    db: Session = Depends(get_db),
):
    """Record a message to a student's parents. The student must be on this
    teacher's roll — otherwise a teacher could message any child in the school.

    `class_id` picks which of the teacher's classes the child is in; it is
    checked against their assignments before we get here."""
    student = (
        student_service.roll_query(db, class_id, teacher_class_service.sections_for(db, teacher, class_id))
        .filter(StudentMaster.student_id == body.student_id)
        .first()
    )
    if not student:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Student not in your class")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    row = ParentNotification(
        teacher_id=teacher.teacher_id,
        student_id=body.student_id,
        notification_type=body.notification_type,
        message_text=body.message,
        sent_via=CHANNEL_MANUAL,
        sent_at=now,
        created_at=now,
        record_status="Active",
        version_no=1,
    )
    db.add(row)
    # The record and the parent's copy land together or not at all.
    delivered = _post_to_communication_center(
        db, teacher, student, body.notification_type, body.message, now,
    )
    db.commit()
    db.refresh(row)
    return _out(row, student.full_name, delivered)


@router.get("", response_model=NotificationListResponse)
def list_notifications(
    student_id: Optional[int] = None,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """What this teacher has sent, newest first. `student_id` filters to one child."""
    q = (
        db.query(ParentNotification, StudentMaster.full_name)
        .outerjoin(StudentMaster, StudentMaster.student_id == ParentNotification.student_id)
        .filter(ParentNotification.teacher_id == teacher.teacher_id, _LIVE)
    )
    if student_id is not None:
        q = q.filter(ParentNotification.student_id == student_id)
    rows = q.order_by(ParentNotification.sent_at.desc().nullslast()).all()
    return NotificationListResponse(
        notifications=[_out(n, name) for n, name in rows],
        total=len(rows),
    )
