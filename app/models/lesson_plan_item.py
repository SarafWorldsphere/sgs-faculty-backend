"""
LessonPlanItem and DailyMarkingItemLog — the sub-topics and activities a
teacher ticks off while marking a period.

Daily Marking records taught / partly / not taken. "Partly" on its own says
nothing about which part, so these two tables carry the detail: what a lesson
plan contains, and what was actually covered on a given day.

Both are additive. Nothing here touches teacher_lesson_plans, teaching_log or
syllabus_plan — see sql/0016_lesson_plan_items.sql for why the detail is not
columns on the mark itself.

tenant_id is deliberately not declared, following the rest of this package:
the kit's stamp trigger fills it on insert and row-level security filters
every read.
"""

from sqlalchemy import BigInteger, Boolean, Column, Date, DateTime, Integer, String, Text

from app.db.session import Base


class LessonPlanItem(Base):
    __tablename__ = "lesson_plan_items"

    item_id        = Column(BigInteger, primary_key=True, autoincrement=True)
    lesson_plan_id = Column(BigInteger, nullable=False, index=True)
    # Copied from the plan so Daily Marking can look items up by class and
    # subject without joining back through teacher_lesson_plans.
    class_id       = Column(BigInteger, nullable=True)
    subject_id     = Column(BigInteger, nullable=True)
    # syllabus_plan.plan_id. No relationship and no FK: that table belongs to
    # the planner service, which deploys on its own schedule.
    plan_id        = Column(BigInteger, nullable=True)
    item_type      = Column(String(16), nullable=False)   # 'subtopic' | 'activity'
    item_text      = Column(Text,       nullable=False)
    item_seq       = Column(Integer,    nullable=False)
    # Which period a sub-topic belongs to. Null for an activity — the teacher
    # chooses those per period rather than them being fixed to one.
    period_no      = Column(Integer,    nullable=True)
    created_at     = Column(DateTime,   nullable=True)


class DailyMarkingItemLog(Base):
    __tablename__ = "daily_marking_item_logs"

    log_id       = Column(BigInteger, primary_key=True, autoincrement=True)
    item_id      = Column(BigInteger, nullable=False, index=True)
    log_date     = Column(Date,       nullable=False)
    period_no    = Column(Integer,    nullable=False)
    class_id     = Column(BigInteger, nullable=False)
    subject_id   = Column(BigInteger, nullable=False)
    # Text, matching timetable.teacher_id, which holds numeric ids ('104') and
    # staff codes ('T1002') alike. Always compare as text.
    teacher_id   = Column(String(50),  nullable=False)
    is_completed = Column(Boolean,     nullable=False, default=True)
    created_at   = Column(DateTime,    nullable=True)
    updated_at   = Column(DateTime,    nullable=True)
