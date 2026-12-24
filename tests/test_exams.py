import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from google.adk.models import BaseLlm, LlmResponse
from google.genai import types

import exam_agent
import exam_notifications
import main
import models
import security
from exams import ATHENS_TZ, normalize_title

SITE = "https://agrtec.uth.gr"
PDF_URL = f"{SITE}/wp-content/uploads/new.pdf"
OLD = exam_agent.Post(1, "Πρόγραμμα Εξεταστικής", f"{SITE}/1", "2026-12-08T08:00:00", "2026-12-08T08:00:00", "", [f"{SITE}/old.pdf"])
NEW = exam_agent.Post(2, "Νέο Πρόγραμμα Εξεταστικής", f"{SITE}/2", "2026-12-17T10:00:00", "2026-12-17T10:00:00", "", [PDF_URL])


def row(title, weekday, day, start="09:00", end="11:00", **extra):
    return {"printed_title": title, "weekday": weekday, "date": day, "starts_at": start, "ends_at": end, **extra}


ROWS = [
    row("ΓΕΩΓΡΑΦΙΚΑ ΣΥΣΤΗΜΑΤΑ ΠΛΗΡΟΦΟΡΙΩΝ ΚΑΙΤΗΛΕΣΚΟΠΙΣΗ", "ΔΕΥΤΕΡΑ", "2027-02-08"),
    row("ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ", "ΔΕΥΤΕΡΑ", "2027-02-08", note="Μόνο επί πτυχίω"),
    row("ΑΓΡΟΤΙΚΗ ΠΟΛΙΤΙΚΗ", "ΔΕΥΤΕΡΑ", "2027-02-15", "16:00", "18:00", course_code="C3"),
    # A real misprint. The weekday fits, only the distance to the exam period gives it away.
    row("ΠΡΟΓΡΑΜΜΑΤΙΣΜΟΣ (MATLAB)", "ΤΕΤΑΡΤΗ", "2027-02-03", "13:00", "15:00"),
    row("ΤΕΧΝΟΛΟΓΙΑ ΠΡΑΣΙΝΟΥ", "ΠΕΜΠΤΗ", "2027-02-12"),
]
COURSES = {
    "C1": "Γεωγραφικά Συστήματα Πληροφοριών και Τηλεσκόπιση",
    "C2": "Γεωργία Ακριβείας",
    "C3": "Αγροτική Πολιτική και Διεθνές Εμπόριο",
    "C4": "Προγραμματισμός (Matlab)",
    "C5": "Τεχνολογία Πρασίνου",
}


PRINTED = "09:00-11:00 one\n09:00-11:00 two\n16.00 - 18.00 three\n13:00-15:00 four\n9:00\u201311:00 five"


class ScriptedModel(BaseLlm):
    """Plays fixed tool calls instead of Gemini and keeps what it was sent."""

    model: str = "scripted"
    calls: list
    last_word: str | None = "done"
    seen: list = []

    async def generate_content_async(self, llm_request, stream=False):
        self.seen.append(llm_request.model_copy(deep=True))
        step = len(self.seen) - 1
        if step == len(self.calls) and self.last_word is None:
            yield LlmResponse(error_code="MODEL_RETURNED_NO_CONTENT", error_message="empty")
            return
        part = types.Part(text="done")
        if step < len(self.calls):
            name, args = self.calls[step]
            part = types.Part(function_call=types.FunctionCall(name=name, args=args))
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


def scripted_reading(rows=ROWS, post=NEW):
    return [
        ("list_posts", {}),
        ("read_document", {"post_id": post.id, "url": post.documents[0]}),
        ("list_courses", {}),
        ("submit_exams", {"post_id": post.id, "document_url": post.documents[0], "exams": rows}),
    ]


def add_student(db, username="student", courses=COURSES, passed=(), department="D1", locale="el"):
    user = models.User(username=username, encrypted_password=security.hash_password("right"), department_code=department)
    db.add(user)
    db.flush()
    for code, title in courses.items():
        db.add(models.Grade(id=f"{username}-{code}", user_id=user.id, subject_name=title, course_code=code, passed=code in passed))
    db.add(models.Device(user_id=user.id, fcm_token=f"token-{username}", locale=locale))
    db.commit()
    return user


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 24, 12, 0, tzinfo=ATHENS_TZ).astimezone(tz)


@pytest.fixture(autouse=True)
def before_the_exams(monkeypatch):
    for module in (exam_agent, main.exams):
        monkeypatch.setattr(module, "datetime", FrozenDatetime)


@pytest.fixture
def site(db, monkeypatch):
    """A department site with one timetable, read by the scripted model."""
    state = {"posts": [NEW, OLD], "calls": scripted_reading(), "pdf": b"%PDF-1.7 timetable", "models": [], "text": PRINTED}
    real_run_agent = exam_agent.run_agent

    def run_agent(*args, **kwargs):
        state["models"].append(ScriptedModel(calls=state["calls"], seen=[]))
        return real_run_agent(*args, **kwargs, model=state["models"][-1])

    db.add(models.ExamSource(department_code="D1", site=f"{SITE}/"))
    db.commit()
    monkeypatch.setattr(exam_agent, "SECONDS_BETWEEN_CALLS", 0)
    monkeypatch.setattr(exam_agent, "fetch_posts", lambda url: state["posts"])
    monkeypatch.setattr(exam_agent, "download_pdf", lambda url, found_on: state["pdf"])
    monkeypatch.setattr(exam_agent, "run_agent", run_agent)
    monkeypatch.setattr(exam_agent, "pdf_text", lambda pdf: state["text"])
    return state


def get_exams(db, username="student", password="right"):
    return main.get_exams(main.ExamsRequest(username=username, password=password), db)


def test_agent_run_end_to_end(db, site):
    add_student(db, passed={"C5"})
    assert exam_agent.check_department("D1") == []

    response = get_exams(db)
    assert response["timetable"]["url"] == NEW.url and response["timetable"]["read"] is True
    exams = {exam["course_code"]: exam for exam in response["data"]}
    assert [exam["course_code"] for exam in response["data"]] == ["C4", "C1", "C2", "C3"]

    assert exams["C1"]["starts_at"] == "2027-02-08T09:00:00+02:00"
    assert exams["C1"]["needs_confirmation"] is False
    assert exams["C1"]["clashes_with"] == [exams["C2"]["id"]]
    assert exams["C2"]["note"] == "Μόνο επί πτυχίω"
    def doubts(code):
        return exams[code]["needs_confirmation"], exams[code]["doubtful_date"]

    assert doubts("C1") == (False, False)
    assert doubts("C3") == (True, False), "matched by the agent, not by title"
    assert doubts("C4") == (True, True), "misprinted date"
    assert response["timetable"]["checked_at"].endswith("+02:00")


def test_model_gets_the_pdf_and_no_student_data(db, site):
    add_student(db, username="secret-student")
    exam_agent.check_department("D1")

    final_request = site["models"][0].seen[-1]
    responses = [p.function_response for c in final_request.contents for p in c.parts if p.function_response]
    pdf_parts = [part.inline_data for r in responses for part in (r.parts or [])]
    assert [(p.mime_type, p.data) for p in pdf_parts] == [("application/pdf", site["pdf"])]
    assert "secret-student" not in final_request.model_dump_json()

    warnings = next(r.response["warnings"] for r in responses if r.name == "submit_exams")
    assert any("2027-02-03 is far from every other exam day" in w for w in warnings)
    assert any("2027-02-12 is not ΠΕΜΠΤΗ" in w for w in warnings)


def test_model_calls_keep_the_rate_limit(db, site, monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    add_student(db)
    monkeypatch.setattr(exam_agent, "SECONDS_BETWEEN_CALLS", 4)
    monkeypatch.setattr(exam_agent, "_next_call_at", 0.0)
    monkeypatch.setattr(exam_agent.asyncio, "sleep", sleep)
    exam_agent.check_department("D1")
    assert waits[0] == 0
    assert len(waits) == 5 and all(3 < wait <= 4 for wait in waits[1:])


def test_unchanged_site_does_not_call_the_model(db, site):
    add_student(db)
    exam_agent.check_department("D1")
    exam_agent.check_department("D1")
    assert len(site["models"]) == 1


def test_newer_timetable_that_is_refused_hides_the_old_dates(db, site):
    add_student(db)
    site["posts"], site["calls"] = [OLD], scripted_reading(post=OLD)
    exam_agent.check_department("D1")
    assert get_exams(db)["data"]

    # The model ignores the refusal and falls back to the old timetable.
    site["posts"], site["pdf"] = [NEW, OLD], None
    site["calls"] = scripted_reading()[:2] + scripted_reading(post=OLD)[3:]
    exam_agent.check_department("D1")

    response = get_exams(db)
    assert response["timetable"]["read"] is False
    assert response["timetable"]["url"] == NEW.url
    assert response["data"] == []


@pytest.mark.parametrize("pdf", [b"%PDF-1.7 last winter", None])
def test_last_years_timetable_counts_as_none(db, site, pdf):
    add_student(db)
    old = exam_agent.Post(1, "Χειμερινό 2025-2026", f"{SITE}/1", "2026-01-08T08:00:00", "2026-01-08T08:00:00", "", [PDF_URL])
    site["posts"], site["pdf"] = [old], pdf
    site["calls"] = scripted_reading([row("ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ", "ΔΕΥΤΕΡΑ", "2026-01-19")], old)[: 4 if pdf else 2]
    exam_agent.check_department("D1")
    assert get_exams(db)["timetable"] is None


def test_local_pdf_is_read_when_the_site_refuses(db, site):
    add_student(db)
    site["pdf"] = None
    exam_agent.check_department("D1", local_pdf=b"%PDF-1.7 from the browser")
    assert get_exams(db)["timetable"]["read"] is True


def test_agent_can_only_open_documents_of_the_posts(db, site):
    add_student(db)
    site["calls"] = [("read_document", {"post_id": NEW.id, "url": "https://evil.example/x.pdf"})]
    exam_agent.check_department("D1")
    answer = site["models"][0].seen[-1].contents[-1].parts[0].function_response.response
    assert "error" in answer
    assert get_exams(db)["timetable"] is None


@pytest.mark.parametrize(
    "url, allowed",
    [
        (PDF_URL, True),
        ("https://evil.example/x.pdf", False),
        ("https://evil-uth.gr/x.pdf", False),
        ("https://uth.gr.evil.example/x.pdf", False),
        ("file:///etc/passwd.pdf", False),
        ("https://agrtec.uth.gr/page", False),
        ("https://ece.uth.gr/wp-content/uploads/programma.doc", True),
    ],
)
def test_only_university_documents_are_links(url, allowed):
    assert exam_agent._is_university_document(url) is allowed


def test_pages_are_read_when_a_site_has_no_posts(monkeypatch):
    def page(number, title):
        return {
            "id": number, "date": "2023-01-01T00:00:00", "modified": "2026-12-14T10:00:00",
            "link": f"{SITE}/page{number}/", "title": {"rendered": title}, "content": {"rendered": "<p>Δείτε το αρχείο</p>"},
        }

    files = f'<ul class="files-group"><a href="{PDF_URL}">new</a><a href="{PDF_URL}">again</a><a href="/news">x</a></ul>'

    class Response:
        def __init__(self, url, params=None, timeout=None):
            kind = (params or {}).get("rest_route", "")
            self.text = files
            self.json = lambda: [page(1, "Πρόγραμμα Εξετάσεων"), page(2, "Γραμματεία")] if kind.endswith("pages") else []

        def raise_for_status(self):
            pass

    monkeypatch.setattr(exam_agent.requests, "get", Response)
    (found,) = exam_agent.fetch_posts(SITE)
    assert (found.title, found.documents) == ("Πρόγραμμα Εξετάσεων", [PDF_URL])


def test_a_page_created_years_ago_still_gets_new_dates():
    old_page = exam_agent.Post(9, "Πρόγραμμα Εξετάσεων", SITE, "2023-05-29T00:00:00", "2026-12-14T00:00:00", "", [PDF_URL])
    exams, warnings = exam_agent.review([exam_agent.ExamRow(**ROWS[1])], old_page, PDF_URL, {})
    assert (len(exams), warnings) == (1, [])


def test_exams_need_the_right_password(db, site):
    add_student(db)
    with pytest.raises(HTTPException) as error:
        get_exams(db, password="wrong")
    assert error.value.status_code == 401


def test_students_only_see_their_own_department(db, site):
    add_student(db)
    add_student(db, username="other", department="D2")
    exam_agent.check_department("D1")
    assert get_exams(db, username="other") == {"status": "success", "timetable": None, "data": []}


def test_moved_exams_are_pushed_once_per_waiting_student(db, site, monkeypatch):
    add_student(db)
    add_student(db, username="english", passed={"C1", "C3"}, locale="en-US")
    add_student(db, username="passed", passed=set(COURSES))
    add_student(db, username="other", department="D2")
    exam_agent.check_department("D1")

    later = [dict(r) for r in ROWS]
    later[1].update(weekday="ΤΡΙΤΗ", date="2027-02-09")
    later[2].update(starts_at="12:00", ends_at="14:00")
    site["text"] = PRINTED.replace("16.00 - 18.00", "12:00-14:00")
    later[3].update(date="2027-02-10")  # was doubtful, so it is not news
    newer = exam_agent.Post(3, "Τροποποίηση", f"{SITE}/3", "2026-12-20T10:00:00", "2026-12-20T10:00:00", "", [PDF_URL])
    site["posts"], site["calls"] = [newer, NEW, OLD], scripted_reading(later, newer)
    moved = exam_agent.check_department("D1")
    assert [m["printed_title"] for m in moved] == ["ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ", "ΑΓΡΟΤΙΚΗ ΠΟΛΙΤΙΚΗ"]
    json.dumps(moved)  # travels through Celery

    sent = {}

    def send(fids, *, title, body, data, channel_id, label):
        sent[fids[0]] = (title, body, data)
        return 1, []

    monkeypatch.setattr(exam_notifications.push, "send_multicast", send)
    assert exam_notifications.notify_moved_exams("D1", moved) == {"delivered": 2, "failed": 0}
    assert sent == {
        "token-student": (
            "Άλλαξε η ημερομηνία εξέτασης",
            "Άλλαξαν 2 από τις εξετάσεις σου. Άνοιξε την εφαρμογή για να δεις τις νέες ημερομηνίες.",
            {"type": "exam_changed"},
        ),
        "token-english": (
            "Exam moved",
            "ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ: Tuesday 9/2, 09:00. It was Monday 8/2, 09:00.",
            {"type": "exam_changed"},
        ),
    }


def test_rows_without_a_time_are_dropped_and_broken_rows_go_back_to_the_agent(db, site):
    add_student(db)
    by_assignment = row("ΑΓΡΟΤΙΚΗ ΠΟΛΙΤΙΚΗ", "ΔΕΥΤΕΡΑ", "2027-02-15", start=None, end=None)
    broken = {"printed_title": "ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ"}
    site["text"] = "09:00-11:00 one"
    site["calls"] = scripted_reading([broken]) + scripted_reading([ROWS[0], by_assignment])[3:]
    exam_agent.check_department("D1")

    answers = [c.parts[0].function_response for c in site["models"][0].seen[-1].contents if c.parts[0].function_response]
    first, second = (a.response for a in answers if a.name == "submit_exams")
    assert "error" in first
    assert second["warnings"] == ["ΑΓΡΟΤΙΚΗ ΠΟΛΙΤΙΚΗ: dropped, it has no start time"]
    assert [exam["course_code"] for exam in get_exams(db)["data"]] == ["C1"]


MERGED_CELL = """
 24/02/27   Τετάρτη   09:00-12:00     Προγραμματισμός Ι (Ε)    Α
                      12:00-15:00
                      15.00 - 18.00   Ψηφιακά Συστήματα VLSI   Γ
"""


def test_a_questioned_date_does_not_become_a_fact_when_the_agent_changes_it(db, site):
    add_student(db)
    guessed = [dict(r) for r in ROWS]
    guessed[3].update(date="2027-02-10")
    site["calls"] = scripted_reading() + scripted_reading(guessed)[3:]
    exam_agent.check_department("D1")
    exams = {exam["course_code"]: exam for exam in get_exams(db)["data"]}
    assert exams["C4"]["starts_at"].startswith("2027-02-10")
    assert exams["C4"]["doubtful_date"] is True
    assert exams["C1"]["doubtful_date"] is False


def test_interim_exams_match_their_course_and_say_who_may_sit_them():
    rows = [
        row("Προχωρημένη Ηλεκτρονική", "Πέμπτη", "2027-02-18", "15:00", "18:00"),
        row("Προχωρημένη Ηλεκτρονική (ΕΜ)", "Πέμπτη", "2027-02-18", "15:00", "18:00"),
        row("Λογισμός ΙΙ (EM)", "Τρίτη", "2027-02-16", "12:00", "15:00", note="Προφορικά"),
    ]
    exams, warnings = exam_agent.review([exam_agent.ExamRow(**r) for r in rows], NEW, PDF_URL, {})
    assert warnings == []
    assert [(exam.printed_title, exam.note) for exam in exams] == [
        ("Προχωρημένη Ηλεκτρονική", None),
        ("Λογισμός ΙΙ (EM)", f"{main.exams.INTERIM_NOTE}. Προφορικά"),
    ]
    assert main.exams.match_course("Λογισμός ΙΙ (EM)", None, {"M2": "Λογισμός ΙΙ"}) == ("M2", True)


@pytest.mark.parametrize("semester, restricted", [(9, True), (11, False)])
def test_interim_exams_are_no_next_exam_or_clash_for_regular_students(db, semester, restricted):
    user = add_student(db, courses={"M2": "Λογισμός ΙΙ", "F": "Φυσική"})
    db.query(models.Grade).update({"semester": semester})
    start = datetime(2027, 2, 9, 12, 0, tzinfo=ATHENS_TZ)
    for title in ("Λογισμός ΙΙ (ΕΜ)", "Φυσική"):
        db.add(models.Exam(department_code="D1", printed_title=title, starts_at=start, doubtful=False, source_url=PDF_URL))
    db.commit()
    interim, regular = main.exams.upcoming_exams(db, user)
    assert (interim["restricted"], regular["restricted"]) == (restricted, False)
    assert bool(interim["clashes_with"]) is bool(regular["clashes_with"]) is not restricted


def test_only_departments_in_the_table_are_checked(db, site):
    assert exam_agent.watched_departments() == ["D1"]
    with pytest.raises(ValueError, match="D9 is not in exam_sources"):
        exam_agent.check_department("D9")


def test_slots_of_a_merged_cell_are_found():
    rows = [
        exam_agent.ExamRow(**row("Προγραμματισμός Ι (Ε)", "Τετάρτη", "2027-02-24", "09:00", "12:00")),
        exam_agent.ExamRow(**row("Ψηφιακά Συστήματα VLSI", "Τετάρτη", "2027-02-24", "15:00", "18:00")),
    ]
    count, hint = exam_agent.find_missing_slots(MERGED_CELL, rows)
    assert count == "12:00 is printed 1 times as a start, you submitted 0."
    assert "The slot 12:00-15:00 is printed without a title" in hint and "Προγραμματισμός Ι (Ε)" in hint

    rows.append(exam_agent.ExamRow(**row("Προγραμματισμός Ι (Ε)", "Τετάρτη", "2027-02-24", "12:00", "15:00")))
    assert exam_agent.find_missing_slots(MERGED_CELL, rows) == []


def test_an_incomplete_reading_is_repeated_the_next_day(db, site):
    add_student(db)
    site["calls"] = scripted_reading(ROWS[1:])
    exam_agent.check_department("D1")
    assert all(exam["doubtful_date"] for exam in get_exams(db)["data"])

    site["calls"] = scripted_reading()
    exam_agent.check_department("D1")
    exams = {exam["course_code"]: exam for exam in get_exams(db)["data"]}
    assert exams["C1"]["doubtful_date"] is False

    exam_agent.check_department("D1")
    assert len(site["models"]) == 2, "complete now, so the model is not called again"


def test_a_course_printed_twice_is_named_when_it_was_submitted_once():
    text = "09:00-11:00  ΑΓΓΛΙΚΑ ΕΙΔΙΚΟΥ ΣΚΟΠΟΥ  A\n09:00-11:00  ΑΓΓΛΙΚΑ ΕΙΔΙΚΟΥ ΣΚΟΠΟΥ *  B\n09:00-11:00  ΓΕΝΙΚΗ ΓΕΩΡΓΙΑ  Γ"
    rows = [
        exam_agent.ExamRow(**row("ΓΕΝΙΚΗ ΓΕΩΡΓΙΑ", "ΠΕΜΠΤΗ", "2027-02-18")),
        exam_agent.ExamRow(**row("ΑΓΓΛΙΚΑ ΕΙΔΙΚΟΥ ΣΚΟΠΟΥ", "ΠΕΜΠΤΗ", "2027-02-18")),
    ]
    count, hint = exam_agent.find_missing_slots(text, rows)
    assert count == "09:00 is printed 3 times as a start, you submitted 2."
    assert "ΑΓΓΛΙΚΑ ΕΙΔΙΚΟΥ ΣΚΟΠΟΥ *" in hint


def test_an_agent_that_goes_silent_is_asked_once_more(db, site, monkeypatch):
    add_student(db)

    class SilentAtFirst(ScriptedModel):
        async def generate_content_async(self, llm_request, stream=False):
            if not self.seen:
                self.seen.append(llm_request)
                self.calls.insert(0, None)
                yield LlmResponse(error_code="MODEL_RETURNED_NO_CONTENT", error_message="empty")
                return
            async for response in super().generate_content_async(llm_request, stream):
                yield response

    monkeypatch.setitem(globals(), "ScriptedModel", SilentAtFirst)
    exam_agent.check_department("D1")
    assert db.query(models.Exam).count() == len(ROWS)


def test_a_run_that_ends_without_a_last_word_keeps_its_exams(db, site, monkeypatch):
    add_student(db)
    monkeypatch.setattr(ScriptedModel.model_fields["last_word"], "default", None)
    ScriptedModel.model_rebuild(force=True)
    try:
        exam_agent.check_department("D1")
    finally:
        monkeypatch.undo()
        ScriptedModel.model_rebuild(force=True)
    assert db.query(models.Exam).count() == len(ROWS)


@pytest.mark.parametrize("text", ["09:00-11:00 one\n12:00-14:00", "", "a scan without times"])
def test_nothing_is_shown_as_fact_unless_the_slots_were_checked(db, site, text):
    add_student(db)
    site["calls"], site["text"] = scripted_reading([ROWS[0]]), text
    exam_agent.check_department("D1")
    (exam,) = get_exams(db)["data"]
    assert (exam["needs_confirmation"], exam["doubtful_date"]) == (True, True)


def test_download_names_the_post_and_keeps_out_other_files(monkeypatch):
    asked = []

    class Response:
        def __init__(self, status, content):
            self.status_code, self.raw = status, self
            self.read = lambda size, decode_content: content

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    def get(url, **options):
        asked.append(options)
        return answers.pop(0)

    monkeypatch.setattr(exam_agent.requests, "get", get)
    answers = [Response(200, b"%PDF-1.7"), Response(403, b""), Response(302, b""), Response(200, b"<html>")]
    assert [exam_agent.download_pdf(PDF_URL, NEW.url) for _ in range(4)] == [b"%PDF-1.7", None, None, None]
    assert asked[0]["headers"] == {"Referer": NEW.url}
    assert asked[0]["allow_redirects"] is False


def test_unknown_course_code_is_dropped_without_doubting_the_date():
    rows = [exam_agent.ExamRow(**row("ΑΓΡΟΤΙΚΗ ΠΟΛΙΤΙΚΗ", "ΔΕΥΤΕΡΑ", "2027-02-15", course_code="X9"))]
    (exam,), warnings = exam_agent.review(rows, NEW, PDF_URL, COURSES)
    assert (exam.course_code, exam.doubtful) == (None, False)
    assert warnings == ["ΑΓΡΟΤΙΚΗ ΠΟΛΙΤΙΚΗ: course X9 does not exist"]


def test_past_exams_are_neither_shown_nor_moved(db):
    user = add_student(db)
    start = FrozenDatetime.now(timezone.utc) - timedelta(days=2)
    past = models.Exam(department_code="D1", printed_title="ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ", starts_at=start, doubtful=False, source_url=PDF_URL)
    db.add(past)
    db.commit()
    next_period = models.Exam(printed_title="ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ", starts_at=start + timedelta(days=120), doubtful=False)
    assert main.exams.upcoming_exams(db, user) == []
    assert exam_agent.find_moved([past], [next_period]) == []


@pytest.mark.parametrize("today, shown", [((2027, 2, 12), ["C4", "C5", "C3"]), ((2027, 2, 20), [])])
def test_doubtful_exams_stay_until_the_period_ends(db, site, monkeypatch, today, shown):
    user = add_student(db)
    exam_agent.check_department("D1")

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(*today, 18, 0, tzinfo=ATHENS_TZ).astimezone(tz)

    monkeypatch.setattr(main.exams, "datetime", Later)
    assert [exam["course_code"] for exam in main.exams.upcoming_exams(db, user)] == shown


def test_titles_match_across_spellings():
    assert normalize_title("ΚΑΙΤΗΛΕΣΚΟΠΙΣΗ *") == normalize_title("και Τηλεσκόπιση")
    assert normalize_title("AΓPOTIKH & ΔΙΕΘΝΕΣ") == normalize_title("Αγροτική και Διεθνές"), "Latin lookalikes"
    assert normalize_title("ΠΟΛΕΟΔΟΜΙΑ Ι") != normalize_title("ΠΟΛΕΟΔΟΜΙΑ ΙΙΙ")


@pytest.mark.parametrize(
    "portal",
    [
        "ΣΥΣΤΗΜΑΤΑ ΡΑΝΤΑΡ ΚΑΙ ΤΗΛΕΠΙΣΚΟΠΗΣΗ",
        "ΣYΣTHMATA PANTAP KAI THΛEΠIΣKOΠHΣH",
        "Συστήματα Ραvτάρ και Τηλεπισκόπηση",
        "Σuστήματα Ραντάρ και Τηλεπισκόπnση",
        "\N{N-ARY SUMMATION}ΥΣΤΗΜΑΤΑ ΡΑΝΤΑΡ ΚΑΙ ΤΗΛΕΠΙΣΚΟΠΗΣΗ",
        "ΣΥΣΤΗΜΑΤΑ\N{NO-BREAK SPACE}ΡΑΝΤΑΡ ΚΑΙ ΤΗΛΕΠΙ\N{SOFT HYPHEN}ΣΚΟΠΗΣΗ\N{ZERO WIDTH SPACE}",
    ],
)
def test_letters_that_only_look_different_to_a_computer_match(portal):
    courses = {"R": portal}
    assert main.exams.match_course("Συστήματα Ραντάρ και Τηλεπισκόπηση", "R", courses) == ("R", True)


def test_latin_names_and_numerals_keep_their_meaning():
    assert normalize_title("Αλγόριθμοι CAD") == normalize_title("ΑΛΓΟΡΙΘΜΟΙ cad")
    assert normalize_title("Ψηφιακά Συστήματα VLSI") == normalize_title("ΨΗΦΙΑΚΑ ΣΥΣΤΗΜΑΤΑ vlsi")
    assert normalize_title("Προγραμματισμός (Matlab)") == normalize_title("ΠΡΟΓΡΑΜΜΑΤΙΣΜΟΣ (MATLAB)")
    assert normalize_title("Λογισμός I") == normalize_title("ΛΟΓΙΣΜΟΣ Ι") != normalize_title("ΛΟΓΙΣΜΟΣ ΙΙ")


def test_summer_exams_carry_the_summer_offset(db):
    user = add_student(db)
    start = datetime(2027, 6, 14, 9, 0, tzinfo=ATHENS_TZ)
    db.add(models.Exam(department_code="D1", printed_title="ΓΕΩΡΓΙΑ ΑΚΡΙΒΕΙΑΣ", starts_at=start, doubtful=False, source_url=PDF_URL))
    db.commit()
    assert main.exams.upcoming_exams(db, user)[0]["starts_at"] == "2027-06-14T09:00:00+03:00"
