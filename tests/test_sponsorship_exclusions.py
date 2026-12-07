"""Read-only sponsorship exclusions, using fake Sheets and fictional data."""
from types import SimpleNamespace
from unittest.mock import Mock
from datetime import datetime, timezone
import logging
import socket

import pytest

from src import main, sheets
from src.companies import CompanyRegistry
from src.models import Draft, Lead, TemplateType
from src.sheets import SheetClient
from src.sourcing.apollo import Candidate
from src.sourcing.hunter import HunterClient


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


@pytest.fixture
def prepare_setup(monkeypatch):
    """Exercise the real prepare/selection flow with all services replaced."""
    for key in ("SPONSORSHIP_SHEET_ID", "HUNTER_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    # These fictional addresses share a domain; disable ordinary company
    # dedupe unless a test explicitly enables it.
    monkeypatch.setenv("COMPANY_DEDUPE", "0")
    monkeypatch.setenv("ENABLE_FOLLOW_UPS", "0")
    monkeypatch.setenv("DAILY_PREPARE_TARGET", "15")
    monkeypatch.setattr(main, "org_address_configured", lambda: True)
    monkeypatch.setattr(main, "configured_api_keys", lambda: False)
    monkeypatch.setattr(sheets, "load_service_account_info", lambda: {})
    monkeypatch.setattr(main, "fetch_alumni_leads", lambda _: [])
    monkeypatch.setattr(main, "_refresh_dashboard", Mock())
    client = Mock(spec=SheetClient)
    client.sheet_id = "outreach-test"
    client.book = FakeWorkbook([], [])
    client.get_suppression_emails.return_value = {"suppressed@example.com"}
    client.get_known_emails.return_value = {"known@example.com"}
    client.get_known_linkedins.return_value = set()
    client.get_contacted_dates.return_value = {}
    client.fetch_company_rows.return_value = []
    client.fetch_alumni_targets.return_value = ([], [])
    client.fetch_prospect_leads.return_value = [
        Lead(name="Sponsor Person", company="Acme Corporation", email="sponsor@example.com"),
        Lead(name="Other Bot Person", company="Otherco", email="person@example.com"),
        Lead(name="Eligible Person", company="Otherco", email="eligible@example.com"),
        Lead(name="Suppressed Person", company="Suppressedco", email="suppressed@example.com"),
        Lead(name="Known Person", company="Knownco", email="known@example.com"),
    ]
    monkeypatch.setattr(main, "SheetClient", Mock(return_value=client))
    scorer = Mock()
    scorer.is_excluded.return_value = (False, "")
    scorer.score.return_value = 1.0
    monkeypatch.setattr(main, "Scorer", Mock(return_value=scorer))
    drafting = Mock(side_effect=lambda leads, *_: [
        (lead, Draft(
            lead_email=lead.email, prepared_at=datetime.now(timezone.utc),
            template_used=TemplateType.BUSINESS, subject="Test subject", body="Test body",
        )) for lead in leads
    ])
    monkeypatch.setattr(main, "draft_for_leads", drafting)
    network = Mock(side_effect=AssertionError("Unexpected network access"))
    monkeypatch.setattr(socket.socket, "connect", network)
    yield client, drafting
    network.assert_not_called()


@pytest.mark.parametrize("dedupe", ["0", "1"])
def test_prepare_excludes_sponsors_and_emails_even_without_company_dedupe(
    prepare_setup, monkeypatch, dedupe,
):
    client, drafting = prepare_setup
    monkeypatch.setenv("SPONSORSHIP_SHEET_ID", "sponsorship-test")
    monkeypatch.setenv("COMPANY_DEDUPE", dedupe)
    sponsorship = client_for(FakeWorkbook(
        [{"company": "Acme Corp.", "status": "prospective"}],
        [{"email": " Person@EXAMPLE.COM "}],
    ))
    client.fetch_sponsorship_exclusions.side_effect = sponsorship.fetch_sponsorship_exclusions

    assert main.cmd_prepare(dry_run=False, force=True) == 0

    client.fetch_sponsorship_exclusions.assert_called_once_with()
    assert [lead.email for lead in drafting.call_args.args[0]] == ["eligible@example.com"]
    assert [lead.email for lead in client.append_leads.call_args.args[0]] == ["eligible@example.com"]
    assert [draft.lead_email for draft in client.append_drafts.call_args.args[0]] == ["eligible@example.com"]


@pytest.mark.parametrize("setting", [None, "", "   "])
def test_prepare_without_setting_preserves_existing_exclusions(
    prepare_setup, monkeypatch, setting,
):
    client, drafting = prepare_setup
    if setting is not None:
        monkeypatch.setenv("SPONSORSHIP_SHEET_ID", setting)

    assert main.cmd_prepare(dry_run=False, force=True) == 0

    client.fetch_sponsorship_exclusions.assert_not_called()
    assert client.log_run.call_args.kwargs["cross_bot_sponsor_companies"] == 0
    assert client.log_run.call_args.kwargs["cross_bot_people"] == 0
    assert [lead.email for lead in drafting.call_args.args[0]] == [
        "sponsor@example.com", "person@example.com", "eligible@example.com",
    ]


@pytest.mark.parametrize("failure_stage", ["open", "Sponsors", "Leads"])
def test_prepare_warns_and_continues_when_sponsorship_sheet_fails(
    prepare_setup, monkeypatch, caplog, failure_stage,
):
    client, drafting = prepare_setup
    monkeypatch.setenv("SPONSORSHIP_SHEET_ID", "unreadable-test")
    book = FakeWorkbook([{"company": "Acme Corp."}], [{"email": "person@example.com"}])
    sponsorship = client_for(book)
    if failure_stage == "open":
        sponsorship.gc.open_by_key.side_effect = RuntimeError("Workbook unavailable")
    else:
        book.tabs[failure_stage].get_all_records = Mock(side_effect=RuntimeError("Tab unavailable"))
    client.fetch_sponsorship_exclusions.side_effect = sponsorship.fetch_sponsorship_exclusions

    with caplog.at_level(logging.WARNING, logger="cube.main"):
        assert main.cmd_prepare(dry_run=False, force=True) == 0

    assert "Sponsorship Sheet could not be read" in caplog.text
    assert "continuing" in caplog.text
    assert client.log_run.call_args.kwargs["cross_bot_sponsor_companies"] == 0
    assert client.log_run.call_args.kwargs["cross_bot_people"] == 0
    assert [lead.email for lead in drafting.call_args.args[0]] == [
        "sponsor@example.com", "person@example.com", "eligible@example.com",
    ]


@pytest.mark.parametrize("populated", [False, True])
def test_prepare_logs_distinct_loaded_exclusions(prepare_setup, monkeypatch, caplog, populated):
    client, _ = prepare_setup
    monkeypatch.setenv("SPONSORSHIP_SHEET_ID", "sponsorship-test")
    sponsorship = client_for(FakeWorkbook(
        sponsors=[
            {"company": "Acme Corp."}, {"company": "Acme Corporation"},
            {"company": "Unseen Sponsor"}, {"company": "  "},
        ] if populated else [],
        leads=[
            {"email": "Person@EXAMPLE.COM"}, {"email": " person@example.com "},
            {"email": "unseen@example.com"}, {"email": "suppressed@example.com"},
            {"email": "  "},
        ] if populated else [],
    ))
    client.fetch_sponsorship_exclusions.side_effect = sponsorship.fetch_sponsorship_exclusions

    with caplog.at_level(logging.INFO, logger="cube.main"):
        assert main.cmd_prepare(dry_run=False, force=True) == 0

    companies, people = (2, 3) if populated else (0, 0)
    assert f"cross-bot: {companies} sponsor companies, {people} people excluded" in caplog.text
    assert client.log_run.call_args.kwargs["cross_bot_sponsor_companies"] == companies
    assert client.log_run.call_args.kwargs["cross_bot_people"] == people


def test_runs_schema_expands_existing_sheet_and_writes_counts():
    old_headers = [
        "run_at", "profile", "candidates_seen", "reveals_attempted", "emails_found",
        "alumni_attempted", "alumni_found", "leads_selected", "drafts_created", "drafts_failed",
    ]
    client = SheetClient.__new__(SheetClient)
    tabs = {}
    for title, headers in sheets.TAB_HEADERS.items():
        ws = Mock()
        ws.title = title
        ws.row_values.return_value = old_headers if title == "Runs" else headers
        ws.col_count = len(ws.row_values.return_value)
        tabs[title] = ws
    client.book = Mock()
    client.book.worksheets.return_value = list(tabs.values())
    client.book.worksheet.side_effect = tabs.__getitem__

    client.bootstrap()
    client.log_run(profile="test", drafts_created=4, cross_bot_sponsor_companies=2, cross_bot_people=3)

    runs = tabs["Runs"]
    runs.add_cols.assert_called_once_with(2)
    runs.update.assert_called_once_with("A1", [old_headers + [
        "cross_bot_sponsor_companies", "cross_bot_people",
    ]])
    row = runs.append_row.call_args.args[0]
    assert row[1] == "test"
    assert row[8] == 4
    assert row[-2:] == [2, 3]
    assert len(row) == len(sheets.RUNS_HEADERS)
    for title, ws in tabs.items():
        if title != "Runs":
            ws.update.assert_not_called()
    client.book.add_worksheet.assert_not_called()


@pytest.mark.parametrize("source", ["apollo", "hunter"])
def test_revealed_email_is_excluded_for_both_lookup_sources(monkeypatch, source):
    scorer = Mock()
    scorer.is_excluded.return_value = (False, "")
    revealed = Lead(name="Test Person", company="Otherco", email="person@example.com")
    apollo_reveal = Mock(return_value=[revealed])
    monkeypatch.setattr(main, "bulk_reveal", apollo_reveal)
    hunter = Mock()
    hunter.find_email.return_value = "person@example.com"
    selector = main._Selector(
        apollo=object() if source == "apollo" else None,
        hunter=hunter if source == "hunter" else None,
        sheets=Mock(), scorer=scorer, known=set(),
        suppression={"person@example.com"}, contacted={}, budget=10,
        sponsor_companies=CompanyRegistry(),
    )
    candidate = Candidate(
        person={}, source="test", enrich=False, name="Test Person",
        title=None, company="Otherco", industry=None, location=None,
        company_stage=None, linkedin="https://example.com/person",
        apollo_id="test", is_uiuc_alum=False,
    )

    assert selector.take([candidate], 1) == []
    if source == "apollo":
        apollo_reveal.assert_called_once()
    else:
        hunter.find_email.assert_called_once()


def test_sponsor_candidate_is_blocked_before_reveal(monkeypatch):
    reveal = Mock()
    monkeypatch.setattr(main, "bulk_reveal", reveal)
    selector = main._Selector(
        apollo=object(), sheets=Mock(), scorer=Mock(), known=set(),
        suppression=set(), contacted={}, budget=10,
        sponsor_companies=CompanyRegistry.from_rows([{"company": "Acme Corp."}]),
    )
    candidate = Candidate(
        person={}, source="test", enrich=False, name="Test Person",
        title=None, company="Acme Corporation", industry=None, location=None,
        company_stage=None, linkedin=None, apollo_id="test", is_uiuc_alum=False,
    )

    assert selector.take([candidate], 1) == []
    reveal.assert_not_called()


@pytest.mark.parametrize("needs_reveal", [False, True])
def test_selector_blocks_sponsor_company_in_ready_or_revealed_lead(monkeypatch, needs_reveal):
    """Also guard fallback leads and company names corrected by enrichment."""
    lead = Lead(name="Test Person", company="Acme Corporation", email="person@example.com")
    reveal = Mock(return_value=[lead])
    monkeypatch.setattr(main, "bulk_reveal", reveal)
    selector = main._Selector(
        apollo=object(), sheets=Mock(), scorer=Mock(), known=set(),
        suppression=set(), contacted={}, budget=10,
        sponsor_companies=CompanyRegistry.from_rows([{"company": "Acme Corp."}]),
    )
    item = Candidate(
        person={}, source="test", enrich=False, name="Test Person",
        title=None, company="Unknown Company", industry=None, location=None,
        company_stage=None, linkedin=None, apollo_id="test", is_uiuc_alum=False,
    ) if needs_reveal else lead

    assert selector.take([item], 1) == []
    if needs_reveal:
        reveal.assert_called_once()
    else:
        reveal.assert_not_called()


@pytest.mark.parametrize("dedupe", ["0", "1"])
@pytest.mark.parametrize("configured", [False, True])
def test_hunter_skips_sponsor_targets_before_spending_or_filling_slots(
    prepare_setup, monkeypatch, dedupe, configured,
):
    client, drafting = prepare_setup
    monkeypatch.setenv("COMPANY_DEDUPE", dedupe)
    monkeypatch.setenv("DAILY_PREPARE_TARGET", "1")
    monkeypatch.setenv("HUNTER_API_KEY", "test")
    if configured:
        monkeypatch.setenv("SPONSORSHIP_SHEET_ID", "test")
    client.fetch_prospect_leads.return_value = []
    client.fetch_sponsorship_exclusions.return_value = (
        CompanyRegistry.from_rows([{"company": "Acme Corp."}]), set(),
    )
    targets = {"companies": [
        {"name": "Acme Corporation", "domain": "sponsor.example.com"},
        {"name": "Eligible Company", "domain": "eligible.example.com"},
    ]}
    monkeypatch.setattr(main, "load_targets", lambda: targets)
    # Day two starts with the sponsor when both targets are present.
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(main, "datetime", clock)
    hunter = HunterClient(api_key="test", max_credits=1)
    monkeypatch.setattr(main, "HunterClient", lambda **_: hunter)
    monkeypatch.setattr(hunter, "can_spend", lambda: hunter.credits_used < 1)

    def answer(path, params):
        assert path == "domain-search"
        email = "eligible@example.com" if params["domain"] == "eligible.example.com" else "sponsor@example.com"
        return {"emails": [{
            "value": email, "first_name": "Test", "last_name": "Person", "confidence": 100,
        }]}

    lookup = Mock(side_effect=answer)
    monkeypatch.setattr(hunter, "_call", lookup)

    assert main.cmd_prepare(dry_run=False, force=True) == 0

    expected = "eligible" if configured else "sponsor"
    lookup.assert_called_once()
    assert lookup.call_args.args[1]["domain"] == f"{expected}.example.com"
    assert hunter.credits_used == 1
    assert [lead.email for lead in drafting.call_args.args[0]] == [f"{expected}@example.com"]
    assert [draft.lead_email for draft in client.append_drafts.call_args.args[0]] == [f"{expected}@example.com"]
    assert len(targets["companies"]) == 2  # Do not mutate the shared config.
