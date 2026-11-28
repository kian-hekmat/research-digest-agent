"""Public signup and self-service state changes. The routes in
app.routers.public parse forms and render; everything that touches the
database for a subscriber lives here."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import catalog, models
from app.config import get_settings
from app.models import gen_uuid

MAX_TOPIC_ROWS = 5
_TYPOGRAPHIC_APOSTROPHES = str.maketrans({"’": "'", "‘": "'"})
NOT_IN_CATALOG = "Pick a topic from the list."


@dataclass
class SignupTopic:
    topic_id: str  # a listed (catalog) topic
    max_papers: int


def parse_email(raw: str | None) -> str | None:
    """The address, normalized by email-validator; None if it isn't one, or
    if it carries a line break (header injection)."""
    if not raw or "\r" in raw or "\n" in raw:
        return None
    try:
        return validate_email(raw.strip(), check_deliverability=False).normalized
    except EmailNotValidError:
        return None


def parse_topic(db: Session, raw: str) -> models.Topic:
    """The listed topic a reader named, or ValueError with a message for people."""
    topic = catalog.find_listed(db, raw.translate(_TYPOGRAPHIC_APOSTROPHES))
    if topic is None:
        raise ValueError(NOT_IN_CATALOG)
    return topic


def parse_papers(raw: str | None) -> tuple[int | None, str | None]:
    s = get_settings()
    if not (raw or "").strip():
        return s.public_papers_per_topic_default, None
    try:
        n = int(raw)
    except ValueError:
        n = None
    if n is None or not s.public_papers_per_topic_min <= n <= s.public_papers_per_topic_max:
        return None, (
            f"Choose between {s.public_papers_per_topic_min} and "
            f"{s.public_papers_per_topic_max} papers."
        )
    return n, None


def parse_signup(
    db: Session, form: Mapping[str, str]
) -> tuple[str | None, list[SignupTopic], dict[str, str]]:
    """(normalized email, topics, field errors) from the signup form: fields
    `email`, `us_resident`, and `topic_i` (a catalog topic's name) /
    `papers_i` for i in 0..4."""
    errors: dict[str, str] = {}
    email = parse_email(form.get("email"))
    if email is None:
        errors["email"] = "Enter a valid email address."
    topics: list[SignupTopic] = []
    seen: set[str] = set()
    for i in range(MAX_TOPIC_ROWS):
        raw = (form.get(f"topic_{i}") or "").strip()
        if not raw:
            continue
        try:
            topic = parse_topic(db, raw)
        except ValueError as exc:
            errors[f"topic_{i}"] = str(exc)
            continue
        if topic.id in seen:
            errors[f"topic_{i}"] = "You already listed this topic."
            continue
        seen.add(topic.id)
        papers, papers_error = parse_papers(form.get(f"papers_{i}"))
        if papers_error:
            errors[f"papers_{i}"] = papers_error
        else:
            topics.append(SignupTopic(topic.id, papers))
    if not topics and not any(k.startswith("topic_") for k in errors):
        errors["topics"] = "Add at least one topic."
    if form.get("us_resident") not in ("on", "yes", "true", "1"):
        errors["us_resident"] = "This service is for US residents only; please confirm you are one."
    return email, topics, errors


def find_subscriber(db: Session, email: str) -> models.Subscriber | None:
    return (
        db.query(models.Subscriber)
        .filter(func.lower(models.Subscriber.email) == email.lower())
        .one_or_none()
    )


def _upsert_subscriber(db: Session, email: str) -> models.Subscriber:
    # Safe under concurrent signups for one address: the unique index on
    # lower(email) turns the loser's insert into a no-op.
    db.execute(insert(models.Subscriber).values(id=gen_uuid(), email=email).on_conflict_do_nothing())
    return find_subscriber(db, email)


def is_active(sub: models.Subscriber) -> bool:
    return sub.confirmed_at is not None and sub.unsubscribed_at is None


def record_signup(
    db: Session, email: str, topics: list[SignupTopic], now: datetime
) -> tuple[str | None, models.Subscriber | None]:
    """Apply a valid signup. A confirmed, subscribed address is left as is and
    gets a manage link ("manage"); a new, pending or unsubscribed one gets the
    submitted topics in place of any it had, and a confirmation ("confirm").
    Commits."""
    sub = _upsert_subscriber(db, email)
    if is_active(sub):
        db.commit()
        return "manage", sub
    for old in list(sub.subscriptions):
        db.delete(old)
    db.flush()
    for t in topics:
        db.add(models.Subscription(
            topic_id=t.topic_id, subscriber_id=sub.id,
            max_papers=t.max_papers, active=True,
        ))
    sub.us_resident_attested_at = now
    db.commit()
    db.refresh(sub)
    return "confirm", sub


def confirm_subscriber(
    db: Session, sub: models.Subscriber, signed_at: datetime, now: datetime
) -> list[str] | None:
    """Confirm from a link signed at `signed_at`. None: the link predates the
    person's latest unsubscribe (treat as expired). []: already active, so
    nothing changes - a repeat can't push back their next digest. Otherwise
    activate, start every subscription's window now, apply the caps, and
    return the waitlist reasons. Commits."""
    from app.waitlist import apply_waitlist

    if sub.unsubscribed_at is not None and signed_at < sub.unsubscribed_at:
        return None
    if is_active(sub):
        return []
    sub.confirmed_at = now
    sub.unsubscribed_at = None
    for s in sub.subscriptions:
        s.last_sent_at = now
    reasons = apply_waitlist(db, sub, list(sub.subscriptions), now)
    db.commit()
    return reasons


# ---------- self-service (manage page, unsubscribe, re-subscribe) ----------
def subscription_for(sub: models.Subscriber, topic_id: str | None) -> models.Subscription | None:
    return next((s for s in sub.subscriptions if s.topic_id == topic_id), None)


def add_topic(
    db: Session, sub: models.Subscriber, raw_topic: str, raw_papers: str | None, now: datetime
) -> tuple[list[str], str | None]:
    """(waitlist reasons, error) for adding one topic from the manage page.
    Same rules as signup, at most five topics, then the cap check. Commits."""
    from app.waitlist import apply_waitlist

    if len(sub.subscriptions) >= MAX_TOPIC_ROWS:
        return [], f"You can follow at most {MAX_TOPIC_ROWS} topics; remove one first."
    try:
        topic = parse_topic(db, raw_topic or "")
    except ValueError as exc:
        return [], str(exc)
    papers, papers_error = parse_papers(raw_papers)
    if papers_error:
        return [], papers_error
    if subscription_for(sub, topic.id) is not None:
        return [], "You already follow this topic."
    new = models.Subscription(
        topic_id=topic.id, subscriber_id=sub.id, max_papers=papers, active=True, last_sent_at=now
    )
    db.add(new)
    db.flush()
    reasons = apply_waitlist(db, sub, [new], now)
    db.commit()
    return reasons, None


def update_topic(db: Session, sub: models.Subscriber, topic_id: str, raw_papers: str | None) -> str | None:
    """Edit one topic's papers per email; an error message or None. Commits."""
    s = subscription_for(sub, topic_id)
    if s is None:
        return "That topic isn't in your list."
    papers, papers_error = parse_papers(raw_papers)
    if papers_error:
        return papers_error
    s.max_papers = papers
    db.commit()
    return None


def set_paused(db: Session, sub: models.Subscriber, paused: bool, now: datetime) -> list[str]:
    """Pause or resume every topic (Subscription.active only). Resuming goes
    through the cap check. Commits."""
    from app.waitlist import apply_waitlist

    for s in sub.subscriptions:
        s.active = not paused
    reasons = [] if paused else apply_waitlist(db, sub, list(sub.subscriptions), now)
    db.commit()
    return reasons


def unsubscribe(db: Session, payload: dict, now: datetime) -> None:
    """One-click unsubscribe: a topic link deletes that subscription, an
    "all" link sets unsubscribed_at. A link whose target is gone is a no-op.
    Commits."""
    sub = db.get(models.Subscriber, payload.get("s")) if isinstance(payload.get("s"), str) else None
    if sub is None:
        return
    if payload.get("t"):
        s = subscription_for(sub, payload["t"])
        if s is not None:
            db.delete(s)
    elif sub.unsubscribed_at is None:
        sub.unsubscribed_at = now
    db.commit()


def resubscribe(db: Session, sub: models.Subscriber, topic_id: str | None, now: datetime) -> tuple[list[str], str | None]:
    """Undo an unsubscribe link: recreate the topic's subscription with the
    defaults, or clear unsubscribed_at; then the cap check. Commits."""
    from app.waitlist import apply_waitlist

    if topic_id:
        if subscription_for(sub, topic_id) is None:
            if db.get(models.Topic, topic_id) is None:
                return [], "That topic no longer exists."
            if len(sub.subscriptions) >= MAX_TOPIC_ROWS:
                return [], f"You can follow at most {MAX_TOPIC_ROWS} topics; remove one first."
            db.add(models.Subscription(
                topic_id=topic_id, subscriber_id=sub.id,
                max_papers=get_settings().public_papers_per_topic_default, active=True, last_sent_at=now,
            ))
            db.flush()
            db.refresh(sub)
    else:
        sub.unsubscribed_at = None
    reasons = apply_waitlist(db, sub, list(sub.subscriptions), now)
    db.commit()
    return reasons, None


def open_requests(db: Session, sub: models.Subscriber) -> list[models.TopicRequest]:
    return (
        db.query(models.TopicRequest)
        .filter(models.TopicRequest.subscriber_id == sub.id, models.TopicRequest.status == "open")
        .order_by(models.TopicRequest.created_at)
        .all()
    )


def request_topic(
    db: Session, sub: models.Subscriber, raw: str, now: datetime
) -> tuple[models.TopicRequest | None, str | None]:
    """(the stored request, error) for a reader asking for a topic that isn't
    in the catalog. Confirmed readers only; commits."""
    if not is_active(sub):
        return None, "Confirm your subscription before requesting a topic."
    text = " ".join((raw or "").split())
    if len(text) < 2:
        return None, "Enter the topic you'd like us to add."
    if len(text) > 200:
        return None, "Topic requests can be at most 200 characters."
    if catalog.find_listed(db, text) is not None:
        return None, "That topic is already in the list; add it above."
    pending = open_requests(db, sub)
    if any(r.text.lower() == text.lower() for r in pending):
        return None, "You already asked for this topic."
    limit = get_settings().topic_requests_open_max
    if len(pending) >= limit:
        return None, f"You can have at most {limit} open requests; we'll email you about each one."
    req = models.TopicRequest(subscriber_id=sub.id, text=text, created_at=now)
    db.add(req)
    db.commit()
    return req, None
