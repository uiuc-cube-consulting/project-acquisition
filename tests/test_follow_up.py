"""Issue #38: safe follow-ups. Made-up leads, fixed dates, no network."""
from datetime import date
from unittest.mock import MagicMock

import pytest

from src import follow_up as fu
from src.follow_up import check_leads, stale_follow_ups

# Mon 2026-11-02 first send. 4 business days later is Fri 11-06.
SENT = "2026-11-02T15:00:00+00:00"


def lead(email="pat@acme.example.com", company="Acme", **kw):
    return {"email": email, "name": "Pat Doe", "company": company, "status": "sent",
            "sent_at": SENT, **kw}


def first(email="pat@acme.example.com", sent_at=SENT, msg="<orig-1@example.com>"):
    return {"lead_email": email, "sent_at": sent_at, "subject": "A spring project with Acme",
            "message_id": msg, "is_follow_up": "FALSE"}


def check(leads=None, drafts=None, replies=(), suppression=(), today=date(2026, 11, 6),
          blackouts=(), after=4):
    leads = [lead()] if leads is None else leads
    drafts = [first()] if drafts is None else drafts
    results = check_leads(leads, drafts, list(replies), set(suppression), today=today,
                          blackouts=blackouts, after_business_days=after)
    return {c.email: c for c in results}


def reason(**kw):
    c = check(**kw)["pat@acme.example.com"]
    return c.reason if not c.eligible else "ELIGIBLE"


def test_eligible_after_four_business_days():
    c = check()["pat@acme.example.com"]
    assert c.eligible
    assert c.original_subject == "A spring project with Acme"
    assert c.original_message_id == "<orig-1@example.com>"


def test_too_soon():
    assert reason(today=date(2026, 11, 5)) == "only 3 of 4 business days since the first email"


def test_weekend_does_not_count():
    # Thu 11-05 send; Fri, Mon, Tue, Wed = 4 business days -> eligible Wed 11-11, not Mon.
    d = [first(sent_at="2026-11-05T15:00:00+00:00")]
    l = [lead(sent_at="2026-11-05T15:00:00+00:00")]
    assert reason(leads=l, drafts=d, today=date(2026, 11, 9)) == "only 2 of 4 business days since the first email"
    assert reason(leads=l, drafts=d, today=date(2026, 11, 11)) == "ELIGIBLE"


def test_blackout_day_does_not_count():
    assert reason(blackouts={date(2026, 11, 4)}) == "only 3 of 4 business days since the first email"
    assert reason(blackouts={date(2026, 11, 4)}, today=date(2026, 11, 9)) == "ELIGIBLE"


def test_bounced():
    assert reason(replies=[{"lead_email": "pat@acme.example.com", "category": "bounce"}]) == "first email bounced"
    assert reason(leads=[lead(status="bounced")]) == "first email bounced"


def test_person_replied():
    assert reason(replies=[{"lead_email": "pat@acme.example.com", "category": "human",
                            "snippet": "Sounds interesting"}]) == "already replied"
    assert reason(leads=[lead(status="hot")]) == "already replied"


def test_someone_else_at_the_company_replied():
    leads = [lead(), lead(email="sam@acme.example.com")]
    drafts = [first(), first(email="sam@acme.example.com", msg="<orig-2@example.com>")]
    replies = [{"lead_email": "sam@acme.example.com", "category": "human", "snippet": "Let's talk"}]
    got = check(leads=leads, drafts=drafts, replies=replies)
    assert got["pat@acme.example.com"].reason == "someone at Acme already replied"


def test_company_match_uses_domain_too():
    leads = [lead(company="Acme Corp"), lead(email="sam@acme.example.com", company="ACME")]
    drafts = [first(), first(email="sam@acme.example.com", msg="<2@x>")]
    replies = [{"lead_email": "sam@acme.example.com", "category": "human", "snippet": "ok"}]
    assert not check(leads=leads, drafts=drafts, replies=replies)["pat@acme.example.com"].eligible


def test_free_mail_reply_does_not_block_other_gmail_leads():
    leads = [lead(email="pat@gmail.com", company="Acme"), lead(email="sam@gmail.com", company="Other")]
    drafts = [first(email="pat@gmail.com"), first(email="sam@gmail.com", msg="<2@x>")]
    replies = [{"lead_email": "sam@gmail.com", "category": "human", "snippet": "ok"}]
    assert check(leads=leads, drafts=drafts, replies=replies)["pat@gmail.com"].eligible


def test_suppressed():
    assert reason(suppression={"PAT@acme.example.com"}) == "on Suppression"


def test_unsubscribe_reply():
    assert reason(replies=[{"lead_email": "pat@acme.example.com", "category": "human",
                            "classification": "unsubscribe", "snippet": "no thanks"}]) == "asked to unsubscribe"
    assert reason(replies=[{"lead_email": "pat@acme.example.com", "category": "human",
                            "snippet": "Unsubscribe"}]) == "asked to unsubscribe"


def test_auto_reply_left_company():
    left = [{"lead_email": "pat@acme.example.com", "category": "auto_reply",
             "snippet": "Pat is no longer with Acme. Please contact info@acme.example.com."}]
    assert reason(replies=left) == "auto-reply says they left the company"
    ooo = [{"lead_email": "pat@acme.example.com", "category": "auto_reply",
            "snippet": "I'm out of the office until Monday."}]
    assert reason(replies=ooo) == "ELIGIBLE"  # an out-of-office alone is fine


def test_exactly_one_follow_up():
    queued = {"lead_email": "pat@acme.example.com", "is_follow_up": "TRUE", "sent_at": ""}
    assert reason(drafts=[first(), queued]) == "already followed up once"
    assert reason(leads=[lead(last_follow_up_at="2026-11-06T12:00:00+00:00")]) == "already followed up once"
    # An expired backlog draft doesn't count as the one follow-up.
    expired = {**queued, "send_error": fu.EXPIRED_ERROR}
    assert reason(drafts=[first(), expired]) == "ELIGIBLE"


def test_no_message_id():
    assert reason(drafts=[first(msg="")]) == "no Message-ID to thread onto"


def test_unsent_lead_is_not_checked():
    assert check(drafts=[{**first(), "sent_at": ""}]) == {}


def test_report_lists_follow_ups_and_reasons():
    leads = [lead(), lead(email="sam@b.example.com", company="B")]
    drafts = [first(), first(email="sam@b.example.com", sent_at="2026-11-05T15:00:00+00:00", msg="<2@x>")]
    text = fu.report(check_leads(leads, drafts, [], set(), today=date(2026, 11, 6)))
    assert "1 of 2 first emails would get a follow-up" in text
    assert "FOLLOW UP  pat@acme.example.com" in text
    assert "skip       sam@b.example.com" in text and "only N of N business days" in text


# ---- drafting ----

class FakeSheets:
    def __init__(self):
        tabs = {"Leads": [lead()], "Drafts": [first()]}
        self.book = MagicMock()
        self.book.worksheet.side_effect = lambda name: MagicMock(get_all_records=lambda: tabs[name])
        self.appended, self.lead_updates = [], None

    def get_replies(self):
        return []

    def get_suppression_emails(self):
        return set()

    def append_drafts(self, drafts):
        self.appended += drafts
        return list(range(10, 10 + len(drafts)))

    def bulk_update_leads(self, updates):
        self.lead_updates = updates


@pytest.fixture
def drafter(monkeypatch):
    monkeypatch.setenv("ORG_PHYSICAL_ADDRESS", "1 Example St")
    from src.draft import Drafter
    return object.__new__(Drafter)  # draft_follow_up needs no model


@pytest.mark.parametrize("auto_approve", [True, False])
def test_prepare_threads_approves_and_stamps(drafter, auto_approve):
    sheets = FakeSheets()
    out = fu.prepare_follow_ups(sheets, "Sam Sender", auto_approve=auto_approve,
                                today=date(2026, 11, 6), blackouts=set(), drafter=drafter,
                                after_business_days=4)
    [(row, d)] = out
    assert row == 10
    assert d.is_follow_up and d.approved is auto_approve
    assert d.subject == "Re: A spring project with Acme"
    assert d.in_reply_to == "<orig-1@example.com>"
    assert "unsubscribe" in d.body.lower()  # footer kept
    assert set(sheets.lead_updates) == {"pat@acme.example.com"}


def test_prepare_does_nothing_on_blackout_or_weekend(drafter):
    sheets = FakeSheets()
    assert fu.prepare_follow_ups(sheets, "S", auto_approve=True, today=date(2026, 11, 6),
                                 blackouts={date(2026, 11, 6)}, drafter=drafter) == []
    assert fu.prepare_follow_ups(sheets, "S", auto_approve=True, today=date(2026, 11, 7),
                                 blackouts=set(), drafter=drafter) == []
    assert sheets.appended == []


def test_threading_headers_on_the_outgoing_message():
    from src.gmail_send import build_message
    msg = build_message("pat@acme.example.com", "Re: A spring project with Acme", "Body",
                        in_reply_to="<orig-1@example.com>", from_addr="bot@example.com")
    assert msg["In-Reply-To"] == "<orig-1@example.com>"
    assert msg["References"] == "<orig-1@example.com>"
    assert msg["Subject"].startswith("Re: ")


def test_re_prefix_is_not_doubled(drafter):
    from src.models import Lead
    d = drafter.draft_follow_up(lead=Lead(name="Pat", email="pat@acme.example.com", company="Acme"),
                                original_message_id="<x>", sender_name="S", footer="",
                                original_subject="Re: Hello")
    assert d.subject == "Re: Hello"


# ---- send priority and cleanup ----

def test_send_mails_new_outreach_before_follow_ups(monkeypatch):
    from src import gmail_send, main
    from src.models import Draft, TemplateType

    def draft(email, follow_up):
        return Draft(lead_email=email, prepared_at="2026-11-06T12:00:00Z",
                     template_used=TemplateType.BUSINESS, subject="s", body="b",
                     approved=True, is_follow_up=follow_up)

    sheets = MagicMock()
    sheets.drafts_activity_today.return_value = (0, 0)
    sheets.list_approved_pending.return_value = [
        (2, draft("old1@example.com", True)), (3, draft("old2@example.com", True)),
        (4, draft("new1@example.com", False)), (5, draft("new2@example.com", False)),
    ]
    sheets.get_sent_emails.return_value = {"old1@example.com", "old2@example.com"}
    sheets.get_suppression_emails.return_value = set()
    sheets.bulk_update_leads.return_value = 0
    sender = MagicMock()
    sender.send.return_value = ("<id>", "t")
    monkeypatch.setenv("DAILY_SEND_CAP", "3")
    monkeypatch.setattr(main, "SheetClient", lambda: sheets)
    monkeypatch.setattr(gmail_send, "GmailSender", lambda: sender)
    monkeypatch.setattr(main, "send_daily_summary", MagicMock())
    monkeypatch.setattr(main, "_refresh_dashboard", lambda _: None)
    main.cmd_send(dry_run=False, force=True)
    sent_to = [c.kwargs["to"] for c in sender.send.call_args_list]
    assert sent_to == ["new1@example.com", "new2@example.com", "old1@example.com"]


def test_stale_follow_ups_only_old_unsent_unexpired():
    drafts = [
        {"is_follow_up": "TRUE", "prepared_at": "2026-09-01T12:00:00Z", "sent_at": ""},   # row 2: stale
        {"is_follow_up": "TRUE", "prepared_at": "2026-11-05T12:00:00Z", "sent_at": ""},   # 3: recent
        {"is_follow_up": "TRUE", "prepared_at": "2026-09-01T12:00:00Z", "sent_at": "x"},  # 4: sent
        {"is_follow_up": "FALSE", "prepared_at": "2026-09-01T12:00:00Z", "sent_at": ""},  # 5: initial
        {"is_follow_up": "TRUE", "prepared_at": "2026-09-01T12:00:00Z", "sent_at": "",
         "send_error": fu.EXPIRED_ERROR},                                                 # 6: done
    ]
    assert stale_follow_ups(drafts, today=date(2026, 11, 6)) == [2]


def test_expired_drafts_are_never_sent_and_leave_the_backlog_count():
    from src.metrics import compute
    from src.sheets import SheetClient
    row = {"lead_email": "a@example.com", "approved": "FALSE", "sent_at": "", "is_follow_up": "TRUE",
           "send_error": fu.EXPIRED_ERROR, "prepared_at": "2026-09-01T12:00:00Z",
           "template_used": "business", "subject": "s", "body": "b"}
    assert compute(leads=[], drafts=[row], alumni=[])["runway"]["stale_follow_up_drafts"] == 0
    sheets = object.__new__(SheetClient)
    sheets.book = MagicMock()
    sheets.book.worksheet.return_value.get_all_records.return_value = [{**row, "approved": "TRUE"}]
    assert sheets.list_approved_pending() == []
