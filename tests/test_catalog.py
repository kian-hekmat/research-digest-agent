"""The topic catalog (docs/public-launch-plan.md, section 4): catalog topics
are ordinary topic rows marked `listed`, each a display name plus phrases
OR'd into one arXiv query."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app import catalog, models
from app.services.arxiv import _build_search_query
from app.topic_query import catalog_query
from tests.conftest import make_result


# ---------- catalog_query ----------
def test_catalog_query_ors_each_phrase_as_an_exact_match():
    assert catalog_query(["RLHF", "direct preference optimization"]) == (
        'all:"RLHF" OR all:"direct preference optimization"'
    )


def test_catalog_query_strips_quotes_and_whitespace_and_drops_repeats():
    assert catalog_query(['  "RLHF" ', "reward   model", "rlhf"]) == 'all:"RLHF" OR all:"reward model"'


@pytest.mark.parametrize("phrases", [[], ["  "], ['""']])
def test_catalog_query_needs_a_phrase(phrases):
    with pytest.raises(ValueError):
        catalog_query(phrases)


@pytest.mark.parametrize("phrase", ["cat:cs.LG", "a OR b", "x) OR all:(y"])
def test_catalog_query_rejects_phrases_that_would_change_the_query(phrase):
    with pytest.raises(ValueError):
        catalog_query([phrase])


def test_catalog_query_is_sent_to_arxiv_as_written():
    query = catalog_query(["RLHF", "reward model"])
    assert _build_search_query(query) == query


# ---------- topic columns ----------
def _listed(db, name, phrases=("x",)):
    topic = models.Topic(
        name=name, query=catalog_query(list(phrases)), listed=True, phrases=list(phrases), area="ML"
    )
    db.add(topic)
    db.commit()
    return topic


def test_topics_are_unlisted_by_default(db_session):
    topic = models.Topic(name="rlhf", query="rlhf")
    db_session.add(topic)
    db_session.commit()

    assert topic.listed is False
    assert topic.phrases is None and topic.per_week is None


def test_listed_topic_names_are_unique_ignoring_case(db_session):
    _listed(db_session, "RLHF & preference tuning", ["RLHF"])

    with pytest.raises(IntegrityError):
        _listed(db_session, "rlhf & Preference Tuning", ["DPO"])


def test_an_unlisted_topic_may_share_a_listed_topics_name(db_session):
    _listed(db_session, "RLHF", ["RLHF", "DPO"])
    db_session.add(models.Topic(name="RLHF", query="rlhf"))
    db_session.commit()


def test_a_catalog_query_longer_than_200_characters_fits(db_session):
    phrases = [f"a fairly long phrase number {i}" for i in range(8)]

    topic = _listed(db_session, "Long", phrases)

    assert len(topic.normalized_query) > 200
    assert topic.phrases == phrases


# ---------- weekly volume (from the newest matches, as ingest fetches them) ----------
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def _results(ages_in_days):
    return [make_result(f"p{i}", f"P{i}", published_at=NOW - timedelta(days=a)) for i, a in enumerate(ages_in_days)]


def test_a_full_batch_inside_30_days_is_rated_by_how_far_back_it_reaches():
    # 100 papers over the last 10 days: the busy topic's real rate, not a
    # "30-day" count capped at 100.
    batch = _results([i / 10 for i in range(100)])
    assert catalog.weekly_volume(batch, NOW, max_results=100) == pytest.approx(100 / 9.9 * 7)


def test_a_batch_reaching_past_30_days_counts_the_last_30():
    batch = _results([1] * 20 + [40] * 80)
    assert catalog.weekly_volume(batch, NOW, max_results=100) == pytest.approx(20 / 30 * 7)


def test_a_short_batch_counts_the_last_30_days():
    batch = _results([2, 5, 29, 31, 400])
    assert catalog.weekly_volume(batch, NOW, max_results=100) == pytest.approx(3 / 30 * 7)


def test_no_matches_is_zero():
    assert catalog.weekly_volume([], NOW, max_results=100) == 0


# ---------- /admin/catalog ----------
def _fake_arxiv(monkeypatch, per_query):
    """search_arxiv stand-in: `per_query` maps a query to ages in days."""
    calls = []

    def search(query, max_results=None, since=None):
        calls.append(query)
        return _results(per_query[query])

    monkeypatch.setattr(catalog, "search_arxiv", search)
    monkeypatch.setattr(catalog, "_now", lambda: NOW)
    return calls


RLHF_QUERY = 'all:"RLHF" OR all:"direct preference optimization"'
BUSY = [i / 10 for i in range(100)]  # ~70 papers/week
RARE = [3, 50, 90]  # ~0.2 papers/week


def test_adding_a_topic_measures_it_and_lists_it(client, db_session, monkeypatch):
    calls = _fake_arxiv(monkeypatch, {RLHF_QUERY: BUSY})

    resp = client.post("/admin/catalog", json={
        "name": "RLHF & preference tuning", "area": "Machine learning",
        "phrases": ["RLHF", "direct preference optimization"],
    })

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["query"] == RLHF_QUERY and body["listed"] is True
    assert body["per_week"] == pytest.approx(100 / 9.9 * 7)
    assert calls == [RLHF_QUERY]
    topic = db_session.get(models.Topic, body["id"])
    assert topic.listed and topic.phrases == ["RLHF", "direct preference optimization"]
    assert topic.per_week_checked_at == NOW


def test_a_topic_under_5_a_week_is_refused(client, db_session, monkeypatch):
    _fake_arxiv(monkeypatch, {'all:"immunotherapy"': RARE})

    resp = client.post("/admin/catalog", json={"name": "Immunotherapy", "area": "Bio", "phrases": ["immunotherapy"]})

    assert resp.status_code == 422
    assert "0.2 papers/week" in resp.json()["detail"] and "force=true" in resp.json()["detail"]
    assert db_session.query(models.Topic).count() == 0


def test_force_adds_a_topic_under_the_bar(client, monkeypatch):
    _fake_arxiv(monkeypatch, {'all:"immunotherapy"': RARE})

    resp = client.post(
        "/admin/catalog?force=true", json={"name": "Immunotherapy", "area": "Bio", "phrases": ["immunotherapy"]}
    )

    assert resp.status_code == 201
    assert resp.json()["per_week"] == pytest.approx(1 / 30 * 7)


def test_a_listed_name_can_only_be_used_once(client, monkeypatch):
    _fake_arxiv(monkeypatch, {RLHF_QUERY: BUSY, 'all:"DPO"': BUSY})
    client.post("/admin/catalog", json={"name": "RLHF", "area": "ML", "phrases": ["RLHF", "direct preference optimization"]})

    resp = client.post("/admin/catalog", json={"name": "rlhf", "area": "ML", "phrases": ["DPO"]})

    assert resp.status_code == 409


def test_a_phrase_with_query_syntax_is_refused_before_any_arxiv_call(client, monkeypatch):
    calls = _fake_arxiv(monkeypatch, {})

    resp = client.post("/admin/catalog", json={"name": "X", "area": "ML", "phrases": ["cat:cs.LG"]})

    assert resp.status_code == 422 and calls == []


def test_the_catalog_lists_catalog_topics_by_area_then_name(client, db_session, monkeypatch):
    _fake_arxiv(monkeypatch, {'all:"b"': BUSY, 'all:"a"': BUSY, 'all:"g"': BUSY})
    for name, area in [("Beta", "Physics"), ("Alpha", "Physics"), ("Gamma", "Machine learning")]:
        client.post("/admin/catalog", json={"name": name, "area": area, "phrases": [name[0].lower()]})
    db_session.add(models.Topic(name="old free-text topic", query="rlhf"))
    db_session.commit()

    resp = client.get("/admin/catalog")

    assert [t["name"] for t in resp.json()] == ["Gamma", "Alpha", "Beta"]


def test_changing_phrases_rebuilds_the_query_and_remeasures(client, db_session, monkeypatch):
    calls = _fake_arxiv(monkeypatch, {'all:"RLHF"': BUSY, RLHF_QUERY: BUSY[:50]})
    topic_id = client.post("/admin/catalog", json={"name": "RLHF", "area": "ML", "phrases": ["RLHF"]}).json()["id"]

    resp = client.patch(f"/admin/catalog/{topic_id}", json={"phrases": ["RLHF", "direct preference optimization"]})

    assert resp.status_code == 200, resp.text
    assert resp.json()["query"] == RLHF_QUERY
    assert calls == ['all:"RLHF"', RLHF_QUERY]


def test_unlisting_needs_no_arxiv_call(client, db_session, monkeypatch):
    calls = _fake_arxiv(monkeypatch, {'all:"RLHF"': BUSY})
    topic_id = client.post("/admin/catalog", json={"name": "RLHF", "area": "ML", "phrases": ["RLHF"]}).json()["id"]

    resp = client.patch(f"/admin/catalog/{topic_id}", json={"listed": False, "area": "Machine learning"})

    assert resp.status_code == 200
    assert resp.json()["listed"] is False and resp.json()["area"] == "Machine learning"
    assert calls == ['all:"RLHF"']


def test_patching_a_non_catalog_topic_is_404(client, db_session):
    topic = models.Topic(name="rlhf", query="rlhf")
    db_session.add(topic)
    db_session.commit()

    assert client.patch(f"/admin/catalog/{topic.id}", json={"listed": True}).status_code == 404
