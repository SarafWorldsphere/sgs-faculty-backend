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

    # Extra periods the teacher planned for this chapter — workbook,
    # homework, review, exam and the like. Planned in the Lesson Planner,
    # only ticked in Daily Marking. One row per period, so "Workbook × 2" is
    # two things to tick. They are not sub-topics: completion_percent and
    # the taught/partly rule ignore them.
    seq = 0
    for extra in _extra_periods(plan_data):
        for n in range(1, extra["periods"] + 1):
            seq += 1
            label = extra["type"] if extra["periods"] == 1 else f"{extra['type']} ({n} of {extra['periods']})"
            items.append({
                "item_type": "extra",
                "item_text": label,
                "item_seq": seq,
                "period_no": None,
            })

    return items


# Ceiling per type, for the same reason as MAX_PERIODS: a typo must not write
# fifty rows. No total cap — Visala has not set one.
MAX_EXTRA_PER_TYPE = 10


def _extra_periods(plan_data) -> list[dict]:
    """`plan.extra_periods` as [{type, periods}], tolerant of bad rows."""
    if isinstance(plan_data, str):
        try:
            plan_data = json.loads(plan_data)
        except (ValueError, TypeError):
            return []
    raw = plan_data.get("extra_periods") if isinstance(plan_data, dict) else None
    if not isinstance(raw, list):
        return []
    out = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("type") or "").strip()[:60]
        try:
            periods = int(row.get("periods") or 0)
        except (TypeError, ValueError):
            continue
        if kind and periods > 0:
            out.append({"type": kind, "periods": min(periods, MAX_EXTRA_PER_TYPE)})
    return out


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


def share_with_sibling_sections(db: Session, plan_row, syllabus_plan_id) -> int:
    """
    Copy a just-saved lesson plan to the other sections of the same class.

    Each section is its own class_master row (6th Class A, 6th Class B), with
    its own subject, chapter and syllabus_plan rows. Visala wants one lesson
    plan per class + subject + chapter, used by every section and by any
    substitute — but Daily Marking per section, so the headmaster can compare
    A with B. So the plan is copied, not pointed at: each sibling section gets
    a teacher_lesson_plans row of its own and a checklist tied to ITS
    syllabus plan row, which keeps ticks and coverage separate per section.

    A sibling is matched by class name, subject name and chapter name. A
    section that already has a checklist for that chapter is left alone —
    its own plan is never overwritten. Returns how many sections got a copy.
    The caller commits.
    """
    from sqlalchemy import text

    from app.models.lesson_plan import TeacherLessonPlan

    siblings = db.execute(
        text("""
            SELECT cb.class_id, sb.subject_id, pb.plan_id
              FROM public.syllabus_plan pa
              JOIN public.class_master ca   ON ca.class_id = pa.class_id AND ca.tenant_id = pa.tenant_id
              JOIN public.subject_master sa ON sa.subject_id = pa.subject_id AND sa.tenant_id = pa.tenant_id
              JOIN public.chapter_master cha ON cha.chapter_id = pa.chapter_id AND cha.tenant_id = pa.tenant_id
              JOIN public.class_master cb   ON cb.tenant_id = ca.tenant_id
                                           AND cb.class_name = ca.class_name
                                           AND cb.class_id <> ca.class_id
              JOIN public.subject_master sb ON sb.tenant_id = cb.tenant_id
                                           AND sb.class_id = cb.class_id
                                           AND lower(sb.subject_name) = lower(sa.subject_name)
              JOIN public.chapter_master chb ON chb.tenant_id = sb.tenant_id
                                            AND chb.subject_id = sb.subject_id
                                            AND lower(trim(chb.chapter_name)) = lower(trim(cha.chapter_name))
              JOIN public.syllabus_plan pb  ON pb.tenant_id = chb.tenant_id
                                           AND pb.chapter_id = chb.chapter_id
                                           AND pb.class_id = cb.class_id
                                           AND pb.is_active
             WHERE pa.plan_id = :plan_id
               AND NOT EXISTS (SELECT 1 FROM public.lesson_plan_items x
                                WHERE x.tenant_id = pb.tenant_id AND x.plan_id = pb.plan_id)
        """),
        {"plan_id": syllabus_plan_id},
    ).all()

    shared = 0
    for class_id, subject_id, sibling_plan_id in siblings:
        copy = TeacherLessonPlan(
            teacher_id=plan_row.teacher_id,
            title=plan_row.title,
            chapter_text=plan_row.chapter_text,
            duration_minutes=plan_row.duration_minutes,
            plan_data=plan_row.plan_data,
            class_id=class_id,
            subject_id=subject_id,
            created_at=plan_row.created_at,
        )
        db.add(copy)
        db.flush()
        replace_items_for_plan(db, copy, sibling_plan_id)
        shared += 1
    return shared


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
