"""Topic requests (docs/public-launch-plan.md, section 4): a confirmed reader
asks for a topic that isn't in the catalog, from the manage page, and the
owner gets an alert."""
import re
from datetime import datetime, timezone

import pytest

from app import models, signup, tokens
from tests.conftest import listed_topic

NOW = datetime.now(timezone.utc)


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    def fake(db, key, subject, body, **kw):
        sent.append({"key": key, "subject": subject, "body": body})
        return True

    monkeypatch.setattr("app.routers.public.send_alert", fake)
    return sent


def _member(db, email="me@example.com", confirm=True):
    _, sub = signup.record_signup(db, email, [signup.SignupTopic(listed_topic(db, "RLHF").id, 5)], NOW)
    if confirm:
        signup.confirm_subscriber(db, sub, NOW, NOW)
    db.refresh(sub)
    return sub


def _request(c, sub, text):
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/signup").text).group(1)
    return c.post("/manage/request", data={"token": tokens.manage_token(sub), "csrf": csrf, "request": text})


def _requests(db):
    db.expire_all()
    return db.query(models.TopicRequest).order_by(models.TopicRequest.created_at).all()


def test_a_request_is_stored_open_and_the_owner_is_alerted(anon_client, db_session, alerts):
    me = _member(db_session)

    resp = _request(anon_client, me, "  immunotherapy  ")

    assert resp.status_code == 200 and "we will email you" in resp.text
    [req] = _requests(db_session)
    assert (req.subscriber_id, req.text, req.status) == (me.id, "immunotherapy", "open")
    [alert] = alerts
    assert alert["key"] == f"topic-request:{req.id}"
    assert "immunotherapy" in alert["subject"] and "/admin/topic-requests" in alert["body"]


def test_the_manage_page_shows_open_requests(anon_client, db_session, alerts):
    me = _member(db_session)
    _request(anon_client, me, "immunotherapy")

    page = anon_client.get("/manage?token=" + tokens.manage_token(me)).text

    assert "immunotherapy" in page and "Requested" in page
    assert 'action="/manage/request"' in page


def test_a_topic_already_in_the_catalog_is_not_requested(anon_client, db_session, alerts):
    me = _member(db_session)
    listed_topic(db_session, "PINNs")

    resp = _request(anon_client, me, "pinns")

    assert resp.status_code == 422 and "already in the list" in resp.text
    assert _requests(db_session) == [] and alerts == []


@pytest.mark.parametrize("text", ["", "   ", "x"])
def test_an_empty_or_one_letter_request_is_refused(anon_client, db_session, alerts, text):
    resp = _request(anon_client, _member(db_session), text)
    assert resp.status_code == 422 and _requests(db_session) == []


def test_the_same_request_twice_is_refused(anon_client, db_session, alerts):
    me = _member(db_session)
    _request(anon_client, me, "immunotherapy")

    resp = _request(anon_client, me, "Immunotherapy")

    assert resp.status_code == 422 and "already asked" in resp.text
    assert len(_requests(db_session)) == 1


def test_at_most_three_open_requests(anon_client, db_session, alerts):
    me = _member(db_session)
    for text in ("one topic", "two topic", "three topic"):
        assert _request(anon_client, me, text).status_code == 200

    resp = _request(anon_client, me, "four topic")

    assert resp.status_code == 422 and "3 open requests" in resp.text
    assert len(_requests(db_session)) == 3 and len(alerts) == 3


def test_only_a_confirmed_reader_can_request(db_session):
    pending = _member(db_session, "new@example.com", confirm=False)

    error = signup.request_topic(db_session, pending, "immunotherapy", NOW)[1]

    assert error is not None and _requests(db_session) == []


def test_deleting_a_subscriber_deletes_their_requests(anon_client, db_session, alerts):
    me = _member(db_session)
    _request(anon_client, me, "immunotherapy")

    db_session.delete(db_session.get(models.Subscriber, me.id))
    db_session.commit()

    assert _requests(db_session) == []


def test_the_confirmed_page_points_to_requests(anon_client, db_session):
    pending = _member(db_session, "new@example.com", confirm=False)
    csrf = re.search(r'name="csrf" value="([^"]+)"', anon_client.get("/signup").text).group(1)

    page = anon_client.post("/confirm", data={"token": tokens.confirm_token(pending), "csrf": csrf}).text

    assert "request" in page.lower() and "manage" in page.lower()
