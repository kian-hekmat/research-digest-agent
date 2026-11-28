"""Email delivery via SMTP, plus rendering a batch of digests into an email.

`EmailSender` wraps smtplib so it can be injected as a Temporal Activity and
faked in tests - constructing it never opens a connection, only `.send()`
does, and the SMTP client itself is swappable via `smtp_client_factory` (same
injection pattern as `Summarizer(http_client=...)`). `build_topic_section` and
`render_digest_email` are pure functions, independently testable without a
DB, SMTP, or Temporal.

Each topic's papers are one numbered list, best first, and each paper is
dated by its own arXiv submission date, never by when the digest run that
found it happened (an email covers several daily runs, and one run can find
papers from many different days).

The HTML is a single 600px column of tables with inline styles, the layout
email clients render most consistently, in the public site's colors.
"""
from __future__ import annotations

import dataclasses
import re
import smtplib
from email.utils import formataddr
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape

from app.config import get_settings
from app.services.ranking import score_papers
from app.temporal.types import DigestEmailContent


@dataclass
class PaperForEmail:
    title: str
    summary: str | None
    arxiv_id: str
    published_at: datetime | None = None
    # Ranking signals - see app.services.ranking. None = unknown.
    relevance: int | None = None
    max_author_h_index: int | None = None
    venue_score: float = 0.0
    prior_similarity: float | None = None
    # Retrieval (app.services.retrieval): the arXiv id of an earlier paper
    # it near-duplicates.
    near_duplicate_of: str | None = None
    # (arxiv_id, title) of the closest earlier paper, if any.
    similar: list[tuple[str, str]] = field(default_factory=list)
    # Near duplicates of this paper in the same section, folded in under it.
    see_also: list["PaperForEmail"] = field(default_factory=list)


@dataclass
class DigestForEmail:
    """One completed digest run, reduced to what the email needs."""

    generated_at: datetime
    overview: str | None
    papers: list[PaperForEmail]


@dataclass
class TopicSection:
    """One topic's part of an email: the papers to show (already capped,
    best first), overviews of the digest runs they came from, and how many
    papers the cap left out."""

    topic_name: str
    papers: list[PaperForEmail]
    overviews: list[str]
    omitted: int = 0
    topic_id: str | None = None  # for the per-topic unsubscribe link


@dataclass
class EmailLinks:
    """A recipient's self-service links: the List-Unsubscribe
    target (all topics), the manage page, and one unsubscribe per topic id."""

    manage_url: str
    unsubscribe_all_url: str
    topic_unsubscribe_urls: dict[str, str] = field(default_factory=dict)


_ARXIV_THANKS = "Thank you to arXiv for use of its open access interoperability."
_AI_NOTE = "Summaries are written by AI and can be wrong; read the paper before relying on them."


def build_topic_section(
    topic_name: str,
    digests: list[DigestForEmail],
    max_papers: int | None = None,
    *,
    novelty: tuple[float, float] | None = None,
    order: list[str] | None = None,
) -> TopicSection | None:
    """Merge a topic's digests into one section, or None if they hold no
    papers at all (empty runs contribute nothing - not even a heading).

    Papers are de-duplicated by arxiv_id and cut to the `max_papers`
    highest-scoring (see app.services.ranking; ties go to the newest), best
    first. A paper with no submission date falls back to its digest's run
    time, so it still shows a date.
    `novelty` is the embedding model's (repeat, unrelated) anchors; None
    means the active model's (Settings.calibration). `order` (arXiv ids,
    best first - an edition's stored ranking) replaces the scoring; papers
    it doesn't list go last.
    """
    picked = _pick(digests)
    if not picked:
        return None
    ranked, _ = _rank(picked, novelty, order)
    kept = ranked[:max_papers] if max_papers else ranked

    # Overviews only from runs that contributed a shown paper, in run order -
    # an overview describing only capped-out papers would be confusing.
    contributing = {id(d) for _, d in kept}
    overviews: list[str] = []
    for digest in digests:
        if id(digest) in contributing and digest.overview and digest.overview not in overviews:
            overviews.append(digest.overview)

    return TopicSection(
        topic_name=topic_name,
        papers=[p for p, _ in kept],
        overviews=overviews,
        omitted=len(ranked) - len(kept),
    )


def rank_papers(
    digests: list[DigestForEmail], *, novelty: tuple[float, float] | None = None
) -> list[PaperForEmail]:
    """The section's papers best first, as `build_topic_section` scores them,
    uncapped. Near duplicates are folded under their original (`see_also`)
    and aren't ranked themselves."""
    picked = _pick(digests)
    if not picked:
        return []
    ranked, _ = _rank(picked, novelty, None)
    return [p for p, _ in ranked]


_Picked = dict[str, tuple[PaperForEmail, DigestForEmail]]


def _pick(digests: list[DigestForEmail]) -> _Picked:
    """Each paper once (first digest wins), dated, near duplicates folded."""
    picked: _Picked = {}
    for digest in digests:
        for paper in digest.papers:
            if paper.arxiv_id in picked:
                continue
            if paper.published_at is None:
                paper = dataclasses.replace(paper, published_at=digest.generated_at)
            picked[paper.arxiv_id] = (paper, digest)
    if picked:
        _fold_near_duplicates(picked)
    return picked


def _rank(
    picked: _Picked, novelty: tuple[float, float] | None, order: list[str] | None
) -> tuple[list[tuple[PaperForEmail, DigestForEmail]], dict[str, float]]:
    """Best first, with each paper's sort score: the ranking's score, or
    (with `order`) minus its position there."""
    candidates = list(picked.values())
    if order is not None:
        position = {aid: i for i, aid in enumerate(order)}
        score_of = {p.arxiv_id: -float(position.get(p.arxiv_id, len(order))) for p, _ in candidates}
    else:
        repeat, unrelated = novelty if novelty is not None else (None, None)
        scores = score_papers(
            [p for p, _ in candidates], novelty_repeat=repeat, novelty_unrelated=unrelated
        )
        score_of = {p.arxiv_id: s for (p, _), s in zip(candidates, scores)}
    ranked = sorted(
        candidates,
        key=lambda pd: (score_of[pd[0].arxiv_id], pd[0].published_at),
        reverse=True,
    )
    return ranked, score_of


def _fold_near_duplicates(picked: dict[str, tuple[PaperForEmail, DigestForEmail]]) -> None:
    """Move each paper whose near-duplicate original is also in this section
    under that original (its `see_also`), in place. Chains (C duplicates B,
    which duplicates A) fold into the first paper. A folded paper isn't
    ranked or counted against the cap - it rides along with its original."""

    def root(arxiv_id: str) -> str:
        seen = {arxiv_id}
        while (parent := picked[arxiv_id][0].near_duplicate_of) in picked and parent not in seen:
            seen.add(parent)
            arxiv_id = parent
        return arxiv_id

    roots = {aid: root(aid) for aid in picked}
    folded = {aid: original for aid, original in roots.items() if original != aid}
    for aid, original in sorted(folded.items()):
        paper, digest = picked[original]
        picked[original] = (dataclasses.replace(paper, see_also=[*paper.see_also, picked[aid][0]]), digest)
    for aid in folded:
        del picked[aid]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _format_day(d: date) -> str:
    # Not strftime("%-d"): that flag is glibc/BSD-only.
    return f"{d:%B} {d.day}, {d.year}"


def _submitted(paper: PaperForEmail) -> str:
    return f"Submitted {_format_day(paper.published_at.astimezone(timezone.utc).date())}"


# The public site's palette (app/static/site.css), inlined: email clients
# drop most <style> blocks.
_BG, _CARD, _FG, _MUTED, _LINE, _INK, _INK_SOFT = (
    "#faf7f0", "#fffdf8", "#1f1d1a", "#6b665c", "#e3ddd0", "#1f3a6b", "#eef1f7",
)
_SERIF = "Georgia, 'Times New Roman', serif"
_SANS = "-apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
_SMALL = f"font-family:{_SANS};font-size:12px;line-height:1.5;color:{_MUTED};"


def _a(url: str, text: str, style: str = "") -> str:
    return f'<a href="{escape(url, quote=True)}" style="color:{_INK};{style}">{escape(text)}</a>'


def render_digest_email(
    sections: list[TopicSection],
    *,
    summaries_enabled: bool = True,
    links: EmailLinks | None = None,
    issue_date: date | None = None,
) -> DigestEmailContent:
    """Render one email covering every section (one per subscribed topic).
    Callers drop empty sections before calling - see `build_topic_section`.
    `issue_date` is the send slot's day, for the "Week of ..." header line."""
    total_papers = sum(len(s.papers) for s in sections)
    names = [s.topic_name for s in sections]
    if len(sections) == 1:
        subject = f"{names[0]}: {_plural(total_papers, 'new paper')}"
    else:
        subject = f"Papers Weekly: {_plural(total_papers, 'new paper')} ({', '.join(names)})"

    counts = _plural(total_papers, "paper")
    if len(sections) > 1:
        counts += f" across {_plural(len(sections), 'topic')}"
    byline = f"Week of {_format_day(issue_date)} · {counts}" if issue_date else counts
    contents = " · ".join(f"{s.topic_name} ({len(s.papers)})" for s in sections) if len(sections) > 1 else None

    text_lines = ["Papers Weekly", byline]
    html_parts = [
        f'<body style="margin:0;padding:0;background:{_BG};">',
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{_BG};">'
        '<tr><td align="center" style="padding:24px 12px;">',
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;'
        f'background:{_CARD};border:1px solid {_LINE};border-radius:8px;">',
        f'<tr><td style="padding:28px 32px 8px;font-family:{_SERIF};color:{_FG};">',
        '<div style="font-size:22px;letter-spacing:-0.01em;">Papers Weekly</div>',
        f'<div style="{_SMALL}font-size:13px;margin-top:4px;">{escape(byline)}</div>',
    ]
    if contents:
        text_lines.append(contents)
        html_parts.append(f'<div style="{_SMALL}font-size:13px;">{escape(contents)}</div>')
    text_lines.append("")

    if not summaries_enabled:
        note = (
            "AI-written summaries are currently disabled for this digest - "
            "set SUMMARY_BACKEND=openai to enable them."
        )
        text_lines += [note, ""]
        html_parts.append(f'<p style="{_SMALL}"><em>{escape(note)}</em></p>')
    html_parts.append("</td></tr>")

    for section in sections:
        heading = f"{section.topic_name} - {_plural(len(section.papers), 'new paper')}"
        text_lines += ["=" * len(heading), heading, "=" * len(heading), ""]
        html_parts.append(
            f'<tr><td style="padding:24px 32px 8px;font-family:{_SERIF};color:{_FG};border-top:1px solid {_LINE};">'
            f'<h2 style="margin:0 0 12px;font-size:20px;font-weight:600;">{escape(section.topic_name)}</h2>'
        )

        for overview in section.overviews:
            text_lines += [f"The week in brief: {overview}", ""]
            html_parts.append(
                f'<div style="background:{_INK_SOFT};border-left:3px solid {_INK};padding:12px 14px;'
                'margin:0 0 18px;font-size:15px;line-height:1.55;">'
                f'<div style="{_SMALL}font-size:11px;letter-spacing:0.06em;text-transform:uppercase;'
                f'margin-bottom:4px;">The week in brief</div>{escape(overview)}</div>'
            )

        for n, paper in enumerate(section.papers, 1):
            url = f"https://arxiv.org/abs/{paper.arxiv_id}"
            text_lines += [f"{n}. {paper.title}", f"   {_submitted(paper)} · {url}"]
            if paper.summary:
                text_lines.append(f"   {paper.summary}")
            if paper.similar:
                sim_id, sim_title = paper.similar[0]
                text_lines.append(f"   Similar earlier paper: {sim_title} https://arxiv.org/abs/{sim_id}")
            for dup in paper.see_also:
                text_lines.append(f"   Also (near-duplicate): {dup.title} https://arxiv.org/abs/{dup.arxiv_id}")
            text_lines.append("")

            html_parts.append(
                '<div style="margin:0 0 20px;">'
                f'<div style="font-size:17px;line-height:1.35;font-weight:600;">{n}. '
                f'{_a(url, paper.title, "text-decoration:none;")}</div>'
                f'<div style="{_SMALL}margin:4px 0 6px;">{_submitted(paper)} · arXiv:{escape(paper.arxiv_id)} · '
                f'{_a(f"https://arxiv.org/pdf/{paper.arxiv_id}", "PDF", f"color:{_MUTED};")}</div>'
            )
            if paper.summary:
                html_parts.append(f'<div style="font-size:15px;line-height:1.55;">{escape(paper.summary)}</div>')
            if paper.similar:
                sim_id, sim_title = paper.similar[0]
                html_parts.append(
                    f'<div style="{_SMALL}margin-top:6px;">Similar earlier paper: '
                    f"{_a(f'https://arxiv.org/abs/{sim_id}', sim_title)}</div>"
                )
            for dup in paper.see_also:
                html_parts.append(
                    f'<div style="{_SMALL}margin-top:6px;">Also (near-duplicate): '
                    f"{_a(f'https://arxiv.org/abs/{dup.arxiv_id}', dup.title)}</div>"
                )
            html_parts.append("</div>")

        notes_html = []
        if section.omitted:
            more = (
                f"{_plural(section.omitted, 'more ' + section.topic_name + ' paper')} matched; "
                f"showing your top {len(section.papers)}."
            )
            text_lines += [more, ""]
            notes_html.append(escape(more))
        unsubscribe = links.topic_unsubscribe_urls.get(section.topic_id or "") if links else None
        if unsubscribe:
            text_lines += [f"Unsubscribe from {section.topic_name}: {unsubscribe}", ""]
            notes_html.append(_a(unsubscribe, f"Unsubscribe from {section.topic_name}", f"color:{_MUTED};"))
        if notes_html:
            html_parts.append(f'<div style="{_SMALL}margin:0 0 16px;">{" ".join(notes_html)}</div>')
        html_parts.append("</td></tr>")

    headers: dict[str, str] = {}
    if links:
        text_lines += ["--", f"Manage your topics: {links.manage_url}",
                       f"Unsubscribe from everything: {links.unsubscribe_all_url}", _AI_NOTE, _ARXIV_THANKS]
        html_parts.append(
            f'<tr><td style="padding:20px 32px 28px;{_SMALL}border-top:1px solid {_LINE};">'
            f'{_a(links.manage_url, "Manage your topics")} · '
            f'{_a(links.unsubscribe_all_url, "Unsubscribe from everything")}'
            f'<p style="margin:10px 0 0;">{escape(_AI_NOTE)} {escape(_ARXIV_THANKS)}</p></td></tr>'
        )
        headers = {
            "List-Unsubscribe": f"<{links.unsubscribe_all_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    html_parts.append("</table></td></tr></table></body>")

    return DigestEmailContent(
        subject=subject,
        text_body="\n".join(text_lines).rstrip() + "\n",
        html_body="\n".join(html_parts),
        headers=headers,
    )


class EmailSender:
    def __init__(self, settings=None, smtp_client_factory=None) -> None:
        self._settings = settings or get_settings()
        # Defaults to a real smtplib.SMTP connected to the configured host -
        # tests pass a fake factory instead.
        self._smtp_client_factory = smtp_client_factory

    def _make_client(self) -> smtplib.SMTP:
        if self._smtp_client_factory is not None:
            return self._smtp_client_factory()
        return smtplib.SMTP(self._settings.smtp_host, self._settings.smtp_port, timeout=10)

    def send(self, to: str, content: DigestEmailContent) -> None:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = content.subject
        msg["From"] = formataddr((self._settings.smtp_from_name, self._settings.smtp_from_address))
        msg["To"] = to
        for name, value in (content.headers or {}).items():
            msg[name] = value
        msg.attach(MIMEText(content.text_body, "plain"))
        msg.attach(MIMEText(content.html_body, "html"))

        with self._make_client() as client:
            if self._settings.smtp_use_tls:
                client.starttls()
            if self._settings.smtp_username:
                client.login(self._settings.smtp_username, self._settings.smtp_password)
            client.sendmail(self._settings.smtp_from_address, [to], msg.as_string())
