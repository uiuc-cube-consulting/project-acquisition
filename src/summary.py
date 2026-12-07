"""Daily summary email (send-only).

After `send` finishes, email a short recap of what went out to APPROVER_EMAIL
(falls back to the sending account). Approval itself happens in the Sheet.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from .env import env_flag
from .gmail_send import GmailSender

log = logging.getLogger(__name__)


def _recipient() -> str:
    return (
        os.environ.get("APPROVER_EMAIL")
        or os.environ.get("DIGEST_RECIPIENT")
        or os.environ["GMAIL_ADDRESS"]
    )


def send_daily_summary(sent_count: int, follow_ups: int, drafts_pending: int | None,
                       unrecorded: list[str] | None = None, sheet_id: str | None = None,
                       gave_up: int = 0, max_attempts: int = 3) -> None:
    sheet_id = sheet_id or os.environ["SHEET_ID"]
    sheet_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    body = "\n".join([
        f"CUBE Outreach — Daily Summary ({today})",
        "",
        f"  Sent today:                    {sent_count}",
        f"  Follow-ups sent:               {follow_ups}",
        f"  Drafts approved + still pending: {drafts_pending if drafts_pending is not None else 'unknown'}",
        "",
        "Review drafts and set 'approved' to yes on the ones to send next:",
        f"  {sheet_url}",
    ])
    if gave_up:
        body += (f"\n\n{gave_up} draft(s) failed {max_attempts} times and will not be retried. "
                 "Fix them in the Drafts tab and clear send_attempts to try again.")
    if unrecorded:
        body += "\n\nSent but not recorded — check the Sheet\n" + "\n".join(unrecorded)
    GmailSender(send_interval_seconds=0).send(
        to=_recipient(),
        subject=f"CUBE Outreach Summary — {today}",
        body=body,
        dry_run=env_flag("DRY_RUN"),
    )


def send_hot_lead_alert(leads: list[dict], sheet_id: str, sender=None) -> None:
    """One email to DIGEST_RECIPIENT (falls back to the sending account) listing
    every newly flagged hot lead."""
    first = leads[0]
    subject = (
        f"Hot lead: {first['name'] or first['email']} wants to talk"
        if len(leads) == 1 else f"{len(leads)} hot leads want to talk"
    )
    blocks = []
    for l in leads:
        lines = [" — ".join(filter(None, [l["name"] or l["email"], l["company"]])), f"  {l['email']}"]
        if l["reason"]:
            lines.append(f"  Why: {l['reason']}")
        lines.append(f'  "{l["reply_excerpt"]}"')
        if l["thread_link"]:
            lines.append(f"  Open in Gmail: {l['thread_link']}")
        if l.get("brief"):
            lines += ["", "  CALL-PREP BRIEF"]
            lines += [f"  {line}" if line else "" for line in l["brief"].splitlines()]
        blocks.append("\n".join(lines))
    body = "\n\n".join([
        "New positive replies. Someone should answer these today.",
        *blocks,
        "Put an owner and next step on the Hot Leads tab:\n"
        f"  https://docs.google.com/spreadsheets/d/{sheet_id}/edit",
    ])
    (sender or GmailSender(send_interval_seconds=0)).send(
        to=os.environ.get("DIGEST_RECIPIENT") or os.environ["GMAIL_ADDRESS"],
        subject=subject,
        body=body,
    )


def send_bounce_pause_alert(state: dict, sheet_id: str, sender=None) -> None:
    """Tell the board the bounce circuit breaker stopped sending."""
    sheet_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
    lines = [
        "The outreach bot has stopped sending because too many recent emails bounced.",
        "",
        f"  {state['reason']}.",
        "",
        "High bounce rates get the sending account's mail filed as spam, for every",
        "recipient. Sending resumes by itself once the rate over the last "
        f"{state['window_days']} days drops back under the limit. Nothing is deleted:",
        "approved drafts wait in the Drafts tab.",
        "",
        "Bounce rate by lead source over the same window:",
    ]
    for row in state["by_source"]:
        rate = "n/a" if row["rate"] is None else f"{row['rate']:.1%}"
        lines.append(f"  {row['source']:28s} {row['bounced']:>3} of {row['sent']:>4}  {rate}")
    lines += [
        "",
        "To send anyway (for example, once the bad source is fixed), run the send",
        "workflow by hand with 'force' checked.",
        "",
        sheet_url,
    ]
    (sender or GmailSender(send_interval_seconds=0)).send(
        to=_recipient(),
        subject="CUBE Outreach paused: bounce rate too high",
        body="\n".join(lines),
        dry_run=env_flag("DRY_RUN"),
    )
