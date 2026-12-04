from typing import Optional
from pydantic import BaseModel, Field


class StudentOut(BaseModel):
    student_id:    int
    full_name:     Optional[str] = None
    roll_no:       Optional[str] = None
    guardian_name: Optional[str] = None
    guardian_phone: Optional[str] = None
    section:       Optional[str] = None
    # The student's class, as a key and as a name.
    #
    # Neither was sent before, and the spotlight card on the Students screen
    # reads `student.class_id` for its CLASS tile — so with response_model
    # filtering the field away, that tile always showed "—" beside a
    # populated SECTION. class_name is what the tile should render:
    # "8th Grade", never the id.
    class_id:      Optional[int] = None
    class_name:    Optional[str] = None

    model_config = {"from_attributes": True}


class StudentListResponse(BaseModel):
    students: list[StudentOut]
    total:    int
