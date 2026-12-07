"""Issue #16: bounces and unsubscribe replies reach the Suppression tab.

No IMAP and no Gemini: scan_mailbox is replaced with fixed ReplyRecords and
classify=False, and `sheets` is a small fake that records what was written.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import replies
from src.replies import (
    BOUNCE, HUMAN, ReplyRecord, ScanResult, looks_like_unsubscribe, sync_replies,
)
from src.sheets import SheetClient

WHEN = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)


def record(email, category=HUMAN, snippet="", classification="", bounce_reason=""):
    return ReplyRecord(
        lead_email=email, category=category, received_at=WHEN, subject="Re: A project",
        snippet=snippet, from_email=email, bounce_reason=bounce_reason,
        classification=classification,
    )


class FakeSheets:
    sheet_id = "fake-sheet"

    def __init__(self):
        drafts = [{"lead_email": "x@example.com", "sent_at": "2026-11-01T15:00:00+00:00",
                   "message_id": "<m1@example.com>", "subject": "A project"}]
        tabs = {"Drafts": drafts, "Leads": []}
        self.book = SimpleNamespace(worksheet=lambda name: SimpleNamespace(
            get_all_records=lambda: tabs[name]))
        self.replies_written = None
        self.lead_updates = None
        self.suppressed: list = []

    def replace_replies(self, records):
        self.replies_written = list(records)

    def bulk_update_leads(self, updates):
        self.lead_updates = updates
        return len(updates)

    def add_suppressions(self, rows):
        rows = list(rows)
        self.suppressed.extend(rows)
        return len(rows)

    def new_hot_leads(self, entries):
        return []

    def append_hot_leads(self, entries):
        raise AssertionError("no hot leads expected")


def run(monkeypatch, records, dry_run=False):
    monkeypatch.setattr(replies, "scan_mailbox", lambda **_: ScanResult(records=records, scanned=9))
    sheets = FakeSheets()
    sync_replies(sheets, classify=False, dry_run=dry_run)
    return sheets


def test_unsubscribe_reply_is_suppressed(monkeypatch):
    sheets = run(monkeypatch, [record("a@example.com", classification="unsubscribe",
                                      snippet="Not interested, take us off.")])
    assert sheets.suppressed == [("a@example.com", "unsubscribe reply")]


def test_bounce_is_suppressed_with_short_reason(monkeypatch):
    sheets = run(monkeypatch, [record("b@example.com", category=BOUNCE,
                                      bounce_reason="550 5.1.1 user unknown " * 10)])
    [(email, reason)] = sheets.suppressed
    assert email == "b@example.com"
    assert reason.startswith("hard bounce: 550 5.1.1 user unknown")
    assert len(reason) <= len("hard bounce: ") + 80


def test_positive_reply_is_not_suppressed(monkeypatch):
    sheets = run(monkeypatch, [record("c@example.com", classification="positive",
                                      snippet="Sure, happy to chat next week.")])
    assert sheets.suppressed == []


def test_dry_run_writes_nothing(monkeypatch):
    sheets = run(monkeypatch, [
        record("a@example.com", snippet="Unsubscribe"),
        record("b@example.com", category=BOUNCE, bounce_reason="550 no such user"),
    ], dry_run=True)
    assert sheets.suppressed == []
    assert sheets.replies_written is None
    assert sheets.lead_updates is None


def test_keyword_unsubscribe_without_gemini(monkeypatch):
    sheets = run(monkeypatch, [record("d@example.com", snippet="Please remove me from your list.")])
    assert sheets.suppressed == [("d@example.com", "unsubscribe reply")]
    assert sheets.replies_written[0].classification == "unsubscribe"


@pytest.mark.parametrize("text", [
    "unsubscribe",
    "Unsubscribe",
    "UNSUBSCRIBE!",
    "Unsubscribe Sent from my iPhone",
    "Please unsubscribe me.",
    "Remove me from your mailing list, thanks",
    "Hi Sujan, please remove me. Best, Pat",
    "Stop emailing me.",
    "Don’t contact me again.",
    "Take me off your list please",
    "Opt out",
    "Please unsubscribe. Pat Doe",
    "Remove me. Best regards, Pat",
])
def test_keyword_matches(text):
    assert looks_like_unsubscribe(text)


@pytest.mark.parametrize("text", [
    "",
    "We don't want to stop the conversation, let's set up a call.",
    "Unsubscribe me from the newsletter but I'd love to hear more about the project",
    "Thanks! Before I unsubscribe, can you send the packet?",
    "Happy to help. Please don't remove me from future updates.",
    "Interested. Stop by our office next week?",
    "Unsubscribe? No, let's talk next week",
    "Opt out of what? Send details",
    "Remove me. Actually let's talk",
    "Thanks, but stop emailing me is not what I meant",
])
def test_keyword_does_not_match(text):
    assert not looks_like_unsubscribe(text)


def test_add_suppressions_one_read_one_write_and_skips_listed():
    ws = MagicMock()
    ws.col_values.return_value = ["email", "already@example.com"]
    sheets = object.__new__(SheetClient)
    sheets.book = MagicMock()
    sheets.book.worksheet.return_value = ws
    added = sheets.add_suppressions([
        ("Already@example.com", "unsubscribe reply"),
        ("new@example.com", "hard bounce"),
        ("NEW@example.com ", "hard bounce"),  # same person twice in one run
    ])
    assert added == 1
    ws.col_values.assert_called_once_with(1)
    ws.append_rows.assert_called_once()
    [rows] = ws.append_rows.call_args.args
    assert [r[0] for r in rows] == ["new@example.com"]
    assert rows[0][2] == "hard bounce"


def test_add_suppressions_nothing_to_add_skips_sheet():
    sheets = object.__new__(SheetClient)
    sheets.book = MagicMock()
    assert sheets.add_suppressions([]) == 0
    sheets.book.worksheet.assert_not_called()
