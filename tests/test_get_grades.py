from types import SimpleNamespace

import pytest

import main
import models
import security


@pytest.fixture
def queued(monkeypatch):
    calls = []

    def delay(*args):
        calls.append(args)
        return SimpleNamespace(id="task")

    monkeypatch.setattr(main.sync_user_grades, "delay", delay)
    monkeypatch.setattr(security, "encrypt_secret", lambda secret: "encrypted")
    return calls


def request_grades(db, password="right", force_refresh=False):
    body = main.LoginRequest(username="student", password=password, force_refresh=force_refresh)
    return main.get_grades_endpoint(body, db)


def test_first_login_is_queued(db, queued):
    assert request_grades(db)["status"] == "processing"
    assert len(queued) == 1


def test_synced_student_without_grades_gets_an_empty_list(db, queued):
    db.add(models.User(username="student", encrypted_password=security.hash_password("right")))
    db.commit()

    response = request_grades(db)

    assert response["status"] == "success"
    assert response["data"] == []
    assert queued == []


@pytest.mark.parametrize("options", [{"password": "wrong"}, {"force_refresh": True}])
def test_wrong_password_and_refresh_still_scrape(db, queued, options):
    db.add(models.User(username="student", encrypted_password=security.hash_password("right")))
    db.commit()

    assert request_grades(db, **options)["status"] == "processing"
    assert len(queued) == 1
