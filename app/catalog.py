"""The topic catalog (docs/public-launch-plan.md, section 4): how busy a
catalog topic is on arXiv.

Volume comes from the topic's newest matches, the same request ingest makes,
not from a date-range count query: those timed out on 2026-11-28.
"""
from datetime import datetime, timezone

from app.config import get_settings
from app.services.arxiv import ArxivResult, search_arxiv

_WINDOW_DAYS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


def weekly_volume(results: list[ArxivResult], now: datetime, *, max_results: int) -> float:
    """Papers per week among `results` (newest first, at most `max_results`).

    A full batch that doesn't reach back `_WINDOW_DAYS` is cut off by the
    result cap, so its rate is how many it holds over how far back it
    reaches. Otherwise it's the last `_WINDOW_DAYS` days' count, per week.
    Undated results are ignored."""
    dates = [r.published_at for r in results if r.published_at is not None]
    if not dates:
        return 0.0
    reach_days = (now - min(dates)).total_seconds() / 86400
    if len(results) >= max_results and reach_days <= _WINDOW_DAYS:
        # At least a day: a firehose topic can fill a batch within hours.
        return len(dates) / max(reach_days, 1.0) * 7
    recent = sum(1 for d in dates if (now - d).total_seconds() <= _WINDOW_DAYS * 86400)
    return recent / _WINDOW_DAYS * 7


def measure(query: str) -> tuple[float, datetime]:
    """(papers per week, when measured) for an arXiv query: one request."""
    now = _now()
    results = search_arxiv(query)
    return weekly_volume(results, now, max_results=get_settings().arxiv_max_results), now
