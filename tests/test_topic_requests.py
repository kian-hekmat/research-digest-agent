"""Topic requests (docs/public-launch-plan.md, section 4): a confirmed reader
asks for a topic that isn't in the catalog, from the manage page, and the
owner gets an alert."""
import re
from datetime import datetime, timezone

import pytest

from app import models, signup, tokens
from app.account_emails import render_account_email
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


# ---------- the owner's side: /admin/topic-requests ----------


def _open_request(db, sub, text="immunotherapy"):
    req, error = signup.request_topic(db, sub, text, NOW)
    assert error is None
    return req


def _emails(fake_temporal_client):
    return [(arg, wid) for _, arg, wid, _ in fake_temporal_client.started]


def test_the_new_emails_carry_their_detail_and_the_manage_link():
    added = render_account_email("topic_added", "http://x/manage?token=t", detail='We added "Immunotherapy".')
    declined = render_account_email("topic_declined", "http://x/manage?token=t", detail="Too few <papers>.")

    assert added.subject == "Your requested topic is live"
    assert 'We added "Immunotherapy".' in added.text_body and "http://x/manage?token=t" in added.text_body
    assert declined.subject == "About the topic you requested"
    assert "Too few &lt;papers&gt;." in declined.html_body


def test_open_requests_are_listed_oldest_first_with_the_readers_email(client, db_session):
    a, b = _member(db_session, "a@example.com"), _member(db_session, "b@example.com")
    first, second = _open_request(db_session, a, "immunotherapy"), _open_request(db_session, b, "string theory")
    done = _open_request(db_session, a, "old one")
    done.status = "declined"
    db_session.commit()

    listing = client.get("/admin/topic-requests").json()
    everything = client.get("/admin/topic-requests?status=all").json()

    assert [(r["id"], r["subscriber_email"]) for r in listing] == [(first.id, "a@example.com"), (second.id, "b@example.com")]
    assert len(everything) == 3


def test_adding_subscribes_the_reader_and_emails_them(client, db_session, fake_temporal_client):
    me = _member(db_session)
    req = _open_request(db_session, me)
    topic = listed_topic(db_session, "Immunotherapy")

    resp = client.post(f"/admin/topic-requests/{req.id}/add", json={"topic_id": topic.id})

    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    req = db_session.get(models.TopicRequest, req.id)
    assert (req.status, req.topic_id) == ("added", topic.id) and req.resolved_at is not None
    assert topic.id in {s.topic_id for s in db_session.get(models.Subscriber, me.id).subscriptions}
    [(email, workflow_id)] = _emails(fake_temporal_client)
    assert (email.kind, email.to) == ("topic_added", "me@example.com")
    assert '"Immunotherapy"' in email.detail and "subscribed you" in email.detail
    assert "/manage?token=" in email.url and req.id in workflow_id


def test_adding_for_a_reader_who_already_follows_it_does_not_subscribe_twice(client, db_session, fake_temporal_client):
    me = _member(db_session)
    req = _open_request(db_session, me, "reinforcement learning from human feedback")

    resp = client.post(f"/admin/topic-requests/{req.id}/add", json={"topic_id": listed_topic(db_session, "RLHF").id})

    assert resp.status_code == 200
    db_session.expire_all()
    assert len(db_session.get(models.Subscriber, me.id).subscriptions) == 1
    [(email, _)] = _emails(fake_temporal_client)
    assert "already follow" in email.detail


def test_adding_for_a_reader_at_five_topics_lists_it_without_subscribing(client, db_session, fake_temporal_client):
    me = _member(db_session)
    for name in ("b two", "c three", "d four", "e five"):
        signup.add_topic(db_session, me, listed_topic(db_session, name).name, "5", NOW)
    req = _open_request(db_session, me)

    resp = client.post(f"/admin/topic-requests/{req.id}/add", json={"topic_id": listed_topic(db_session, "Immunotherapy").id})

    assert resp.status_code == 200
    db_session.expire_all()
    assert len(db_session.get(models.Subscriber, me.id).subscriptions) == 5
    [(email, _)] = _emails(fake_temporal_client)
    assert "five topics" in email.detail


def test_adding_needs_an_open_request_and_a_listed_topic(client, db_session):
    me = _member(db_session)
    req = _open_request(db_session, me)
    unlisted = models.Topic(name="immunotherapy", query="immunotherapy")
    db_session.add(unlisted)
    db_session.commit()

    assert client.post(f"/admin/topic-requests/{req.id}/add", json={"topic_id": unlisted.id}).status_code == 422
    assert client.post("/admin/topic-requests/not-a-uuid/add", json={"topic_id": unlisted.id}).status_code == 404
    req.status = "declined"
    db_session.commit()
    listed = listed_topic(db_session, "Immunotherapy")
    assert client.post(f"/admin/topic-requests/{req.id}/add", json={"topic_id": listed.id}).status_code == 409


def test_declining_stores_the_reason_and_emails_it_with_a_suggestion(client, db_session, fake_temporal_client):
    me = _member(db_session)
    req = _open_request(db_session, me)
    suggestion = listed_topic(db_session, "Computational biology")

    resp = client.post(f"/admin/topic-requests/{req.id}/decline", json={
        "reason": "arXiv gets under one paper a week on it.", "suggest_topic_id": suggestion.id,
    })

    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    req = db_session.get(models.TopicRequest, req.id)
    assert (req.status, req.reason) == ("declined", "arXiv gets under one paper a week on it.")
    [(email, workflow_id)] = _emails(fake_temporal_client)
    assert email.kind == "topic_declined" and req.id in workflow_id
    assert '"immunotherapy"' in email.detail and "under one paper a week" in email.detail
    assert '"Computational biology"' in email.detail


def test_a_declined_request_leaves_the_readers_open_list(anon_client, client, db_session, fake_temporal_client):
    me = _member(db_session)
    req = _open_request(db_session, me)

    client.post(f"/admin/topic-requests/{req.id}/decline", json={"reason": "Too few papers."})

    db_session.expire_all()
    assert signup.open_requests(db_session, db_session.get(models.Subscriber, me.id)) == []
