"""Admin-only views for running the service. For now: what OpenAI cost this
month, by purpose and by topic - the numbers the topic cap is set from
(docs/public-launch-plan.md §1, "Cost model")."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import catalog, crud, models, schemas
from app.auth import require_admin
from app.config import get_settings
from app.database import get_db
from app.spend_ledger import month_start, spend_state
from app.topic_query import catalog_query, clean_phrases, normalize_query

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

_MONTH = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    match = _MONTH.match(month)
    if not match:
        raise HTTPException(status_code=422, detail="month must be YYYY-MM")
    year, mon = int(match[1]), int(match[2])
    start = datetime(year, mon, 1, tzinfo=timezone.utc)
    end = datetime(year + (mon == 12), mon % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


def _money(value) -> float:
    return round(float(value or 0), 6)


@router.get("/usage", response_model=schemas.UsageReport)
def usage(
    month: str | None = Query(None, description="YYYY-MM (UTC); defaults to the current month"),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    current = month_start(now).strftime("%Y-%m")
    month = month or current
    start, end = _month_bounds(month)
    usage = models.LlmUsage
    in_month = (usage.created_at >= start, usage.created_at < end)

    by_purpose = {
        purpose: schemas.PurposeUsage(
            calls=calls, input_tokens=i, cached_input_tokens=c, output_tokens=o, cost_usd=_money(cost)
        )
        for purpose, calls, i, c, o, cost in db.query(
            usage.purpose,
            func.count(),
            func.sum(usage.input_tokens),
            func.sum(usage.cached_input_tokens),
            func.sum(usage.output_tokens),
            func.sum(usage.cost_usd),
        )
        .filter(*in_month)
        .group_by(usage.purpose)
    }

    total_cost = func.sum(usage.cost_usd)
    by_topic = [
        schemas.TopicUsage(topic_id=topic_id, topic_name=name, calls=calls, cost_usd=_money(cost))
        for topic_id, name, calls, cost in db.query(
            usage.topic_id, models.Topic.name, func.count(), total_cost
        )
        .outerjoin(models.Topic, models.Topic.id == usage.topic_id)
        .filter(*in_month)
        .group_by(usage.topic_id, models.Topic.name)
        .order_by(total_cost.desc(), models.Topic.name)
    ]

    return schemas.UsageReport(
        month=month,
        budget_usd=get_settings().openai_monthly_budget_usd,
        spent_usd=_money(sum(p.cost_usd for p in by_purpose.values())),
        state=spend_state(db, now) if month == current else None,
        by_purpose=by_purpose,
        by_topic=by_topic,
    )


# ---------- waitlist (admitted by hand) ----------
@router.get("/waitlist", response_model=schemas.WaitlistReport)
def waitlist(db: Session = Depends(get_db)):
    """Waitlisted subscribers, and waitlisted subscriptions of subscribers
    who aren't themselves waitlisted, oldest first."""
    subscribers = (
        db.query(models.Subscriber)
        .filter(models.Subscriber.waitlisted_at.is_not(None))
        .order_by(models.Subscriber.waitlisted_at)
        .all()
    )
    subscriptions = (
        db.query(models.Subscription)
        .join(models.Subscription.subscriber)
        .filter(models.Subscription.waitlisted_at.is_not(None), models.Subscriber.waitlisted_at.is_(None))
        .order_by(models.Subscription.waitlisted_at)
        .all()
    )
    return schemas.WaitlistReport(
        subscribers=[
            schemas.WaitlistedSubscriber(id=s.id, email=s.email, waitlisted_at=s.waitlisted_at)
            for s in subscribers
        ],
        subscriptions=[
            schemas.WaitlistedSubscription(
                id=s.id, subscriber_email=s.subscriber.email, topic=s.topic.name, waitlisted_at=s.waitlisted_at
            )
            for s in subscriptions
        ],
    )


def _admit(db: Session, model, row_id: str) -> Response:
    row = db.get(model, row_id) if crud._is_valid_uuid(row_id) else None
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    row.waitlisted_at = None
    db.commit()
    return Response(status_code=204)


@router.post("/subscribers/{subscriber_id}/admit", status_code=204)
def admit_subscriber(subscriber_id: str, db: Session = Depends(get_db)):
    """Let a waitlisted person in. The caps aren't re-checked: the owner's call."""
    return _admit(db, models.Subscriber, subscriber_id)


@router.post("/subscriptions/{subscription_id}/admit", status_code=204)
def admit_subscription(subscription_id: str, db: Session = Depends(get_db)):
    return _admit(db, models.Subscription, subscription_id)


# ---------- the topic catalog (docs/public-launch-plan.md, section 4) ----------
def _catalog_topic(db: Session, topic_id: str) -> models.Topic:
    topic = db.get(models.Topic, topic_id) if crud._is_valid_uuid(topic_id) else None
    if topic is None or topic.phrases is None:
        raise HTTPException(status_code=404, detail="Not a catalog topic")
    return topic


def _phrases_or_422(phrases: list[str]) -> list[str]:
    try:
        return clean_phrases(phrases)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


def _measure_or_refuse(query: str, force: bool) -> tuple[float, datetime]:
    per_week, checked_at = catalog.measure(query)
    minimum = get_settings().catalog_min_per_week
    if per_week < minimum and not force:
        raise HTTPException(
            status_code=422,
            detail=f"Only {per_week:.1f} papers/week match (the bar is {minimum:g}); "
            "pass force=true to add it anyway.",
        )
    return per_week, checked_at


def _name_taken(db: Session, name: str, other_than: str | None = None) -> bool:
    q = db.query(models.Topic).filter(models.Topic.listed, func.lower(models.Topic.name) == name.lower())
    if other_than:
        q = q.filter(models.Topic.id != other_than)
    return db.query(q.exists()).scalar()


def _commit_or_409(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A listed topic with that name, or a topic with that query, exists")


@router.get("/catalog", response_model=list[schemas.CatalogTopicOut])
def list_catalog(db: Session = Depends(get_db)):
    """Every catalog topic, listed or not, by area then name."""
    return (
        db.query(models.Topic)
        .filter(models.Topic.phrases.is_not(None))
        .order_by(models.Topic.area, models.Topic.name)
        .all()
    )


@router.post("/catalog", response_model=schemas.CatalogTopicOut, status_code=201)
def add_catalog_topic(body: schemas.CatalogTopicIn, force: bool = False, db: Session = Depends(get_db)):
    """Add a listed topic: its phrases OR'd into one query, measured on
    arXiv (one request) and refused under the bar unless `force`."""
    phrases = _phrases_or_422(body.phrases)
    if _name_taken(db, body.name):
        raise HTTPException(status_code=409, detail="A listed topic already has that name")
    query = catalog_query(phrases)
    per_week, checked_at = _measure_or_refuse(query, force)
    topic = models.Topic(
        name=body.name, query=query, normalized_query=normalize_query(query), description=body.description,
        listed=True, phrases=phrases, area=body.area, per_week=per_week, per_week_checked_at=checked_at,
    )
    db.add(topic)
    _commit_or_409(db)
    db.refresh(topic)
    return topic


@router.patch("/catalog/{topic_id}", response_model=schemas.CatalogTopicOut)
def update_catalog_topic(
    topic_id: str, body: schemas.CatalogTopicUpdate, force: bool = False, db: Session = Depends(get_db)
):
    """Rename, regroup, describe, list or unlist a catalog topic, or change
    its phrases. New phrases are measured like a new topic; the papers and
    watermark it already has stay."""
    topic = _catalog_topic(db, topic_id)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k == "description"}
    if "phrases" in changes:
        phrases = _phrases_or_422(changes.pop("phrases"))
        query = catalog_query(phrases)
        if query != topic.query:
            topic.per_week, topic.per_week_checked_at = _measure_or_refuse(query, force)
            topic.query, topic.normalized_query = query, normalize_query(query)
        topic.phrases = phrases
    if "name" in changes and _name_taken(db, changes["name"], other_than=topic.id):
        raise HTTPException(status_code=409, detail="A listed topic already has that name")
    for field, value in changes.items():
        setattr(topic, field, value)
    _commit_or_409(db)
    db.refresh(topic)
    return topic
