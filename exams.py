"""Matches the exam timetable of a department to the courses a student has not passed."""

import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func

from models import Exam, Grade

ATHENS_TZ = ZoneInfo("Europe/Athens")

# Greek documents often contain Latin letters and symbols that look the same.
_LOOKALIKES = str.maketrans("ABEHIKMNOPTXYZ", "ΑΒΕΗΙΚΜΝΟΡΤΧΥΖ")
_SMALL_LOOKALIKES = str.maketrans("aeiknoptuvwxy", "αεικηορτυνωχγ")
_SYMBOLS = str.maketrans({"\N{N-ARY SUMMATION}": "Σ", "\N{INCREMENT}": "Δ", "&": " ΚΑΙ "})
_GREEK_WORD = re.compile(r"\w*[α-ωΑ-Ω]\w*")

# (ΕΜ) after a title: the extra exam (εμβόλιμη) of that course, in Greek or Latin letters.
_INTERIM_MARK = re.compile(r"\(\s*[ΕE][ΜM]\s*\)\s*$")
INTERIM_NOTE = "Εμβόλιμη εξέταση, μόνο για φοιτητές επί πτυχίω"


# Regular studies last 10 semesters at ECE, the only department known to print (ΕΜ).
# shortcut: one limit for everyone, store it per department if a four year one starts using the mark.
REGULAR_SEMESTERS = 10


def is_interim(printed_title: str) -> bool:
    return _INTERIM_MARK.search(printed_title) is not None


def normalize_title(title: str) -> str:
    """Drops everything that differs between two spellings of one title: case, accents, spaces, punctuation."""
    decomposed = unicodedata.normalize("NFD", _INTERIM_MARK.sub("", title).translate(_SYMBOLS))
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    # Only inside a Greek word, a small Latin v stands for ν. In Matlab it is what it is.
    greek = _GREEK_WORD.sub(lambda word: word[0].translate(_SMALL_LOOKALIKES), plain)
    letters = "".join(c for c in greek if c.isalnum())
    return letters.upper().translate(_LOOKALIKES)


def unpassed_courses(db, user_id: int) -> dict[str, str]:
    """{course_code: title}. A failed attempt does not count once the course is passed."""
    rows = db.query(Grade.course_code, Grade.subject_name, Grade.passed).filter(Grade.user_id == user_id).all()
    passed = {code for code, _, is_passed in rows if is_passed}
    return {code: title for code, title, _ in rows if code not in passed}


def match_course(printed_title: str, course_code: str | None, courses: dict[str, str]) -> tuple[str, bool] | None:
    """Returns (course_code, is_certain). Only an equal title is certain, the agent's own match is not."""
    printed = normalize_title(printed_title)
    for code, title in courses.items():
        if normalize_title(title) == printed:
            return code, True
    if course_code in courses:
        return course_code, False
    return None


def upcoming_exams(db, user) -> list[dict]:
    now = datetime.now(ATHENS_TZ)
    courses = unpassed_courses(db, user.id)
    semester = db.query(func.max(Grade.semester)).filter(Grade.user_id == user.id).scalar() or 0
    rows = (
        db.query(Exam)
        .filter(Exam.department_code == user.department_code)
        .order_by(Exam.starts_at, Exam.id)
        .all()
    )

    # A doubtful date may be printed too early, so that exam stays until the period is over.
    period_is_on = any(_end(exam) >= now for exam in rows if not exam.doubtful)

    matched = []
    for exam in rows:
        match = match_course(exam.printed_title, exam.course_code, courses)
        if match and (_end(exam) >= now or (exam.doubtful and period_is_on)):
            matched.append((exam, *match))

    # The portal's semester could mean something else for older students, so these exams stay listed.
    restricted = {
        exam.id for exam, _, _ in matched if is_interim(exam.printed_title) and semester <= REGULAR_SEMESTERS
    }

    return [
        {
            "id": exam.id,
            "course_code": code,
            "title": courses[code],
            "printed_title": exam.printed_title,
            "starts_at": exam.starts_at.astimezone(ATHENS_TZ).isoformat(),
            "ends_at": exam.ends_at.astimezone(ATHENS_TZ).isoformat() if exam.ends_at else None,
            "room": exam.room,
            "note": exam.note,
            "needs_confirmation": exam.doubtful or not is_certain,
            "doubtful_date": exam.doubtful,
            "restricted": exam.id in restricted,
            "clashes_with": [
                other.id
                for other, other_code, _ in matched
                if other_code != code and not {exam.id, other.id} & restricted and _overlap(exam, other)
            ],
            "source_url": exam.source_url,
        }
        for exam, code, is_certain in matched
    ]


def _end(exam: Exam) -> datetime:
    return exam.ends_at or exam.starts_at


def _overlap(a: Exam, b: Exam) -> bool:
    if a.starts_at == b.starts_at:
        return True
    first, second = sorted((a, b), key=lambda exam: exam.starts_at)
    return first.ends_at is not None and second.starts_at < first.ends_at
