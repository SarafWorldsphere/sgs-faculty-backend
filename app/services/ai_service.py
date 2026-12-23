import base64
import json
import re
import asyncio

import httpx
from fastapi import HTTPException, status
from saraswati_tenant import current_school

from app.core.config import settings
from app.models.class_master import ClassMaster

_TIMEOUT = 180.0 

# Reading a stack of scanned sheets, or planning a whole subject's year, both
# run well past a single answer's worth of work.
_SCAN_TIMEOUT = 300.0

# State and CBSE set different question patterns, so every generation call has
# to carry the board. One process now serves every school, and the two schools
# on it do not share a board — SGS is CBSE, SSS follows AP SCERT — so a single
# configured value would be wrong for one of them on every paper it generated.
#
# Read from the school this request resolved to, the same way schoolName is.
# settings.SCHOOL_BOARD stays as the fallback: a single-school deployment has
# no tenant config to read, and a tenant whose config predates this key should
# keep working rather than send the AI something it does not understand.
# "SCERT AP" is the value that switches the AI service onto the Andhra
# Pradesh CCE/CBA blueprints — FA1-FA4 at 35 marks, SA1/SA2 at 80, the Class 8
# split science papers, slip tests. Without it in this tuple the board fell
# back to the configured default and every AP paper came back generic, because
# the engine was never told which syllabus to follow.
_BOARDS = ("State", "CBSE", "SCERT AP")


def _school_board() -> str:
    """The board for the school this request belongs to."""
    try:
        board = (current_school().config or {}).get("board")
    except Exception:
        # No school resolved — a background job, or a single-school deployment
        # with no tenant middleware in front of it.
        board = None
    return board if board in _BOARDS else settings.SCHOOL_BOARD



# ── Helpers ──────────────────────────────────────────────────────────────────

def _user_info(teacher) -> dict:
    return {
        "id": teacher.teacher_id,
        "name": teacher.full_name or "",
        "email": teacher.email_id or "",
        "role": "Teacher",
    }


def _client_name() -> str:
    """
    The `client_name` the AI service logs token usage against.

    One process serves several schools, so this is read from the school the
    request resolved to and not from .env. A tenant that has not been given an
    `aiClientName` falls back to the configured default.
    """
    try:
        name = (current_school().config or {}).get("aiClientName")
    except Exception:
        # No school resolved — a background job, or a single-school
        # deployment with no tenant middleware in front of it.
        name = None
    return name or settings.AI_CLIENT_NAME


def _principal_admin_usage_email(admin) -> str:
    """
    Stand-in address for a Principal Admin with no email on their row.

    Principal Admins often sign in by phone only, and their email is unique per
    school, so it can't simply be copied from the same person's Admin row. The
    AI service only uses user_email to log token usage, so an address that
    names the user and school keeps that usage traceable.
    """
    try:
        slug = current_school().slug
    except Exception:
        slug = "school"
    return f"principal-admin-{admin.user_id}@{slug}.swais.in"


def _caller(teacher) -> dict:
    """
    The two fields every /api/faculty/* endpoint expects.

    `user_email` is required by the service on every call — it is what token
    usage is billed against, so a teacher with no email on their record would
    be rejected with a 422 that says nothing useful. Fail here instead.
    """
    email = (teacher.email_id or "").strip()
    if not email and getattr(teacher, "role", None) == "Principal Admin":
        email = _principal_admin_usage_email(teacher)
    if not email:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This teacher record has no email address, and the AI service "
            "requires one. Add an email to the teacher before using AI features.",
        )
    return {"user_email": email, "client_name": _client_name()}


def _ai_error(e: Exception):
    if isinstance(e, httpx.TimeoutException):
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="AI service timed out")
    if isinstance(e, httpx.HTTPStatusError):
        try:
            body = e.response.json()
            detail = body.get("details") or body.get("error") or body.get("message") or "AI service error"
        except Exception:
            detail = "AI service error"
        raise HTTPException(status_code=e.response.status_code, detail=detail)
    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="AI service unreachable")


# Section headings exactly as the AI service emits them, in the order they
# appear on the school's printed lesson-plan form.
_SECTIONS: list[tuple[str, str]] = [
    ("objectives",  "Learning objectives"),
    ("outcomes",    "Learning outcomes"),
    ("methodology", "Methodology"),
    ("tlm",         "TLM"),
    ("activities",  "Activities"),
    ("assessment",  "Assessment"),
    ("homework",    "Home Work"),
]

_ANY_HEADING = "|".join(re.escape(h) for _, h in _SECTIONS)

_ITEM_MARKER = re.compile(r'^(?:\d+[.)]|[-•*])\s+')


def _extract_section(text: str, heading: str) -> str:
    """
    Return the block under a `Heading:` line, up to the next known heading,
    the signature line, or end of text.

    The AI writes headings bare at the start of a line and numbers the items
    beneath them, so the heading itself is never numbered.
    """
    pattern = (
        rf'^[ \t]*{re.escape(heading)}[ \t]*:[ \t]*$\n'
        rf'(.*?)'
        rf'(?=^[ \t]*(?:{_ANY_HEADING})[ \t]*:[ \t]*$|^[ \t]*Sign\.|\Z)'
    )
    m = re.search(pattern, text, re.DOTALL | re.IGNORECASE | re.MULTILINE)
    return m.group(1).strip() if m else ""


def _bullets(block: str) -> list[str]:
    """
    Split a block into its numbered or bulleted items.

    A line without a marker continues the item above it, so an item that wraps
    across lines stays one item. A block with no markers at all (Home Work is
    written as a paragraph) comes back as a single item.
    """
    items: list[str] = []
    for line in block.split("\n"):
        line = line.strip()
        if not line:
            continue
        if _ITEM_MARKER.match(line):
            items.append(_ITEM_MARKER.sub('', line).strip())
        elif items:
            items[-1] = f"{items[-1]} {line}"
        else:
            items.append(line)
    return [i for i in items if i]


_SECTION_TOKEN = re.compile(r"^[A-Za-z]{1,2}\d?$")   # A, B, A1, AB — not "10"


def _split_class_section(value: str) -> tuple[str, str]:
    """
    "Class 8 A" → ("Class 8", "A");  "8th Grade - A" → ("8th Grade", "A");
    "Class 10"  → ("Class 10", "")   — a trailing number is the class, not a section.
    """
    text = value.strip()
    level, _, last = text.rpartition(" ")
    if level and _SECTION_TOKEN.match(last):
        return level.rstrip(" -").strip(), last
    return text, ""


def _class_name(teacher, db=None) -> str:
    """
    The class as a person says it — `8th Grade`, not `Class 32`.

    class_id is a primary key, not a class. Using it directly printed headers
    like "Class 32 A" on a document the teacher hands over, 32 being the row
    number of their class in class_master, and told the AI the grade level was
    "Class 32" — so the plan came back pitched at no real year group. The name
    lives in class_master.class_name, resolved here the way marks_service
    already does it.

    Without a session there is nothing to resolve against, so fall back to the
    old shape rather than printing a bare id with no label at all.
    """
    if not teacher.class_id:
        return ""
    if db is not None:
        row = (
            db.query(ClassMaster)
            .filter(ClassMaster.class_id == teacher.class_id)
            .first()
        )
        name = (row.class_name or "").strip() if row else ""
        if name:
            return name
    return f"Class {teacher.class_id}"


def _class_section(teacher, db=None) -> str:
    """`8th Grade A` — the two columns the form prints as one field."""
    parts = [p for p in (_class_name(teacher, db), teacher.section_1) if p]
    return " ".join(parts)


def _chapter_subject(db, chapter_id) -> str | None:
    """
    The subject the chosen chapter belongs to.

    The header used to fall back to teacher.subject_name whenever the form
    did not send a subject, and the lesson planner never sends one — so a
    teacher whose record says Mathematics got "Mathematics" printed on an
    English plan, a Hindi plan and a Biology plan alike. The chapter knows
    its own subject; the teacher's record is about the teacher.
    """
    if not chapter_id or db is None:
        return None
    try:
        from app.models.chapter_master import ChapterMaster
        from app.models.subject import SubjectMaster
        name = (
            db.query(SubjectMaster.subject_name)
            .join(ChapterMaster, ChapterMaster.subject_id == SubjectMaster.subject_id)
            .filter(ChapterMaster.chapter_id == chapter_id)
            .scalar()
        )
    except Exception:
        return None
    return (name or "").strip() or None


def _chapter_class(db, chapter_id) -> str | None:
    """
    The class the chosen chapter belongs to, as "8th Grade A".

    Same reasoning as _chapter_subject: the header fell back to the
    teacher's own class, so a teacher whose record says 6th Grade got that
    printed on a plan written for an 8th Grade chapter. A chapter belongs to
    a subject, and a subject to a class.
    """
    if not chapter_id or db is None:
        return None
    try:
        from app.models.chapter_master import ChapterMaster
        from app.models.class_master import ClassMaster
        from app.models.subject import SubjectMaster
        row = (
            db.query(ClassMaster.class_name, ClassMaster.section_name)
            .join(SubjectMaster, SubjectMaster.class_id == ClassMaster.class_id)
            .join(ChapterMaster, ChapterMaster.subject_id == SubjectMaster.subject_id)
            .filter(ChapterMaster.chapter_id == chapter_id)
            .first()
        )
    except Exception:
        return None
    if row is None:
        return None
    return " ".join(p for p in (row[0], row[1]) if p) or None


def _parse_lesson_plan(raw_text: str, header: dict, teacher) -> dict:
    """
    Convert the AI service's plain-text lesson plan into the structured dict
    the printable form renders.

    The AI echoes a header block above `Learning objectives:` — teacher name,
    designation, dates. That block is ignored. Those facts are ours: we know
    who is logged in and what they asked for, and the AI has been observed
    filling them with "Not specified" or inventing a designation. Only the
    seven teaching sections are read out of the text.
    """
    sections = {key: _bullets(_extract_section(raw_text, heading))
                for key, heading in _SECTIONS}

    return {
        "title": f"Lesson Plan: {header['chapter']}" if header["chapter"] else "Lesson Plan",
        "header": header,
        "sections": sections,
        # Legacy top-level keys, kept so plans saved by the previous version
        # and any frontend still reading them keep rendering.
        "chapter_text": header["chapter"],
        "duration_minutes": header["no_of_periods"],
        "class_name": str(teacher.class_id or ""),
        "section": teacher.section_1 or "",
        "subject": header["subject"],
        "objectives": sections["objectives"],
        "homework": "\n".join(sections["homework"]),
    }


# ── Internal chat caller ─────────────────────────────────────────────────────

async def _chat(message: str, target_language: str, teacher) -> str:
    """Call Node.js /api/v1/ai/teacher/chat and return the reply text."""
    payload = {
        "message": message,
        "targetLanguage": target_language,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/chat",
                json=payload,
            )
            r.raise_for_status()
            data = r.json()
            return data.get("reply") or data.get("message") or data.get("response") or ""
    except Exception as e:
        _ai_error(e)


# ── Public functions ──────────────────────────────────────────────────────────

async def generate_lesson_plan(req, teacher, db=None) -> dict:
    """
    `req` is a LessonPlanGenerateRequest. Header fields fall back to the
    teacher's own record, so the frontend only has to send what was overridden
    on the form.

    `db` is needed only to turn the teacher's class_id into the class name for
    the header, and is optional so existing callers keep working.
    """
    header = {
        # The school is whichever one this request resolved to, not a value
        # from .env — one process now serves every school, so a configured
        # name would print the wrong masthead on all but one of them.
        "school_name":          req.schoolName or current_school().config.get("schoolName", ""),
        "teacher_name":         teacher.full_name or "",
        "designation":          req.designation or teacher.role or "Teacher",
        "class_section":        (req.classSection
                                 or _chapter_class(db, getattr(req, "chapterId", None))
                                 or _class_section(teacher, db)),
        # Form override first, then the chapter's own subject, and only then
        # the teacher's record — which is the right answer least often.
        "subject":              (req.subject
                                 or _chapter_subject(db, getattr(req, "chapterId", None))
                                 or teacher.subject_name or ""),
        "chapter":              req.chapter,
        "no_of_periods":        req.noOfPeriods,
        "date_of_commencement": req.dateOfCommencement.isoformat() if req.dateOfCommencement else "",
        "expected_completion":  req.expectedCompletion.isoformat() if req.expectedCompletion else "",
        # Filled in after the lesson is taught, via PATCH — never at generation.
        "actual_completion":    "",
    }

    # The AI writes the plan body from this. Class, section, subject, designation
    # and dates are what its prompt prints; without them it reads "Not specified"
    # and the plan comes back pitched at no class in particular. The AI service
    # wants class and section as separate fields; the teacher record already has
    # them apart, and a form override ("Class 8 A") is split on its last space.
    # Split from whichever answer the header settled on, so the prompt and
    # the printed header always name the same class.
    resolved_class = header["class_section"]
    if resolved_class:
        level, section = _split_class_section(resolved_class)
    else:
        level = _class_name(teacher, db)
        section = teacher.section_1 or ""

    def _or_unspecified(v):
        # Her handler defaults absent fields to this; sending "" would print "".
        return v or "Not specified"

    payload = {
        # Required by the service.
        "topic": req.chapter,
        "grade_level": _or_unspecified(level),
        # Optional, but each one it does not get prints "Not specified" on the
        # plan, so send everything the teacher record or the form can supply.
        "syllabus": _school_board(),
        "subject": _or_unspecified(header["subject"]),
        "teacher_name": header["teacher_name"],
        "designation": _or_unspecified(header["designation"]),
        "section": _or_unspecified(section),
        "no_of_periods": str(req.noOfPeriods or ""),
        "date_of_commencement": _or_unspecified(header["date_of_commencement"]),
        "expected_completion": _or_unspecified(header["expected_completion"]),
        # Filled in after the lesson is taught, via PATCH — never at generation.
        "actual_completion": "",
        **_caller(teacher),
    }

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/generate-material",
                json=payload,
            )
            r.raise_for_status()
            data = r.json()
            # The plan body arrives under response.teaching_material. The older
            # service returned it as `lessonPlan`; both are read so a rollback
            # of the AI service does not take this endpoint down with it.
            raw_text = (
                (data.get("response") or {}).get("teaching_material")
                or data.get("teaching_material")
                or data.get("lessonPlan")
                or ""
            )
            return _parse_lesson_plan(raw_text, header, teacher)
    except Exception as e:
        _ai_error(e)


def _with_questions(body):
    """
    Lift the generated questions to the top level, whatever they arrived in.

    The service answers {"status": "success", "question_paper": {...}}, so the
    list sits two levels down. The review screen looks for an array under
    `questions`, `data`, `questionPaper`, `question_paper` or `items` — all at
    the top level — finds an object rather than an array, and treats the paper
    as ungenerated: every slot renders "Not generated by AI yet" even though
    the questions came back fine and the request logged 200.

    `question_paper` is also sometimes the paper as plain text rather than a
    structure, which the screen prints as-is. That case must keep working, so
    nothing is removed here — `questions` is only *added*, and only when a
    list is actually found.
    """
    if not isinstance(body, dict):
        return body
    if isinstance(body.get("questions"), list):
        return body

    paper = body.get("question_paper")
    if isinstance(paper, str):
        try:
            paper = json.loads(paper)
        except (ValueError, TypeError):
            return body          # the plain-text paper; leave it alone

    found = None
    if isinstance(paper, list):
        found = paper
    elif isinstance(paper, dict):
        for key in ("questions", "items", "data"):
            if isinstance(paper.get(key), list):
                found = paper[key]
                break

    return {**body, "questions": found} if found is not None else body


# The service names the question mix it understands; anything else makes it
# fall back to a mixed paper silently, which looks like the filter was ignored.
_FORMAT_TYPES = ("all", "mcq", "true_false", "short", "fill")


def _format_type(question_type: str | None) -> str:
    if not question_type:
        return "all"
    key = question_type.strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "multiple_choice": "mcq",
        "mcqs": "mcq",
        "truefalse": "true_false",
        "fill_in_the_blanks": "fill",
        "fill_in_blank": "fill",
        "short_answer": "short",
    }
    key = aliases.get(key, key)
    return key if key in _FORMAT_TYPES else "all"


def _grade_level(class_label: str | None) -> str | None:
    """
    "7th Grade - A" -> "Class 7", which is the spelling the AI service uses.

    Section is dropped: a paper is set for a class, not for one section of it,
    and sending "7th Grade - A" matched nothing on their side.
    """
    if not class_label:
        return None
    import re
    m = re.search(r"(\d+)", str(class_label))
    return f"Class {m.group(1)}" if m else str(class_label).strip() or None


async def generate_question_paper(
    topics: list[str],
    difficulty: str,
    total_marks: float | int,
    teacher,
    question_type: str | None = None,
    num_questions: int | None = None,
    assessment_type: str | None = None,
    class_level: str | None = None,
    subject: str | None = None,
) -> dict:
    """
    `topics` are chapter *names*, not ids.

    The service scopes generation to the topics it is given, so the caller
    resolves ids to names first. It used to take a single chapterId, which is
    why a paper spanning several chapters could only ever send the first one.

    `num_questions` is how many questions the blueprint asks for. The service
    has always accepted it and we never sent it, so the length of a paper was
    inferred from the marks alone — which is why a 50-mark paper came back
    with an arbitrary number of questions regardless of what the teacher had
    laid out on the Configure screen.
    """
    payload = {
        "topics": topics,
        "difficulty": difficulty,
        "total_marks": total_marks,
        "format_type": _format_type(question_type),
        # State and CBSE set different question patterns for the same chapter.
        # Without this the AI was never told which, and answered from the
        # chapter text alone — whichever textbook happened to be uploaded
        # decided the pattern, with nothing stating it anywhere.
        "syllabus": _school_board(),
        **_caller(teacher),
    }
    # Omitted rather than sent as null when the caller has no blueprint, so
    # the service keeps its own default instead of reading a null as zero.
    if num_questions:
        payload["num_questions"] = num_questions

    # The three fields the service's own specification names and we were not
    # sending. Together with syllabus they are what selects a blueprint:
    # assessment_type picks FA1 / SA1 / CBA-1 / SLIP_TEST, grade_level lets it
    # apply the Class 8 split-science rule, and subject scopes the questions.
    # Omitted when unknown rather than sent empty, so the service keeps its
    # own defaults instead of reading a blank as a choice.
    if assessment_type and str(assessment_type).strip():
        payload["assessment_type"] = str(assessment_type).strip()
    grade = _grade_level(class_level)
    if grade:
        payload["grade_level"] = grade
    if subject and str(subject).strip():
        payload["subject"] = str(subject).strip()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/generate-exam",
                json=payload,
            )
            r.raise_for_status()
            return _with_questions(r.json())
    except Exception as e:
        _ai_error(e)


# The competitive endpoint answers with about five questions per topic. Used
# only to decide how many topics to ask for; the real count is whatever comes
# back, and a short paper shows as blanks rather than being hidden.
_COMPETITIVE_PER_TOPIC = 5
# A ceiling on the fan-out. Twelve requests is already a long wait and a lot
# of load on one teacher's click.
_COMPETITIVE_MAX_CALLS = 100
# How many of those run at once. The AI service is a single process and
# serialises its upstream calls, so firing ten together does not make them
# finish sooner — it makes the last ones sit in its queue past our 60 second
# timeout and fail, which is exactly what happened: every call reached the
# service and returned 200, and four of them came back after we had given up.
# Four at a time keeps each request being served rather than queued.
_COMPETITIVE_CONCURRENCY = 4


def _competitive_target(req) -> int:
    """How many questions the teacher's pattern asks for, or 0 if it is silent."""
    count = getattr(req, "questionCount", None)
    if isinstance(count, int) and count > 0:
        return count

    blueprint = getattr(req, "blueprint", None)
    if isinstance(blueprint, list):
        total = 0
        for row in blueprint:
            n = row.get("count") if isinstance(row, dict) else getattr(row, "count", None)
            if isinstance(n, int) and n > 0:
                total += n
        if total:
            return total

    marks = getattr(req, "totalMarks", None)
    each = getattr(req, "marksEach", None)
    if each is None or not isinstance(each, (int, float)) or each <= 0:
        each = 1
    if isinstance(marks, (int, float)) and marks > 0:
        return max(1, int(round(marks / each)))
    return 0


async def _competitive_topics(exam, grade, subject, board, teacher,
                              exclude: list[str]) -> list[str]:
    """
    The exam's own syllabus for this class, from /competitive/structure.

    It answers with the subjects an exam covers and the topics under each.
    Narrowed to the teacher's subject when they picked one, because an NMMS
    Social Science paper should not quietly fill up with Physics.

    A failure here is not an error: the paper is simply built from the
    chapters the teacher chose, which is what happened before this existed.
    """
    payload = {
        "exam_type": exam or "General",
        "class_level": (grade or "").replace("Class ", "") or "",
        "syllabus": board,
        **_caller(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/competitive/structure",
                json=payload,
            )
            r.raise_for_status()
            body = r.json()
    except Exception:
        return []

    structure = (body or {}).get("exam_structure") or {}
    subjects = structure.get("subjects")
    if not isinstance(subjects, list):
        return []

    seen = {t.strip().lower() for t in exclude}

    def _collect(only_matching: bool) -> list[str]:
        found: list[str] = []
        taken = set(seen)
        for entry in subjects:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("subject_name") or "").strip()
            if only_matching and not _subject_matches(name, subject):
                continue
            for topic in entry.get("topics") or []:
                t = str(topic).strip()
                if t and t.lower() not in taken:
                    taken.add(t.lower())
                    found.append(t)
        return found

    out = _collect(only_matching=True)
    # The exam names its subjects however it likes, and a name we fail to
    # recognise should not leave the teacher with no paper at all. A paper
    # from the whole syllabus is a worse match than one from their subject,
    # and a much better answer than "no topics found".
    return out or _collect(only_matching=False)


# What a subject is called on the exam's syllabus is not what the school
# calls it. NTSE answers "Social Studies" where the school says "Social
# Science", and sometimes splits the same thing into History, Geography and
# Civics. Each school subject maps to every name it might appear under.
_COMPETITIVE_SUBJECT_GROUPS = {
    "social": {"social science", "social studies", "history", "geography",
               "civics", "political science", "economics", "eco", "pol science"},
    "science": {"science", "general science", "physics", "chemistry", "biology",
                "physical science", "biological science", "life science"},
    "maths": {"maths", "mathematics", "math"},
}


def _subject_group(name: str) -> str | None:
    """Which family a subject name belongs to, or None if it is its own thing."""
    n = (name or "").strip().lower()
    if not n:
        return None
    for group, members in _COMPETITIVE_SUBJECT_GROUPS.items():
        if n in members:
            return group
    return None


def _subject_matches(exam_subject: str, wanted: str) -> bool:
    """Is this subject on the exam's syllabus the one the teacher asked for?"""
    a, b = (exam_subject or "").strip().lower(), (wanted or "").strip().lower()
    if not b:
        return True
    if not a:
        return False
    if a == b or a in b or b in a:
        return True
    ga, gb = _subject_group(a), _subject_group(b)
    return bool(ga and ga == gb)


async def generate_competitive_paper(req, teacher, topics: list[str]) -> dict:
    """
    A competitive paper — NMMS, an olympiad, a scholarship test.

    This used to POST the whole Configure screen, camelCased, at
    /api/v1/ai/teacher/question-paper. That path is gone: it answers 404, and
    _ai_error passes the upstream status through, so the screen reported
    "AI service error" with a 404 and looked as though our own endpoint was
    missing. It was not — the route was registered the whole time and the
    call behind it was dead.

    The replacement is /api/faculty/competitive/generate, and it is a
    narrower thing. It takes one exam, one class, one subject and one topic,
    and answers with a handful of multiple-choice questions, each with its
    answer and an explanation. There is no marks, no blueprint, no difficulty
    and no question count in that contract, so the rest of what the screen
    collects has nowhere to go: the pattern still decides the marks, here,
    and the paper is assembled from however many questions come back.
    """
    exam = (req.examTarget or req.examType or "").strip()
    grade = _grade_level(req.classLevel)
    subject = (req.subject or "").strip()
    board = _school_board()

    # No chapter is a valid answer here, and the screen says so: a
    # competitive paper draws on the whole syllabus. It used to be refused,
    # because the old endpoint wrote questions from chapter text and had no
    # source without one. /competitive/structure removes that limit — it
    # returns the exam's own syllabus for the class, which is a better source
    # for NTSE or NMMS than this school's chapter list anyway.
    if not topics and not (exam or subject):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Choose an exam pattern, or a subject, or at least one chapter — "
            "the generator needs something to write about.",
        )

    gate = asyncio.Semaphore(_COMPETITIVE_CONCURRENCY)

    async def _one(topic: str) -> list[dict]:
        payload = {
            "exam_type": exam or "General",
            "class_level": (grade or "").replace("Class ", "") or "",
            "subject": subject,
            "topic": topic,
            # Quiz returns questions with the answer and an explanation.
            # Study Material returns notes, which is a different screen.
            "content_type": "Quiz",
            "syllabus": board,
            **_caller(teacher),
        }
        # Inside the gate: the timeout should measure how long the service
        # takes to answer, not how long we spent waiting our turn.
        async with gate:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                r = await client.post(
                    f"{settings.AI_SERVICE_URL}/api/faculty/competitive/generate",
                    json=payload,
                )
                r.raise_for_status()
                body = r.json()
        content = body.get("competitive_content") if isinstance(body, dict) else None
        found = (content or {}).get("questions") if isinstance(content, dict) else None
        return found if isinstance(found, list) else []

    # How many questions the paper actually needs. The competitive endpoint
    # answers with about five per topic, so one chapter never fills a
    # fifty-question paper and the rest printed as "Not generated by AI yet".
    wanted = _competitive_target(req)

    # The teacher's own chapters first — those are what they chose — then the
    # exam's own syllabus from /competitive/structure, which exists precisely
    # to say what an exam covers at a given class. Without it there is nowhere
    # else to draw from once the chosen chapters run out.
    if not topics or (wanted and len(topics) * _COMPETITIVE_PER_TOPIC < wanted):
        topics = topics + await _competitive_topics(exam, grade, subject, board, teacher,
                                                    exclude=topics)

    # Enough topics for the target, and no more: each request costs about
    # fifteen seconds and nobody wants a minute of extra waiting for
    # questions that will be dropped.
    if wanted:
        needed = max(1, -(-wanted // _COMPETITIVE_PER_TOPIC))
        topics = topics[:min(len(topics), max(needed, 1), _COMPETITIVE_MAX_CALLS)]
    else:
        topics = topics[:_COMPETITIVE_MAX_CALLS]

    try:
        # One topic per request: the endpoint takes a single `topic`. Run them
        # together rather than in turn — each takes around fifteen seconds and
        # a teacher is waiting.
        results = await asyncio.gather(*(_one(t) for t in topics),
                                       return_exceptions=True)
    except Exception as e:  # pragma: no cover - gather itself rarely raises
        _ai_error(e)

    questions: list[dict] = []
    failures: list[Exception] = []
    for topic, result in zip(topics, results):
        if isinstance(result, Exception):
            failures.append(result)
            continue
        for q in result:
            # The competitive shape names the answer differently and carries
            # no type or marks. Options are present, so the paper reads it as
            # multiple choice; marks come from the teacher's pattern, which
            # this endpoint knows nothing about.
            questions.append({
                **q,
                "type": q.get("type") or "mcq",
                "answer": q.get("answer") or q.get("correct_answer"),
                "topic": topic,
            })

    # Every topic failed: that is the service being unavailable, not a thin
    # paper. One failing out of three is a thin paper, and the blueprint
    # shows the gap rather than hiding it.
    if failures and not questions:
        _ai_error(failures[0])

    if not questions and not topics:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "No topics found for this exam and class. Pick a chapter and try "
            "again.",
        )

    return {
        "status": "success",
        "questions": questions,
        "competitive": {
            "exam": exam or None,
            "class": grade,
            "subject": subject or None,
            "syllabus": board,
            "topics": topics,
            "topics_failed": len(failures),
        },
    }


async def correct_answer(
    question: str,
    student_answer: str,
    max_marks: int,
    rubric: str,
    teacher,
) -> dict:
    # The service takes no max_marks on this endpoint — the ceiling belongs in
    # the rubric, so it is stated there when the caller did not write one.
    payload = {
        "question": question,
        "student_answer": student_answer,
        "rubric": rubric or f"Mark out of {max_marks}.",
        **_caller(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/auto-correct",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def scan_answer_sheets(
    answer_sheets: list[tuple[str, bytes, str]],
    teacher,
    mode: str = "direct_grade",
    question_paper_file: tuple[str, bytes, str] | None = None,
    question_paper_json: str | None = None,
    rubric_or_answer_key: str | None = None,
    subject: str | None = None,
    class_level: str | None = None,
    max_marks: int | None = None,
    student_name: str | None = None,
    roll_number: str | None = None,
) -> dict:
    """
    Read and mark scanned answer sheets.

    `answer_sheets` is a list of (filename, content, content_type). This
    endpoint is multipart/form-data, not JSON like the rest of the service —
    the sheets are uploaded files.

    Scanning a whole paper takes far longer than a single answer, so this call
    gets its own timeout rather than the service-wide one.

    `question_paper_file` is the official paper, scanned or digital. It is sent
    as a file rather than only as question_paper_json because the JSON is
    produced by a *text* extractor: a photographed or scanned question paper
    yields nothing from it, and then the marker has no reference at all. It
    also tells the marker how the questions are numbered — an answer sheet
    written as "Section B, 1, 2" has to be matched to questions 3 and 4 of the
    paper, and without the paper those numbers collide.
    """
    files = [("answer_sheets", (name, blob, ctype)) for name, blob, ctype in answer_sheets]
    if question_paper_file is not None:
        name, blob, ctype = question_paper_file
        files.append(("question_paper_file", (name, blob, ctype)))

    data = {"mode": mode, **_caller(teacher)}
    for key, value in (
        ("question_paper_json", question_paper_json),
        ("rubric_or_answer_key", rubric_or_answer_key),
        ("subject", subject),
        ("class_level", class_level),
        ("max_marks", max_marks),
        ("student_name", student_name),
        ("roll_number", roll_number),
    ):
        if value is not None and value != "":
            data[key] = str(value)

    try:
        async with httpx.AsyncClient(timeout=_SCAN_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/auto-correct/scan",
                data=data,
                files=files,
            )
            r.raise_for_status()
            body = r.json()

            # The service wraps the whole result in `evaluation`, with only
            # `status` beside it:
            #
            #   {"status": "success",
            #    "evaluation": {"student_details": …, "summary": …,
            #                   "questions": [...]}}
            #
            # The field names inside are the ones the screen reads; it was the
            # extra level that broke it. Returned flat so callers see
            # student_details / summary / questions at the top, which is what
            # the integration note asks the gateway to do.
            #
            # Falls back to the body itself rather than assuming the wrapper:
            # the service declares this response as untyped `{}` in its
            # OpenAPI, so nothing but this code would catch the shape changing
            # back.
            evaluation = body.get("evaluation") if isinstance(body, dict) else None
            return evaluation if isinstance(evaluation, dict) and evaluation else body
    except Exception as e:
        _ai_error(e)


async def identify_bundle_pages(bundle: tuple[str, bytes, str], teacher) -> list[dict]:
    """Ask the AI service whose paper each page of a whole-class PDF is."""
    name, blob, ctype = bundle
    try:
        async with httpx.AsyncClient(timeout=_SCAN_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/auto-correct/identify-pages",
                data={**_caller(teacher)},
                files=[("bundle", (name, blob, ctype))],
            )
            r.raise_for_status()
            pages = r.json().get("pages")
            return pages if isinstance(pages, list) else []
    except Exception as e:
        _ai_error(e)


async def academic_planner(
    grade_level: str,
    subject: str,
    teacher,
    chapters: list[str] | None = None,
    total_chapters: int | None = None,
    academic_year: str | None = None,
    total_teaching_periods: int | None = None,
) -> dict:
    """A subject's chapters mapped onto the four-exam academic calendar."""
    payload = {
        "grade_level": grade_level,
        "subject": subject,
        "syllabus": _school_board(),
        **_caller(teacher),
    }
    if chapters:
        payload["chapters"] = chapters
    if total_chapters is not None:
        payload["total_chapters"] = total_chapters
    if academic_year:
        payload["academic_year"] = academic_year
    if total_teaching_periods is not None:
        payload["total_teaching_periods"] = total_teaching_periods

    try:
        async with httpx.AsyncClient(timeout=_SCAN_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/academic-planner",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


def _with_message(body) -> dict:
    """Surface the alert wording under `message`, whatever key it arrived in."""
    if not isinstance(body, dict):
        return {"message": str(body)}
    for key in ("alert_message", "message", "alert", "text", "content"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return {**body, "message": value}
    return body


async def _alert(alert_type: str, details: dict, teacher) -> dict:
    """
    One alert, written by the AI service from facts we supply.

    Was two endpoints, /api/v1/ai/teacher/assignment-reminders and
    /completion-alerts, both of which 404. The replacement is a single
    /api/faculty/alerts taking an `alert_type` and a `details` object — and
    `details` is the point: the old pair were sent nothing but the teacher's
    name, so whatever they wrote was invented. The caller gathers the real
    assignment figures first.

    `alert_type` is free text on their side — an unknown value is accepted and
    fed to the model rather than rejected — so the two values used here are
    descriptive rather than from a fixed list.
    """
    payload = {
        "alert_type": alert_type,
        "details": details,
        **_caller(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/alerts",
                json=payload,
            )
            r.raise_for_status()
            return _with_message(r.json())
    except Exception as e:
        _ai_error(e)


async def get_assignment_reminders(teacher, details: dict | None = None) -> dict:
    """Work that is due — a nudge for the class."""
    return await _alert("assignment_reminder", details or {}, teacher)


async def get_completion_alerts(teacher, details: dict | None = None) -> dict:
    """Work that was set but not handed in."""
    return await _alert("completion_alert", details or {}, teacher)


async def virtual_slate(raw_text: str, action: str, teacher) -> dict:
    payload = {
        "rawText": raw_text,
        "action": action,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/virtual-slate",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


def _as_analysis(body) -> dict:
    """
    Give the Reports screen the `analysis` field it reads.

    It renders `data.analysis || data.message || JSON.stringify(data)`, so an
    answer under any other key is printed to the teacher as raw JSON. The
    service's own wording is kept intact underneath.
    """
    if not isinstance(body, dict):
        return {"analysis": str(body)}
    if isinstance(body.get("analysis"), str) and body["analysis"].strip():
        return body

    # /api/faculty/assess answers with a structured report, not prose:
    # {scope, overall_score, strengths[], weaknesses[], recommendation}.
    # The screen prints a string, so render it — and keep the structure in
    # place underneath for a richer panel later.
    report = body.get("assessment_report")
    if isinstance(report, dict):
        rendered = _render_report(report)
        if rendered:
            return {**body, "analysis": rendered}

    for key in ("assessment_report", "assessment", "result", "summary",
                "message", "text", "content"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return {**body, "analysis": value}
    return body


def _bullet_list(value) -> list[str]:
    items = value if isinstance(value, list) else ([value] if isinstance(value, str) else [])
    return [str(i).strip() for i in items if str(i).strip()]


def _render_chapters(report: dict) -> list[str]:
    """
    The chapter breakdown, which is the body of an individual report.

    The service returns strong_chapters, average_chapters and weak_chapters,
    each with the chapter, its subject and a written note. We were printing
    only the one-line strengths and weaknesses and dropping all of this —
    the part that tells a teacher which chapter to go back to.
    """
    breakdown = report.get("chapter_breakdown")
    if not isinstance(breakdown, dict):
        return []

    lines: list[str] = []
    for key, heading in (("strong_chapters", "Strong chapters"),
                         ("average_chapters", "Coming along"),
                         ("weak_chapters", "Needs attention")):
        entries = breakdown.get(key)
        if not isinstance(entries, list) or not entries:
            continue
        lines.append("")
        lines.append(f"{heading}:")
        for e in entries:
            if not isinstance(e, dict):
                lines.append(f"• {str(e).strip()}")
                continue
            chapter = str(e.get("chapter") or "").strip()
            subject = str(e.get("subject") or "").strip()
            note = str(e.get("performance_note") or "").strip()
            title = f"{chapter} ({subject})" if chapter and subject else (chapter or subject)
            lines.append(f"• {title}" if title else "•")
            if note:
                lines.append(f"  {note}")
    return lines


def _render_students(report: dict) -> list[str]:
    """The whole-class tiers: who is doing well, who needs support."""
    categories = report.get("student_categories")
    if not isinstance(categories, dict):
        return []

    lines: list[str] = []
    for key, heading in (("good_students", "Doing well"),
                         ("average_students", "Steady"),
                         ("needs_support_students", "Needs support")):
        entries = categories.get(key)
        if not isinstance(entries, list) or not entries:
            continue
        lines.append("")
        lines.append(f"{heading}:")
        for e in entries:
            if isinstance(e, dict):
                name = str(e.get("student_name") or "").strip()
                summary = str(e.get("summary") or "").strip()
                lines.append(f"• {name}" if name else "•")
                if summary:
                    lines.append(f"  {summary}")
            else:
                lines.append(f"• {str(e).strip()}")
    return lines


def _render_report(report: dict) -> str:
    """The assess report as something a teacher can read."""
    lines: list[str] = []

    scope = report.get("scope")
    if isinstance(scope, str) and scope.strip():
        lines.append(scope.strip())

    score = report.get("overall_score")
    if isinstance(score, (int, float)):
        lines.append(f"Overall: {score}%")

    subjects = report.get("subjects_covered")
    if isinstance(subjects, list) and subjects:
        lines.append("Subjects: " + ", ".join(str(x).strip() for x in subjects if str(x).strip()))

    # The two shapes the service answers with. Only one is ever present.
    lines.extend(_render_chapters(report))
    lines.extend(_render_students(report))

    overview = report.get("subject_overview")
    if isinstance(overview, list) and overview:
        lines.append("")
        lines.append("By subject:")
        for o in overview:
            if isinstance(o, dict):
                subject = str(o.get("subject") or "").strip()
                highlight = str(o.get("highlight") or "").strip()
                lines.append(f"• {subject}: {highlight}" if subject else f"• {highlight}")

    focus = _bullet_list(report.get("focus_areas"))
    if focus:
        lines.append("")
        lines.append("Focus on:")
        lines.extend(f"• {f}" for f in focus)

    for key, heading in (("strengths", "Strengths"),
                         ("weaknesses", "Needs work")):
        value = report.get(key)
        items = value if isinstance(value, list) else ([value] if isinstance(value, str) else [])
        items = [str(i).strip() for i in items if str(i).strip()]
        if items:
            lines.append("")
            lines.append(f"{heading}:")
            lines.extend(f"• {i}" for i in items)

    recommendation = report.get("recommendation")
    if isinstance(recommendation, str) and recommendation.strip():
        lines.append("")
        lines.append(f"Recommendation: {recommendation.strip()}")

    return "\n".join(lines).strip()


async def assess_performance(scope_description: str, performance_data: dict,
                             teacher, report_type: str = "individual_student") -> dict:
    """
    Ask the AI service to read a set of marks.

    Was two endpoints, /api/v1/ai/teacher/student-analytics and
    /class-analytics, both of which 404 — that prefix is gone. There is no
    analytics endpoint on the new contract at all; /api/faculty/assess is the
    nearest thing, and it differs in the way that matters: it wants the marks
    sent to it. The AI service cannot reach this database, so the caller
    gathers them first (see performance_service).
    """
    payload = {
        # The service has two modes and the report it returns is shaped
        # differently in each: individual_student answers with a chapter
        # breakdown, whole_class with students sorted into tiers. We were
        # sending neither, leaving it to infer the mode from the prose in
        # scope_description.
        "report_type": report_type,
        "scope_description": scope_description,
        "performance_data": performance_data,
        **_caller(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/assess",
                json=payload,
            )
            r.raise_for_status()
            return _as_analysis(r.json())
    except Exception as e:
        _ai_error(e)


async def translate_text(text: str, target_language: str, teacher) -> dict:
    # Was /api/v1/ai/teacher/translate, which 404s: that whole prefix belonged
    # to the old service and is gone. The live route also renames the field —
    # target_language, not targetLanguage — and takes the caller as two flat
    # fields instead of a userInfo object.
    payload = {
        "text": text,
        "target_language": target_language,
        **_caller(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/translate",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def translate_audio(audio_file: str, target_language: str, teacher,
                          source_language: str | None = None) -> dict:
    """
    Translate a recording into another language.

    Was /api/v1/ai/teacher/audio-translate, which 404s. The replacement,
    /api/faculty/audio-translator, is multipart and names the field `file`,
    so the base64 the screen sends is decoded here and posted as one.
    """
    blob = _decode_audio(audio_file, "recording")
    data = {"target_language": target_language, **_caller(teacher)}
    if source_language:
        data["source_language"] = source_language
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/audio-translator",
                data=data,
                files={"file": ("recording.webm", blob, "audio/webm")},
            )
            r.raise_for_status()
            return _with_text(r.json())
    except Exception as e:
        _ai_error(e)


def _decode_audio(audio_file: str, what: str) -> bytes:
    """
    The recording, from whatever the browser put in the JSON field.

    The microphone records to a Blob and the screen sends it base64 encoded,
    sometimes as a bare string and sometimes as a full data: URI. Both are
    accepted here so the screens do not have to change.
    """
    if not audio_file:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"No {what} was sent.")
    blob = audio_file.strip()
    if blob.startswith("data:"):
        _, _, blob = blob.partition(",")
    try:
        return base64.b64decode(blob, validate=False)
    except (ValueError, TypeError):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"That {what} could not be read — it is not valid base64 audio.",
        )


_TEXT_KEYS = ("text", "transcript", "transcription", "translated_text",
              "original_text", "result", "content")


def _with_text(body) -> dict:
    """
    Give the screens the `text` field they read.

    The two audio endpoints answer differently: voice-to-text returns
    `transcription` at the top level, audio-translator nests `translated_text`
    and `audio_base64` inside `data`. Both are flattened here so a screen does
    not have to know which it called. Nothing is dropped — the original keys
    stay, and a nested `data` is lifted alongside them.
    """
    if not isinstance(body, dict):
        return {"text": str(body)}

    flat = dict(body)
    inner = body.get("data")
    if isinstance(inner, dict):
        # The outer keys win: only fill in what the envelope did not carry.
        flat = {**inner, **flat}

    for key in _TEXT_KEYS:
        value = flat.get(key)
        if isinstance(value, str) and value.strip():
            return {**flat, "text": value}
    return flat


async def speech_to_text(audio_file: str, language: str, teacher) -> dict:
    """
    Turn a recording into text.

    Was /api/v1/ai/teacher/speech-to-text, which 404s. The replacement,
    /api/faculty/voice-to-text, takes the recording as a real multipart
    upload rather than base64 inside JSON — so the string the microphone
    produced is decoded here and posted as a file. The screens keep sending
    what they always sent.
    """
    blob = _decode_audio(audio_file, "recording")
    data = {**_caller(teacher)}
    if language:
        data["language"] = language
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/voice-to-text",
                data=data,
                files={"file": ("recording.webm", blob, "audio/webm")},
            )
            r.raise_for_status()
            return _with_text(r.json())
    except Exception as e:
        _ai_error(e)


async def text_to_speech(text: str, language: str, voice: str, teacher) -> dict:
    """
    Read text aloud.

    Was /api/v1/ai/teacher/speak, which 404s — that whole prefix is gone.

    `voice` is still accepted from the screen but is not forwarded: the
    /api/faculty/text-to-voice contract has no voice field. Sending it anyway
    is tolerated — the service answers 200 and ignores it — so this is about
    not implying a choice that has no effect rather than about avoiding a 422.
    The parameter is kept rather than removed so the screen's Male/Female
    control keeps working as a no-op, and so it is one line to forward again
    if a voice field is added.
    """
    payload = {
        "text": text,
        "language": language,
        **_caller(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/faculty/text-to-voice",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def content_search(subject: str, keyword: str, teacher) -> dict:
    payload = {
        "subject": subject,
        "keyword": keyword,
        "teacherId": teacher.teacher_id,
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/content-search",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)
