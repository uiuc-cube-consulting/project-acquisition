"""Google Sheets data layer.

One workbook (env: SHEET_ID). Every tab `bootstrap()` creates, with its
header row, is listed in TAB_HEADERS below; the `Dashboard` tab is written
separately by dashboard.py. The key tabs:

  Leads        — every contact we've ever pulled in, with status
  Drafts       — pending + sent drafts; the `approved` checkbox is the gate
  Hot Leads    — auto-populated when a reply is classified positive
  Suppression  — emails we will never contact (unsubscribes, bounces, do-not-contact)

We keep one row per lead in `Leads` (deduped by lowercased email). Drafts
can have multiple rows per lead over time (initial + follow-up). Status
transitions live here, not in the source code, so the director can also
edit them by hand.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Iterable

import gspread
from google.oauth2.service_account import Credentials

from .companies import CompanyRegistry
from .env import env_int, env_str
from .models import Draft, Lead, LeadSource, LeadStatus

log = logging.getLogger(__name__)


class MissingLeadRowsError(RuntimeError):
    """The batch wrote matching Leads rows, but these addresses had no row."""

    def __init__(self, emails: set[str]):
        self.emails = emails
        super().__init__(f"No Leads row for: {', '.join(sorted(emails))}")


def retry_sheet_write(write):
    """Retry idempotent Sheets writes on quota errors, at most four attempts."""
    for attempt in range(4):
        try:
            return write()
        except gspread.exceptions.APIError as exc:
            if exc.response.status_code != 429 or attempt == 3:
                raise
            time.sleep(2 ** attempt)


SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

LEADS_HEADERS = [
    "date_added", "name", "title", "company", "email", "linkedin",
    "industry", "location", "company_stage", "is_uiuc_alum", "schools",
    "source", "score", "status", "sent_at", "replied_at",
    "last_follow_up_at", "thread_id", "message_id", "email_status",
]

DRAFTS_HEADERS = [
    "prepared_at", "lead_email", "template_used", "subject", "body",
    "approved", "sent_at", "send_error", "message_id",
    "is_follow_up", "in_reply_to", "send_attempts",
]

HOT_LEADS_HEADERS = [
    "flagged_at", "name", "company", "email", "linkedin",
    "reply_excerpt", "thread_link", "owner", "next_step", "next_touch",
    "brief",  # call-prep brief (src/brief.py)
    # Conversation stages (src/stages.py). New columns always go last, so
    # older rows keep their positions.
    "stage", "stage_updated_at", "lost_reason",
]

# Appended by `sync_stages` each time a Hot Lead's stage changes.
STAGE_HISTORY_HEADERS = ["email", "from", "to", "at"]

SUPPRESSION_HEADERS = ["email", "added_at", "reason"]

# Ledger for `remind`: one row per follow-through reminder sent, so the same
# item is nagged about at most once every two business days.
REMINDERS_HEADERS = ["lead_email", "reminder_type", "sent_at"]

# Free, manually-curated lead source. The team pastes prospective-client rows
# here and `prepare` reads them — the no-cost stand-in for Apollo discovery.
# Only name + email are required; the rest improves personalization.
PROSPECTS_HEADERS = [
    "name", "title", "company", "email", "linkedin",
    "industry", "location", "is_uiuc_alum",
]

# UIUC-alumni input tab. Paste alumni from LinkedIn's Alumni tool — name +
# company is enough (email is looked up via Apollo if blank). Every row here is
# treated as a UIUC alum and ranked first.
ALUMNI_HEADERS = [
    "name", "company", "linkedin", "title", "industry", "location", "email", "cube_member",
]

# What came back from the mailbox, one row per person (see replies.py). Rebuilt
# on every `replies` run — derived data, safe to delete.
REPLIES_HEADERS = [
    "received_at", "lead_email", "category", "classification",
    "subject", "snippet", "bounce_reason", "from_email", "reason",
    # Gmail thread, and when the prospect's message became the thread's latest
    # (blank once anyone else wrote after it). Read by `remind`.
    "thread_id", "waiting_since",
]

# One row per `prepare` run: how many email lookups we spent and how many
# actually resolved. This is what makes the Apollo find rate measurable rather
# than inferred.
# The running list of companies we've already contacted — one row per company.
# Written by `prepare`, read back as an exclusion set so we never pitch the same
# organization twice. Hand-adding a row here permanently blocks that company.
COMPANIES_HEADERS = [
    "company", "normalized", "domain", "first_contacted_at", "people_contacted", "source",
]

RUNS_HEADERS = [
    "run_at", "profile", "candidates_seen", "reveals_attempted", "emails_found",
    "alumni_attempted", "alumni_found", "leads_selected", "drafts_created",
    "drafts_failed",
    # Distinct exclusions loaded, rather than candidates rejected in this run.
    "cross_bot_sponsor_companies", "cross_bot_people",
]

TAB_HEADERS = {
    "Leads": LEADS_HEADERS,
    "Drafts": DRAFTS_HEADERS,
    "Hot Leads": HOT_LEADS_HEADERS,
    "Suppression": SUPPRESSION_HEADERS,
    "Reminders": REMINDERS_HEADERS,
    "Prospects": PROSPECTS_HEADERS,
    "Alumni": ALUMNI_HEADERS,
    "Replies": REPLIES_HEADERS,
    "Runs": RUNS_HEADERS,
    "Companies": COMPANIES_HEADERS,
    "Stage History": STAGE_HISTORY_HEADERS,
}


def load_service_account_info() -> dict:
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if raw:
        return json.loads(raw)
    path = env_str("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    with open(path) as f:
        return json.load(f)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SheetClient:
    def __init__(
        self,
        service_account_info: dict | None = None,
        sheet_id: str | None = None,
    ) -> None:
        info = service_account_info or load_service_account_info()
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
        self.gc = gspread.authorize(creds)
        self.sheet_id = sheet_id or os.environ["SHEET_ID"]
        self.book = self.gc.open_by_key(self.sheet_id)

    def fetch_sponsorship_exclusions(
        self, sheet_id: str | None = None,
    ) -> tuple[CompanyRegistry, set[str]]:
        """Read sponsor companies and lead emails using this service account.

        The optional workbook is read only: never bootstrap it or write its
        tabs. All sponsor statuses count; Leads contributes only person-level
        email exclusions, not company or domain exclusions. Read errors are
        left to the caller to handle.
        """
        sheet_id = (
            env_str("SPONSORSHIP_SHEET_ID", "") if sheet_id is None else sheet_id
        ).strip()
        companies = CompanyRegistry()
        emails: set[str] = set()
        if not sheet_id:
            return companies, emails

        book = self.gc.open_by_key(sheet_id)
        for row in book.worksheet("Sponsors").get_all_records():
            companies.claim(row.get("company"))
        for row in book.worksheet("Leads").get_all_records():
            email = str(row.get("email") or "").strip().lower()
            if email:
                emails.add(email)
        return companies, emails

    def ensure_headers(self, tab: str, exists: bool = True) -> None:
        """Create `tab` if needed and make its header row match TAB_HEADERS."""
        headers = TAB_HEADERS[tab]
        if not exists:
            ws = self.book.add_worksheet(title=tab, rows=1000, cols=len(headers))
        else:
            ws = self.book.worksheet(tab)
        current_headers = ws.row_values(1)
        if current_headers != headers:
            # Tabs were created exactly as wide as their headers, and a
            # header write past the last column fails with a grid error.
            if ws.col_count < len(headers):
                ws.add_cols(len(headers) - ws.col_count)
            ws.update("A1", [headers])

    def bootstrap(self) -> None:
        """Create any missing tabs + set the header row."""
        existing = {ws.title for ws in self.book.worksheets()}
        for tab in TAB_HEADERS:
            self.ensure_headers(tab, exists=tab in existing)
        try:
            self.set_stage_dropdown()
        except Exception as exc:  # a dropdown is a nicety; never fail prepare over it
            log.warning("Could not set the Hot Leads stage dropdown: %s", exc)
        # Drop "Sheet1" default if present
        if "Sheet1" in existing and len(existing) > 1:
            try:
                self.book.del_worksheet(self.book.worksheet("Sheet1"))
            except Exception:
                pass

    # ---------------- Prospects (free lead source) ----------------

    def fetch_prospect_leads(self) -> list[Lead]:
        """Read the 'Prospects' input tab into Lead records.

        A manually compiled list of prospective clients — the free stand-in for
        Apollo. Rows missing a name or a valid email are skipped. `is_uiuc_alum`
        accepts true/yes/1 (default false), so the drafter only adds the "fellow
        Illini" line when the row actually marks an alumnus.
        """
        try:
            ws = self.book.worksheet("Prospects")
        except gspread.WorksheetNotFound:
            log.info("No 'Prospects' tab found; skipping the manual lead source")
            return []

        now = datetime.now(timezone.utc)
        out: list[Lead] = []
        for row in ws.get_all_records():
            keyed = {str(k).lower().strip(): (v if v is not None else "") for k, v in row.items()}
            email = str(keyed.get("email", "")).strip()
            name = str(keyed.get("name", "")).strip()
            if not email or not name or "@" not in email:
                continue
            is_alum = str(keyed.get("is_uiuc_alum", "")).strip().lower() in ("true", "yes", "1", "y")
            out.append(Lead(
                name=name,
                title=str(keyed.get("title", "")).strip() or None,
                company=str(keyed.get("company", "")).strip() or "",
                email=email,
                linkedin=str(keyed.get("linkedin", "")).strip() or None,
                industry=str(keyed.get("industry", "")).strip() or None,
                location=str(keyed.get("location", "")).strip() or None,
                is_uiuc_alum=is_alum,
                schools=["University of Illinois Urbana-Champaign"] if is_alum else [],
                source=LeadSource.PROSPECTS_SHEET,
                date_added=now,
            ))
        log.info("Loaded %d leads from the Prospects tab", len(out))
        return out

    def fetch_alumni_targets(self) -> tuple[list[Lead], list[dict]]:
        """Read the 'Alumni' input tab. Every row is treated as a UIUC alum.

        Returns (ready_leads, contacts_to_enrich): rows that already have an
        email become Leads immediately; rows with just name + company are
        returned as dicts for Apollo to look up the email.
        """
        try:
            ws = self.book.worksheet("Alumni")
        except gspread.WorksheetNotFound:
            log.info("No 'Alumni' tab found; skipping the alumni source")
            return [], []

        now = datetime.now(timezone.utc)
        leads: list[Lead] = []
        contacts: list[dict] = []
        skipped = 0
        # start=2: row 1 is the header, so records line up with sheet row numbers.
        for sheet_row, row in enumerate(ws.get_all_records(), start=2):
            keyed = {str(k).lower().strip(): (v if v is not None else "") for k, v in row.items()}
            name = str(keyed.get("name", "")).strip()
            if not name:
                continue
            company = str(keyed.get("company", "")).strip()
            common = dict(
                name=name,
                company=company,
                linkedin=str(keyed.get("linkedin", "")).strip() or None,
                title=str(keyed.get("title", "")).strip() or None,
                industry=str(keyed.get("industry", "")).strip() or None,
                location=str(keyed.get("location", "")).strip() or None,
                is_cube_member=_truthy(keyed.get("cube_member")),
            )
            email = str(keyed.get("email", "")).strip()
            if email and "@" in email:
                leads.append(Lead(
                    **common,
                    email=email,
                    is_uiuc_alum=True,
                    schools=["University of Illinois Urbana-Champaign"],
                    source=LeadSource.ALUMNI_INPUT,
                    date_added=now,
                ))
            elif email:
                # Non-email marker (e.g. NOT_FOUND) written back on a prior run —
                # already looked up and unresolvable, so don't spend a credit again.
                skipped += 1
            elif company:  # name + company: look up the email (record the row to write back)
                contacts.append({**common, "_row": sheet_row})
        log.info("Alumni tab: %d with email, %d to look up, %d already-processed (skipped)",
                 len(leads), len(contacts), skipped)
        return leads, contacts

    NOT_FOUND_MARKER = "NOT_FOUND"

    def set_alumni_email(self, row_index: int, value: str) -> None:
        """Write the resolved email (or NOT_FOUND) back to an Alumni row so it's
        not looked up again on the next run."""
        ws = self.book.worksheet("Alumni")
        ws.update_cell(row_index, ALUMNI_HEADERS.index("email") + 1, value)

    # ---------------- Leads ----------------

    def get_known_emails(self) -> set[str]:
        ws = self.book.worksheet("Leads")
        col = ws.col_values(LEADS_HEADERS.index("email") + 1)[1:]
        return {e.strip().lower() for e in col if e.strip()}

    def get_known_linkedins(self) -> set[str]:
        """LinkedIn URLs already in the pipeline — used to dedup Apollo
        candidates *before* spending a credit to reveal their email."""
        ws = self.book.worksheet("Leads")
        col = ws.col_values(LEADS_HEADERS.index("linkedin") + 1)[1:]
        return {u.strip().lower() for u in col if u.strip()}

    def get_contacted_dates(self) -> dict[str, datetime]:
        ws = self.book.worksheet("Leads")
        rows = ws.get_all_records()
        out: dict[str, datetime] = {}
        for r in rows:
            sent = r.get("sent_at")
            email = (r.get("email") or "").strip().lower()
            if sent and email:
                try:
                    out[email] = datetime.fromisoformat(sent.replace("Z", "+00:00"))
                except ValueError:
                    pass
        return out

    def get_suppression_emails(self) -> set[str]:
        ws = self.book.worksheet("Suppression")
        col = ws.col_values(1)[1:]
        return {e.strip().lower() for e in col if e.strip()}

    def append_leads(self, leads: Iterable[Lead]) -> int:
        ws = self.book.worksheet("Leads")
        rows = [_lead_to_row(l) for l in leads]
        if not rows:
            return 0
        ws.append_rows(rows, value_input_option="USER_ENTERED")
        return len(rows)

    def update_lead_status(
        self,
        email: str,
        status: LeadStatus,
        **fields,
    ) -> None:
        ws = self.book.worksheet("Leads")
        records = ws.get_all_records()
        for i, row in enumerate(records, start=2):  # row 1 is header
            if (row.get("email") or "").strip().lower() == email.lower():
                updates = {"status": status.value, **fields}
                for k, v in updates.items():
                    if k not in LEADS_HEADERS:
                        continue
                    col_idx = LEADS_HEADERS.index(k) + 1
                    if isinstance(v, datetime):
                        v = v.isoformat(timespec="seconds")
                    ws.update_cell(i, col_idx, v if v is not None else "")
                return

    def bulk_update_leads(self, updates: dict[str, dict], *, require_all: bool = False) -> int:
        """Apply {email: {column: value}} to the Leads tab in ONE write.

        `update_lead_status` re-reads the whole tab and writes a cell at a time,
        which blows the API quota when a scan touches ~80 leads at once. This
        reads once and batches every cell into a single batch_update. With
        require_all, report absent rows after recording all matching rows.
        """
        if not updates:
            return 0
        ws = self.book.worksheet("Leads")
        records = ws.get_all_records()
        wanted = {e.strip().lower(): v for e, v in updates.items()}
        payload: list[dict] = []
        touched = 0
        matched = set()
        for i, row in enumerate(records, start=2):  # row 1 is the header
            email = str(row.get("email") or "").strip().lower()
            fields = wanted.get(email)
            if not fields:
                continue
            touched += 1
            matched.add(email)
            for key, value in fields.items():
                if key not in LEADS_HEADERS:
                    continue
                if isinstance(value, datetime):
                    value = value.isoformat(timespec="seconds")
                cell = gspread.utils.rowcol_to_a1(i, LEADS_HEADERS.index(key) + 1)
                payload.append({"range": f"Leads!{cell}", "values": [[value if value is not None else ""]]})
        if payload:
            retry_sheet_write(lambda: self.book.values_batch_update({
                "valueInputOption": "USER_ENTERED",
                "data": payload,
            }))
        if require_all and (missing := wanted.keys() - matched):
            raise MissingLeadRowsError(missing)
        return touched

    # ---------------- Replies (inbox scan) ----------------

    def replace_replies(self, records: Iterable) -> int:
        """Rewrite the `Replies` tab from a fresh scan. Derived data, so the tab
        is replaced wholesale rather than merged."""
        ws = self._ensure_tab("Replies")
        rows = [
            [
                r.received_at.isoformat(timespec="seconds"),
                r.lead_email,
                r.category,
                r.classification or "",
                r.subject,
                r.snippet,
                r.bounce_reason,
                r.from_email,
                r.classification_reason,
                r.thread_id,
                r.waiting_since.isoformat(timespec="seconds") if r.waiting_since else "",
            ]
            for r in records
        ]
        ws.clear()
        ws.update(range_name="A1", values=[REPLIES_HEADERS, *rows])
        return len(rows)

    # ---------------- Companies (one company, one conversation) ----------------

    def fetch_company_rows(self) -> list[dict]:
        """The `Companies` tab, or [] if it doesn't exist yet."""
        try:
            return self.book.worksheet("Companies").get_all_records()
        except gspread.WorksheetNotFound:
            return []

    def record_companies(self, entries: Iterable[dict]) -> int:
        """Append newly-contacted companies to the running list.

        Only rows whose `normalized` key isn't already present are added, so
        this is safe to call on every run.
        """
        ws = self._ensure_tab("Companies")
        existing = {
            str(r.get("normalized") or "").strip().lower()
            for r in ws.get_all_records()
        }
        rows = []
        for e in entries:
            key = str(e.get("normalized") or "").strip().lower()
            if not key or key in existing:
                continue
            existing.add(key)
            rows.append([
                e.get("company", ""), key, e.get("domain", ""),
                _now_iso(), e.get("people_contacted", 1), e.get("source", ""),
            ])
        if rows:
            ws.append_rows(rows, value_input_option="USER_ENTERED")
        return len(rows)

    # ---------------- Runs (sourcing telemetry) ----------------

    def log_run(self, **fields) -> None:
        """Append one row of per-run sourcing stats. Never raises — telemetry
        must not be able to fail a `prepare`."""
        try:
            ws = self._ensure_tab("Runs")
            ws.append_row(
                [fields.get(h, "") if h != "run_at" else _now_iso() for h in RUNS_HEADERS],
                value_input_option="USER_ENTERED",
            )
        except Exception as exc:
            log.warning("Run logging failed (non-fatal): %s", exc)

    def _ensure_tab(self, title: str):
        """Fetch a tab, creating it with its headers if it doesn't exist yet."""
        headers = TAB_HEADERS[title]
        try:
            return self.book.worksheet(title)
        except gspread.WorksheetNotFound:
            ws = self.book.add_worksheet(title=title, rows=1000, cols=max(len(headers), 8))
            ws.update(range_name="A1", values=[headers])
            return ws

    # ---------------- Drafts ----------------

    def append_drafts(self, drafts: Iterable[Draft]) -> list[int]:
        """Append drafts and return the Sheet row index of each new row."""
        ws = self.book.worksheet("Drafts")
        rows = [_draft_to_row(d) for d in drafts]
        if not rows:
            return []
        resp = ws.append_rows(rows, value_input_option="USER_ENTERED")
        updated_range = (resp or {}).get("updates", {}).get("updatedRange", "")
        start = _parse_start_row(updated_range)
        if start is None:
            # Fallback: assume they landed at the current tail of the sheet.
            start = len(ws.col_values(1)) - len(rows) + 1
        return list(range(start, start + len(rows)))

    def get_sent_emails(self) -> set[str]:
        """Emails already contacted (a send recorded in Drafts or Leads) — used to
        guard against re-emailing someone via a duplicate approved draft."""
        out: set[str] = set()
        for d in self.book.worksheet("Drafts").get_all_records():
            if str(d.get("sent_at", "")).strip() and d.get("lead_email"):
                out.add(str(d["lead_email"]).strip().lower())
        for lead in self.book.worksheet("Leads").get_all_records():
            if str(lead.get("sent_at", "")).strip() and lead.get("email"):
                out.add(str(lead["email"]).strip().lower())
        return out

    def drafts_activity_today(self) -> tuple[int, int]:
        """(initial drafts prepared, emails sent) so far today, Central time.
        Lets the several daily cron slots run `prepare` once and cap `send`
        per day — see schedule.py."""
        from .schedule import is_today_ct

        prepared = sent = 0
        for d in self.book.worksheet("Drafts").get_all_records():
            if is_today_ct(d.get("prepared_at")) and not _truthy(d.get("is_follow_up")):
                prepared += 1
            if is_today_ct(d.get("sent_at")):
                sent += 1
        return prepared, sent

    def list_approved_pending(self) -> list[tuple[int, Draft]]:
        """Returns (sheet_row_index, draft) for unsent, approved rows."""
        ws = self.book.worksheet("Drafts")
        records = ws.get_all_records()
        out: list[tuple[int, Draft]] = []
        max_attempts = max(1, env_int("MAX_SEND_ATTEMPTS", 3))
        for i, row in enumerate(records, start=2):
            error = str(row.get("send_error") or "").strip().lower()
            attempts = _send_attempts(row)
            if (error.startswith(("skipped:", "permanent:"))
                    or attempts >= max_attempts):
                continue
            if _truthy(row.get("approved")) and not row.get("sent_at"):
                out.append((i, _row_to_draft(row)))
        return out

    def bulk_update_drafts(self, updates: dict[int, dict]) -> None:
        """Record successes and errors together in one idempotent batch write."""
        payload = []
        for row, fields in updates.items():
            for key, value in fields.items():
                if isinstance(value, datetime):
                    value = value.isoformat(timespec="seconds")
                cell = gspread.utils.rowcol_to_a1(row, DRAFTS_HEADERS.index(key) + 1)
                payload.append({"range": f"Drafts!{cell}", "values": [[value]]})
        if payload:
            retry_sheet_write(lambda: self.book.values_batch_update({
                "valueInputOption": "RAW", "data": payload,
            }))

    def mark_draft_sent(self, row_index: int, message_id: str) -> None:
        ws = self.book.worksheet("Drafts")
        ws.update_cell(row_index, DRAFTS_HEADERS.index("sent_at") + 1, _now_iso())
        ws.update_cell(row_index, DRAFTS_HEADERS.index("message_id") + 1, message_id)

    def mark_draft_error(self, row_index: int, error: str) -> None:
        ws = self.book.worksheet("Drafts")
        row = ws.get_all_records()[row_index - 2]
        self.bulk_update_drafts({row_index: {
            "send_error": error[:500],
            "send_attempts": _send_attempts(row) + 1,
        }})

    def approve_draft_rows(self, row_indices: Iterable[int]) -> int:
        """Flip the `approved` cell to TRUE for the given Drafts rows."""
        ws = self.book.worksheet("Drafts")
        col = DRAFTS_HEADERS.index("approved") + 1
        count = 0
        for ri in row_indices:
            ws.update_cell(ri, col, "TRUE")
            count += 1
        return count

    def list_awaiting_follow_up(self, business_days: int = 3) -> list[dict]:
        """Leads sent >= N business days ago, not yet replied, not yet followed up."""
        ws = self.book.worksheet("Leads")
        rows = ws.get_all_records()
        out = []
        now = datetime.now(timezone.utc)
        for r in rows:
            if r.get("status") != LeadStatus.SENT.value:
                continue
            if r.get("last_follow_up_at"):
                continue
            sent = r.get("sent_at")
            if not sent:
                continue
            try:
                sent_dt = datetime.fromisoformat(sent.replace("Z", "+00:00"))
            except ValueError:
                continue
            if _business_days_between(sent_dt, now) >= business_days:
                out.append(r)
        return out

    # ---------------- Hot leads / Suppression ----------------

    def new_hot_leads(self, entries: Iterable[dict]) -> list[dict]:
        """The entries whose email isn't on `Hot Leads` yet, in one read."""
        ws = self._ensure_tab("Hot Leads")
        col = HOT_LEADS_HEADERS.index("email") + 1
        existing = {e.strip().lower() for e in ws.col_values(col)[1:]}
        new = []
        for e in entries:
            key = str(e.get("email") or "").strip().lower()
            if not key or key in existing:
                continue
            existing.add(key)
            new.append(e)
        return new

    def append_hot_leads(self, entries: list[dict]) -> None:
        """Append-only, so `owner` and `next_step` (filled in by the board) are
        never overwritten."""
        if entries:
            self._ensure_tab("Hot Leads").append_rows(
                [[_now_iso() if h in ("flagged_at", "stage_updated_at") and not e.get(h)
                  else e.get(h, "") for h in HOT_LEADS_HEADERS]
                 for e in entries],
                value_input_option="USER_ENTERED",
            )

    def set_stage_dropdown(self) -> None:
        """Data validation on Hot Leads `stage`: a dropdown of the stages, and
        typed values that aren't one are rejected. Idempotent."""
        from .stages import STAGES

        ws = self._ensure_tab("Hot Leads")
        col = HOT_LEADS_HEADERS.index("stage")
        self.book.batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": ws.id, "startRowIndex": 1,
                      "startColumnIndex": col, "endColumnIndex": col + 1},
            "rule": {
                "condition": {"type": "ONE_OF_LIST",
                              "values": [{"userEnteredValue": s} for s in STAGES]},
                "strict": True, "showCustomUi": True,
            },
        }}]})

    def get_stage_history(self) -> list[dict]:
        return self._ensure_tab("Stage History").get_all_records()

    def append_stage_history(self, rows: list[list[str]]) -> None:
        if rows:
            ws = self._ensure_tab("Stage History")
            retry_sheet_write(lambda: ws.append_rows(rows, value_input_option="RAW"))

    def update_hot_lead_cells(self, updates: dict[int, dict[str, str]]) -> None:
        """Write {sheet row: {column: value}} on Hot Leads in one batch."""
        payload = []
        for row, fields in updates.items():
            for key, value in fields.items():
                cell = gspread.utils.rowcol_to_a1(row, HOT_LEADS_HEADERS.index(key) + 1)
                payload.append({"range": f"'Hot Leads'!{cell}", "values": [[value]]})
        if payload:
            retry_sheet_write(lambda: self.book.values_batch_update({
                "valueInputOption": "RAW", "data": payload,
            }))

    def get_hot_leads(self) -> list[dict]:
        return self._ensure_tab("Hot Leads").get_all_records()

    def get_replies(self) -> list[dict]:
        return self._ensure_tab("Replies").get_all_records()

    def deliverability_rows(self) -> tuple[list[dict], list[dict], list[dict]]:
        """(Leads, Drafts, Replies) rows for the bounce circuit breaker."""
        def rows(tab: str) -> list[dict]:
            try:
                return self.book.worksheet(tab).get_all_records()
            except gspread.WorksheetNotFound:
                return []
        return rows("Leads"), rows("Drafts"), rows("Replies")

    def get_reminder_history(self) -> list[dict]:
        return self._ensure_tab("Reminders").get_all_records()

    def append_reminders(self, items: Iterable[tuple[str, str]]) -> None:
        """Log (lead_email, reminder_type) pairs as sent now, in one write."""
        rows = [[email, reason, _now_iso()] for email, reason in items]
        if rows:
            self._ensure_tab("Reminders").append_rows(rows, value_input_option="RAW")

    def add_suppressions(self, rows: Iterable[tuple[str, str]]) -> int:
        """Append (email, reason) rows not already on Suppression: one read, one
        write, whatever the count. Returns how many rows were added."""
        rows = [(e.strip().lower(), reason) for e, reason in rows if e and e.strip()]
        if not rows:
            return 0
        ws = self.book.worksheet("Suppression")
        existing = {e.strip().lower() for e in ws.col_values(1)[1:]}
        now = _now_iso()
        new = []
        for email, reason in rows:
            if email not in existing:
                existing.add(email)
                new.append([email, now, reason])
        if new:
            retry_sheet_write(lambda: ws.append_rows(new, value_input_option="RAW"))
        return len(new)

    def add_suppression(self, email: str, reason: str) -> None:
        ws = self.book.worksheet("Suppression")
        existing = {e.strip().lower() for e in ws.col_values(1)[1:]}
        if email.lower() in existing:
            return
        ws.append_row([email.lower(), _now_iso(), reason], value_input_option="USER_ENTERED")


# --------- helpers ---------

def _lead_to_row(l: Lead) -> list:
    return [
        (l.date_added or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        l.name, l.title or "", l.company, l.email, l.linkedin or "",
        l.industry or "", l.location or "", l.company_stage or "",
        "TRUE" if l.is_uiuc_alum else "FALSE",
        "; ".join(l.schools), l.source, round(l.score, 2),
        l.status.value,
        l.sent_at.isoformat(timespec="seconds") if l.sent_at else "",
        l.replied_at.isoformat(timespec="seconds") if l.replied_at else "",
        l.last_follow_up_at.isoformat(timespec="seconds") if l.last_follow_up_at else "",
        l.thread_id or "", l.message_id or "", l.email_status or "",
    ]


def _send_attempts(row: dict) -> int:
    """Parse the Drafts `send_attempts` cell; blank or hand-edited junk counts as 0."""
    try:
        return max(0, int(str(row.get("send_attempts") or 0).strip() or 0))
    except ValueError:
        return 0


def _draft_to_row(d: Draft) -> list:
    return [
        d.prepared_at.isoformat(timespec="seconds"),
        d.lead_email, d.template_used.value, d.subject, d.body,
        # Normally starts unchecked and a human ticks it. With AUTO_APPROVE the
        # orchestrator sets Draft.approved itself and this writes TRUE, so the
        # send job picks the row up without anyone in the loop.
        "TRUE" if d.approved else "FALSE",
        d.sent_at.isoformat(timespec="seconds") if d.sent_at else "",
        d.send_error or "", d.message_id or "",
        "TRUE" if d.is_follow_up else "FALSE",
        d.in_reply_to or "", d.send_attempts,
    ]


def _row_to_draft(row: dict) -> Draft:
    from .models import TemplateType
    return Draft(
        lead_email=row["lead_email"],
        prepared_at=datetime.fromisoformat(str(row["prepared_at"]).replace("Z", "+00:00")),
        template_used=TemplateType(row["template_used"]),
        subject=row["subject"],
        body=row["body"],
        approved=_truthy(row.get("approved")),
        is_follow_up=_truthy(row.get("is_follow_up")),
        in_reply_to=row.get("in_reply_to") or None,
        message_id=row.get("message_id") or None,
        send_error=row.get("send_error") or None,
        send_attempts=_send_attempts(row),
    )


def _parse_start_row(updated_range: str) -> int | None:
    """Pull the first row number out of an A1 range like 'Drafts!A10:K12'."""
    import re

    m = re.search(r"![A-Z]+(\d+)", updated_range or "")
    return int(m.group(1)) if m else None


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("true", "yes", "y", "1", "✓", "checked")


def _business_days_between(a: datetime, b: datetime) -> int:
    days = 0
    cur = a.date()
    end = b.date()
    while cur < end:
        cur = cur.fromordinal(cur.toordinal() + 1)
        if cur.weekday() < 5:
            days += 1
    return days
