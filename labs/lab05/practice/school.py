"""Lab 5 Practice: a small school, its students and their course grades.

Usage (from the repository root):
  python labs/lab05/practice/school.py              # SQLite in memory, no server needed
  python labs/lab05/practice/school.py --postgres   # the shared course database

Read orm_demo.py first: each part below is the same idea, adapted to a school.
"""
import argparse
import sys
from pathlib import Path

from sqlalchemy import ForeignKey, String, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orm_demo import course_engine  # noqa: E402


class Base(DeclarativeBase):
    pass


class Student(Base):
    __tablename__ = "practice05_students"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class Enrollment(Base):
    """One student in one course: student_id points to practice05_students.id,
    course has at most 20 characters, grade is an integer."""
    __tablename__ = "practice05_enrollments"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("practice05_students.id"))
    course: Mapped[str] = mapped_column(String(20))
    grade: Mapped[int]


PERMISSIONS = {"student": {"read"}, "teacher": {"read", "report"},
               "registrar": {"read", "report", "write"}}

STUDENTS = [(1, "Sara"), (2, "Omar"), (3, "Laila")]
# (student_id, course, grade); the enrollment ids become 1..5 in this order
ENROLLMENTS = [(1, "CSAI302", 85), (1, "CSAI201", 62), (2, "CSAI302", 91),
               (3, "CSAI302", 48), (3, "CSAI201", 77)]


class SchoolService:
    """Role must come from trusted authentication, never from the user's input."""
    def __init__(self, session, role):
        self.session, self.role = session, role

    def authorize(self, action):
        """Raise PermissionError unless this role may perform the action."""
        # An unknown role gets the empty set, so it may do nothing (deny by default).
        if action not in PERMISSIONS.get(self.role, set()):
            raise PermissionError(f"{self.role!r} cannot perform {action!r}")

    def find_student(self, name):
        """'read': return the Student objects with exactly this name, using an ORM select."""
        self.authorize("read")
        # The ORM sends `name` as a bound parameter, never as part of the SQL text.
        return self.session.scalars(select(Student).where(Student.name == name)).all()

    def top_grades(self, minimum):
        """'report': return [(name, course, grade), ...] with grade >= minimum, ordered by
        enrollment id. Use text() with a bound :minimum parameter."""
        self.authorize("report")
        # :minimum is a placeholder; its value travels separately from the SQL text.
        return self.session.execute(text(
            "SELECT s.name, e.course, e.grade FROM practice05_students s "
            "JOIN practice05_enrollments e ON s.id = e.student_id "
            "WHERE e.grade >= :minimum ORDER BY e.id"
        ), {"minimum": minimum}).all()

    def add_enrollment(self, student_id, course, grade):
        """'write': add one enrollment, flush (do not commit) and return its new id.
        Raise ValueError if the grade is not between 0 and 100."""
        self.authorize("write")
        if not 0 <= grade <= 100:
            raise ValueError("grade must be between 0 and 100")
        enrollment = Enrollment(student_id=student_id, course=course, grade=grade)
        self.session.add(enrollment)
        self.session.flush()  # sends the INSERT, so the database assigns the id; no commit
        return enrollment.id


def seed(engine):
    """Create both tables, then insert STUDENTS and ENROLLMENTS only if no student exists yet."""
    Base.metadata.create_all(engine)  # CREATE TABLE only for tables that do not exist
    with Session(engine) as session, session.begin():  # one transaction, committed at the end
        if session.scalar(select(Student.id).limit(1)) is None:
            session.add_all([Student(id=i, name=name) for i, name in STUDENTS])
            session.flush()  # students first, so the foreign keys below have a target
            session.add_all([Enrollment(student_id=sid, course=course, grade=grade)
                             for sid, course, grade in ENROLLMENTS])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--postgres", action="store_true")
    args = parser.parse_args()
    engine = course_engine() if args.postgres else create_engine("sqlite:///:memory:")
    seed(engine)
    with Session(engine) as session:
        student = SchoolService(session, "student")
        print("Lookup:", [s.name for s in student.find_student("Sara")])
        print("Injection input returns:", student.find_student("' OR 1=1 --"))
        print("Grades >= 80:", SchoolService(session, "teacher").top_grades(80))
        try:
            student.top_grades(0)
        except PermissionError as error:
            print("Access denied:", error)
        print("New enrollment id:", SchoolService(session, "registrar").add_enrollment(2, "CSAI201", 70))
        session.rollback()  # demo only: the new enrollment is not kept
