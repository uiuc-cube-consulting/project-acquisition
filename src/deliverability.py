"""Bounce-rate circuit breaker: rising bounces slow the bot down by themselves.

Bounces are the quickest way to get the outreach account's mail filed as spam.
Gmail's sender guidelines expect bounce and complaint rates well under a few
percent, so before `send` mails anything it measures the bounce rate of the
initial emails sent over the last `BOUNCE_WINDOW_DAYS` days:

  * overall rate above `BOUNCE_PAUSE_RATE` (over at least `BOUNCE_MIN_SENDS`
    sends) -> pause: send nothing this run, and email the board once.
  * one lead source above `BOUNCE_SOURCE_LIMIT` (over at least
    `BOUNCE_SOURCE_MIN_SENDS` of its sends) -> hold that source's drafts and
    send the rest.
  * too few sends to judge -> do nothing.

There is no state to reset: while paused nothing new is sent, so old bounces
age out of the window and the breaker closes again on its own. `send --force`
skips it entirely.

Everything here is a pure function of Sheet rows (Leads, Drafts, Replies as
`get_all_records()` returns them), so it runs on fake rows in tests and the
dashboard reports exactly what `send` decides.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .env import env_float, env_int
from .models import LeadStatus

# Defaults, and why:
# - 14 days: at 10-40 sends a weekday that's enough mail to judge, and short
#   enough that a fixed source recovers within two weeks.
# - 5% overall over 50+ sends: Gmail's guidelines want bounces well under a few
#   percent; 5% is where we're clearly in trouble, not just unlucky.
# - 8% per source over 25+ sends: one bad source (e.g. guessed alumni emails)
#   should be held before it drags the whole account over 5%.
DEFAULT_WINDOW_DAYS = 14
DEFAULT_PAUSE_RATE = 0.05
DEFAULT_MIN_SENDS = 50
DEFAULT_SOURCE_LIMIT = 0.08
DEFAULT_SOURCE_MIN_SENDS = 25

# Drafts held back by the breaker carry this send_error prefix. They stay
# approved and unsent, so the first send after the source recovers mails them.
HELD_PREFIX = "held:"


@dataclass
class Settings:
    window_days: int = DEFAULT_WINDOW_DAYS
    pause_rate: float = DEFAULT_PAUSE_RATE
    min_sends: int = DEFAULT_MIN_SENDS
    source_limit: float = DEFAULT_SOURCE_LIMIT
    source_min_sends: int = DEFAULT_SOURCE_MIN_SENDS

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            window_days=max(1, env_int("BOUNCE_WINDOW_DAYS", DEFAULT_WINDOW_DAYS)),
            pause_rate=env_float("BOUNCE_PAUSE_RATE", DEFAULT_PAUSE_RATE),
            min_sends=max(1, env_int("BOUNCE_MIN_SENDS", DEFAULT_MIN_SENDS)),
            source_limit=env_float("BOUNCE_SOURCE_LIMIT", DEFAULT_SOURCE_LIMIT),
            source_min_sends=max(1, env_int("BOUNCE_SOURCE_MIN_SENDS", DEFAULT_SOURCE_MIN_SENDS)),
        )


@dataclass
class Tally:
    sent: int = 0
    bounced: int = 0

    @property
    def rate(self) -> float | None:
        return self.bounced / self.sent if self.sent else None


@dataclass
class Window:
    """Bounces among the initial emails sent in the last `days` days."""

    days: int
    since: date
    overall: Tally = field(default_factory=Tally)
    by_source: dict[str, Tally] = field(default_factory=dict)


@dataclass
class Decision:
    window: Window
    paused: bool = False
    held_sources: dict[str, float] = field(default_factory=dict)  # source -> its rate
    reason: str = ""
    # Filled in by send: lead email -> (source, rate) for every held lead.
    held_by_email: dict[str, tuple[str, float]] = field(default_factory=dict)
    settings: Settings | None = None


def _s(row: dict, key: str) -> str:
    v = row.get(key)
    return "" if v is None else str(v).strip()


def _truthy(v) -> bool:
    return str(v).strip().lower() in {"true", "yes", "y", "1", "x"}


def _parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def bounce_window(leads: list[dict], drafts: list[dict], replies: list[dict],
                  *, days: int = DEFAULT_WINDOW_DAYS, today: date | None = None) -> Window:
    """Bounce rate of initial sends in the last `days` days, overall and per
    lead source. Each person counts once. A bounce is a `bounce` row on Replies
    or a Leads status of `bounced`. Follow-ups are left out: they go to people
    whose first email already landed."""
    today = today or datetime.now(timezone.utc).date()
    since = today - timedelta(days=days)
    window = Window(days=days, since=since)

    source_of: dict[str, str] = {}
    bounced: set[str] = set()
    for lead in leads:
        email = _s(lead, "email").lower()
        if not email:
            continue
        source_of[email] = _s(lead, "source") or "unknown"
        if _s(lead, "status") == LeadStatus.BOUNCED.value:
            bounced.add(email)
    for r in replies:
        if _s(r, "category") == "bounce" and _s(r, "lead_email"):
            bounced.add(_s(r, "lead_email").lower())

    counted: set[str] = set()
    for d in drafts:
        if _truthy(d.get("is_follow_up")):
            continue
        email = _s(d, "lead_email").lower()
        sent_at = _parse_dt(_s(d, "sent_at"))
        if not email or sent_at is None or email in counted:
            continue
        if not (since < sent_at.date() <= today):
            continue
        counted.add(email)
        tally = window.by_source.setdefault(source_of.get(email, "unknown"), Tally())
        tally.sent += 1
        window.overall.sent += 1
        if email in bounced:
            tally.bounced += 1
            window.overall.bounced += 1
    return window


def decide(window: Window, settings: Settings | None = None) -> Decision:
    """What `send` should do given the window. Too little data never trips it."""
    settings = settings or Settings()
    decision = Decision(window=window)
    o = window.overall
    if o.sent >= settings.min_sends and o.rate is not None and o.rate > settings.pause_rate:
        decision.paused = True
        decision.reason = (
            f"{o.bounced} of {o.sent} initial emails in the last {window.days} days bounced "
            f"({o.rate:.1%}), above the {settings.pause_rate:.0%} pause limit"
        )
        return decision
    for source, t in sorted(window.by_source.items()):
        if t.sent >= settings.source_min_sends and t.rate is not None and t.rate > settings.source_limit:
            decision.held_sources[source] = t.rate
    if decision.held_sources:
        decision.reason = "holding " + ", ".join(
            f"{s} ({r:.1%})" for s, r in decision.held_sources.items()
        ) + f", above the {settings.source_limit:.0%} per-source limit"
    return decision


def held_error(source: str, rate: float) -> str:
    return f"{HELD_PREFIX} {source} bounce rate {rate:.1%}; sends again once it recovers"


def summary(decision: Decision, settings: Settings | None = None) -> dict:
    """The breaker's state for the dashboard (plain JSON)."""
    settings = settings or Settings()
    w = decision.window
    return {
        "window_days": w.days,
        "sent": w.overall.sent,
        "bounced": w.overall.bounced,
        "rate": w.overall.rate,
        "paused": decision.paused,
        "held_sources": [{"source": s, "rate": r} for s, r in decision.held_sources.items()],
        "reason": decision.reason,
        "pause_rate": settings.pause_rate,
        "min_sends": settings.min_sends,
        "source_limit": settings.source_limit,
        "by_source": [
            {"source": s, "sent": t.sent, "bounced": t.bounced, "rate": t.rate}
            for s, t in sorted(w.by_source.items(), key=lambda kv: -kv[1].sent)
        ],
    }


def pause_alert_due(history: list[dict], today: date, window_days: int) -> bool:
    """Email the board once per pause. A pause can't outlast its window without
    new bounces, so one alert per window length is "once"."""
    since = today - timedelta(days=window_days)
    for row in history:
        if _s(row, "reminder_type") != PAUSE_LEDGER_TYPE:
            continue
        at = _parse_dt(_s(row, "sent_at"))
        if at is not None and at.date() > since:
            return False
    return True


# Row written to the Reminders ledger when the pause alert goes out.
PAUSE_LEDGER_EMAIL = "(bounce circuit breaker)"
PAUSE_LEDGER_TYPE = "bounce_pause"


def held_count(drafts: list[dict]) -> int:
    """Unsent drafts the breaker is currently holding back."""
    return sum(
        1 for d in drafts
        if _s(d, "send_error").lower().startswith(HELD_PREFIX) and not _s(d, "sent_at")
    )
