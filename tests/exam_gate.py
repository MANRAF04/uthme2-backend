"""Accuracy gate for the exam agent: reads three real timetables with the real model.

GOOGLE_API_KEY=... python -m tests.exam_gate
GOOGLE_API_KEY=... python -m tests.exam_gate <site> [timetable.pdf]   prints one timetable to check by eye

The answers in fixtures/exam_timetables.json were checked by hand on 24 December 2026.
Fails when an exam is wrong, missing or matched to another course. Run it before release and after every change to the model or prompt.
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


# Marks some departments print after a title. The agent gets the titles without them, so it has to match.
MARK = re.compile(r"\s*\((?:ΕΜ|EM|Ε|Θ\.)\)$")


def check(site: str, expected: dict) -> bool:
    titles = {normalize_title(title): title for _, title in expected["exams"]}
    unmarked = {normalize_title(MARK.sub("", title)): MARK.sub("", title) for title in titles.values()}
    courses = {f"C{number}": title for number, title in enumerate(unmarked.values(), start=1)}
    reading = exam_agent.run_agent(exam_agent.fetch_posts(site), courses)

    post_id = reading.post.id if reading.post else None
    if post_id != expected["post_id"]:
        print(f"FAIL {site}: picked post {post_id}, expected {expected['post_id']}. Did the department publish a newer one?")
        return False

    answers = {(normalize_title(title), start) for start, title in expected["exams"]}
    shown_as_fact = {
        (normalize_title(exam.printed_title), f"{exam.starts_at:%Y-%m-%d %H:%M}")
        for exam in reading.exams
        if not exam.doubtful
    }
    wrong, missing = shown_as_fact - answers, answers - shown_as_fact
    print(f"{'FAIL' if wrong else 'PASS'} {site}: {len(shown_as_fact & answers)} right, {len(wrong)} wrong, {len(missing)} missing")
    for label, rows in (("wrong", wrong), ("missing", missing)):
        for title, start in sorted(rows):
            print(f"  {label}: {start} {titles.get(title, title)}")
    print("  doubtful:", [f"{exam.printed_title} {exam.starts_at:%Y-%m-%d %H:%M}" for exam in reading.exams if exam.doubtful])

    wrong_course, unmatched, certain = [], [], 0
    for exam in reading.exams:
        match = match_course(exam.printed_title, exam.course_code, courses)
        if match is None:
            unmatched.append(exam.printed_title)
        elif normalize_title(courses[match[0]]) != normalize_title(MARK.sub("", exam.printed_title)):
            wrong_course.append(f"{exam.printed_title} -> {courses[match[0]]}")
        else:
            certain += match[1]
    print(f"  courses: {certain} by equal title, {len(reading.exams) - certain - len(unmatched) - len(wrong_course)} by the agent")
    print(f"  wrong course: {wrong_course}\n  no course: {unmatched}")
    return not wrong and not missing and not wrong_course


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
