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

from app import account_emails, catalog, crud, models, schemas, signup, tokens
from app.auth import require_admin
from app.config import get_settings
from app.database import get_db
from app.temporal.client import get_temporal_client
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


# ---------- topic requests (docs/public-launch-plan.md, section 4) ----------
def _request_out(r: models.TopicRequest) -> schemas.TopicRequestOut:
    return schemas.TopicRequestOut(
        id=r.id, subscriber_email=r.subscriber.email, text=r.text, status=r.status, reason=r.reason,
        topic_id=r.topic_id, created_at=r.created_at, resolved_at=r.resolved_at,
    )


def _open_request(db: Session, request_id: str) -> models.TopicRequest:
    req = db.get(models.TopicRequest, request_id) if crud._is_valid_uuid(request_id) else None
    if req is None:
        raise HTTPException(status_code=404, detail="Not found")
    if req.status != "open":
        raise HTTPException(status_code=409, detail=f"This request is already {req.status}")
    return req


def _listed(db: Session, topic_id: str | None) -> models.Topic:
    topic = db.get(models.Topic, topic_id) if topic_id and crud._is_valid_uuid(topic_id) else None
    if topic is None or not topic.listed:
        raise HTTPException(status_code=422, detail="topic_id must be a listed catalog topic")
    return topic


async def _reply(client, kind: str, req: models.TopicRequest, detail: str) -> None:
    sub = req.subscriber
    url = tokens.link("/manage", tokens.manage_token(sub))
    now = datetime.now(timezone.utc)
    await account_emails.start_account_email(client, kind, f"{sub.id}-{req.id}", sub.email, url, now, detail)


@router.get("/topic-requests", response_model=list[schemas.TopicRequestOut])
def list_topic_requests(
    status: str = Query("open", description='"open", "added", "declined" or "all"'),
    db: Session = Depends(get_db),
):
    q = db.query(models.TopicRequest)
    if status != "all":
        q = q.filter(models.TopicRequest.status == status)
    return [_request_out(r) for r in q.order_by(models.TopicRequest.created_at).all()]


@router.post("/topic-requests/{request_id}/add", response_model=schemas.TopicRequestOut)
async def add_topic_request(
    request_id: str, body: schemas.TopicRequestAdd,
    db: Session = Depends(get_db), client=Depends(get_temporal_client),
):
    """Resolve a request with a listed topic (add it with POST /admin/catalog
    first): subscribe the reader if they have room, and email them."""
    from app.waitlist import apply_waitlist

    req = _open_request(db, request_id)
    topic = _listed(db, body.topic_id)
    sub, now = req.subscriber, datetime.now(timezone.utc)
    name = f'"{topic.name}"'
    if signup.subscription_for(sub, topic.id) is not None:
        detail = f"We added {name} to the topic list for your request, and you already follow it."
    elif len(sub.subscriptions) >= signup.MAX_TOPIC_ROWS:
        detail = (
            f"We added {name} to the topic list for your request. You follow five topics already, "
            "so remove one on your manage page to add it."
        )
    else:
        new = models.Subscription(topic_id=topic.id, subscriber_id=sub.id, active=True, last_sent_at=now)
        db.add(new)
        db.flush()
        held = apply_waitlist(db, sub, [new], now)
        detail = f"We added {name} to the topic list for your request and subscribed you to it."
        detail += " " + " ".join(held) if held else " It will be in your next Monday digest."
    req.status, req.topic_id, req.resolved_at = "added", topic.id, now
    db.commit()
    await _reply(client, "topic_added", req, detail)
    return _request_out(req)


@router.post("/topic-requests/{request_id}/decline", response_model=schemas.TopicRequestOut)
async def decline_topic_request(
    request_id: str, body: schemas.TopicRequestDecline,
    db: Session = Depends(get_db), client=Depends(get_temporal_client),
):
    """Close a request with a reason, optionally naming a listed topic to
    try instead, and email the reader."""
    req = _open_request(db, request_id)
    suggestion = _listed(db, body.suggest_topic_id) if body.suggest_topic_id else None
    detail = f'We looked at "{req.text}" and couldn\'t add it: {body.reason.strip()}'
    if suggestion is not None:
        detail += f' You might like "{suggestion.name}" instead.'
    req.status, req.reason, req.resolved_at = "declined", body.reason.strip(), datetime.now(timezone.utc)
    db.commit()
    await _reply(client, "topic_declined", req, detail)
    return _request_out(req)
