"""`python -m app.load_catalog`: loads scripts/catalog_seed.json through
POST /admin/catalog, skipping topics already there."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from app import catalog, load_catalog, models
from app.topic_query import catalog_query
from tests.conftest import make_result

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
SEED = Path(__file__).resolve().parent.parent / "scripts" / "catalog_seed.json"
BUSY = [i / 10 for i in range(100)]
RARE = [3, 50, 90]


def _fake_arxiv(monkeypatch, ages_by_query):
    def search(query, max_results=None, since=None):
        ages = ages_by_query.get(query, BUSY)
        return [make_result(f"p{i}", f"P{i}", published_at=NOW - timedelta(days=a)) for i, a in enumerate(ages)]

    monkeypatch.setattr(catalog, "search_arxiv", search)
    monkeypatch.setattr(catalog, "_now", lambda: NOW)


SAMPLE = [
    {"area": "Machine learning & AI", "name": "RLHF", "phrases": ["RLHF"]},
    {"area": "Physics", "name": "Dark matter", "phrases": ["dark matter"]},
]


def test_the_repos_seed_file_is_valid():
    seed = json.loads(SEED.read_text())
    assert len(seed) >= 60
    for topic in seed:
        assert set(topic) == {"area", "name", "phrases"}
        catalog_query(topic["phrases"])
    assert len({t["name"].lower() for t in seed}) == len(seed)


def test_loads_every_topic_then_skips_them_on_a_second_run(client, db_session, monkeypatch):
    _fake_arxiv(monkeypatch, {})

    first = load_catalog.load(client, SAMPLE, pause=0)
    second = load_catalog.load(client, SAMPLE, pause=0)

    assert [name for name, _ in first["added"]] == ["RLHF", "Dark matter"]
    assert second["added"] == [] and second["skipped"] == ["RLHF", "Dark matter"]
    db_session.expire_all()
    assert db_session.query(models.Topic).filter(models.Topic.listed).count() == 2


def test_a_topic_under_the_bar_is_reported_and_the_rest_still_load(client, db_session, monkeypatch):
    _fake_arxiv(monkeypatch, {'all:"RLHF"': RARE})

    report = load_catalog.load(client, SAMPLE, pause=0)

    [(name, detail)] = report["refused"]
    assert name == "RLHF" and "papers/week" in detail
    assert [name for name, _ in report["added"]] == ["Dark matter"]


class _FlakyClient:
    """Answers GET /admin/catalog with [] and every POST with `codes` in turn."""

    def __init__(self, codes):
        self.codes, self.posts = list(codes), 0

    def get(self, path):
        return httpx.Response(200, json=[], request=httpx.Request("GET", path))

    def post(self, path, json):
        self.posts += 1
        code = self.codes.pop(0)
        body = {"per_week": 9.0} if code == 201 else {"detail": "boom"}
        return httpx.Response(code, json=body, request=httpx.Request("POST", path))


def test_a_server_error_is_retried():
    client = _FlakyClient([502, 201])

    report = load_catalog.load(client, SAMPLE[:1], pause=0)

    assert report["added"] == [("RLHF", 9.0)] and client.posts == 2


def test_a_topic_that_keeps_failing_is_reported_failed():
    client = _FlakyClient([502, 502, 502])

    report = load_catalog.load(client, SAMPLE[:1], pause=0)

    assert report["failed"] == [("RLHF", "HTTP 502")] and client.posts == 3
