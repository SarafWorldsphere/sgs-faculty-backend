import re
import re
import httpx
from fastapi import HTTPException, status

from app.core.config import settings

# Generation is slow, and how slow scales with the size of the paper. An
# 80-mark PT paper over three chapters measured 65.6s end to end — past the
# 60s this used to allow, so a term exam or a PT1 failed on the clock while a
# small class test passed. 180 covers a 100-mark paper with headroom.
#
# nginx in front has to agree. Its proxy_read_timeout defaults to 60s and
# nothing overrides it in /etc/nginx/sites-enabled/staging.swais.in on the
# proxy box, so raising only this value moves the failure rather than fixing
# it: nginx closes the connection first and the teacher gets a 504 from the
# proxy instead of an answer. Both have to be raised together.
_TIMEOUT = 180.0


# ── Helpers ──────────────────────────────────────────────────────────────────

def _user_info(teacher) -> dict:
    return {
        "id": teacher.teacher_id,
        "name": teacher.full_name or "",
        "email": teacher.email_id or "",
        "role": "Teacher",
    }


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


def _class_level_section(teacher, class_row, sections=None) -> tuple[str, str]:
    """
    ("8th Grade", "A") from sgs_class_master. class_id is a row id, not a
    class: printing it gave "Class 25 B" on the form and sent "Class 25" to
    the AI. With no master row, leave the level blank rather than invent one.
    """
    level = (class_row.class_name or "").strip() if class_row else ""
    # The teacher's own sections first: a class row may hold all of them
    # ("A,B,C,D"), which is the class, not this teacher.
    if sections:
        return level, ", ".join(sections)
    section = ((class_row.section_name if class_row else None) or teacher.section_1 or "").strip()
    return level, section


# The fields the AI service sends per day. They are named exactly as our
# section keys, so the mapping is the name itself.
#
# It sent only four of these at first — objectives, activities, tlm and
# homework — and the printed form's other three rows came back empty. The AI
# service now produces all seven. Anything it stops sending simply yields an
# empty section rather than an error, so this list can stay ahead of it.
_DAY_FIELDS = (
    "objectives",
    "outcomes",
    "methodology",
    "tlm",
    "activities",
    "assessment",
    "homework",
)


def _parse_lesson_plan(raw_plan, header: dict, teacher) -> dict:
    """
    Convert whatever the AI service returned into the structured dict the
    printable form renders.

    Two shapes, because the AI service changed under us. It used to answer
    with a plain-text document under `lessonPlan`; it now answers with an
    object — {chapter, total_days, days[]} — and each day carries its own
    objectives, activities, tlm and homework.

    Both are handled. The object is read directly rather than being flattened
    back into text for the regex parser: _extract_section takes the *first*
    match of a heading and stops at the next one, so a document repeating
    "Learning objectives:" once per day would keep day one and drop the rest
    without saying so.

    For the text shape, the AI echoes a header block above
    `Learning objectives:` — teacher name, designation, dates. That block is
    ignored. Those facts are ours: we know who is logged in and what they
    asked for, and the AI has been observed filling them with "Not specified"
    or inventing a designation.
    """
    if isinstance(raw_plan, dict):
        sections: dict[str, list[str]] = {key: [] for key, _ in _SECTIONS}
        for day in raw_plan.get("days") or []:
            if not isinstance(day, dict):
                continue
            day_no = day.get("day_no", "")
            for key in _DAY_FIELDS:
                value = day.get(key)
                if not value:
                    continue
                text_value = str(value).strip()
                if not text_value:
                    continue
                # Prefixed, because the form prints one list per section and
                # a teacher reading "revise the water cycle" needs to know
                # which period it belongs to.
                sections[key].append(
                    f"Day {day_no}: {text_value}" if day_no != "" else text_value
                )
    else:
        raw_text = raw_plan or ""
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

async def generate_lesson_plan(req, teacher, class_row=None, sections=None) -> dict:
    """
    `req` is a LessonPlanGenerateRequest. Header fields fall back to the
    teacher's own record, so the frontend only has to send what was overridden
    on the form. `class_row` is the sgs_class_master row for the class picked
    in the header (or the teacher's primary class).
    """
    class_level, class_sec = _class_level_section(teacher, class_row, sections)
    header = {
        "school_name":          req.schoolName or settings.SCHOOL_NAME,
        "teacher_name":         teacher.full_name or "",
        "designation":          req.designation or teacher.role or "Teacher",
        "class_section":        req.classSection or " - ".join(p for p in (class_level, class_sec) if p),
        "subject":              req.subject or teacher.subject_name or "",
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
    if req.classSection:
        level, section = _split_class_section(req.classSection)
    else:
        level, section = class_level, class_sec

    def _or_unspecified(v):
        # Her handler defaults absent fields to this; sending "" would print "".
        return v or "Not specified"

    payload = {
        "chapterId": req.chapterId,
        "topic": req.chapter,
        "noOfPeriods": req.noOfPeriods,
        # Kept for the AI service's current handler, which still reads it.
        "durationMinutes": req.noOfPeriods * settings.PERIOD_MINUTES,
        "classLevel": _or_unspecified(level),
        "section": _or_unspecified(section),
        "subject": _or_unspecified(header["subject"]),
        "designation": _or_unspecified(header["designation"]),
        "dateOfCommencement": _or_unspecified(header["date_of_commencement"]),
        "expectedCompletion": _or_unspecified(header["expected_completion"]),
        "actualCompletion": "",
        "userInfo": _user_info(teacher),
    }

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/lesson-plan",
                json=payload,
            )
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        _ai_error(e)

    # Deliberately outside the try. _ai_error maps anything that is not a
    # timeout or an HTTP status to 502 "AI service unreachable", so with the
    # parsing inside it every failure of ours was reported as the network
    # being down — which is what sent us looking at AI_SERVICE_URL and
    # connectivity while the service was answering 200 the whole time.
    raw_plan = data.get("lessonPlan", "")

    # The lesson-planner screen does not send a subject, so header["subject"]
    # falls back to the teacher's own subject_name — which is wrong for a
    # teacher who takes more than one. The AI service resolves the subject
    # from the chapter itself and returns it, so prefer that when the caller
    # did not specify one. An explicit req.subject still wins, and "general"
    # is the AI service's own placeholder rather than a real subject.
    if not req.subject and isinstance(raw_plan, dict):
        db_subject = str(raw_plan.get("subject") or "").strip()
        if db_subject and db_subject.lower() != "general":
            header["subject"] = db_subject

    return _parse_lesson_plan(raw_plan, header, teacher)


async def generate_question_paper(
    chapter_id: int,
    difficulty: str,
    total_marks: float,
    teacher,
    question_type: str | None = None,
    chapter_ids: list[int] | None = None,
    title: str | None = None,
    exam_type: str | None = None,
    exam_category: str | None = None,
    class_level: str | None = None,
    subject: str | None = None,
    taught_topics: list[str] | None = None,
    difficulty_mix: dict[str, int] | None = None,
    blueprint: list[dict] | None = None,
    minutes: int | None = None,
    negative_marking: bool | None = None,
) -> dict:
    """
    Ask the AI service for a school paper.

    The field names are the service's, taken from its own specification —
    chapterIds, examType, examCategory, classLevel, subject, taughtTopics.
    They are sent only when set, because the service falls back to its own
    defaults for anything absent, and an explicit null is not the same as
    saying nothing.

    Subject and classLevel used not to be sent at all. The service then chose
    for itself, and a Class 11 Mathematics paper came back as Class 8 Science.
    """
    payload = {
        "chapterId": chapter_id,
        "difficulty": difficulty,
        "totalMarks": total_marks,
        "questionType": question_type,
        # State and CBSE set different question patterns for the same chapter.
        # Without this the AI was never told which, and answered from the
        # chapter text alone — whichever textbook happened to be uploaded
        # decided the pattern, with nothing stating it anywhere.
        "syllabus": settings.SCHOOL_BOARD,
        "userInfo": _user_info(teacher),
    }
    # Only what the teacher actually chose. Sending "subject": null would have
    # the service fall back exactly as it does when the key is missing, but it
    # also makes the request read as though a subject was chosen and was empty.
    for key, value in (
        ("chapterIds", chapter_ids or None),
        ("title", title),
        ("examType", exam_type),
        ("examCategory", exam_category),
        ("classLevel", class_level),
        ("subject", subject),
        ("taughtTopics", taught_topics or None),
        ("difficultyMix", difficulty_mix),
        ("blueprint", blueprint),
        ("minutes", minutes),
        ("negativeMarking", negative_marking),
    ):
        if value is not None:
            payload[key] = value
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/question-paper",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def generate_competitive_paper(req, teacher) -> dict:
    """
    A competitive paper — NMMS, an olympiad, a scholarship test.

    The AI service now has a competitive endpoint of its own,
    /competitive/generate, and this calls it. It used to post to
    /question-paper with the competitive pattern attached as extra fields —
    which that endpoint ignored, so a competitive test came back following
    the school PT pattern. The comment below used to say the service "has one
    paper endpoint"; its published specification says otherwise.

    examTarget is what the service keys on: IIT, NEET or CEAM. It is required
    there, so a request without one is sent to the school endpoint instead
    rather than rejected — a teacher who picked no target still gets a paper.

    totalMarks is deliberately not checked here. The service accepts a fixed
    set of totals and answers "Total marks must be valid." for anything else,
    and _ai_error passes that message straight through to the teacher. One
    rule, living in the service that owns it, rather than a copy here that
    goes stale the day they widen it.
    """
    payload = {
        # What the service reads today.
        "chapterId": req.chapterId if req.chapterId is not None
                     else (req.chapterIds[0] if req.chapterIds else None),
        "difficulty": req.difficulty,
        "totalMarks": req.totalMarks,
        "questionType": req.questionType,
        "syllabus": settings.SCHOOL_BOARD,
        "userInfo": _user_info(teacher),

        # The competitive pattern, in the names the service's specification
        # uses. examTarget, subject, classLevel and contentType are the ones
        # it requires; the rest it reads where it knows them.
        "examTarget": req.examTarget,
        "contentType": "Exam",
        "topic": req.subject,
        "taughtTopics": [],
        "examDifficulty": req.difficulty,
        "examType": req.examType,
        "examTarget": req.examTarget,
        "chapterIds": req.chapterIds,
        "classLevel": req.classLevel,
        "subject": req.subject,
        "difficultyMix": req.difficultyMix,
        "blueprint": req.blueprint,
        "minutes": req.minutes,
        "negativeMarking": req.negativeMarking,
        "questionCount": req.questionCount,
        "marksEach": req.marksEach,
    }
    # The competitive endpoint when a target was chosen, the school one
    # otherwise — /competitive/generate requires examTarget.
    path = ("/api/v1/ai/teacher/competitive/generate" if req.examTarget
            else "/api/v1/ai/teacher/question-paper")
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}{path}",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def correct_answer(
    question: str,
    student_answer: str,
    max_marks: int,
    rubric: str,
    teacher,
) -> dict:
    payload = {
        "question": question,
        "studentAnswer": student_answer,
        "maxMarks": max_marks,
        "rubric": rubric,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/correct-answer",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def get_assignment_reminders(teacher) -> dict:
    payload = {"userInfo": _user_info(teacher)}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/assignment-reminders",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def get_completion_alerts(teacher) -> dict:
    payload = {"userInfo": _user_info(teacher)}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/completion-alerts",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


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


async def student_analytics(student_name: str, subject: str, teacher) -> dict:
    payload = {
        "studentName": student_name,
        "subject": subject,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/student-analytics",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def class_analytics(subject: str, teacher) -> dict:
    payload = {
        "subject": subject,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/class-analytics",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def translate_text(text: str, target_language: str, teacher) -> dict:
    payload = {
        "text": text,
        "targetLanguage": target_language,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/translate",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def translate_audio(audio_file: str, target_language: str, teacher) -> dict:
    payload = {
        "audioFile": audio_file,
        "targetLanguage": target_language,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/audio-translate",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def speech_to_text(audio_file: str, language: str, teacher) -> dict:
    payload = {
        "audioFile": audio_file,
        "language": language,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/speech-to-text",
                json=payload,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)


async def text_to_speech(text: str, language: str, voice: str, teacher) -> dict:
    payload = {
        "text": text,
        "language": language,
        "voice": voice,
        "userInfo": _user_info(teacher),
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(
                f"{settings.AI_SERVICE_URL}/api/v1/ai/teacher/speak",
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


async def rewrite_or_replace_question(req, teacher) -> dict:
    """
    Rewrite one question, or replace it with a different one.

    Two actions, one endpoint, because that is how the AI service models it:
    "rewrite" reworks the question it is given, "replace" asks for a fresh one
    on the same topic. The service names the field `action` and requires
    `question` when rewriting — replacing has nothing to rework.
    """
    payload = {
        "action": req.action,
        "question": req.question,
        "type": req.type,
        "marks": req.marks,
        "section": req.section,
        "difficulty": req.difficulty,
        "classLevel": req.classLevel,
        "subject": req.subject,
        "chapterId": req.chapterId,
        "chapterName": req.chapterName,
        "instruction": req.instruction,
        "userInfo": _user_info(teacher),
    }
    path = ("/api/v1/ai/teacher/question-paper/rewrite" if req.action == "rewrite"
            else "/api/v1/ai/teacher/question-paper/replace")
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(f"{settings.AI_SERVICE_URL}{path}", json=payload)
            r.raise_for_status()
            return r.json()
    except Exception as e:
        _ai_error(e)
