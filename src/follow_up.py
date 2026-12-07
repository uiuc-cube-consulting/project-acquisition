"""Follow-ups, rebuilt to be safe to run unattended. OFF unless ENABLE_FOLLOW_UPS=1.

Most replies to cold outreach come after a follow-up, but a careless one is
worse than none. Each person gets **exactly one** follow-up, and only when all
of these hold (`check_lead`, which says why when one fails):

  * the first email went out at least FOLLOW_UP_AFTER_BUSINESS_DAYS (default 4)
    business days ago (weekends and config/blackout_dates.yaml don't count),
    and it was delivered: no bounce
  * nobody has replied: not this person, and no human at their company
    (matched with CompanyRegistry, so "PwC" and pwc.com are one company)
  * not on Suppression, and no unsubscribe-like reply
  * any auto-reply didn't say they've left the company
  * today isn't a weekend or blackout day

A follow-up is a threaded reply: `Re:` + the original subject, with
In-Reply-To/References set to the original Message-ID. It's approved the same
way as initial outreach (AUTO_APPROVE). `send` mails initial outreach first and
gives follow-ups only the daily-cap slots left over.

`python -m src.main follow-ups` prints who would get one and why the rest
wouldn't, and writes nothing. `--expire-stale` handles the old backlog.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .companies import CompanyRegistry
from .follow_through import business_days_between
from .models import Draft, Lead, LeadStatus
from .replies import looks_like_unsubscribe

log = logging.getLogger(__name__)

DEFAULT_AFTER_BUSINESS_DAYS = 4

# An auto-reply saying the person is gone: following up would only reach an
# unwatched inbox (or annoy whoever inherited it).
_LEFT_COMPANY = re.compile(
    r"\b(?:no longer (?:with|at|employed|working|work)|(?:has|have) left|left the (?:company|firm|organi[sz]ation)"
    r"|last day (?:was|at)|is not with .{0,40} anymore|retired from)\b",
    re.IGNORECASE,
)

# Statuses on Leads that mean the person already answered (or we closed it).
_ANSWERED = {LeadStatus.REPLIED.value, LeadStatus.HOT.value, LeadStatus.CLOSED.value}

EXPIRED_ERROR = "skipped: expired follow-up"


@dataclass
class Check:
    email: str
    eligible: bool
    reason: str
    original_subject: str = ""
    original_message_id: str = ""
    lead: dict | None = None


def _s(row: dict, key: str) -> str:
    v = row.get(key)
    return "" if v is None else str(v).strip()


def _truthy(v) -> bool:
    return str(v).strip().lower() in {"true", "yes", "y", "1", "x"}


def _parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def left_company(auto_reply_text: str) -> bool:
    return bool(_LEFT_COMPANY.search(auto_reply_text or ""))


def check_leads(
    leads: list[dict],
    drafts: list[dict],
    replies: list[dict],
    suppression: set[str],
    *,
    today: date,
    blackouts=(),
    after_business_days: int = DEFAULT_AFTER_BUSINESS_DAYS,
) -> list[Check]:
    """A Check for every lead that got a first email. Pure: Sheet rows in."""
    suppression = {e.strip().lower() for e in suppression}
    lead_by_email = {_s(l, "email").lower(): l for l in leads if _s(l, "email")}

    first_send: dict[str, dict] = {}
    followed_up: set[str] = set()
    for d in sorted(drafts, key=lambda d: _s(d, "sent_at") or "9999"):
        email = _s(d, "lead_email").lower()
        if not email:
            continue
        if _truthy(d.get("is_follow_up")):
            # Any follow-up row counts, sent or still queued, unless it was expired.
            if _s(d, "send_error") != EXPIRED_ERROR:
                followed_up.add(email)
        elif _s(d, "sent_at") and email not in first_send:
            first_send[email] = d

    by_reply: dict[str, list[dict]] = {}
    for r in replies:
        by_reply.setdefault(_s(r, "lead_email").lower(), []).append(r)

    # Companies where a human already answered us: one conversation per company.
    answered_companies = CompanyRegistry()
    for email, rows in by_reply.items():
        if any(_s(r, "category") == "human" for r in rows):
            answered_companies.claim(_s(lead_by_email.get(email, {}), "company") or None, email)
    for email, lead in lead_by_email.items():
        if _s(lead, "status") in _ANSWERED or _s(lead, "replied_at"):
            answered_companies.claim(_s(lead, "company") or None, email)

    out: list[Check] = []
    for email, d in first_send.items():
        lead = lead_by_email.get(email, {})
        rows = by_reply.get(email, [])
        check = Check(email=email, eligible=False, reason="",
                      original_subject=_s(d, "subject"),
                      original_message_id=_s(d, "message_id"), lead=lead)
        out.append(check)
        categories = {_s(r, "category") for r in rows}
        sent_at = _parse_dt(_s(d, "sent_at"))
        days = business_days_between(sent_at, today, blackouts) if sent_at else 0

        if email in followed_up or _s(lead, "last_follow_up_at") \
                or _s(lead, "status") == LeadStatus.FOLLOWED_UP.value:
            check.reason = "already followed up once"
        elif email in suppression:
            check.reason = "on Suppression"
        elif "bounce" in categories or _s(lead, "status") == LeadStatus.BOUNCED.value:
            check.reason = "first email bounced"
        elif any(_s(r, "classification") == "unsubscribe" or looks_like_unsubscribe(_s(r, "snippet"))
                 for r in rows):
            check.reason = "asked to unsubscribe"
        elif "human" in categories or _s(lead, "status") in _ANSWERED or _s(lead, "replied_at"):
            check.reason = "already replied"
        elif any(_s(r, "category") == "auto_reply" and left_company(_s(r, "snippet")) for r in rows):
            check.reason = "auto-reply says they left the company"
        elif answered_companies.seen(_s(lead, "company") or None, email):
            check.reason = f"someone at {_s(lead, 'company') or 'their company'} already replied"
        elif days < after_business_days:
            check.reason = f"only {days} of {after_business_days} business days since the first email"
        elif not check.original_message_id:
            check.reason = "no Message-ID to thread onto"
        else:
            check.eligible = True
            check.reason = f"{days} business days, no reply"
    return out


def is_business_day(day: date, blackouts) -> bool:
    return day.weekday() < 5 and day not in set(blackouts)


def prepare_follow_ups(sheets, sender_name: str, *, auto_approve: bool,
                       today: date | None = None, blackouts=None, drafter=None,
                       after_business_days: int | None = None) -> list[tuple[int, Draft]]:
    """Draft today's follow-ups and append them to Drafts. Returns (row, Draft)."""
    from .env import env_int
    from .schedule import blackout_days, now_ct

    today = today or now_ct().date()
    blackouts = blackout_days() if blackouts is None else blackouts
    if not is_business_day(today, blackouts):
        log.info("%s is a weekend or blackout day; no follow-ups", today)
        return []
    after = after_business_days or max(1, env_int("FOLLOW_UP_AFTER_BUSINESS_DAYS",
                                                  DEFAULT_AFTER_BUSINESS_DAYS))
    checks = check_leads(
        sheets.book.worksheet("Leads").get_all_records(),
        sheets.book.worksheet("Drafts").get_all_records(),
        sheets.get_replies(),
        sheets.get_suppression_emails(),
        today=today, blackouts=blackouts, after_business_days=after,
    )
    due = [c for c in checks if c.eligible]
    if not due:
        log.info("No follow-ups due today (%d first emails checked)", len(checks))
        return []

    if drafter is None:
        from .draft import Drafter
        drafter = Drafter()
    from .draft import make_footer

    footer = make_footer()
    drafts = []
    for c in due:
        lead = c.lead or {}
        try:
            d = drafter.draft_follow_up(
                lead=Lead(name=_s(lead, "name") or c.email, email=c.email,
                          company=_s(lead, "company"), title=_s(lead, "title") or None,
                          industry=_s(lead, "industry") or None),
                original_message_id=c.original_message_id,
                sender_name=sender_name,
                footer=footer,
                original_subject=c.original_subject,
            )
        except Exception as exc:
            log.exception("Follow-up draft failed for %s: %s", c.email, exc)
            continue
        d.approved = auto_approve
        drafts.append(d)

    rows = sheets.append_drafts(drafts) if drafts else []
    # Stamp the lead now, so a queued follow-up is never drafted twice.
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sheets.bulk_update_leads({d.lead_email.lower(): {"last_follow_up_at": now} for d in drafts})
    log.info("Prepared %d follow-up drafts", len(drafts))
    return list(zip(rows, drafts))


def report(checks: list[Check]) -> str:
    """The dry-run table: who gets a follow-up, and why the rest don't."""
    from collections import Counter

    due = [c for c in checks if c.eligible]
    lines = [f"{len(due)} of {len(checks)} first emails would get a follow-up today", ""]
    for c in due:
        lines.append(f"  FOLLOW UP  {c.email:45s} {c.reason}")
    skipped = [c for c in checks if not c.eligible]
    if skipped:
        lines.append("")
        for c in skipped:
            lines.append(f"  skip       {c.email:45s} {c.reason}")
        lines += ["", "Skipped, by reason:"]
        for reason, n in Counter(re.sub(r"\d+", "N", c.reason) for c in skipped).most_common():
            lines.append(f"  {n:5d}  {reason}")
    return "\n".join(lines)


def stale_follow_ups(drafts: list[dict], *, today: date, older_than_days: int = 7) -> list[int]:
    """Sheet rows of unsent follow-up drafts prepared more than N days ago."""
    cutoff = today - timedelta(days=older_than_days)
    out = []
    for i, d in enumerate(drafts, start=2):
        if not _truthy(d.get("is_follow_up")) or _s(d, "sent_at"):
            continue
        if _s(d, "send_error") == EXPIRED_ERROR:
            continue
        prepared = _parse_dt(_s(d, "prepared_at"))
        if prepared is None or prepared.date() < cutoff:
            out.append(i)
    return out
