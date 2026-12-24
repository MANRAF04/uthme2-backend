"""Tells students that an exam of a course they have not passed was moved."""

from datetime import datetime

from sqlalchemy import text

import push
from database import SessionLocal
from exams import match_course, unpassed_courses

_WEEKDAYS_EL = ["Δευτέρα", "Τρίτη", "Τετάρτη", "Πέμπτη", "Παρασκευή", "Σάββατο", "Κυριακή"]

_TEXTS = {
    "el": {
        "title": "Άλλαξε η ημερομηνία εξέτασης",
        "one": "{course}: {new}. Πριν ήταν {old}.",
        "many": "Άλλαξαν {count} από τις εξετάσεις σου. Άνοιξε την εφαρμογή για να δεις τις νέες ημερομηνίες.",
    },
    "en": {
        "title": "Exam moved",
        "one": "{course}: {new}. It was {old}.",
        "many": "{count} of your exams moved. Open the app to see the new dates.",
    },
}

_DEVICES_SQL = text(
    """
    SELECT d.user_id, d.fcm_token, d.locale
    FROM devices d
    JOIN users u ON u.id = d.user_id
    WHERE u.department_code = :department_code
    ORDER BY d.user_id
    """
)


def notify_moved_exams(department_code: str, moved: list[dict]) -> dict:
    """One push per student, however many of their exams moved."""
    delivered = failed = 0
    dead: list[str] = []

    db = SessionLocal()
    try:
        devices = db.execute(_DEVICES_SQL, {"department_code": department_code}).all()
        for user_id, fid, locale in devices:
            courses = unpassed_courses(db, user_id)
            own = [m for m in moved if match_course(m["printed_title"], m["course_code"], courses)]
            if not own:
                continue

            title, body = _localized(push.language_of(locale), own)
            try:
                sent, gone = push.send_multicast(
                    [fid],
                    title=title,
                    body=body,
                    data={"type": "exam_changed"},
                    channel_id="grades",
                    label=f"exams of department {department_code}",
                )
            except Exception as e:
                print(f"[Exams] Push to one device failed: {e}")
                failed += 1
                continue
            delivered += sent
            dead.extend(gone)

        push.delete_devices(db, dead)
    finally:
        db.close()

    # Retrying after a partial send would tell the first students twice.
    if failed and not delivered:
        raise RuntimeError(f"All {failed} exam pushes failed.")
    return {"delivered": delivered, "failed": failed}


def _localized(language: str, own: list[dict]) -> tuple[str, str]:
    if language not in _TEXTS:
        language = push.DEFAULT_LANGUAGE
    strings = _TEXTS[language]
    if len(own) > 1:
        return strings["title"], strings["many"].format(count=len(own))

    move = own[0]
    return strings["title"], strings["one"].format(
        course=move["printed_title"],
        new=_when(language, move["new_start"]),
        old=_when(language, move["old_start"]),
    )


def _when(language: str, iso: str) -> str:
    moment = datetime.fromisoformat(iso)
    weekday = _WEEKDAYS_EL[moment.weekday()] if language == "el" else moment.strftime("%A")
    return f"{weekday} {moment.day}/{moment.month}, {moment:%H:%M}"
