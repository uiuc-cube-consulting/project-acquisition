"""Issue #35: the bounce-rate circuit breaker. Fake Sheet rows only, no network."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

from src import deliverability as dv
from src import gmail_send, main
from src.models import Draft, TemplateType

TODAY = date(2026, 11, 20)


def week(n_sent, n_bounced, source="tech_founders", days_ago=2, prefix=None, follow_up=False,
         base=TODAY):
    """n_sent initial sends `days_ago` days before `base`, the first n_bounced bounced."""
    prefix = prefix or source
    when = datetime.combine(base - timedelta(days=days_ago), datetime.min.time(),
                            tzinfo=timezone.utc).replace(hour=15)
    leads, drafts, replies = [], [], []
    for i in range(n_sent):
        email = f"{prefix}{i}@example.com"
        leads.append({"email": email, "source": source})
        drafts.append({"lead_email": email, "sent_at": when.isoformat(),
                       "is_follow_up": "TRUE" if follow_up else "FALSE"})
        if i < n_bounced:
            replies.append({"lead_email": email, "category": "bounce"})
    return leads, drafts, replies


def combine(*parts):
    return tuple(sum((p[i] for p in parts), []) for i in range(3))


def decide(rows, **settings):
    leads, drafts, replies = rows
    s = dv.Settings(**settings)
    return dv.decide(dv.bounce_window(leads, drafts, replies, days=s.window_days, today=TODAY), s)


def test_rate_math_including_zero_sends():
    w = dv.bounce_window([], [], [], today=TODAY)
    assert (w.overall.sent, w.overall.bounced, w.overall.rate) == (0, 0, None)
    w = dv.bounce_window(*week(40, 3), today=TODAY)
    assert w.overall.rate == 3 / 40
    assert w.by_source["tech_founders"].sent == 40


def test_twelve_percent_week_pauses():
    d = decide(week(100, 12))
    assert d.paused
    assert "12 of 100" in d.reason


def test_three_percent_week_does_not_pause():
    d = decide(week(100, 3))
    assert not d.paused and not d.held_sources


def test_two_of_ten_is_too_few_sends():
    d = decide(week(10, 2))
    assert not d.paused and not d.held_sources


def test_bad_source_is_held_while_good_sources_send():
    rows = combine(week(30, 6, source="alumni_input"), week(120, 1, source="tech_founders"))
    d = decide(rows)
    assert not d.paused  # 7 of 150 = 4.7%, under the 5% pause
    assert set(d.held_sources) == {"alumni_input"}
    assert d.held_sources["alumni_input"] == 0.2


def test_small_source_is_not_held():
    rows = combine(week(10, 3, source="alumni_input"), week(120, 1))
    assert decide(rows).held_sources == {}


def test_recovers_as_old_bounces_age_out():
    bad_old = week(100, 12, days_ago=13)
    assert decide(bad_old).paused
    # Same bounces, three days later: they're outside the 14-day window.
    rows = bad_old
    later = dv.bounce_window(*rows, days=14, today=TODAY + timedelta(days=3))
    assert not dv.decide(later).paused
    # And good new mail dilutes a bad stretch below the limit too.
    assert not decide(combine(week(60, 6, days_ago=10, prefix="old"),
                              week(100, 0, days_ago=1, prefix="new"))).paused


def test_follow_ups_and_unsent_and_repeat_drafts_are_ignored():
    leads, drafts, replies = week(60, 6)
    drafts += week(60, 0, follow_up=True)[1]               # follow-ups to the same people
    drafts += [{"lead_email": "x@example.com", "sent_at": ""}]  # never sent
    w = dv.bounce_window(leads, drafts, replies, today=TODAY)
    assert (w.overall.sent, w.overall.bounced) == (60, 6)


def test_leads_status_bounced_counts_without_a_replies_row():
    leads, drafts, _ = week(60, 0)
    for lead in leads[:6]:
        lead["status"] = "bounced"
    assert dv.bounce_window(leads, drafts, [], today=TODAY).overall.bounced == 6


def test_pause_alert_once_per_window():
    assert dv.pause_alert_due([], TODAY, 14)
    recent = [{"lead_email": dv.PAUSE_LEDGER_EMAIL, "reminder_type": dv.PAUSE_LEDGER_TYPE,
               "sent_at": "2026-11-18T15:00:00+00:00"}]
    assert not dv.pause_alert_due(recent, TODAY, 14)
    old = [{**recent[0], "sent_at": "2026-10-01T15:00:00+00:00"}]
    assert dv.pause_alert_due(old, TODAY, 14)
    other = [{**recent[0], "reminder_type": "Reply owed"}]
    assert dv.pause_alert_due(other, TODAY, 14)


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("BOUNCE_PAUSE_RATE", "0.03")
    monkeypatch.setenv("BOUNCE_MIN_SENDS", "20")
    s = dv.Settings.from_env()
    assert (s.pause_rate, s.min_sends, s.window_days) == (0.03, 20, 14)


# ---- send integration ----

def fake_send_sheets(rows, approved):
    sheets = MagicMock()
    sheets.sheet_id = "fake"
    sheets.drafts_activity_today.return_value = (0, 0)
    sheets.list_approved_pending.return_value = approved
    sheets.get_sent_emails.return_value = set()
    sheets.get_suppression_emails.return_value = set()
    sheets.deliverability_rows.return_value = rows
    sheets.get_reminder_history.return_value = []
    sheets.bulk_update_leads.return_value = 0
    return sheets


def draft(email, follow_up=False):
    return Draft(lead_email=email, prepared_at="2026-11-19T12:00:00Z",
                 template_used=TemplateType.BUSINESS, subject="Hi", body="Body",
                 approved=True, is_follow_up=follow_up)


NOW = datetime.now(timezone.utc).date()  # send measures against the real clock


def run_send(monkeypatch, sheets, force=False):
    monkeypatch.setattr(main, "in_send_window", lambda now: True)
    sender = MagicMock()
    sender.send.return_value = ("<id@example.com>", "thread")
    monkeypatch.setattr(main, "SheetClient", lambda: sheets)
    monkeypatch.setattr(gmail_send, "GmailSender", lambda: sender)
    monkeypatch.setattr(main, "send_daily_summary", MagicMock())
    monkeypatch.setattr(main, "_refresh_dashboard", lambda _: None)
    alert = MagicMock()
    monkeypatch.setattr("src.summary.send_bounce_pause_alert", alert)
    rc = main.cmd_send(dry_run=False, force=force)
    return rc, sender, alert


def test_send_pauses_and_alerts_once(monkeypatch):
    rows = week(100, 12, days_ago=1, base=NOW)
    sheets = fake_send_sheets(rows, [(2, draft("new@example.com"))])
    rc, sender, alert = run_send(monkeypatch, sheets)
    assert rc == 0
    sender.send.assert_not_called()
    alert.assert_called_once()
    sheets.append_reminders.assert_called_once_with([(dv.PAUSE_LEDGER_EMAIL, dv.PAUSE_LEDGER_TYPE)])


def test_force_overrides_the_breaker(monkeypatch):
    sheets = fake_send_sheets(week(100, 12, days_ago=1, base=NOW), [(2, draft("new@example.com"))])
    rc, sender, alert = run_send(monkeypatch, sheets, force=True)
    sender.send.assert_called_once()
    alert.assert_not_called()


def test_send_holds_bad_source_and_sends_the_rest(monkeypatch):
    rows = combine(week(30, 6, source="alumni_input", days_ago=1, base=NOW),
                   week(120, 1, source="tech_founders", days_ago=1, base=NOW))
    leads = rows[0] + [{"email": "alum@example.com", "source": "alumni_input"},
                       {"email": "founder@example.com", "source": "tech_founders"}]
    sheets = fake_send_sheets((leads, rows[1], rows[2]), [
        (2, draft("alum@example.com")),
        (3, draft("founder@example.com")),
        (4, draft("alumni_input0@example.com", follow_up=True)),  # follow-ups aren't held
    ])
    rc, sender, alert = run_send(monkeypatch, sheets)
    sent_to = [c.kwargs["to"] for c in sender.send.call_args_list]
    assert sent_to == ["founder@example.com", "alumni_input0@example.com"]
    updates = sheets.bulk_update_drafts.call_args.args[0]
    assert updates[2]["send_error"].startswith(dv.HELD_PREFIX)
    alert.assert_not_called()


def test_unreadable_sheet_does_not_stop_sending(monkeypatch):
    sheets = fake_send_sheets(None, [(2, draft("new@example.com"))])
    sheets.deliverability_rows.side_effect = RuntimeError("quota")
    rc, sender, _ = run_send(monkeypatch, sheets)
    sender.send.assert_called_once()


def test_held_drafts_are_retried_and_not_counted_as_failures():
    from src.metrics import compute
    from src.sheets import SheetClient
    drafts = [{"lead_email": "a@example.com", "approved": "TRUE", "sent_at": "",
               "send_error": dv.held_error("alumni_input", 0.2)}]
    m = compute(leads=[], drafts=drafts, alumni=[])
    assert m["quality"]["failed_sends"] == 0
    assert m["deliverability"]["breaker"]["held_drafts"] == 1
    sheets = object.__new__(SheetClient)
    sheets.book = MagicMock()
    sheets.book.worksheet.return_value.get_all_records.return_value = [
        {**drafts[0], "prepared_at": "2026-11-19T12:00:00Z", "template_used": "business",
         "subject": "Hi", "body": "Body"}]
    assert len(sheets.list_approved_pending()) == 1
