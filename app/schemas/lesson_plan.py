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
