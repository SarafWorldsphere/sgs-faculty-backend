"""
Question papers — generate with the AI, then keep the ones worth keeping.

  POST   /question-papers/generate               ask the AI for a school paper (not stored)
  POST   /question-papers/generate-competitive   the same, for a competitive pattern
  POST   /question-papers            save a generated paper
  GET    /question-papers            the teacher's saved papers, newest first
  GET    /question-papers/{id}       one saved paper, full content
  DELETE /question-papers/{id}       soft delete (record_status = Deleted)

Saved papers are the source for printing and for assigning a test later.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.deps import get_current_teacher
from app.db.session import get_db
from app.models.question_paper import TeacherQuestionPaper
from app.models.teacher import TeacherMaster
from app.services.ai_service import (
    generate_competitive_paper, generate_question_paper, rewrite_or_replace_question,
)

router = APIRouter(prefix="/question-papers", tags=["question-papers"])

DELETED = "Deleted"
_LIVE = or_(TeacherQuestionPaper.record_status.is_(None),
            TeacherQuestionPaper.record_status != DELETED)


# ── schemas ───────────────────────────────────────────────────────────────────

class QuestionPaperRequest(BaseModel):
    """
    What the Configure screen collects for a school paper.

    The screen has been sending subject, classLevel, examType and chapterIds
    for some time; this model declared only four fields, so pydantic dropped
    the rest before anything could read them. The AI service, given no
    subject and no class, answered from its own defaults — which is why
    Mathematics for Class 11 came back as Science for Class 8 on a PT2
    pattern. Nothing was wrong with the screen or the AI; the request was
    narrowed in between.
    """
    chapterId: int
    difficulty: str = "Medium"
    # float, not int. A blueprint total is 12.5 as often as it is 50, and an
    # int here rejected the whole request with a 422 the teacher could not
    # interpret.
    totalMarks: float = 50
    questionType: str | None = None   # None = all question types

    # Forwarded to the AI service, which names them exactly this way.
    chapterIds: list[int] = []
    title: Optional[str] = None
    examType: Optional[str] = None
    examCategory: Optional[str] = None
    classLevel: Optional[str] = None
    subject: Optional[str] = None
    taughtTopics: Optional[list[str]] = None
    difficultyMix: Optional[dict[str, int]] = None
    blueprint: Optional[list[dict[str, Any]]] = None
    minutes: Optional[int] = None
    negativeMarking: Optional[bool] = None


class CompetitivePaperRequest(BaseModel):
    """
    What the Configure screen collects for a competitive paper.

    Wider than QuestionPaperRequest and almost all of it optional, because the
    screen was built against the pattern the paper should follow while the
    generator still reads the older, narrower shape. Nothing here is required
    beyond the marks: a competitive paper may draw on the whole syllabus, so
    an empty chapter list is a valid answer, unlike a school test.
    """
    chapterId: Optional[int] = None
    chapterIds: list[int] = []
    difficulty: str = "Medium"
    totalMarks: int
    questionType: Optional[str] = None

    examType: Optional[str] = None
    examTarget: Optional[str] = None
    classLevel: Optional[str] = None
    subject: Optional[str] = None
    difficultyMix: Optional[dict[str, int]] = None
    blueprint: Optional[Any] = None
    minutes: Optional[int] = None
    negativeMarking: Optional[bool] = None
    questionCount: Optional[int] = None
    marksEach: Optional[int] = None


class QuestionRewriteRequest(BaseModel):
    """
    One question to rework or swap out.

    action is "rewrite" (rework the question given) or "replace" (a fresh one
    on the same topic). The question text is required for a rewrite and not
    for a replace, which is the only difference the service cares about.
    """
    action: str = "rewrite"
    question: Optional[str] = None
    type: Optional[str] = None
    marks: Optional[float] = None
    section: Optional[str] = None
    difficulty: Optional[str] = None
    classLevel: Optional[str] = None
    subject: Optional[str] = None
    chapterId: Optional[int] = None
    chapterName: Optional[str] = None
    instruction: Optional[str] = None


class QuestionPaperSave(BaseModel):
    title: str
    chapterId: Optional[int] = None
    subject: Optional[str] = None
    difficulty: Optional[str] = None
    totalMarks: Optional[float] = None   # 12.5 is a valid paper total
    questionType: Optional[str] = None
    # One of these must be present — whichever shape the AI produced.
    paperText: Optional[str] = None
    questions: Optional[list[Any]] = None

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Title is required")
        return v[:255]


class QuestionPaperSummary(BaseModel):
    paper_id: int
    title: str
    subject: Optional[str] = None
    difficulty: Optional[str] = None
    total_marks: Optional[float] = None
    question_type: Optional[str] = None
    question_count: Optional[int] = None
    created_at: Optional[datetime] = None


class QuestionPaperOut(QuestionPaperSummary):
    chapter_id: Optional[int] = None
    paper_text: Optional[str] = None
    questions: Optional[list[Any]] = None


class QuestionPaperListResponse(BaseModel):
    papers: list[QuestionPaperSummary]
    total: int


def _summary(p: TeacherQuestionPaper) -> QuestionPaperSummary:
    return QuestionPaperSummary(
        paper_id=p.paper_id, title=p.title, subject=p.subject, difficulty=p.difficulty,
        total_marks=p.total_marks, question_type=p.question_type,
        question_count=len(p.questions) if isinstance(p.questions, list) else None,
        created_at=p.created_at,
    )


def _out(p: TeacherQuestionPaper) -> QuestionPaperOut:
    return QuestionPaperOut(**_summary(p).model_dump(), chapter_id=p.chapter_id,
                            paper_text=p.paper_text, questions=p.questions)


def _mine(db: Session, teacher_id: int, paper_id: int) -> TeacherQuestionPaper | None:
    return db.query(TeacherQuestionPaper).filter(
        TeacherQuestionPaper.paper_id == paper_id,
        TeacherQuestionPaper.teacher_id == teacher_id,
        _LIVE,
    ).first()


# ── endpoints ─────────────────────────────────────────────────────────────────

@router.post("/generate")
async def generate(
    body: QuestionPaperRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
):
    return await generate_question_paper(
        chapter_id=body.chapterId,
        difficulty=body.difficulty,
        total_marks=body.totalMarks,
        question_type=body.questionType,
        teacher=teacher,
        chapter_ids=body.chapterIds,
        title=body.title,
        exam_type=body.examType,
        exam_category=body.examCategory,
        class_level=body.classLevel,
        subject=body.subject,
        taught_topics=body.taughtTopics,
        difficulty_mix=body.difficultyMix,
        blueprint=body.blueprint,
        minutes=body.minutes,
        negative_marking=body.negativeMarking,
    )


@router.post("/generate-competitive")
async def generate_competitive(
    body: CompetitivePaperRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
):
    """
    A competitive paper, as opposed to a school test.

    Separate from /generate because the two collect different things: a
    school test is marked out of a fixed total and its blueprint has to reach
    it, while a competitive paper takes its total from the pattern and may
    ignore chapters entirely. Keeping them apart means /generate stays the
    narrow, required-chapter call it has always been.
    """
    return await generate_competitive_paper(body, teacher)


@router.post("", response_model=QuestionPaperOut, status_code=status.HTTP_201_CREATED)
def save_paper(
    body: QuestionPaperSave,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    text = (body.paperText or "").strip() or None
    questions = body.questions or None
    if not text and not questions:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to save — the paper is empty")

    paper = TeacherQuestionPaper(
        teacher_id=teacher.teacher_id,
        chapter_id=body.chapterId,
        title=body.title,
        subject=body.subject,
        difficulty=body.difficulty,
        total_marks=body.totalMarks,
        question_type=body.questionType,
        paper_text=text,
        questions=questions,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        record_status="Active",
    )
    db.add(paper)
    db.commit()
    db.refresh(paper)
    return _out(paper)


@router.get("", response_model=QuestionPaperListResponse)
def list_papers(
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    papers = (
        db.query(TeacherQuestionPaper)
        .filter(TeacherQuestionPaper.teacher_id == teacher.teacher_id, _LIVE)
        .order_by(TeacherQuestionPaper.created_at.desc().nullslast())
        .all()
    )
    return QuestionPaperListResponse(papers=[_summary(p) for p in papers], total=len(papers))


@router.get("/capabilities")
def capabilities():
    """
    What this deployment can generate.

    Declared above /{paper_id} deliberately. FastAPI matches in declaration
    order, so with the dynamic route first a GET of /capabilities was read as
    a paper id, failed to parse "capabilities" as an int, and answered 422 —
    an error about a malformed id for a request that had no id in it.

    Static rather than derived: these are the question types the review screen
    knows how to render, not something the database can answer. When the AI
    service learns a new one, this list and the renderer change together.
    """
    return {
        "questionTypes": [
            {"id": "mcq", "label": "Multiple choice", "aiGenerated": True},
            {"id": "truefalse", "label": "True or false", "aiGenerated": True},
            {"id": "short", "label": "Short answer", "aiGenerated": True},
            {"id": "long", "label": "Long answer", "aiGenerated": True},
            {"id": "fill", "label": "Fill in the blanks", "aiGenerated": True},
            # Needs the AI service prompt to allow "One Word Answer" as a type;
            # until then it labels these "Short Answer" and the slots stay blank.
            {"id": "oneword", "label": "One word answer", "aiGenerated": True},
            {"id": "match", "label": "Match the following", "aiGenerated": False},
        ],
        "actions": {"rewrite": True, "replace": True, "writeYourOwn": True},
        "decimalMarks": True,
    }


@router.post("/question")
async def rewrite_question(
    body: QuestionRewriteRequest,
    teacher: TeacherMaster = Depends(get_current_teacher),
):
    """
    Rewrite or replace a single question.

    The review screen has had Rewrite and Replace buttons for some time and
    there was no route behind them, so both answered 405. The AI service has
    had the endpoint throughout.
    """
    action = (body.action or "").strip().lower()
    if action not in {"rewrite", "replace"}:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            'action must be "rewrite" or "replace"',
        )
    if action == "rewrite" and not (body.question or "").strip():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "A question is required to rewrite. Use replace to ask for a new one.",
        )
    body.action = action
    return await rewrite_or_replace_question(body, teacher)


@router.get("/{paper_id}", response_model=QuestionPaperOut)
def get_paper(
    paper_id: int,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    paper = _mine(db, teacher.teacher_id, paper_id)
    if not paper:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question paper not found")
    return _out(paper)


@router.delete("/{paper_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_paper(
    paper_id: int,
    teacher: TeacherMaster = Depends(get_current_teacher),
    db: Session = Depends(get_db),
):
    paper = _mine(db, teacher.teacher_id, paper_id)
    if not paper:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question paper not found")
    paper.record_status = DELETED
    db.commit()
