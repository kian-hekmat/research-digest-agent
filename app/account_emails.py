"""Account emails: the confirmation link, the manage link, and the replies
to a topic request (added or declined). Sent by SendAccountEmailWorkflow so a
failed SMTP send retries; started from the API."""
from __future__ import annotations

from datetime import datetime
from html import escape

from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.config import get_settings
from app.temporal.types import AccountEmailInput, DigestEmailContent

_COPY = {
    "confirm": (
        "Confirm your research digest subscription",
        "Someone (hopefully you) asked to subscribe this address to a weekly research digest. "
        "To confirm, open this link within 48 hours:",
        "If this wasn't you, ignore this email and nothing will be sent.",
    ),
    "manage": (
        "Your research digest manage link",
        "Here's the link to manage your research digest: edit your topics, pause, unsubscribe "
        "or delete your data:",
        "Keep it private: anyone with this link can change your subscription.",
    ),
    # `{detail}` is the request's own sentence, written by the admin route.
    "topic_added": (
        "Your requested topic is live",
        "{detail} Manage your topics here:",
        "Keep this link private: anyone with it can change your subscription.",
    ),
    "topic_declined": (
        "About the topic you requested",
        "{detail} You can pick from the topics we have on your manage page:",
        "Keep this link private: anyone with it can change your subscription.",
    ),
}


def render_account_email(kind: str, url: str, detail: str = "") -> DigestEmailContent:
    subject, lead, tail = _COPY[kind]
    lead = lead.format(detail=detail)
    text = f"{lead}\n\n{url}\n\n{tail}\n"
    html = (
        f"<p>{escape(lead)}</p>"
        f'<p><a href="{escape(url, quote=True)}">{escape(url)}</a></p>'
        f"<p>{escape(tail)}</p>"
    )
    return DigestEmailContent(subject=subject, text_body=text, html_body=html)


async def start_account_email(
    client, kind: str, subscriber_id: str, to: str, url: str, now: datetime, detail: str = ""
) -> None:
    """Start the send. The id is bucketed to 10 minutes so a double-submitted
    form sends once; topic-request emails pass "<subscriber>-<request>" as
    `subscriber_id`, so two requests answered together both send. The
    workflow is named, not imported, to keep this module clear of
    app.temporal.workflows (which imports the activities)."""
    bucket = f"{now:%Y%m%dT%H}{now.minute // 10}"
    try:
        await client.start_workflow(
            "SendAccountEmailWorkflow",
            AccountEmailInput(kind=kind, to=to, url=url, detail=detail),
            id=f"account-{kind}-{subscriber_id}-{bucket}",
            task_queue=get_settings().temporal_task_queue,
            # The default (allow duplicate) would start a second send once
            # the first finished - within a second of the first submit.
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
    except WorkflowAlreadyStartedError:
        pass
