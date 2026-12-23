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

from app.api.deps import get_current_teacher, require_faculty_auto_test
from app.db.session import get_db
from app.models.chapter_master import ChapterMaster
from app.models.question_paper import TeacherQuestionPaper
from app.models.teacher import TeacherMaster
from app.services import exam_blueprint_service
from app.services.ai_service import generate_competitive_paper, generate_question_paper

router = APIRouter(prefix="/question-papers", tags=["question-papers"])

DELETED = "Deleted"
_LIVE = or_(TeacherQuestionPaper.record_status.is_(None),
            TeacherQuestionPaper.record_status != DELETED)


def _chapter_names(db: Session, chapter_ids: list[int]) -> list[str]:
    """
    Chapter names for the ids given, in the order the teacher picked them.

    Ids that do not resolve are dropped rather than raising: RLS already
    confines this to the caller's school, so an id from elsewhere is simply
    not a chapter here. The caller decides what an empty result means.
    """
    rows = (
        db.query(ChapterMaster.chapter_id, ChapterMaster.chapter_name)
        .filter(ChapterMaster.chapter_id.in_(chapter_ids))
        .filter(or_(ChapterMaster.record_status.is_(None),
                    ChapterMaster.record_status != DELETED))
        .all()
    )
    by_id = {row.chapter_id: (row.chapter_name or "").strip() for row in rows}
    return [by_id[cid] for cid in chapter_ids if by_id.get(cid)]


# ── schemas ───────────────────────────────────────────────────────────────────

class BlueprintRow(BaseModel):
    """One section of the paper: how many questions of a type, and the marks each."""

    id: str
    count: int = 0
    each: float = 0


class QuestionPaperRequest(BaseModel):
    """
    What the Auto Test screen collects.

    chapterId is optional and kept only for callers that still send a single
    chapter. The screen sends chapterIds, and the generator now scopes a paper
    to every chapter it is given rather than the first one.

    Neither is required by the schema on purpose: an empty selection is a
    mistake the teacher can fix, and it should read as one rather than as the
    422 a required field produces before the handler ever runs.
    """
    chapterId: int | None = None
    chapterIds: list[int] = []
    difficulty: str = "Medium"
    totalMarks: float = 50
    questionType: str | None = None   # None = all question types
    # The Configure screen has always sent this and the schema never declared
    # it, so Pydantic dropped it on the way in and the paper's shape was lost
    # between the two. It is how many questions the teacher asked for.
    blueprint: list[BlueprintRow] = []
    # Declared for the same reason blueprint is: the Configure screen has been
    # sending all three and Pydantic silently dropped them, so the paper was
    # generated without knowing which test, which class or which subject it
    # was for. They are what the AI service uses to pick a blueprint.
    examType: str | None = None
    classLevel: str | None = None
    subject: str | None = None

    def selected_chapter_ids(self) -> list[int]:
        ids = list(self.chapterIds) if self.chapterIds else []
        if self.chapterId is not None and self.chapterId not in ids:
            ids.insert(0, self.chapterId)
        return ids

    def question_count(self) -> int | None:
        """How many questions the blueprint asks for, or None if it is silent."""
        total = sum(row.count for row in self.blueprint if row.count > 0)
        return total or None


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
    totalMarks: float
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
    marksEach: Optional[float] = None

    def selected_chapter_ids(self) -> list[int]:
        """Same reading as the school paper: chapterId first, then the list."""
        ids = list(self.chapterIds) if self.chapterIds else []
        if self.chapterId is not None and self.chapterId not in ids:
            ids.insert(0, self.chapterId)
        return ids


class QuestionPaperSave(BaseModel):
    title: str
    chapterId: Optional[int] = None
    subject: Optional[str] = None
    difficulty: Optional[str] = None
    totalMarks: Optional[float] = None
    questionType: Optional[str] = None
    # One of these must be present — whichever shape the AI produced.
    paperText: Optional[str] = None
    questions: Optional[list[Any]] = None
    # The test type (blueprint code) the paper was generated for. Its current
    # format is copied onto the paper so later edits never change it.
    testTypeId: Optional[str] = None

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
    total_marks: Optional[int] = None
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
    teacher: TeacherMaster = Depends(require_faculty_auto_test),
    db: Session = Depends(get_db),
):
    """
    The AI service scopes a paper to topic *names*, so the ids the screen
    sends are resolved here. Chapters are tenant-scoped by RLS, so an id
    belonging to another school simply does not resolve — which is the right
    answer, and says so plainly instead of generating from nothing.
    """
    chapter_ids = body.selected_chapter_ids()
    if not chapter_ids:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Choose at least one chapter before generating a paper.",
        )

    topics = _chapter_names(db, chapter_ids)
    if not topics:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Those chapters are not in this school's syllabus. Pick them "
            "again from the list — a saved selection can outlive the chapter "
            "it pointed at.",
        )

    return await generate_question_paper(
        topics=topics,
        difficulty=body.difficulty,
        total_marks=body.totalMarks,
        question_type=body.questionType,
        num_questions=body.question_count(),
        teacher=teacher,
        assessment_type=body.examType,
        class_level=body.classLevel,
        subject=body.subject,
    )


@router.post("/generate-competitive")
async def generate_competitive(
    body: CompetitivePaperRequest,
    teacher: TeacherMaster = Depends(require_faculty_auto_test),
    db: Session = Depends(get_db),
):
    """
    A competitive paper, as opposed to a school test.

    Separate from /generate because the two collect different things: a
    school test is marked out of a fixed total and its blueprint has to reach
    it, while a competitive paper takes its total from the pattern and may
    ignore chapters entirely. Keeping them apart means /generate stays the
    narrow, required-chapter call it has always been.
    """
    # The competitive endpoint works a topic at a time, so the chapters the
    # teacher picked are resolved to names here, the same way /generate does.
    topics = _chapter_names(db, body.selected_chapter_ids()) if body.selected_chapter_ids() else []
    return await generate_competitive_paper(body, teacher, topics)


@router.post("", response_model=QuestionPaperOut, status_code=status.HTTP_201_CREATED)
def save_paper(
    body: QuestionPaperSave,
    teacher: TeacherMaster = Depends(require_faculty_auto_test),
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
        blueprint_snapshot=exam_blueprint_service.snapshot(db, body.testTypeId),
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


# ── Principal Admin: Auto Test for any class ─────────────────────────────────
#
# The format is never taken from the request. The Principal Admin picks a
# blueprint; the counts, marks each and total come from the stored blueprint,
# so a paper is always exactly the school's format ("locked").

from app.api.deps import PrincipalAdmin, get_current_principal_admin  # noqa: E402
from app.models.class_master import ClassMaster  # noqa: E402


class AdminPaperRequest(BaseModel):
    testTypeId: str                  # blueprint code
    classId: int
    subject: Optional[str] = None
    chapterIds: list[int] = []
    difficulty: str = "Medium"
    numberedLabel: Optional[str] = None   # e.g. "PT-2"


class AdminPaperSave(QuestionPaperSave):
    classId: Optional[int] = None


def _blueprint_for(db: Session, code: str, class_id: int) -> dict:
    snap = exam_blueprint_service.snapshot(db, code)
    if snap is None or not snap.get("is_active"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That test format is not active for this school.")
    ids = snap.get("class_ids")
    if ids and int(class_id) not in {int(c) for c in ids}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That test format is not set for this class.")
    return snap


def _class_label(db: Session, class_id: int) -> Optional[str]:
    row = db.query(ClassMaster).filter(ClassMaster.class_id == class_id).first()
    if row is None:
        return None
    return (row.class_name or "").strip() or None


def _admin_paper(db: Session, admin: PrincipalAdmin, paper_id: int) -> TeacherQuestionPaper | None:
    return db.query(TeacherQuestionPaper).filter(
        TeacherQuestionPaper.paper_id == paper_id,
        TeacherQuestionPaper.created_by_user_id == admin.user_id,
        _LIVE,
    ).first()


@router.get("/manage/chapters")
def admin_chapters(
    subject_id: int,
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    """Chapters of one subject, for the chapter picker."""
    rows = (
        db.query(ChapterMaster)
        .filter(ChapterMaster.subject_id == subject_id)
        .filter(or_(ChapterMaster.record_status.is_(None), ChapterMaster.record_status != DELETED))
        .order_by(ChapterMaster.chapter_order, ChapterMaster.chapter_no, ChapterMaster.chapter_id)
        .all()
    )
    return {"items": [
        {"chapter_id": c.chapter_id, "chapter_no": c.chapter_no, "chapter_name": c.chapter_name}
        for c in rows if (c.chapter_name or "").strip()
    ]}


@router.post("/manage/generate")
async def admin_generate(
    body: AdminPaperRequest,
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    bp = _blueprint_for(db, body.testTypeId, body.classId)
    class_label = _class_label(db, body.classId)
    topics = _chapter_names(db, body.chapterIds) if body.chapterIds else []
    exam_type = body.numberedLabel or bp.get("exam_type") or bp.get("label")
    rows = bp.get("rows") or []

    if bp.get("group") == "competitive":
        mcq = next((r for r in rows if r["question_type"] == "mcq"), None)
        req = CompetitivePaperRequest(
            chapterIds=body.chapterIds,
            difficulty=body.difficulty,
            totalMarks=bp["total_marks"],
            examType=exam_type,
            classLevel=class_label,
            subject=body.subject,
            minutes=bp.get("minutes"),
            questionCount=mcq["question_count"] if mcq else None,
            marksEach=mcq["marks_each"] if mcq else None,
        )
        result = await generate_competitive_paper(req, admin, topics)
    else:
        if not topics:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose at least one chapter before generating a paper.")
        result = await generate_question_paper(
            topics=topics,
            difficulty=body.difficulty,
            total_marks=bp["total_marks"],
            question_type=None,
            num_questions=sum(r["question_count"] for r in rows) or None,
            teacher=admin,
            assessment_type=exam_type,
            class_level=class_label,
            subject=body.subject,
        )
    if isinstance(result, dict):
        result.setdefault("blueprint", bp)
    return result


@router.post("/manage", response_model=QuestionPaperOut, status_code=status.HTTP_201_CREATED)
def admin_save(
    body: AdminPaperSave,
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    text_ = (body.paperText or "").strip() or None
    questions = body.questions or None
    if not text_ and not questions:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to save — the paper is empty")
    snap = exam_blueprint_service.snapshot(db, body.testTypeId)
    if snap is not None and body.classId is not None:
        snap["class_id"] = body.classId
    paper = TeacherQuestionPaper(
        teacher_id=None,
        created_by_user_id=admin.user_id,
        chapter_id=body.chapterId,
        title=body.title,
        subject=body.subject,
        difficulty=body.difficulty,
        # Locked format: the blueprint's total, not whatever the browser sent.
        total_marks=snap["total_marks"] if snap else body.totalMarks,
        question_type=body.questionType,
        paper_text=text_,
        questions=questions,
        blueprint_snapshot=snap,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        record_status="Active",
    )
    db.add(paper)
    db.commit()
    db.refresh(paper)
    return _out(paper)


@router.get("/manage", response_model=QuestionPaperListResponse)
def admin_list(
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    papers = (
        db.query(TeacherQuestionPaper)
        .filter(TeacherQuestionPaper.created_by_user_id == admin.user_id, _LIVE)
        .order_by(TeacherQuestionPaper.created_at.desc())
        .all()
    )
    return QuestionPaperListResponse(papers=[_summary(p) for p in papers], total=len(papers))


@router.get("/manage/{paper_id}", response_model=QuestionPaperOut)
def admin_get(
    paper_id: int,
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    paper = _admin_paper(db, admin, paper_id)
    if not paper:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Paper not found")
    return _out(paper)


@router.delete("/manage/{paper_id}", status_code=status.HTTP_204_NO_CONTENT)
def admin_delete(
    paper_id: int,
    admin: PrincipalAdmin = Depends(get_current_principal_admin),
    db: Session = Depends(get_db),
):
    paper = _admin_paper(db, admin, paper_id)
    if not paper:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Paper not found")
    paper.record_status = DELETED
    db.commit()


# ── Teacher: one saved paper ─────────────────────────────────────────────────
# Last on purpose: "/{paper_id}" would otherwise swallow "/manage".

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
