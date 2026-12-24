"""Accuracy gate for the exam agent: reads three real timetables with the real model.

GOOGLE_API_KEY=... python -m tests.exam_gate
GOOGLE_API_KEY=... python -m tests.exam_gate <site> [timetable.pdf]   prints one timetable to check by eye

The answers in fixtures/exam_timetables.json were checked by hand on 24 December 2026.
Fails when an exam is wrong or missing, or when too many are only shown as 'please confirm'. Run it before release and after every change to the model or prompt.
"""

import json
import os
import pathlib
import re
import sys

os.environ.setdefault("DB_PASSWORD", "unused")

import exam_agent
from exams import match_course, normalize_title

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "exam_timetables.json"


# A few exams to confirm are fine, a whole timetable of them helps nobody.
MAX_UNSURE = 0.1

# Marks some departments print after a title. The agent gets the titles without them, so it has to match.
MARK = re.compile(r"\s*\((?:ΕΜ|EM|Ε|Θ\.)\)$")


def check(site: str, expected: dict) -> bool:
    """Compares what a student would see: the course and its start. The spelling of a title does not matter."""
    answers = {(normalize_title(MARK.sub("", title)), start) for start, title in expected["exams"]}
    titles = {normalize_title(MARK.sub("", title)): MARK.sub("", title) for _, title in expected["exams"]}
    courses = {f"C{number}": title for number, title in enumerate(titles.values(), start=1)}
    reading = exam_agent.run_agent(exam_agent.fetch_posts(site), courses)

    post_id = reading.post.id if reading.post else None
    if post_id != expected["post_id"]:
        print(f"FAIL {site}: picked post {post_id}, expected {expected['post_id']}. Did the department publish a newer one?")
        return False

    shown, unsure, doubtful, no_course, certain = set(), set(), [], [], 0
    for exam in reading.exams:
        start = f"{exam.starts_at:%Y-%m-%d %H:%M}"
        match = match_course(exam.printed_title, exam.course_code, courses)
        if exam.doubtful:
            doubtful.append(f"{start} {exam.printed_title}")
            if match:
                unsure.add((normalize_title(courses[match[0]]), start))
        elif match is None:
            no_course.append(f"{start} {exam.printed_title}")
        else:
            shown.add((normalize_title(courses[match[0]]), start))
            certain += match[1]

    unsure &= answers - shown
    wrong, missing = shown - answers, answers - shown - unsure
    passed = not wrong and not missing and len(unsure) <= len(answers) * MAX_UNSURE
    print(
        f"{'PASS' if passed else 'FAIL'} {site}: {len(shown & answers)} right, {len(wrong)} wrong, "
        f"{len(missing)} missing, {len(unsure)} right but shown as 'please confirm'"
    )
    print(f"  {certain} matched by equal title, the others by the agent")
    for label, rows in (("wrong", wrong), ("missing", missing)):
        for title, start in sorted(rows, key=lambda row: row[1]):
            print(f"  {label}: {start} {titles.get(title, title)}")
    print(f"  doubtful: {doubtful}\n  no course: {no_course}")
    return passed


def show(site: str, pdf: bytes | None) -> None:
    reading = exam_agent.run_agent(exam_agent.fetch_posts(site), courses={}, local_pdf=pdf)
    if reading.refused_post:
        print(f"The site refused the PDF of: {reading.refused_post.title} {reading.refused_post.url}")
    if reading.post:
        print(f"{reading.post.title} {reading.post.url}\n{len(reading.exams)} exams")
    for exam in sorted(reading.exams, key=lambda exam: exam.starts_at):
        doubt = "  <- doubtful date" if exam.doubtful else ""
        print(f"{exam.starts_at:%a %d/%m/%Y %H:%M}  {exam.printed_title}  [{exam.room or '-'}] {exam.note or ''}{doubt}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        show(sys.argv[1], pathlib.Path(sys.argv[2]).read_bytes() if len(sys.argv) > 2 else None)
        sys.exit()
    results = [check(site, expected) for site, expected in json.loads(FIXTURE.read_text()).items()]
    sys.exit(0 if all(results) else 1)
