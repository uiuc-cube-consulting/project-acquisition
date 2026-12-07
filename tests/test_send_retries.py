"""Issue #52 regression tests, using only fake sheets and SMTP errors."""
import smtplib
from unittest.mock import MagicMock

import pytest

from src.gmail_send import is_permanent_recipient_error
from src.models import Draft, TemplateType
from src.sheets import DRAFTS_HEADERS, SheetClient, _draft_to_row
from src import main, gmail_send


def row(**changes):
    return dict(prepared_at="2026-10-01T12:00:00+00:00",
                lead_email="pat@example.com", template_used="business",
                subject="Hello", body="Body", approved="TRUE", **changes)


def client(records):
    sheet = MagicMock()
    sheet.get_all_records.return_value = records
    book = MagicMock()
    book.worksheet.return_value = sheet
    result = object.__new__(SheetClient)
    result.book = book
    return result, sheet


@pytest.mark.parametrize("attempts,expected", [("", 1), (0, 1), (2, 1), (3, 0), (4, 0)])
def test_retry_limit(attempts, expected, monkeypatch):
    monkeypatch.setenv("MAX_SEND_ATTEMPTS", "3")
    sheets, _ = client([row(send_attempts=attempts)])
    assert len(sheets.list_approved_pending()) == expected


@pytest.mark.parametrize("error", ["skipped: suppressed", "skipped: duplicate",
                                  "permanent: invalid address"])
def test_final_errors_never_selected(error):
    sheets, _ = client([row(send_error=error)])
    assert sheets.list_approved_pending() == []


def test_custom_retry_limit(monkeypatch):
    monkeypatch.setenv("MAX_SEND_ATTEMPTS", "2")
    sheets, _ = client([row(send_attempts=2)])
    assert sheets.list_approved_pending() == []


def test_old_draft_round_trip():
    sheets, _ = client([row()])
    draft = sheets.list_approved_pending()[0][1]
    assert draft.send_attempts == 0
    assert len(_draft_to_row(draft)) == len(DRAFTS_HEADERS)


def test_bootstrap_extends_existing_tab_without_moving_columns():
    sheets, ws = client([])
    old_headers = DRAFTS_HEADERS[:-1]
    ws.title = "Drafts"
    ws.row_values.return_value = old_headers
    ws.col_count = len(old_headers)
    sheets.book.worksheets.return_value = [ws]
    sheets.book.add_worksheet.side_effect = lambda **kwargs: MagicMock(col_count=kwargs["cols"])
    sheets.bootstrap()
    ws.add_cols.assert_called_once_with(1)
    ws.update.assert_called_once_with("A1", [DRAFTS_HEADERS])
    assert DRAFTS_HEADERS[:-1] == old_headers


@pytest.mark.parametrize("error,permanent", [
    (smtplib.SMTPRecipientsRefused({"pat@example.com": (550, b"Rejected")}), True),
    (smtplib.SMTPRecipientsRefused({"pat@example.com": (450, b"Try later")}), False),
    (smtplib.SMTPAuthenticationError(535, b"Auth failed"), False),
    (TimeoutError("timeout"), False),
    (ValueError("invalid address"), True),
])
def test_only_permanent_recipient_failures_are_final(error, permanent):
    assert is_permanent_recipient_error(error) is permanent


@pytest.mark.parametrize("permanent", [False, True])
def test_send_records_failed_attempt_and_summary(monkeypatch, permanent):
    sheets, _ = client([])
    sheets.sheet_id = "fake-sheet"
    draft = Draft(lead_email="pat@example.com", prepared_at="2026-10-01T12:00:00Z",
                  template_used=TemplateType.BUSINESS, subject="Hello", body="Body",
                  approved=True, send_attempts=0 if permanent else 2)
    sheets.drafts_activity_today = lambda: (0, 0)
    sheets.ensure_headers = MagicMock()
    sheets.list_approved_pending = lambda: [(2, draft)]
    sheets.get_sent_emails = lambda: set()
    sheets.get_suppression_emails = lambda: set()
    sheets.bulk_update_drafts = MagicMock()
    sheets.bulk_update_leads = MagicMock()
    sender = MagicMock()
    sender.send.side_effect = (smtplib.SMTPRecipientsRefused(
        {"pat@example.com": (550, b"Rejected")}) if permanent else TimeoutError())
    monkeypatch.setenv("MAX_SEND_ATTEMPTS", "3")
    monkeypatch.setattr(main, "SheetClient", lambda: sheets)
    monkeypatch.setattr(gmail_send, "GmailSender", lambda: sender)
    summary = MagicMock()
    monkeypatch.setattr(main, "send_daily_summary", summary)
    monkeypatch.setattr(main, "_refresh_dashboard", lambda _: None)
    assert main.cmd_send(dry_run=False, force=True) == 0
    update = sheets.bulk_update_drafts.call_args.args[0][2]
    assert update["send_attempts"] == (1 if permanent else 3)
    assert update["send_error"].startswith("permanent:") is permanent
    if not permanent:
        assert summary.call_args.kwargs["gave_up"] == 1


def test_send_attempts_cell_tolerates_junk():
    from src.sheets import _send_attempts
    assert _send_attempts({"send_attempts": "abc"}) == 0
    assert _send_attempts({"send_attempts": " 2 "}) == 2
    assert _send_attempts({}) == 0


def test_send_widens_drafts_tab_before_writing(monkeypatch):
    calls = []
    sheets = object.__new__(SheetClient)
    sheets.ensure_headers = lambda tab: calls.append(tab)
    sheets.drafts_activity_today = lambda: (0, 0)
    sheets.list_approved_pending = lambda: []
    sheets.get_sent_emails = lambda: set()
    sheets.get_suppression_emails = lambda: set()
    sheets.bulk_update_drafts = MagicMock()
    sheets.bulk_update_leads = MagicMock()
    monkeypatch.setattr(main, "SheetClient", lambda: sheets)
    monkeypatch.setattr(gmail_send, "GmailSender", lambda: MagicMock())
    monkeypatch.setattr(main, "_refresh_dashboard", lambda _: None)
    main.cmd_send(dry_run=False, force=True)
    assert calls == ["Drafts"]
