"""Read-only sponsorship exclusions, using fake Sheets and fictional data."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.sheets import SheetClient


class FakeWorksheet:
    def __init__(self, rows):
        self.rows = rows

    def get_all_records(self):
        return self.rows


class FakeWorkbook:
    def __init__(self, sponsors, leads):
        self.tabs = {
            "Sponsors": FakeWorksheet(sponsors),
            "Leads": FakeWorksheet(leads),
        }

    def worksheet(self, name):
        return self.tabs[name]


def client_for(book):
    # Bypass authentication entirely. The fake workbook only exposes reads,
    # so attempts to bootstrap, create tabs or write cells fail the test.
    client = SheetClient.__new__(SheetClient)
    client.gc = SimpleNamespace(open_by_key=Mock(return_value=book))
    return client


def test_reads_all_sponsor_statuses_and_normalizes_exclusions(monkeypatch):
    monkeypatch.setenv("SPONSORSHIP_SHEET_ID", "  sponsorship-test  ")
    client = client_for(FakeWorkbook(
        sponsors=[
            {"company": "Acme Corp.", "status": "active"},
            {"company": "Acme Corporation", "status": "prospective"},
            {"company": "Otherco LLC", "status": "inactive"},
            {"company": "Thirdco", "status": ""},
            {"company": "  "}, {"company": None}, {},
        ],
        leads=[
            {"email": "  Person@EXAMPLE.COM  ", "company": "Lead Only LLC"},
            {"email": "person@example.com"},
            {"email": "second@example.com"},
            {"email": "  "}, {"email": None}, {},
        ],
    ))

    companies, emails = client.fetch_sponsorship_exclusions()

    client.gc.open_by_key.assert_called_once_with("sponsorship-test")
    assert len(companies) == 3
    assert companies.seen("Acme Corporation")
    assert companies.seen("Otherco")
    assert companies.seen("Thirdco")
    assert not companies.seen("Lead Only LLC")
    assert not companies.seen("Unrelated", "someone@example.com")
    assert companies.domains == set()
    assert emails == {"person@example.com", "second@example.com"}


@pytest.mark.parametrize("setting", [None, "", "   "])
def test_unset_setting_does_not_open_workbook(setting, monkeypatch):
    if setting is None:
        monkeypatch.delenv("SPONSORSHIP_SHEET_ID", raising=False)
    else:
        monkeypatch.setenv("SPONSORSHIP_SHEET_ID", setting)
    client = client_for(None)

    companies, emails = client.fetch_sponsorship_exclusions()

    assert len(companies) == 0
    assert emails == set()
    client.gc.open_by_key.assert_not_called()


def test_explicit_workbook_id_overrides_environment(monkeypatch):
    monkeypatch.setenv("SPONSORSHIP_SHEET_ID", "other-test-workbook")
    client = client_for(FakeWorkbook([], []))

    companies, emails = client.fetch_sponsorship_exclusions("explicit-test")

    client.gc.open_by_key.assert_called_once_with("explicit-test")
    assert len(companies) == 0
    assert emails == set()


def test_read_failure_is_propagated_to_caller():
    client = client_for(None)
    client.gc.open_by_key.side_effect = RuntimeError("Workbook unavailable")

    with pytest.raises(RuntimeError, match="Workbook unavailable"):
        client.fetch_sponsorship_exclusions("unavailable-test")
