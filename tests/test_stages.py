"""Issue #53: conversation stages after the first reply. Fake Sheets only."""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock

from src import stages
from src.sheets import HOT_LEADS_HEADERS, STAGE_HISTORY_HEADERS, SheetClient
from src.stages import detect_changes, pipeline_metrics, sync_stages

NOW = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)


def hot(email, stage="", flagged="2026-11-01T15:00:00+00:00", updated="", company="Acme", owner=""):
    return {"email": email, "stage": stage, "flagged_at": flagged, "stage_updated_at": updated,
            "company": company, "owner": owner}


def apply(rows, history, changes):
    """What the Sheet looks like after sync_stages writes `changes`."""
    by_row = dict(rows)
    for row_idx, cells in changes.row_updates.items():
        by_row[row_idx] = {**by_row[row_idx], **cells}
    history = history + [dict(zip(STAGE_HISTORY_HEADERS, r)) for r in changes.history_rows]
    return sorted(by_row.items()), history


# ---- detection ----

def test_blank_stage_is_backfilled_as_replied_at_flag_time():
    rows = [(2, hot("a@example.com"))]
    ch = detect_changes(rows, [], NOW)
    assert ch.history_rows == [["a@example.com", "", "replied", "2026-11-01T15:00:00+00:00"]]
    assert ch.row_updates == {2: {"stage": "replied", "stage_updated_at": "2026-11-01T15:00:00+00:00"}}
    assert ch.signed == []


def test_change_is_logged_exactly_once():
    rows = [(2, hot("a@example.com", "replied", updated="2026-11-01T15:00:00+00:00"))]
    rows, history = apply(rows, [], detect_changes(rows, [], NOW))
    assert len(history) == 1
    # The board picks "call scheduled".
    rows = [(2, {**rows[0][1], "stage": "call scheduled"})]
    ch = detect_changes(rows, history, NOW)
    assert ch.history_rows == [["a@example.com", "replied", "call scheduled", "2026-11-20T15:00:00+00:00"]]
    assert ch.row_updates == {2: {"stage_updated_at": "2026-11-20T15:00:00+00:00"}}
    rows, history = apply(rows, history, ch)
    # Next run: nothing new.
    again = detect_changes(rows, history, NOW)
    assert again.history_rows == [] and again.row_updates == {} and again.signed == []


def test_signed_is_reported_once():
    history = [{"email": "a@example.com", "from": "", "to": "proposal sent", "at": "2026-11-10T00:00:00+00:00"}]
    rows = [(2, hot("a@example.com", "signed"))]
    ch = detect_changes(rows, history, NOW)
    assert ch.signed == ["a@example.com"]
    rows, history = apply(rows, history, ch)
    assert detect_changes(rows, history, NOW).signed == []


def test_lead_already_past_replied_when_tracking_starts():
    rows = [(2, hot("a@example.com", "Call Held", updated="2026-11-05T10:00:00+00:00"))]
    ch = detect_changes(rows, [], NOW)
    assert [r[1:3] for r in ch.history_rows] == [["", "replied"], ["replied", "call held"]]
    assert ch.row_updates == {2: {"stage": "call held"}}  # tidied to the dropdown value


def test_free_text_stage_is_reported_not_recorded():
    ch = detect_changes([(2, hot("a@example.com", "maybe?"))], [], NOW)
    assert ch.invalid == [(2, "maybe?")]
    assert ch.history_rows == []


# ---- sync against a fake Sheet ----

class FakeSheets:
    def __init__(self, hot_rows, history=()):
        self.hot_rows = hot_rows
        self.history = list(history)
        self.appended, self.cells, self.lead_updates = [], {}, None

    def get_hot_leads(self):
        return self.hot_rows

    def get_stage_history(self):
        return self.history

    def append_stage_history(self, rows):
        self.appended += rows

    def update_hot_lead_cells(self, updates):
        self.cells.update(updates)

    def bulk_update_leads(self, updates):
        self.lead_updates = updates


def test_sync_signed_closes_the_lead():
    history = [{"email": "a@example.com", "from": "", "to": "proposal sent", "at": "2026-11-10T00:00:00+00:00"}]
    sheets = FakeSheets([hot("a@example.com", "signed")], history)
    sync_stages(sheets, now=NOW)
    assert sheets.appended == [["a@example.com", "proposal sent", "signed", "2026-11-20T15:00:00+00:00"]]
    assert sheets.cells == {2: {"stage_updated_at": "2026-11-20T15:00:00+00:00"}}
    assert sheets.lead_updates == {"a@example.com": {"status": "closed"}}


def test_sync_dry_run_writes_nothing():
    sheets = FakeSheets([hot("a@example.com", "signed")])
    sync_stages(sheets, dry_run=True, now=NOW)
    assert sheets.appended == [] and sheets.cells == {} and sheets.lead_updates is None


# ---- bootstrap on an existing Sheet ----

class FakeWorksheet:
    def __init__(self, title, headers, sid):
        self.title, self.id = title, sid
        self.headers = list(headers)
        self.col_count = len(headers)

    def row_values(self, _):
        return list(self.headers)

    def add_cols(self, n):
        self.col_count += n

    def update(self, _range, values):
        assert len(values[0]) <= self.col_count, "header written past the grid"
        self.headers = list(values[0])


class FakeBook:
    def __init__(self, tabs):
        self.tabs = tabs
        self.requests = []

    def worksheets(self):
        return list(self.tabs.values())

    def worksheet(self, title):
        import gspread
        if title not in self.tabs:
            raise gspread.WorksheetNotFound(title)
        return self.tabs[title]

    def add_worksheet(self, title, rows, cols):
        ws = FakeWorksheet(title, [], len(self.tabs) + 1)
        ws.col_count = cols
        self.tabs[title] = ws
        return ws

    def batch_update(self, body):
        self.requests += body["requests"]


def test_bootstrap_adds_stage_columns_dropdown_and_history_tab():
    from src.sheets import TAB_HEADERS
    old_hot_headers = HOT_LEADS_HEADERS[: HOT_LEADS_HEADERS.index("brief")]  # before #55/#53
    tabs = {t: FakeWorksheet(t, h, i) for i, (t, h) in enumerate(TAB_HEADERS.items())
            if t not in ("Hot Leads", "Stage History")}
    tabs["Hot Leads"] = FakeWorksheet("Hot Leads", old_hot_headers, 99)
    client = object.__new__(SheetClient)
    client.book = FakeBook(tabs)
    client.bootstrap()

    hot_ws = client.book.tabs["Hot Leads"]
    assert hot_ws.headers == HOT_LEADS_HEADERS
    assert hot_ws.headers[: len(old_hot_headers)] == old_hot_headers  # existing columns unmoved
    assert client.book.tabs["Stage History"].headers == STAGE_HISTORY_HEADERS
    [req] = client.book.requests
    rule = req["setDataValidation"]
    assert rule["range"]["sheetId"] == 99
    assert rule["range"]["startColumnIndex"] == HOT_LEADS_HEADERS.index("stage")
    assert [v["userEnteredValue"] for v in rule["rule"]["condition"]["values"]] == stages.STAGES
    assert rule["rule"]["strict"] is True


def test_bootstrap_survives_a_dropdown_failure():
    from src.sheets import TAB_HEADERS
    tabs = {t: FakeWorksheet(t, h, i) for i, (t, h) in enumerate(TAB_HEADERS.items())}
    client = object.__new__(SheetClient)
    client.book = FakeBook(tabs)
    client.book.batch_update = MagicMock(side_effect=RuntimeError("no permission"))
    client.bootstrap()  # logs a warning, doesn't raise


# ---- metrics ----

def history_row(email, frm, to, at):
    return {"email": email, "from": frm, "to": to, "at": at}


def test_pipeline_funnel_medians_stalled_and_signed_breakdown():
    leads = [
        hot("a@x.com", "signed", company="A Co"),
        hot("b@x.com", "lost", company="B Co"),
        hot("c@x.com", "call scheduled", updated="2026-10-20T00:00:00+00:00", company="C Co", owner="pat"),
        hot("d@x.com", "replied", updated="2026-11-15T00:00:00+00:00", company="D Co"),
        hot("old@x.com", "signed", flagged="2025-01-01T00:00:00+00:00"),  # before the campaign
    ]
    history = [
        history_row("a@x.com", "", "replied", "2026-11-01T00:00:00+00:00"),
        history_row("a@x.com", "replied", "call scheduled", "2026-11-03T00:00:00+00:00"),
        history_row("a@x.com", "call scheduled", "proposal sent", "2026-11-09T00:00:00+00:00"),
        history_row("a@x.com", "proposal sent", "signed", "2026-11-19T00:00:00+00:00"),
        history_row("b@x.com", "", "replied", "2026-11-01T00:00:00+00:00"),
        history_row("b@x.com", "replied", "call scheduled", "2026-11-05T00:00:00+00:00"),
        history_row("b@x.com", "call scheduled", "lost", "2026-11-07T00:00:00+00:00"),
        history_row("c@x.com", "", "replied", "2026-10-15T00:00:00+00:00"),
        history_row("c@x.com", "replied", "call scheduled", "2026-10-20T00:00:00+00:00"),
    ]
    p = pipeline_metrics(leads, history, today=date(2026, 11, 20), start=date(2026, 10, 1),
                         template_of={"a@x.com": "business"}, source_of={"a@x.com": "alumni_input"})
    assert p["hot_leads"] == 4
    funnel = {f["stage"]: f for f in p["funnel"]}
    assert [funnel[s]["count"] for s in ("Replied", "Call", "Proposal", "Signed")] == [4, 3, 1, 1]
    assert funnel["Call"]["from_prev"] == 0.75
    assert funnel["Signed"]["from_prev"] == 1.0
    medians = {m["stage"]: m for m in p["median_days"]}
    assert medians["replied"]["median_days"] == 4.0  # a: 2 days, b: 4, c: 5 -> median 4
    assert medians["call scheduled"]["median_days"] == 4.0  # a: 6, b: 2
    assert medians["proposal sent"]["median_days"] == 10.0
    assert p["stalled"] == [{"company": "C Co", "stage": "call scheduled", "days": 31, "owner_set": True}]
    assert p["signed"] == 1
    assert p["signed_by_template"] == [{"label": "business", "count": 1}]
    assert p["signed_by_source"] == [{"label": "alumni_input", "count": 1}]


def test_pipeline_empty():
    p = pipeline_metrics([], [], today=date(2026, 11, 20))
    assert p["hot_leads"] == 0 and p["stalled"] == [] and p["median_days"] == []
    assert [f["count"] for f in p["funnel"]] == [0, 0, 0, 0]


def test_compute_and_dashboard_carry_the_pipeline():
    from src.metrics import compute
    m = compute(leads=[], drafts=[], alumni=[], hot_leads=[hot("a@x.com", "replied",
                flagged=datetime.now(timezone.utc).isoformat())], stage_history=[])
    assert m["pipeline"]["hot_leads"] == 1


def test_closed_stages_silence_reminders():
    from src.follow_through import due_reminders
    lead = {"email": "a@x.com", "flagged_at": "2026-11-01T15:00:00+00:00", "owner": "", "next_step": ""}
    today = date(2026, 11, 20)
    assert due_reminders([lead], [], [], today)  # unowned: reminded
    for stage in ("signed", "lost", "not now"):
        assert due_reminders([{**lead, "stage": stage}], [], [], today) == []
