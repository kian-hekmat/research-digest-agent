"""Signup and the manage page pick topics from the catalog, and /catalog
lists it (docs/public-launch-plan.md, section 4)."""
import re
from datetime import datetime, timezone

from app import catalog, models, signup, tokens
from tests.conftest import catalog_topic
from tests.test_public_signup import _subscriber, form, sent, turnstile  # noqa: F401 (fixtures)

NOW = datetime.now(timezone.utc)


def _unlisted(db, query):
    """A topic from before the catalog: a free-text phrase."""
    topic = models.Topic(name=query, query=query)
    db.add(topic)
    db.commit()
    return topic


def _member(db, *topics):
    _, sub = signup.record_signup(db, "me@example.com", [signup.SignupTopic(t.id, 5) for t in topics], NOW)
    signup.confirm_subscriber(db, sub, NOW, NOW)
    db.refresh(sub)
    return sub


def _manage_post(c, sub, path, **data):
    csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/signup").text).group(1)
    return c.post(path, data={"token": tokens.manage_token(sub), "csrf": csrf, **data})


# ---------- how a topic is described ----------
def test_a_topic_is_described_by_weekly_count_and_phrases(db_session):
    topic = catalog_topic(db_session, "RLHF", ["RLHF", "DPO"], per_week=14.4)
    assert catalog.describe(topic) == "~14 papers/week · RLHF, DPO"


def test_quiet_topics_say_under_one_or_one_paper(db_session):
    assert catalog.describe(catalog_topic(db_session, "A", per_week=0.2)) == "under 1 paper/week · A"
    assert catalog.describe(catalog_topic(db_session, "B", per_week=1.2)) == "~1 paper/week · B"


# ---------- signup ----------
def test_signup_offers_every_listed_topic_with_count_and_phrases(anon_client, db_session):
    catalog_topic(db_session, "RLHF & preference tuning", ["RLHF", "direct preference optimization"], per_week=14.2)
    catalog_topic(db_session, "Hidden", per_week=20, listed=False)
    _unlisted(db_session, "immunotherapy")

    page = anon_client.get("/signup").text

    assert '<datalist id="catalog-topics">' in page
    assert (
        '<option value="RLHF &amp; preference tuning" '
        'label="~14 papers/week · RLHF, direct preference optimization">'
    ) in page
    assert "immunotherapy" not in page and "Hidden" not in page
    assert page.count('list="catalog-topics"') == 5
    assert 'href="/catalog"' in page


def test_signup_subscribes_to_the_catalog_topic_by_name_ignoring_case(anon_client, db_session, turnstile, sent):
    pinns = catalog_topic(db_session, "PINNs", ["physics-informed neural networks"])

    resp = anon_client.post("/signup", data=form(anon_client, topic_0=" pinns "))

    assert resp.status_code == 200, resp.text
    sub = _subscriber(db_session, "new@example.com")
    assert [s.topic_id for s in sub.subscriptions] == [pinns.id]
    assert db_session.query(models.Topic).count() == 1


def test_signup_refuses_a_topic_not_in_the_catalog(anon_client, db_session, turnstile, sent):
    catalog_topic(db_session, "PINNs", ["physics-informed neural networks"])
    _unlisted(db_session, "immunotherapy")

    for raw in ("immunotherapy", "absolute nonsense"):
        resp = anon_client.post("/signup", data=form(anon_client, topic_0=raw))
        assert resp.status_code == 422
        assert "Pick a topic from the list" in resp.text

    assert _subscriber(db_session, "new@example.com") is None
    assert db_session.query(models.Topic).count() == 2


def test_signup_refuses_the_same_catalog_topic_twice(anon_client, db_session, turnstile, sent):
    catalog_topic(db_session, "PINNs")

    resp = anon_client.post("/signup", data=form(anon_client, topic_0="PINNs", topic_1="pinns", papers_1="5"))

    assert resp.status_code == 422 and "already listed" in resp.text


# ---------- manage ----------
def test_manage_add_picks_from_the_catalog(anon_client, db_session):
    rlhf, pinns = catalog_topic(db_session, "RLHF"), catalog_topic(db_session, "PINNs")
    me = _member(db_session, rlhf)

    ok = _manage_post(anon_client, me, "/manage/add", topic="pinns", papers="5")
    bad = _manage_post(anon_client, me, "/manage/add", topic="absolute nonsense", papers="5")

    assert ok.status_code == 200
    db_session.refresh(me)
    assert {s.topic_id for s in me.subscriptions} == {rlhf.id, pinns.id}
    assert bad.status_code == 422 and "Pick a topic from the list" in bad.text


def test_manage_shows_each_followed_topics_count_and_phrases(anon_client, db_session):
    me = _member(db_session, catalog_topic(db_session, "RLHF", ["RLHF", "DPO"], per_week=14))

    page = anon_client.get("/manage?token=" + tokens.manage_token(me)).text

    assert "~14 papers/week · RLHF, DPO" in page
    assert re.search(r'<input[^>]*id="new-topic"[^>]*list="catalog-topics"', page)
    assert '<datalist id="catalog-topics">' in page


# ---------- /catalog ----------
def test_catalog_page_lists_listed_topics_by_area_without_a_token(anon_client, db_session):
    catalog_topic(db_session, "RLHF", ["RLHF", "DPO"], area="Machine learning")
    catalog_topic(db_session, "Graph neural networks", area="Machine learning", per_week=60)
    catalog_topic(db_session, "Numerical analysis", area="Mathematics", per_week=131)
    catalog_topic(db_session, "Hidden", area="Mathematics", listed=False)
    _unlisted(db_session, "immunotherapy")

    resp = anon_client.get("/catalog")

    assert resp.status_code == 200
    text = resp.text
    order = ["Machine learning", "Graph neural networks", "RLHF", "Mathematics", "Numerical analysis"]
    assert [text.index(s) for s in order] == sorted(text.index(s) for s in order)
    assert "~14 papers/week · RLHF, DPO" in text and "~131 papers/week" in text
    assert "immunotherapy" not in text and "Hidden" not in text
