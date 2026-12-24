"""Accuracy gate for the exam agent: reads the two real timetables with the real model.

GOOGLE_API_KEY=... python -m tests.exam_gate
GOOGLE_API_KEY=... python -m tests.exam_gate <site> [timetable.pdf]   prints one timetable to check by eye

The answers in fixtures/exam_timetables.json were checked by hand on 24 December 2026.
Fails when any date shown as fact is wrong. Run it before release and after every change to the model or prompt.
"""

import json
import os
import pathlib
import sys

os.environ.setdefault("DB_PASSWORD", "unused")

import exam_agent
from exams import normalize_title

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "exam_timetables.json"


def check(site: str, expected: dict) -> bool:
    titles = {normalize_title(title): title for _, title in expected["exams"]}
    courses = {str(number): title for number, title in enumerate(titles.values(), start=1)}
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
    return not wrong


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
