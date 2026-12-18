from datetime import date as date_
from typing import Optional, List
from pydantic import BaseModel


class ReportMark(BaseModel):
    assessment_id: int
    marks:         Optional[float] = None   # None when absent
    percent:       Optional[float] = None
    absent:        bool = False


class ReportTest(BaseModel):
    """One test the teacher gave this class: a column of the marks grid."""
    assessment_id: int
    title:         str
    exam_name:     Optional[str] = None     # PT-1, Weekly test… (sgs_exam_master)
    group:         str                      # pt | term | weekly | other
    subject:       Optional[str] = None
    max_marks:     float
    date:          Optional[date_] = None


class StudentReportRow(BaseModel):
    student_id:       int
    name:             str
    roll_number:      str
    section:          Optional[str] = None
    total_assessed:   int          # number of assessments they sat
    average_marks:    Optional[float]
    average_percent:  Optional[float]
    highest_marks:    Optional[float]
    lowest_marks:     Optional[float]
    rank:             int
    marks:            List[ReportMark] = []   # one per test sat, absent included


class ReportResponse(BaseModel):
    teacher_id:    str
    class_name:    str
    section:       str
    total_students: int
    total_assessments: int
    students: List[StudentReportRow]
    tests:    List[ReportTest] = []
