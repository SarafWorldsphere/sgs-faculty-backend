import json
import logging
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, or_, text
from sqlalchemy.orm import Session

from app.api.deps import get_current_teacher
from app.db.session import get_db
from app.models.lesson_plan import TeacherLessonPlan
from app.models.lesson_plan_item import DailyMarkingItemLog, LessonPlanItem
from app.models.subject import SubjectMaster
from app.models.teacher import TeacherMaster
from app.services.teacher_subjects import subject_ids_for
from app.schemas.lesson_plan import (
    LessonPlanGenerateRequest,
    LessonPlanSaveRequest,
    LessonPlanCompletionRequest,
    LessonPlanListResponse,
    LessonPlanOut,
    LessonPlanItemOut,
    LessonPlanItemsResponse,
    LessonPlanItemsLogRequest,
    LessonPlanItemsLogResponse,
)
from app.services.ai_service import generate_lesson_plan
from app.services.lesson_plan_items_service import (
    completion_percent,
    replace_items_for_plan,
    share_with_sibling_sections,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/lesson-plans", tags=["lesson-plans"])


@router.post("/generate")
async def generate(
    body: LessonPlanGenerateRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """Call the AI service and return a structured lesson plan."""
    if not body.chapter:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="topic is required",
        )
    # db is for the header's class name only — class_id alone printed as
    # "Class 32 A", the row number rather than the class.
    return await generate_lesson_plan(body, teacher, db)


@router.get("", response_model=LessonPlanListResponse)
def list_plans(
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    # Plans this teacher wrote, plus plans anyone wrote for a class and
    # subject they also teach.
    #
    # A plan was readable only by its author, so a teacher covering a
    # colleague's lesson could not see the plan that already existed for it,
    # and neither could the class teacher. Reading is shared; writing and
    # marking complete are not — those still check teacher_id, so nobody can
    # alter or close someone else's plan.
    #
    # A plan with no class or subject recorded stays private to its author,
    # which is every plan saved before migration 0013.
    mine = TeacherLessonPlan.teacher_id == teacher.teacher_id

    pairs = {
        (s.class_id, s.subject_id)
        for s in db.query(SubjectMaster)
                   .filter(SubjectMaster.subject_id.in_(subject_ids_for(db, teacher)))
                   .all()
        if s.class_id and s.subject_id
    }

    visible = mine
    if pairs:
        shared = or_(*[
            and_(TeacherLessonPlan.class_id == c, TeacherLessonPlan.subject_id == sub)
            for c, sub in pairs
        ])
        visible = or_(mine, shared)

    records = (
        db.query(TeacherLessonPlan)
        .filter(visible)
        .order_by(TeacherLessonPlan.created_at.desc())
        .all()
    )

    # One query for the authors, rather than one per plan.
    author_ids = {r.teacher_id for r in records if r.teacher_id != teacher.teacher_id}
    author_names = {}
    if author_ids:
        author_names = {
            t.teacher_id: t.full_name
            for t in db.query(TeacherMaster)
                       .filter(TeacherMaster.teacher_id.in_(author_ids)).all()
        }

    plans: list[LessonPlanOut] = []
    for record in records:
        # plan_data holds the full structured plan as a JSON string.
        try:
            full = json.loads(record.plan_data) if record.plan_data else {}
        except (ValueError, TypeError):
            full = {}
        # Backfill summary fields so the viewer always has them, even for
        # legacy rows saved before a field existed.
        full.setdefault("title", record.title)
        full.setdefault("chapter_text", record.chapter_text)
        full.setdefault("duration_minutes", record.duration_minutes)

        plans.append(LessonPlanOut(
            is_mine=(record.teacher_id == teacher.teacher_id),
            author_name=author_names.get(record.teacher_id),
            lesson_plan_id=record.lesson_plan_id,
            title=record.title,
            chapter_text=record.chapter_text,
            duration_minutes=record.duration_minutes,
            created_at=record.created_at,
            plan=full,
        ))

    return LessonPlanListResponse(plans=plans)


@router.post("", status_code=status.HTTP_201_CREATED)
def save_plan(
    body: LessonPlanSaveRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    plan = body.plan
    record = TeacherLessonPlan(
        teacher_id=teacher.teacher_id,
        title=plan.get("title", "Untitled Plan"),
        chapter_text=plan.get("chapter_text"),
        duration_minutes=plan.get("duration_minutes"),
        plan_data=json.dumps(plan),
        # Recorded so colleagues teaching the same class and subject can read
        # the plan. Without them it is saved unscoped and stays private to
        # the author, which is how every plan behaved before this.
        class_id=body.classId,
        subject_id=body.subjectId,
        created_at=datetime.now(timezone.utc),
    )
    db.add(record)
    # flush, not commit: the plan needs its id so its items can point at it,
    # and both are written in one transaction so a plan never exists without
    # the checklist Daily Marking expects to find.
    db.flush()

    # A checklist is a convenience; the plan is the work. If extraction fails
    # — an unexpected plan shape, a missing section — the plan is still saved
    # and the failure is logged. Losing a teacher's lesson plan because a
    # sub-topic list could not be built would be the wrong trade.
    items_saved = 0
    try:
        items_saved = replace_items_for_plan(db, record, body.planId)
    except Exception:
        log.exception("Could not extract items for lesson plan %s", record.lesson_plan_id)
        db.rollback()
        db.add(record)

    db.commit()
    db.refresh(record)

    # One plan per class + subject + chapter (Visala): copy it to the other
    # sections of this class that have the same chapter and no plan of their
    # own. After the commit and in its own transaction, so a failure here
    # never costs the teacher the plan they just saved.
    sections_shared = 0
    if body.planId:
        try:
            sections_shared = share_with_sibling_sections(db, record, body.planId)
            db.commit()
        except Exception:
            log.exception("Could not share lesson plan %s with other sections", record.lesson_plan_id)
            db.rollback()

    return {
        "lesson_plan_id": record.lesson_plan_id,
        "items_saved": items_saved,
        "sections_shared": sections_shared,
        "message": "Plan saved",
    }


@router.get("/items", response_model=LessonPlanItemsResponse)
def list_items(
    class_id: int,
    subject_id: int,
    period_no: int | None = None,
    plan_id: int | None = None,
    log_date: date | None = None,
    log_period: int | None = None,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """
    The checklist for one class and subject: sub-topics to tick, activities to
    choose from, and how far through the syllabus this class is.

    period_no narrows the sub-topics to the ones a plan placed in that period.
    Items with no period are always included — they belong to the subject, not
    to one slot — so a teacher never finds a period with nothing to tick.

    plan_id (syllabus_plan.plan_id) narrows the list to one chapter. Daily
    Marking sends it so "all sub-topics ticked" means the chapter is taught,
    not the whole subject. When no item carries that plan_id — lesson plans
    saved before plans were linked — the whole subject is returned as before,
    so the teacher still has something to tick.

    Row-level security scopes this to the caller's school; the query adds no
    tenant filter of its own.
    """
    rows = (
        db.query(LessonPlanItem)
        .filter(
            LessonPlanItem.class_id == class_id,
            LessonPlanItem.subject_id == subject_id,
        )
        .order_by(LessonPlanItem.item_type, LessonPlanItem.item_seq)
        .all()
    )
    if plan_id is not None and any(r.plan_id == plan_id for r in rows):
        rows = [r for r in rows if r.plan_id == plan_id]

    done_ids: set = set()
    here_ids: set = set()
    done_before: dict = {}
    for item_id, d, p in (
        db.query(DailyMarkingItemLog.item_id, DailyMarkingItemLog.log_date, DailyMarkingItemLog.period_no)
        .filter(
            DailyMarkingItemLog.class_id == class_id,
            DailyMarkingItemLog.subject_id == subject_id,
            DailyMarkingItemLog.is_completed.is_(True),
        ).all()
    ):
        done_ids.add(item_id)
        if log_date is not None and log_period is not None and d == log_date and p == log_period:
            here_ids.add(item_id)
        elif item_id not in done_before or d < done_before[item_id]:
            done_before[item_id] = d

    def out(r):
        return LessonPlanItemOut(
            item_id=r.item_id,
            item_text=r.item_text,
            item_seq=r.item_seq,
            period_no=r.period_no,
            is_completed=r.item_id in done_ids,
            done_here=r.item_id in here_ids,
            done_on=done_before.get(r.item_id),
        )

    subtopics = [
        out(r) for r in rows
        if r.item_type == "subtopic"
        and (period_no is None or r.period_no is None or r.period_no == period_no)
    ]
    activities = [out(r) for r in rows if r.item_type == "activity"]
    extras = [out(r) for r in rows if r.item_type == "extra"]

    return LessonPlanItemsResponse(
        class_id=class_id,
        subject_id=subject_id,
        subtopics=subtopics,
        activities=activities,
        extras=extras,
        completion_percent=completion_percent(db, class_id, subject_id),
    )


def _school_today():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _check_not_locked(db: Session, body: LessonPlanItemsLogRequest, teacher_id: str) -> None:
    """
    Daily Marking is editable on the day it is marked. A period whose ticks
    were saved on an earlier day is locked until the headmaster approves a
    correction (marking_correction, owned by the syllabus planner), which
    opens it for 24 hours. Ticking a past period for the first time is
    still allowed — that is late marking, not a change.
    """
    if body.log_date >= _school_today():
        return
    already_ticked = db.query(DailyMarkingItemLog.log_id).filter(
        DailyMarkingItemLog.log_date == body.log_date,
        DailyMarkingItemLog.period_no == body.period_no,
        DailyMarkingItemLog.class_id == body.class_id,
        DailyMarkingItemLog.subject_id == body.subject_id,
    ).first()
    if already_ticked is None:
        return
    unlocked = None
    try:
        with db.begin_nested():
            unlocked = db.execute(
                text(
                    "SELECT 1 FROM marking_correction "
                    "WHERE teacher_id = :teacher AND class_id = :class_id "
                    "AND log_date = :log_date AND period_no = :period_no "
                    "AND status = 'approved' AND unlocked_until > now() LIMIT 1"
                ),
                {"teacher": teacher_id, "class_id": body.class_id,
                 "log_date": body.log_date, "period_no": body.period_no},
            ).first()
    except Exception:
        # No correction table in this database yet: nothing can be unlocked.
        unlocked = None
    if unlocked is None:
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="This period was marked on an earlier day and is locked. Request a correction from the headmaster.",
        )


@router.post("/items/log", response_model=LessonPlanItemsLogResponse)
def log_items(
    body: LessonPlanItemsLogRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """
    Record what was covered in one period.

    The whole period is sent each time, not a single tick: the rows for that
    (date, period) are replaced by what the teacher now has selected. That
    makes unticking work, and makes a re-save correct rather than additive —
    a teacher fixing period 3 at 6pm must not double the count.
    """
    scoped = (
        db.query(LessonPlanItem.item_id)
        .filter(
            LessonPlanItem.class_id == body.class_id,
            LessonPlanItem.subject_id == body.subject_id,
        ).all()
    )
    allowed = {r[0] for r in scoped}
    # An id from another class, or another school, is dropped rather than
    # trusted. RLS already bars another school's rows; this bars another
    # class's within the same one.
    chosen = [i for i in body.item_ids if i in allowed]

    _check_not_locked(db, body, str(teacher.teacher_id))

    db.query(DailyMarkingItemLog).filter(
        DailyMarkingItemLog.log_date == body.log_date,
        DailyMarkingItemLog.period_no == body.period_no,
        DailyMarkingItemLog.class_id == body.class_id,
        DailyMarkingItemLog.subject_id == body.subject_id,
        DailyMarkingItemLog.teacher_id == str(teacher.teacher_id),
    ).delete(synchronize_session=False)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for item_id in chosen:
        db.add(DailyMarkingItemLog(
            item_id=item_id,
            log_date=body.log_date,
            period_no=body.period_no,
            class_id=body.class_id,
            subject_id=body.subject_id,
            teacher_id=str(teacher.teacher_id),
            is_completed=True,
            created_at=now,
            updated_at=now,
        ))
    db.commit()

    return LessonPlanItemsLogResponse(
        saved=len(chosen),
        ignored=len(body.item_ids) - len(chosen),
        completion_percent=completion_percent(db, body.class_id, body.subject_id),
    )


@router.patch("/{plan_id}/completion")
def record_completion(
    plan_id: int,
    body: LessonPlanCompletionRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    """
    Stamp the actual date of completion on a saved plan.

    Separate from generation because the teacher only knows this date after
    the lesson has been taught — at generation time the field is blank on the
    paper form too.
    """
    record = db.query(TeacherLessonPlan).filter(
        TeacherLessonPlan.lesson_plan_id == plan_id,
        TeacherLessonPlan.teacher_id == teacher.teacher_id,
    ).first()
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    try:
        plan = json.loads(record.plan_data) if record.plan_data else {}
    except (ValueError, TypeError):
        plan = {}
    plan.setdefault("header", {})["actual_completion"] = body.actualCompletion.isoformat()

    record.plan_data = json.dumps(plan)
    db.commit()
    return {"lesson_plan_id": plan_id, "actual_completion": body.actualCompletion.isoformat()}


@router.delete("/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_plan(
    plan_id: int,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    record = db.query(TeacherLessonPlan).filter(
        TeacherLessonPlan.lesson_plan_id == plan_id,
        TeacherLessonPlan.teacher_id == teacher.teacher_id,
    ).first()
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    db.delete(record)
    db.commit()
