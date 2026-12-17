"""
Marks, shaped for the AI service's /api/faculty/assess endpoint.

Why this exists
---------------
The old /api/v1/ai/teacher/student-analytics and /class-analytics endpoints
were handed a student name and a subject and nothing else. Whatever analysis
came back was therefore written from the name alone — the AI service has no
access to this database and never did.

The replacement, /api/faculty/assess, is honest about that: it asks for
`performance_data` outright. So the marks have to be gathered here and sent.
That is the whole of the work — it is not a repoint.

Shape
-----
The AI service's own specification sets the shape, and it is chapter-wise
and assignment-aware, which is not how we first sent it:

  individual_student  {student_name, roll_number,
                       chapters: [{subject, chapter, marks: "24/25",
                                   assessment_score, assignment_status}]}

  whole_class         {class_level, subjects: [...],
                       students: [{student_name, avg_assessment_pct,
                                   assignment_completion}]}

We were sending one row per assessment with no chapter and no assignment
status at all, so the strong/average/weak chapter breakdown the service
returns — the part of the report worth reading — could not be produced from
what it was given. assessments.chapter carries the chapter, and
assignment_results.status carries whether the work came in.

Relationship to reports.py
--------------------------
endpoints/reports.py computes very similar per-student aggregates for the
Reports table. It is deliberately left alone: it is a working screen, and
folding both onto one helper mid-release risks changing numbers teachers are
already reading. Both read the same roll through student_service.roll_query,
so the two agree on who is in the class. If they are ever unified, this is the
one to keep — it filters by subject, which reports does not.
"""

from __future__ import annotations

from sqlalchemy import func

from app.models.assignment import AssignmentResult
from app.models.student import StudentMaster
from app.services import student_service


def _pct(obtained, maximum) -> float | None:
    try:
        maximum = float(maximum)
        if maximum <= 0:
            return None
        return round(float(obtained) / maximum * 100, 1)
    except (TypeError, ValueError):
        return None


def _marks_for(student, teacher_id: int, subject: str | None) -> list[dict]:
    """One row per assessment this student actually sat."""
    out: list[dict] = []
    for r in student.results:
        assessment = r.assessment
        if assessment is None or assessment.teacher_id != teacher_id:
            continue
        # Absent is not zero. Averaging a blank as 0 drags a child's mean down
        # for a day they were ill, which is how "weak student" conclusions get
        # manufactured out of attendance.
        if r.is_absent or r.marks_obtained is None:
            continue
        if subject and (assessment.subject or "").strip().lower() != subject.strip().lower():
            continue
        out.append({
            "assessment": assessment.title,
            "type": assessment.assessment_type,
            # The chapter the test covered. Without it the service cannot
            # group a child's marks into strong, average and weak chapters,
            # which is the body of the report it sends back.
            "chapter": (assessment.chapter or "").strip() or None,
            "subject": assessment.subject,
            "date": assessment.assessment_date.isoformat() if assessment.assessment_date else None,
            "marks_obtained": float(r.marks_obtained),
            "max_marks": float(assessment.max_marks),
            "percent": _pct(r.marks_obtained, assessment.max_marks),
        })
    out.sort(key=lambda m: (m["date"] or ""))
    return out


def _assignment_status(db, student_id: int, subject: str | None) -> dict[str, str]:
    """
    How this child's assignments stand, per chapter-less subject key.

    The report reads "submitted on time" very differently from "pending
    revision", and we were sending neither. Status is taken as the school
    recorded it rather than recomputed, except that a missing row is read as
    nothing set rather than as a failure to submit.
    """
    rows = (
        db.query(AssignmentResult)
        .filter(AssignmentResult.student_id == student_id)
        .all()
    )
    out: dict[str, str] = {}
    for r in rows:
        key = (r.assignment_title or "").strip().lower()
        status = (r.status or "").strip()
        if key and status:
            out[key] = status
    return out


def _overall_assignment_completion(db, student_id: int) -> str:
    """
    One phrase for the whole-class table: what share of this child's
    assignments came in. The spec's example uses "100%", "80%", "Partial",
    so a percentage is given where there is anything to count.
    """
    rows = (
        db.query(AssignmentResult)
        .filter(AssignmentResult.student_id == student_id)
        .all()
    )
    if not rows:
        return "No assignments set"
    done = sum(1 for r in rows if (r.status or "").strip().lower() in
               {"submitted", "submitted on time", "completed", "done", "graded"})
    return f"{round(done / len(rows) * 100)}%"


def _summarise(marks: list[dict]) -> dict:
    pcts = [m["percent"] for m in marks if m["percent"] is not None]
    if not pcts:
        return {"assessments_taken": 0, "average_percent": None,
                "highest_percent": None, "lowest_percent": None}
    return {
        "assessments_taken": len(pcts),
        "average_percent": round(sum(pcts) / len(pcts), 1),
        "highest_percent": max(pcts),
        "lowest_percent": min(pcts),
    }


def _class_level(db, class_id) -> str | None:
    """The class as a person would say it — "7th Grade - A" — not its id."""
    try:
        from app.models.class_master import ClassMaster
        row = db.query(ClassMaster).filter(ClassMaster.class_id == class_id).first()
    except Exception:
        return None
    if row is None:
        return None
    return " - ".join(p for p in [row.class_name, getattr(row, "section_name", None)] if p) or None


def student_performance(db, teacher, class_id, student_name: str,
                        subject: str | None) -> tuple[str, dict]:
    """
    (scope_description, performance_data) for one child.

    The child is found by name because that is all the Reports screen sends.
    Name is not unique, so the roll is searched case-insensitively and the
    first match on this teacher's roll is used — which is at least always a
    child the teacher actually teaches, rather than anyone in the school.
    """
    wanted = (student_name or "").strip().lower()
    student = next(
        (s for s in student_service.roll_query(db, class_id)
            .order_by(StudentMaster.roll_no).all()
         if (s.full_name or "").strip().lower() == wanted),
        None,
    )

    if student is None:
        scope = f"{student_name or 'A student'}"
        if subject:
            scope += f", {subject}"
        return scope, {"error": "That student is not on this class roll.",
                       "student_name": student_name}

    marks = _marks_for(student, teacher.teacher_id, subject)
    scope = f"{student.full_name}"
    if subject:
        scope += f", {subject}"
    scope += ". Their marks across the assessments this teacher has set."

    # Chapter-wise, as the service's contract asks. One entry per chapter the
    # child was tested on, with every mark for it folded together — a chapter
    # tested twice is one line, not two, because the report talks about
    # chapters and not about test days.
    statuses = _assignment_status(db, student.student_id, subject)
    by_chapter: dict[tuple, list[dict]] = {}
    for m in marks:
        key = ((m.get("subject") or subject or "").strip(), m.get("chapter") or "General")
        by_chapter.setdefault(key, []).append(m)

    chapters = []
    for (subj, chapter), rows in by_chapter.items():
        obtained = sum(r["marks_obtained"] for r in rows)
        out_of = sum(r["max_marks"] for r in rows)
        chapters.append({
            "subject": subj or None,
            "chapter": chapter,
            "marks": f"{obtained:g}/{out_of:g}",
            "assessment_score": _pct(obtained, out_of),
            "assignment_status": statuses.get(chapter.strip().lower(), "Not set"),
        })
    chapters.sort(key=lambda c: ((c["subject"] or ""), c["chapter"]))

    return scope, {
        "student_name": student.full_name,
        "roll_number": student.roll_no,
        "chapters": chapters,
        # Kept alongside the contract fields: the service ignores what it does
        # not know, and these are what our own Reports screen reads today.
        "subject": subject,
        "summary": _summarise(marks),
        "assessments": marks,
    }


def class_performance(db, teacher, class_id, subject: str | None,
                      section: str | None = None) -> tuple[str, dict]:
    """(scope_description, performance_data) for a whole class, or one section of it."""
    q = student_service.roll_query(db, class_id)
    section = (section or "").strip()
    if section:
        # Matched as the Reports screen groups sections: trimmed, any case.
        q = q.filter(func.lower(func.trim(StudentMaster.section)) == section.lower())
    students = q.order_by(StudentMaster.roll_no).all()

    rows: list[dict] = []
    for s in students:
        marks = _marks_for(s, teacher.teacher_id, subject)
        summary = _summarise(marks)
        rows.append({
            "student_name": s.full_name,
            "roll_number": s.roll_no,
            # The two fields the contract names for a whole-class read. The
            # service sorts students into good / average / needs support on
            # them, and it had neither.
            "avg_assessment_pct": summary["average_percent"],
            "assignment_completion": _overall_assignment_completion(db, s.student_id),
            **summary,
        })

    averaged = [r["average_percent"] for r in rows if r["average_percent"] is not None]
    scope = (f"Section {section} of a class, {len(students)} students" if section
             else f"A class of {len(students)} students")
    if subject:
        scope += f", {subject}"
    scope += ". Each student's average across the assessments this teacher has set."

    subjects = sorted({
        (m.get("subject") or "").strip()
        for s in students
        for m in _marks_for(s, teacher.teacher_id, subject)
        if (m.get("subject") or "").strip()
    })

    return scope, {
        # class_level and subjects are what the contract names; the service
        # prints the scope back in its report and lists the subjects covered.
        "class_level": _class_level(db, class_id),
        "subjects": subjects,
        "students": rows,
        # Our own aggregates, kept for the Reports screen.
        "subject": subject,
        "section": section or None,
        "student_count": len(students),
        "students_with_marks": len(averaged),
        "class_average_percent": round(sum(averaged) / len(averaged), 1) if averaged else None,
    }
