from pydantic import BaseModel, field_validator, model_validator
from typing import Optional
from datetime import datetime, date

from app.core.dates import reject_past


class LessonPlanGenerateRequest(BaseModel):
    chapterId: int
    # The teacher may retitle the chapter on the form; `topic` is the new name
    # for it. `chapterName` is the name the older frontend sends — accepted so
    # a stale build keeps working.
    topic: Optional[str] = None
    chapterName: Optional[str] = None
    noOfPeriods: int = 1
    dateOfCommencement: Optional[date] = None
    expectedCompletion: Optional[date] = None
    # Header fields default to the teacher's own record; sent only when the
    # teacher overrides them on the form.
    classSection: Optional[str] = None
    subject: Optional[str] = None
    designation: Optional[str] = None
    schoolName: Optional[str] = None

    @property
    def chapter(self) -> str:
        return (self.topic or self.chapterName or "").strip()

    # A plan is made for lessons still to be taught: neither date may be in
    # the past, and completion cannot precede commencement. actualCompletion
    # (LessonPlanCompletionRequest) is deliberately exempt — it records
    # something that already happened.
    @field_validator("dateOfCommencement")
    @classmethod
    def _start_not_past(cls, v):
        return reject_past(v, "Date of commencement")

    @field_validator("expectedCompletion")
    @classmethod
    def _end_not_past(cls, v):
        return reject_past(v, "Expected completion")

    @model_validator(mode="after")
    def _end_after_start(self):
        if (self.dateOfCommencement and self.expectedCompletion
                and self.expectedCompletion < self.dateOfCommencement):
            raise ValueError("Expected completion cannot be before date of commencement")
        return self


class LessonPlanSaveRequest(BaseModel):
    plan: dict
    # Which class and subject this plan is for. Optional so the existing
    # caller keeps working; without them the plan is saved unscoped and
    # stays visible only to the teacher who wrote it.
    classId: Optional[int] = None
    subjectId: Optional[int] = None
    # syllabus_plan.plan_id — the chapter this plan was written for.
    #
    # Without it a subject's sub-topics are one undifferentiated pool: five
    # lesson plans for five chapters become "24 sub-topics, 9 ticked", and no
    # report can say which chapter is behind. Optional because a teacher may
    # write a plan for a topic the syllabus does not list.
    planId: Optional[int] = None


class LessonPlanCompletionRequest(BaseModel):
    """Recorded after the lesson is actually taught, not at generation time."""
    actualCompletion: date


class LessonPlanOut(BaseModel):
    lesson_plan_id: int
    title: str
    chapter_text: Optional[str]
    duration_minutes: Optional[int]
    created_at: Optional[datetime]
    # Full structured plan (parsed from the stored plan_data JSON) so the
    # "View" action can render the whole plan without a second request.
    plan: Optional[dict] = None
    # False for a colleague's plan. The list now includes plans written by
    # anyone teaching the same class and subject, and only the author may
    # edit one or mark it complete — so the screen needs to tell them apart
    # rather than offering actions that will be refused.
    is_mine: bool = True
    author_name: Optional[str] = None

    class Config:
        from_attributes = True


class LessonPlanListResponse(BaseModel):
    plans: list[LessonPlanOut]


# ── Sub-topics and activities a teacher ticks while marking ──────────────────


class LessonPlanItemOut(BaseModel):
    item_id: int
    item_text: str
    item_seq: int
    # Which period a sub-topic belongs to. Null for an activity, and for a
    # sub-topic the plan could not place in one.
    period_no: Optional[int] = None
    # Whether this has been ticked on any date, not only the one being
    # marked: the checklist is progress through the syllabus, not a single
    # day's register.
    is_completed: bool = False
    # Daily Marking asks for one period (log_date + log_period). done_here is
    # "ticked in that period"; done_on is the first date it was ticked in any
    # other period, so earlier days' ticks show as done and are not re-saved.
    done_here: bool = False
    done_on: Optional[date] = None


class LessonPlanItemsResponse(BaseModel):
    class_id: int
    subject_id: int
    subtopics: list[LessonPlanItemOut]
    activities: list[LessonPlanItemOut]
    # Extra periods planned for the chapter (workbook, homework, review…).
    # Ticked in Daily Marking; never part of completion_percent.
    extras: list[LessonPlanItemOut] = []
    # Completed sub-topics over all sub-topics, as a whole number. Computed on
    # every read rather than stored — saving a plan changes the denominator
    # and marking a period changes the numerator, so a stored copy would have
    # two writers and drift away from both.
    completion_percent: int


class LessonPlanItemsLogRequest(BaseModel):
    log_date: date
    period_no: int
    class_id: int
    subject_id: int
    # The complete selection for this period, not a single tick. Sending the
    # whole set is what makes unticking work and a re-save idempotent.
    item_ids: list[int] = []


class LessonPlanItemsLogResponse(BaseModel):
    saved: int
    # Ids that belonged to another class and were dropped rather than trusted.
    # Normally zero; a number here means the screen sent something stale.
    ignored: int
    completion_percent: int
