"""
Turning a saved lesson plan into things a teacher can tick off.

A lesson plan is prose. Daily Marking needs a list: which sub-topics were
covered this period, and which activity was run. This module reads the plan's
own JSON and produces that list.

**Where the two lists come from**

`activities` is taken straight from the plan. `_parse_lesson_plan` already
extracts an "Activities" section into `sections.activities`, so each bullet
becomes one activity option. Nothing is invented.

Sub-topics are harder, because **the plan does not contain any**. The AI is
never asked for a period-wise breakdown and the parser would not keep one if
it arrived. Changing that means changing the AI service, which is a different
repository and out of scope before UAT.

So a sub-topic list is built instead, one item per period:

    period 1 .. no_of_periods            <- the structure
    text = the matching objective bullet <- the content, where there is one
           otherwise "Period N"

That is deliberate and it is a compromise. The periods are real — they come
from what the teacher asked for when generating the plan. The text is only as
good as the objectives, and an objective is not the same thing as a sub-topic.
A plan with no objectives yields "Period 1 … Period N", which is a usable
checklist of empty labels rather than no checklist at all.

When the AI service does learn to write period-wise sub-topics, this is the
one function to change: read them from `sections` and keep the rest as it is.
"""

import json
import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.lesson_plan_item import DailyMarkingItemLog, LessonPlanItem

log = logging.getLogger(__name__)

# A plan asking for more periods than this is a data-entry slip, not a term's
# teaching. Without a ceiling a mistyped "500" would write 500 checklist rows.
MAX_PERIODS = 40


def _plan_sections(plan_data) -> dict:
    """The plan's `sections` dict, whatever shape the row is stored in."""
    if isinstance(plan_data, str):
        try:
            plan_data = json.loads(plan_data)
        except (ValueError, TypeError):
            return {}
    if not isinstance(plan_data, dict):
        return {}
    sections = plan_data.get("sections")
    return sections if isinstance(sections, dict) else {}


def _bullets(value) -> list[str]:
    """A section is a list of bullets, but older rows stored one string."""
    if isinstance(value, list):
        items = value
    elif isinstance(value, str):
        items = value.splitlines()
    else:
        return []
    return [str(i).strip() for i in items if str(i).strip()]


def _period_count(plan_data, fallback: int | None) -> int:
    """
    How many periods this plan covers.

    `header.no_of_periods` is what the teacher asked for. The column
    `duration_minutes` holds the same number despite its name — see
    _parse_lesson_plan, which writes no_of_periods into it — so it is the
    fallback rather than a minutes value to convert.
    """
    if isinstance(plan_data, str):
        try:
            plan_data = json.loads(plan_data)
        except (ValueError, TypeError):
            plan_data = {}
    header = plan_data.get("header") if isinstance(plan_data, dict) else None
    raw = (header or {}).get("no_of_periods") if isinstance(header, dict) else None
    for candidate in (raw, fallback):
        try:
            n = int(candidate)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return min(n, MAX_PERIODS)
    return 1


def build_items(plan_data, no_of_periods: int | None) -> list[dict]:
    """
    The rows to write for one saved plan. Pure — no database, so it can be
    tested on a plan dict alone.
    """
    sections = _plan_sections(plan_data)
    objectives = _bullets(sections.get("objectives"))
    activities = _bullets(sections.get("activities"))
    periods = _period_count(plan_data, no_of_periods)

    items: list[dict] = []

    if objectives:
        # One sub-topic per objective. Every row then says something a
        # teacher can recognise and tick.
        #
        # This used to generate one row per period and fill the surplus with
        # "Period 5", "Period 6" — a plan with four objectives over seven
        # periods produced three empty rows. They were unstickable, so the
        # most a teacher could reach was four of seven, and the completion
        # figure topped out at 57% for a topic they had finished.
        #
        # period_no is a hint for the first few, where the plan's own order
        # lines up with the timetable. Beyond that it is left null rather
        # than invented: nothing knows which period the fifth objective
        # belongs to.
        for i, text in enumerate(objectives):
            items.append({
                "item_type": "subtopic",
                "item_text": text,
                "item_seq": i + 1,
                "period_no": i + 1 if i < periods else None,
            })
    else:
        # No objectives at all — an older plan, or one the AI returned
        # without them. Period slots are a poor checklist but a better
        # answer than no checklist, and they still let a teacher record
        # that a period's work was done.
        for i in range(periods):
            items.append({
                "item_type": "subtopic",
                "item_text": f"Period {i + 1}",
                "item_seq": i + 1,
                "period_no": i + 1,
            })

    for k, text in enumerate(activities, start=1):
        items.append({
            "item_type": "activity",
            "item_text": text,
            "item_seq": k,
            "period_no": None,
        })

    return items


def replace_items_for_plan(db: Session, plan_row, syllabus_plan_id=None) -> int:
    """
    Write this plan's items, replacing any it had before.

    Called in the same transaction as the plan insert, so a plan never exists
    without its checklist. The caller commits.

    Returns how many rows were written. Raising is the caller's decision —
    see the endpoint, which logs and keeps the plan rather than losing it
    because a checklist could not be built.
    """
    db.query(LessonPlanItem).filter(
        LessonPlanItem.lesson_plan_id == plan_row.lesson_plan_id
    ).delete(synchronize_session=False)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = build_items(plan_row.plan_data, plan_row.duration_minutes)
    for row in rows:
        db.add(LessonPlanItem(
            lesson_plan_id=plan_row.lesson_plan_id,
            class_id=plan_row.class_id,
            subject_id=plan_row.subject_id,
            # The caller's value, not plan_row's. This read
            # getattr(plan_row, "plan_id", None), and teacher_lesson_plans has
            # no such column — so it returned None on every row ever written
            # and the column sat empty, which is exactly the link a chapter-wise
            # report needs. The syllabus plan id is known by the screen that
            # saves the plan, so it is passed in.
            plan_id=syllabus_plan_id,
            created_at=now,
            **row,
        ))
    return len(rows)


def completion_percent(db: Session, class_id, subject_id) -> int:
    """
    Completed sub-topics over all sub-topics, for this class and subject.

    Computed, never stored. A stored percentage would have to be updated from
    two places — saving a plan changes the denominator, marking a period
    changes the numerator — and the two would drift.

    Activities are excluded: running one is not progress through the syllabus.
    """
    total = (
        db.query(LessonPlanItem.item_id)
        .filter(
            LessonPlanItem.class_id == class_id,
            LessonPlanItem.subject_id == subject_id,
            LessonPlanItem.item_type == "subtopic",
        )
        .count()
    )
    if not total:
        return 0

    done = (
        db.query(DailyMarkingItemLog.item_id)
        .join(LessonPlanItem, LessonPlanItem.item_id == DailyMarkingItemLog.item_id)
        .filter(
            LessonPlanItem.class_id == class_id,
            LessonPlanItem.subject_id == subject_id,
            LessonPlanItem.item_type == "subtopic",
            DailyMarkingItemLog.is_completed.is_(True),
        )
        .distinct()
        .count()
    )
    return round(done / total * 100)
