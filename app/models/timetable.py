"""
PeriodMaster + Timetable — map to period_master and timetable.

The school's day is described once in period_master: numbered periods with
their label and timings, including the non-teaching ones (assembly, breaks) so
a rendered timetable has the gaps in the right places. There are two schedule
types, 'full' and 'half', and the same period_no means different timings in
each.

timetable holds one row per filled slot: which class, section, day and
period, the subject, and the teacher taking it. A slot is unique per
(academic_year, class_id, section, day_of_week, period_no), so a class cannot
be double-booked — but a *teacher* can appear twice in one period, which is a
clash worth surfacing rather than hiding.

**These were sgs_period_master and sgs_timetable.** Both still exist and both
are empty, as are these. The Admin module writes the week into `timetable` and
the student module reads it from there, so a faculty module reading
`sgs_timetable` would never see anything an admin saved — three modules, two
schemas, and nobody noticed because no school has entered a timetable yet.
The unprefixed tables are the SaaS ones and match the rest of this schema
(teacher_master, class_master, student_master), so faculty moves to them.

They carry no record_status: soft delete is not part of this schema, and the
Admin save replaces a class-section's week outright. Filtering on it is what
made the Admin screen fail with `column "record_status" does not exist`.

teacher_id is text here, as it is on the old table — teacher_master.teacher_id
is a bigint but these ids are stored as strings, some numeric ('11'), some
staff codes ('T1002'). Always compare as text.
"""

from sqlalchemy import BigInteger, Boolean, Column, Integer, String, Time

from app.db.session import Base


class PeriodMaster(Base):
    __tablename__ = "period_master"

    period_id     = Column(BigInteger, primary_key=True)
    academic_year = Column(String(9),   nullable=False)
    schedule_type = Column(String(10),  nullable=False, default="full")
    period_no     = Column(Integer,     nullable=False)
    period_label  = Column(String(50),  nullable=False)
    start_time    = Column(Time,        nullable=False)
    end_time      = Column(Time,        nullable=False)
    # False for assembly and breaks. They are still returned, so the grid shows
    # them in place instead of leaving a silent gap between periods.
    is_teaching   = Column(Boolean,     nullable=False, default=True)


class Timetable(Base):
    __tablename__ = "timetable"

    timetable_id  = Column(BigInteger, primary_key=True)
    academic_year = Column(String(9),   nullable=False)
    class_id      = Column(BigInteger,  nullable=False)
    section       = Column(String(10),  nullable=False)
    # 1 = Monday .. 6 = Saturday. The table's own check constraint enforces it.
    day_of_week   = Column(Integer,     nullable=False)
    period_no     = Column(Integer,     nullable=False)
    subject_name  = Column(String(150), nullable=False)
    teacher_id    = Column(String(50),  nullable=False, index=True)
