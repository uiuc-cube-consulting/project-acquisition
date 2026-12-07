"""Conversation stages after the first reply: replied -> call -> proposal -> signed.

The board moves each Hot Lead through a `stage` dropdown on the Hot Leads tab.
People only change the dropdown; the bot works out the dates. On every
`replies` and `report` run, `sync_stages` compares each row's stage with the
last one recorded on the `Stage History` tab (email, from, to, at). Each change
is appended there once and stamped on the row's `stage_updated_at`. That gives
time-in-stage without anyone typing dates.

`signed` also sets the lead's Leads status to `closed`, so it leaves every
other queue. `signed`, `lost` and `not now` end the conversation, so the
follow-through reminders stop for that lead.
"""
from __future__ import annotations

import logging
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from .models import LeadStatus

log = logging.getLogger(__name__)

REPLIED = "replied"
CALL_SCHEDULED = "call scheduled"
CALL_HELD = "call held"
PROPOSAL_SENT = "proposal sent"
SIGNED = "signed"
LOST = "lost"
NOT_NOW = "not now"

# The forward path, in order. `lost` and `not now` can follow any of them.
PIPELINE = [REPLIED, CALL_SCHEDULED, CALL_HELD, PROPOSAL_SENT, SIGNED]
STAGES = PIPELINE + [LOST, NOT_NOW]
CLOSED_STAGES = {SIGNED, LOST, NOT_NOW}
OPEN_STAGES = [s for s in PIPELINE if s not in CLOSED_STAGES]

# Funnel steps shown on the dashboard: label, and the stage that counts as reaching it.
FUNNEL_STEPS = [
    ("Replied", REPLIED),
    ("Call", CALL_SCHEDULED),
    ("Proposal", PROPOSAL_SENT),
    ("Signed", SIGNED),
]

DEFAULT_STALLED_DAYS = 14


def normalize_stage(value) -> str | None:
    """The canonical stage for a cell, or None if blank or not a stage."""
    v = " ".join(str(value or "").strip().lower().replace("_", " ").split())
    return v if v in STAGES else None


def _s(row: dict, key: str) -> str:
    v = row.get(key)
    return "" if v is None else str(v).strip()


def _parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def last_recorded(history: list[dict]) -> dict[str, tuple[str, datetime | None]]:
    """email -> (latest `to` stage, when) from the Stage History rows, in order."""
    out: dict[str, tuple[str, datetime | None]] = {}
    for row in history:
        email = _s(row, "email").lower()
        to = normalize_stage(row.get("to"))
        if email and to:
            out[email] = (to, _parse_dt(_s(row, "at")))
    return out


@dataclass
class StageChanges:
    history_rows: list[list[str]] = field(default_factory=list)  # [email, from, to, at]
    row_updates: dict[int, dict[str, str]] = field(default_factory=dict)  # sheet row -> cells
    signed: list[str] = field(default_factory=list)
    invalid: list[tuple[int, str]] = field(default_factory=list)  # (row, raw value)


def detect_changes(hot_rows: list[tuple[int, dict]], history: list[dict],
                   now: datetime) -> StageChanges:
    """What to record for this run. Pure: rows in, writes out.

    `hot_rows` are (sheet row number, Hot Leads record). A blank stage is a row
    from before stages existed (or typed in by hand): it's set to `replied` as of
    its `flagged_at`. A stage that differs from the last recorded one is a
    change, stamped `now`. Running again with the result applied finds nothing.
    """
    known = last_recorded(history)
    changes = StageChanges()
    seen: set[str] = set()
    for row_idx, row in hot_rows:
        email = _s(row, "email").lower()
        if not email or email in seen:
            continue
        seen.add(email)
        raw = _s(row, "stage")
        stage = normalize_stage(raw)
        if raw and stage is None:
            changes.invalid.append((row_idx, raw))
            continue
        updates: dict[str, str] = {}
        if stage is None:
            stage = REPLIED
            updates["stage"] = REPLIED
        elif raw != stage:
            updates["stage"] = stage  # tidy "Call Scheduled " to the dropdown value
        previous = known.get(email)
        if previous is None:
            # First time the bot sees this lead: it entered its current stage when
            # it was last stamped, or when it was flagged.
            at = (_parse_dt(_s(row, "stage_updated_at")) or _parse_dt(_s(row, "flagged_at"))
                  or now)
            if stage != REPLIED:
                # Moved on before stages were tracked: record the reply first.
                flagged = _parse_dt(_s(row, "flagged_at")) or at
                changes.history_rows.append([email, "", REPLIED, _iso(min(flagged, at))])
                changes.history_rows.append([email, REPLIED, stage, _iso(at)])
            else:
                changes.history_rows.append([email, "", REPLIED, _iso(at)])
            if not _s(row, "stage_updated_at"):
                updates["stage_updated_at"] = _iso(at)
        elif previous[0] != stage:
            changes.history_rows.append([email, previous[0], stage, _iso(now)])
            updates["stage_updated_at"] = _iso(now)
        else:
            if updates:
                changes.row_updates[row_idx] = updates
            continue
        if updates:
            changes.row_updates[row_idx] = updates
        if stage == SIGNED and (previous is None or previous[0] != SIGNED):
            changes.signed.append(email)
    return changes


def sync_stages(sheets, *, dry_run: bool = False, now: datetime | None = None) -> StageChanges:
    """Record stage changes on Hot Leads: history rows, stamps, and `closed` on
    Leads for signed projects."""
    now = now or datetime.now(timezone.utc)
    hot_rows = list(enumerate(sheets.get_hot_leads(), start=2))
    changes = detect_changes(hot_rows, sheets.get_stage_history(), now)
    for row_idx, raw in changes.invalid:
        log.warning("Hot Leads row %d: %r is not a stage; pick one from the dropdown", row_idx, raw)
    log.info("Stage changes: %d recorded, %d signed", len(changes.history_rows), len(changes.signed))
    if dry_run:
        return changes
    # History first: if the stamp write fails, the next run still sees the same
    # stage as recorded and doesn't log the change twice.
    sheets.append_stage_history(changes.history_rows)
    sheets.update_hot_lead_cells(changes.row_updates)
    if changes.signed:
        sheets.bulk_update_leads({e: {"status": LeadStatus.CLOSED.value} for e in changes.signed})
    return changes


# ---------------- metrics ----------------

def _reached(stages_seen: set[str]) -> set[str]:
    """Every pipeline stage at or before the furthest one seen."""
    furthest = max((PIPELINE.index(s) for s in stages_seen if s in PIPELINE), default=-1)
    return set(PIPELINE[: furthest + 1])


def pipeline_metrics(
    hot_leads: list[dict],
    history: list[dict],
    *,
    today: date,
    start: date | None = None,
    stalled_days: int = DEFAULT_STALLED_DAYS,
    template_of: dict[str, str] | None = None,
    source_of: dict[str, str] | None = None,
) -> dict:
    """Funnel, conversion, median days per stage, stalled list, and signed
    projects by template and source, for hot leads flagged on/after `start`."""
    template_of = template_of or {}
    source_of = source_of or {}
    by_email: dict[str, dict] = {}
    for row in hot_leads:
        email = _s(row, "email").lower()
        if not email or email in by_email:
            continue
        flagged = _parse_dt(_s(row, "flagged_at"))
        if start and flagged and flagged.date() < start:
            continue
        by_email[email] = row

    transitions: dict[str, list[tuple[datetime, str]]] = {}
    for row in history:
        email = _s(row, "email").lower()
        to = normalize_stage(row.get("to"))
        at = _parse_dt(_s(row, "at"))
        if email in by_email and to and at:
            transitions.setdefault(email, []).append((at, to))

    reached = Counter()
    for email, row in by_email.items():
        seen = {s for _, s in transitions.get(email, [])}
        seen.add(normalize_stage(row.get("stage")) or REPLIED)
        for s in _reached(seen):
            reached[s] += 1

    funnel = []
    for i, (label, stage) in enumerate(FUNNEL_STEPS):
        n = reached[stage]
        prev = funnel[i - 1]["count"] if i else None
        funnel.append({
            "stage": label,
            "count": n,
            "from_prev": (n / prev) if prev else None,
        })

    stints: dict[str, list[float]] = {s: [] for s in STAGES}
    for ts in transitions.values():
        ts.sort()
        for (at, stage), (nxt, _) in zip(ts, ts[1:]):
            stints[stage].append((nxt - at).total_seconds() / 86400)
    median_days = [
        {"stage": s, "median_days": round(statistics.median(v), 1), "n": len(v)}
        for s in PIPELINE[:-1] if (v := stints[s])
    ]

    stalled = []
    for email, row in by_email.items():
        stage = normalize_stage(row.get("stage")) or REPLIED
        if stage not in OPEN_STAGES:
            continue
        since = _parse_dt(_s(row, "stage_updated_at"))
        if since is None and transitions.get(email):
            since = transitions[email][-1][0]
        since = since or _parse_dt(_s(row, "flagged_at"))
        if since is None:
            continue
        days = (today - since.date()).days
        if days > stalled_days:
            # Company only: this lands in the public dashboard, so no person names.
            stalled.append({"company": _s(row, "company") or "(unknown)", "stage": stage,
                            "days": days, "owner_set": bool(_s(row, "owner"))})
    stalled.sort(key=lambda r: -r["days"])

    signed = [e for e, row in by_email.items()
              if (normalize_stage(row.get("stage")) or REPLIED) == SIGNED]
    current = Counter(normalize_stage(r.get("stage")) or REPLIED for r in by_email.values())
    return {
        "hot_leads": len(by_email),
        "funnel": funnel,
        "by_stage": [{"stage": s, "count": current[s]} for s in STAGES if current[s]],
        "median_days": median_days,
        "stalled_days": stalled_days,
        "stalled": stalled,
        "signed": len(signed),
        "signed_by_template": [{"label": k, "count": v} for k, v in
                               Counter(template_of.get(e, "unknown") for e in signed).most_common()],
        "signed_by_source": [{"label": k, "count": v} for k, v in
                             Counter(source_of.get(e, "unknown") for e in signed).most_common()],
    }
