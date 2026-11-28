"""The topic catalog (docs/public-launch-plan.md, section 4): catalog topics
are ordinary topic rows marked `listed`, each a display name plus phrases
OR'd into one arXiv query."""
import pytest
from sqlalchemy.exc import IntegrityError

from app import models
from app.services.arxiv import _build_search_query
from app.topic_query import catalog_query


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
