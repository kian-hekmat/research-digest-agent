"""Topic query normalization, and building a catalog topic's query from
its phrases.

Normalizing makes "RLHF", " rlhf " and '"RLHF"' one topic, so the same
query typed differently shares one arXiv fetch.
"""
import re

from app.services.arxiv import FIELD_PREFIX

_QUOTES = str.maketrans("", "", '"“”')
# Inside a catalog phrase these would turn it into query syntax.
_QUERY_SYNTAX = re.compile(r"[():]|\b(?:AND|OR|ANDNOT)\b")


def normalize_query(query: str) -> str:
    """Canonical form of a topic query.

    Field-prefixed queries (admin-only power syntax like ``cat:cs.LG``) are
    only stripped: lowercasing or dropping quotes could change their meaning.
    Phrases lose double quotes (arxiv.py re-quotes them), collapse whitespace
    and are lowercased. Apostrophes stay ("Bayes' rule").
    """
    stripped = query.strip()
    if FIELD_PREFIX.match(stripped):
        return stripped
    phrase = " ".join(stripped.translate(_QUOTES).split()).lower()
    if not phrase:
        raise ValueError("empty query")
    return phrase


def clean_phrases(phrases: list[str]) -> list[str]:
    """A catalog topic's phrases without quotes, extra whitespace or repeats
    (ignoring case). A phrase holding query syntax (a field prefix,
    parentheses or AND/OR) raises ValueError, as does an empty list."""
    cleaned: list[str] = []
    for raw in phrases:
        phrase = " ".join(raw.translate(_QUOTES).split())
        if not phrase or phrase.lower() in (c.lower() for c in cleaned):
            continue
        if _QUERY_SYNTAX.search(phrase):
            raise ValueError(f"Phrase {phrase!r} contains query syntax.")
        cleaned.append(phrase)
    if not cleaned:
        raise ValueError("A catalog topic needs at least one phrase.")
    return cleaned


def catalog_query(phrases: list[str]) -> str:
    """A catalog topic's arXiv query: each cleaned phrase as an exact match,
    OR'd. It starts with a field prefix, so arxiv.py sends it as written."""
    return " OR ".join(f'all:"{p}"' for p in clean_phrases(phrases))
