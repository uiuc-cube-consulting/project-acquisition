"""Inbox reply scanner (read-only IMAP).

The pipeline sends over SMTP and never reads mail, so nothing ever recorded what
came *back* — which made the reply rate look like zero when it isn't. This module
closes that loop: it reads the sending mailbox over IMAP with the same Gmail App
Password, matches each incoming message to a lead we emailed, and sorts it into
one of three buckets.

  bounce      the address doesn't exist / permanently rejects us. This is the
              real measure of how accurate the sourced emails are — a bounce
              means Apollo handed us a wrong address.
  auto_reply  out-of-office and other machine answers. The person exists and the
              mail landed, but they haven't actually read it yet.
  human       a person typed something back. This is the hit rate.

Human replies are then classified by Gemini into positive / neutral / negative /
unsubscribe so "21 replies" can be split into "who actually wants to talk".

Everything is written to the `Replies` tab (one row per person per category) and
mirrored onto the `Leads` tab (`status`, `replied_at`) so every downstream
consumer — the Sheet dashboard and the standalone HTML one — reads real numbers
without needing IMAP access.

Read-only by construction: the mailbox is opened with readonly=True, so this can
never delete, move, or mark anything in the inbox.

Setup: the same GMAIL_ADDRESS + GMAIL_APP_PASSWORD used for sending. IMAP must be
enabled on the account (Gmail → Settings → Forwarding and POP/IMAP).
"""
from __future__ import annotations

import email
import imaplib
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from urllib.parse import quote

from .env import env_str
from .models import LeadStatus, ReplyClass

log = logging.getLogger(__name__)

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
# "All Mail" rather than INBOX so archived replies still count.
MAILBOX = '"[Gmail]/All Mail"'

# Read per run via GEMINI_CLASSIFY_MODEL (see classify_sentiment), so a retired
# model can be swapped in settings instead of in code.
DEFAULT_CLASSIFY_MODEL = "gemini-3.5-flash-lite"

BOUNCE = "bounce"
AUTO_REPLY = "auto_reply"
HUMAN = "human"

# Ordered by how much they matter: a person who eventually typed a reply counts
# as a human reply even if they also auto-replied first.
CATEGORY_RANK = {HUMAN: 3, AUTO_REPLY: 2, BOUNCE: 1}

_BOUNCE_SENDER = re.compile(r"(mailer-daemon|postmaster|mail delivery)", re.I)
_AUTO_SUBJECT = re.compile(
    r"^\s*(automatic reply|auto[-\s]?reply|autoreply|out of (the )?office|"
    r"automatische|réponse automatique|respuesta automática)",
    re.I,
)
# Subject decorations both mail clients and gateways bolt on to our own subject.
_SUBJECT_PREFIX = re.compile(
    r"^\s*((re|fw|fwd|aw|sv|automatic reply|auto[-\s]?reply|out of (the )?office|"
    r"undeliverable|returned mail|delivery status notification)\s*:\s*|"
    r"\[(external|ext|e)\]\s*:?\s*|ext:\s*|\[external\]\s*)+",
    re.I,
)


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def normalize_subject(subject: str) -> str:
    """Strip Re:/Automatic reply:/[EXTERNAL] noise so a reply's subject can be
    compared against the subject we originally sent."""
    prev = None
    out = subject or ""
    while out != prev:
        prev = out
        out = _SUBJECT_PREFIX.sub("", out)
    return re.sub(r"\s+", " ", out).strip().lower()


@dataclass
class ReplyRecord:
    """One classified inbound message, already matched to a lead."""

    lead_email: str
    category: str
    received_at: datetime
    subject: str
    snippet: str
    from_email: str
    bounce_reason: str = ""
    classification: str = ""
    classification_reason: str = ""
    message_id: str = ""  # the reply's own Message-ID, for linking to it in Gmail
    thread_id: str = ""  # Gmail's X-GM-THRID for the conversation
    # When this person's message became the thread's latest, if nobody has
    # written since. None once we (or anyone else) replied after it.
    waiting_since: datetime | None = None


@dataclass
class ScanResult:
    records: list[ReplyRecord] = field(default_factory=list)
    scanned: int = 0
    unmatched: int = 0


# ---------------- message parsing ----------------

def _body_text(msg: Message) -> str:
    """Flatten the readable parts (including any delivery-status report)."""
    chunks: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype in ("text/plain", "message/delivery-status", "message/rfc822", "text/rfc822-headers"):
            try:
                payload = part.get_payload(decode=True)
            except Exception:
                continue
            if payload:
                chunks.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
            elif ctype == "message/delivery-status":
                # Some servers nest the status blocks as sub-Messages.
                for sub in part.get_payload() or []:
                    if isinstance(sub, Message):
                        chunks.append(str(sub))
    return "\n".join(chunks)


def _quoted_stripped(text: str) -> str:
    """Drop the quoted original so the snippet is what the person actually wrote."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if re.match(r"^\s*(on .{5,80}wrote:|from:\s|-{3,}\s*original message)", stripped, re.I):
            break
        lines.append(line)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def _bounce_details(body: str, msg: Message) -> tuple[str, str, bool]:
    """(failed_recipient, diagnostic, is_permanent) out of a delivery report.

    `Action: delayed` / a 4.x.x status is a *retry*, not a bounce — the mail may
    still land, so those are dropped rather than counted against deliverability.
    """
    recipient = ""
    m = re.search(r"(?:Final|Original)-Recipient:\s*rfc822;\s*<?([^\s>]+)", body, re.I)
    if m:
        recipient = m.group(1).strip().lower()
    if not recipient:
        failed = msg.get("X-Failed-Recipients")
        if failed:
            recipient = parseaddr(failed)[1].lower()

    action = ""
    m = re.search(r"^Action:\s*(\w+)", body, re.I | re.M)
    if m:
        action = m.group(1).lower()

    status = ""
    m = re.search(r"^Status:\s*([245])\.\d+\.\d+", body, re.I | re.M)
    if m:
        status = m.group(1)

    diagnostic = ""
    m = re.search(r"Diagnostic-Code:\s*[^;]*;\s*(.{0,200})", body, re.I | re.S)
    if m:
        diagnostic = re.sub(r"\s+", " ", m.group(1)).strip()
    if not diagnostic:
        m = re.search(r"\b(55\d[\s-][\d.]+[^\n]{0,120})", body)
        diagnostic = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""

    permanent = status == "5" or (action == "failed" and status != "4")
    if action == "delayed" or status == "4":
        permanent = False
    return recipient, diagnostic[:200], permanent


def classify_message(
    msg: Message,
    *,
    our_message_ids: set[str],
    sent_emails: set[str],
    sent_subjects: set[str],
    our_address: str,
) -> ReplyRecord | None:
    """Turn one raw message into a ReplyRecord, or None if it isn't a response
    to our outreach (newsletters, LinkedIn noise, our own sent copies)."""
    from_email = parseaddr(_decode(msg.get("From")))[1].lower()
    if not from_email or from_email == our_address.lower():
        return None

    subject = _decode(msg.get("Subject"))
    body = _body_text(msg)
    in_reply_to = (msg.get("In-Reply-To") or "").strip()
    references = (msg.get("References") or "").split()

    threaded = in_reply_to in our_message_ids or any(r in our_message_ids for r in references)
    subject_match = normalize_subject(subject) in sent_subjects

    is_bounce = bool(_BOUNCE_SENDER.search(from_email)) or msg.get_content_type() == "multipart/report"
    auto_header = " ".join(filter(None, [
        msg.get("Auto-Submitted", ""),
        msg.get("X-Autoreply", ""),
        msg.get("X-Autorespond", ""),
    ])).lower()
    is_auto = bool(_AUTO_SUBJECT.match(subject)) or "auto-replied" in auto_header or "auto-generated" in auto_header

    if is_bounce:
        recipient, diagnostic, permanent = _bounce_details(body, msg)
        if not recipient:
            # Last resort: an address in the report that we know we emailed.
            for candidate in re.findall(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+", body):
                if candidate.lower() in sent_emails:
                    recipient = candidate.lower()
                    break
        if not recipient or recipient not in sent_emails:
            return None
        if not permanent:
            return None  # transient delay — the message may still be delivered
        return ReplyRecord(
            lead_email=recipient,
            category=BOUNCE,
            received_at=_received_at(msg),
            subject=subject[:200],
            snippet="",
            from_email=from_email,
            bounce_reason=diagnostic,
        )

    # Non-bounce: it must tie back to something we sent.
    if not (threaded or subject_match or from_email in sent_emails):
        return None

    lead_email = from_email if from_email in sent_emails else ""
    if not lead_email:
        # Replied from a different address (alias, assistant, shared mailbox).
        # Keep it — it is still a response — attributed to the sending address.
        lead_email = from_email

    return ReplyRecord(
        lead_email=lead_email,
        category=AUTO_REPLY if is_auto else HUMAN,
        received_at=_received_at(msg),
        subject=subject[:200],
        snippet=_quoted_stripped(body)[:600],
        from_email=from_email,
        message_id=(msg.get("Message-ID") or "").strip(),
    )


def _maybe_related(
    head: Message,
    our_message_ids: set[str],
    sent_emails: set[str],
    sent_subjects: set[str],
    our_address: str,
) -> bool:
    """Cheap header-only pre-filter for `scan_mailbox` phase 1.

    Deliberately permissive — `classify_message` makes the real decision once it
    has the body. It only has to be right about what to *discard*.
    """
    from_email = parseaddr(_decode(head.get("From")))[1].lower()
    if not from_email or from_email == our_address.lower():
        return False
    if _BOUNCE_SENDER.search(from_email):
        return True  # bounce reports name their victim in the body, not the headers
    if from_email in sent_emails:
        return True
    if (head.get("In-Reply-To") or "").strip() in our_message_ids:
        return True
    if any(r in our_message_ids for r in (head.get("References") or "").split()):
        return True
    return normalize_subject(_decode(head.get("Subject"))) in sent_subjects


def _received_at(msg: Message) -> datetime:
    try:
        dt = parsedate_to_datetime(msg.get("Date")) # type: ignore
        if dt:
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    return datetime.now(timezone.utc)


# ---------------- IMAP ----------------

_FETCH_SEQ = re.compile(rb"^\s*(\d+)\s")
_FETCH_THRID = re.compile(rb"X-GM-THRID\s+(\d+)")


def _fetch_items(chunk: list) -> list[tuple[bytes, str, bytes]]:
    """(sequence number, Gmail thread id or "", literal) per message in an IMAP
    FETCH response. Gmail may report X-GM-THRID before or after the literal; in
    the second case imaplib leaves it in the bytes that follow the tuple."""
    out: list[list] = []
    for part in chunk:
        if isinstance(part, tuple):
            seq = _FETCH_SEQ.match(part[0])
            if not seq:
                continue
            thrid = _FETCH_THRID.search(part[0])
            out.append([seq.group(1), thrid.group(1).decode() if thrid else "", part[1]])
        elif isinstance(part, bytes) and out and not out[-1][1]:
            thrid = _FETCH_THRID.search(part)
            if thrid:
                out[-1][1] = thrid.group(1).decode()
    return [(seq, thrid, raw) for seq, thrid, raw in out]


def _note_latest(latest: dict[str, tuple[datetime, str]], thread_id: str, head: Message) -> None:
    """Keep the newest (date, sender) seen for each thread."""
    try:
        when = parsedate_to_datetime(head.get("Date"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return
    if when is None:
        return
    when = when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)
    sender = parseaddr(_decode(head.get("From")))[1].strip().lower()
    if thread_id not in latest or when > latest[thread_id][0]:
        latest[thread_id] = (when, sender)


def waiting_since(record: ReplyRecord, latest: dict[str, tuple[datetime, str]]) -> datetime | None:
    """When the ball landed in our court on this reply's thread, or None.

    It's waiting on us only if the newest message in the thread is from the
    person who replied. Anyone else writing after them (us from the outreach
    account, or a board member who CC'd it) means it was answered. Without a
    thread id we can't tell, so we say nothing rather than nag on a guess.
    """
    if record.category != HUMAN or not record.thread_id:
        return None
    last = latest.get(record.thread_id)
    if last is None:
        return None
    when, sender = last
    return when if sender == record.from_email.strip().lower() else None


def scan_mailbox(
    *,
    since: date,
    our_message_ids: set[str],
    sent_emails: set[str],
    sent_subjects: set[str],
    address: str | None = None,
    password: str | None = None,
    batch: int = 100,
) -> ScanResult:
    """Read the mailbox (read-only) and return every message that answers our
    outreach. Never mutates the mailbox."""
    address = address or os.environ["GMAIL_ADDRESS"]
    password = (password or os.environ["GMAIL_APP_PASSWORD"]).replace(" ", "")

    result = ScanResult()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        conn.login(address, password)
        conn.select(MAILBOX, readonly=True)
        typ, data = conn.search(None, f'(SINCE {since.strftime("%d-%b-%Y")})')
        if typ != "OK":
            raise RuntimeError(f"IMAP search failed: {typ}")
        ids = data[0].split()
        result.scanned = len(ids)
        log.info("Scanning %d messages since %s", len(ids), since)

        # Phase 1 — headers only. A mailbox is mostly newsletters and LinkedIn
        # noise; pulling every full body would make this a multi-minute job, so
        # we cheaply narrow to messages that could plausibly answer our outreach.
        # The same pass records who wrote last in each Gmail thread (X-GM-THRID),
        # which is how `remind` knows a reply is waiting on us. Our own replies
        # sit in [Gmail]/All Mail too, so they count without any extra fetch.
        candidates: list[bytes] = []
        thread_of: dict[bytes, str] = {}
        latest: dict[str, tuple[datetime, str]] = {}
        header_fields = (
            "(X-GM-THRID BODY.PEEK[HEADER.FIELDS "
            "(FROM DATE SUBJECT IN-REPLY-TO REFERENCES CONTENT-TYPE X-FAILED-RECIPIENTS)])"
        )
        for start in range(0, len(ids), batch):
            window = ids[start:start + batch]
            typ, chunk = conn.fetch(b",".join(window).decode(), header_fields)
            if typ != "OK":
                continue
            for seq, thread_id, raw in _fetch_items(chunk):
                try:
                    head = email.message_from_bytes(raw)
                except Exception:
                    continue
                if thread_id:
                    thread_of[seq] = thread_id
                    _note_latest(latest, thread_id, head)
                if _maybe_related(head, our_message_ids, sent_emails, sent_subjects, address):
                    candidates.append(seq)
        log.info("%d of %d messages look related; fetching those in full", len(candidates), len(ids))

        # Phase 2 — full bodies for the shortlist, where the real classification
        # happens (bounce reports only name the failed recipient in the body).
        for start in range(0, len(candidates), batch):
            seq_set = b",".join(candidates[start:start + batch]).decode()
            typ, chunk = conn.fetch(seq_set, "(BODY.PEEK[])")
            if typ != "OK":
                continue
            for seq, _, raw in _fetch_items(chunk):
                try:
                    msg = email.message_from_bytes(raw)
                    record = classify_message(
                        msg,
                        our_message_ids=our_message_ids,
                        sent_emails=sent_emails,
                        sent_subjects=sent_subjects,
                        our_address=address,
                    )
                except Exception as exc:  # one malformed message can't stop the scan
                    log.warning("Skipping unparseable message: %s", exc)
                    continue
                if record:
                    record.thread_id = thread_of.get(seq, "")
                    record.waiting_since = waiting_since(record, latest)
                    result.records.append(record)
                else:
                    result.unmatched += 1
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return result


# ---------------- sentiment ----------------

CLASSIFY_SYSTEM = """You label replies to a cold outreach email from CUBE Consulting,
a student consulting group at the University of Illinois asking companies to sponsor
a semester-long student consulting project.

Return JSON: {"classification": "...", "reason": "short phrase"}

classification is exactly one of:
  positive     — interested, wants a call/more info, asks a qualifying question,
                 or refers us to a specific colleague who can say yes
  neutral      — acknowledges without commitment ("will keep you in mind",
                 "circle back next year", forwarded internally with no answer)
  negative     — declines, not a fit, or wrong person with no referral
  unsubscribe  — asks us to stop emailing them, or to be removed from the list
  ooo          — an out-of-office / automated absence notice
Judge only what the sender wrote, not politeness."""


# A reply that is essentially just "unsubscribe" needs no model to label it,
# and catching it without Gemini means an unsubscribe is never lost to a missing
# key or a failed call. Kept strict on purpose: the phrase must open the reply
# and either end its sentence there or be nearly the whole reply, so "we don't
# want to stop the conversation" or "unsubscribe me from the newsletter but
# let's talk" never match.
_UNSUB_PHRASE = (
    r"(?:unsubscribe(?: me)?|opt(?: me)? out"
    r"|remove me(?: from (?:your|this|the) (?:mailing |email |distribution |contact )?list)?"
    r"|take me off (?:your|this|the) (?:mailing |email |distribution |contact )?list"
    r"|stop (?:emailing|e-mailing|contacting|messaging|sending emails to|sending) me"
    r"|(?:do not|don't|dont) (?:email|e-mail|contact|message) me(?: again)?"
    r"|no more emails)"
)
_UNSUB_START = re.compile(
    r"^(?:(?:hi|hello|hey|dear)\b[^,.!]{0,30}[,.!]\s*)?(?:please\s+)?"
    + _UNSUB_PHRASE + r"(?:,?\s+(?:please|thanks?|thank you))?",
    re.IGNORECASE,
)
# What may follow the phrase: nothing, a short sign-off, a phone's "Sent from
# my iPhone", or a bare name. Anything else ("Unsubscribe? No, let's talk")
# could change the meaning, so it is left for Gemini (or a person) to judge.
_SIGN_OFF = re.compile(
    r"^(?:thanks|thank you|thx|best|regards|best regards|kind regards|cheers|sincerely"
    r"|sent from my)\b", re.IGNORECASE,
)
_NAME = re.compile(r"^[A-Z][\w.'-]*(?: [A-Z][\w.'-]*){0,2}$")


def looks_like_unsubscribe(text: str) -> bool:
    """True when a reply is, in essence, only a request to stop emailing."""
    text = re.sub(r"\s+", " ", (text or "").replace("\u2019", "'")).strip()
    m = _UNSUB_START.match(text)
    if not m:
        return False
    rest = text[m.end():]
    if rest and rest[0].isalnum():
        return False  # the phrase runs on: "unsubscribe me from the newsletter but..."
    rest = rest.strip(" .!,;-")
    return (not rest or bool(_NAME.match(rest))
            or (bool(_SIGN_OFF.match(rest)) and len(rest.split()) <= 6))


def apply_unsubscribe_keywords(records: list[ReplyRecord]) -> int:
    """Label plain "unsubscribe" replies without Gemini. Returns how many changed."""
    changed = 0
    for r in records:
        if (r.category == HUMAN and r.classification != ReplyClass.UNSUBSCRIBE.value
                and looks_like_unsubscribe(r.snippet)):
            r.classification = ReplyClass.UNSUBSCRIBE.value
            r.classification_reason = "keyword: asked to unsubscribe"
            changed += 1
    return changed


def suppression_rows(records: list[ReplyRecord]) -> list[tuple[str, str]]:
    """(email, reason) for everyone who must never be emailed again: hard
    bounces (classify_message only marks permanent failures as bounces) and
    unsubscribe replies."""
    rows: list[tuple[str, str]] = []
    for r in records:
        if r.category == BOUNCE:
            reason = re.sub(r"\s+", " ", r.bounce_reason or "").strip()[:80]
            rows.append((r.lead_email, f"hard bounce: {reason}" if reason else "hard bounce"))
        elif r.category == HUMAN and r.classification == ReplyClass.UNSUBSCRIBE.value:
            rows.append((r.lead_email, "unsubscribe reply"))
    return rows


def classify_sentiment(records: list[ReplyRecord]) -> None:
    """Fill `classification` on human replies via Gemini. Best-effort: any
    failure leaves the record unclassified rather than failing the sync."""
    from .llm import generate_json

    if not os.environ.get("GEMINI_API_KEY"):
        log.info("GEMINI_API_KEY unset — skipping reply sentiment classification")
        return

    targets = [r for r in records if r.category == HUMAN and r.snippet]
    valid = {c.value for c in ReplyClass}
    model = env_str("GEMINI_CLASSIFY_MODEL", DEFAULT_CLASSIFY_MODEL)
    if targets:
        log.info("Classifying %d replies with %s", len(targets), model)
    for record in targets:
        try:
            out = generate_json(
                model=model,
                system=CLASSIFY_SYSTEM,
                prompt=f"Subject: {record.subject}\n\nReply:\n{record.snippet}",
                max_tokens=200,
            )
        except Exception as exc:
            log.warning("Classification failed for %s: %s", record.lead_email, exc)
            continue
        label = str(out.get("classification", "")).strip().lower()
        if label in valid:
            record.classification = label
            record.classification_reason = str(out.get("reason", ""))[:200]
    log.info("Classified %d human replies", sum(1 for r in targets if r.classification))


# ---------------- orchestration ----------------

def dedupe(records: list[ReplyRecord]) -> list[ReplyRecord]:
    """One row per person: a human reply outranks an auto-reply, which outranks a
    bounce. Keeps the earliest timestamp for the winning category."""
    best: dict[str, ReplyRecord] = {}
    for record in sorted(records, key=lambda r: r.received_at):
        current = best.get(record.lead_email)
        if current is None or CATEGORY_RANK[record.category] > CATEGORY_RANK[current.category]:
            best[record.lead_email] = record
    return sorted(best.values(), key=lambda r: r.received_at)


def gmail_link(message_id: str) -> str:
    """A link that opens the message in the sending account's Gmail."""
    if not message_id:
        return ""
    return f"https://mail.google.com/mail/u/0/#search/rfc822msgid:{quote(message_id.strip('<>'))}"


def _hot_lead_entries(records: list[ReplyRecord], leads: list[dict]) -> list[dict]:
    """A Hot Leads entry for every positive reply. `new_hot_leads` drops the
    ones already on the tab."""
    lead_by_email = {str(l.get("email", "")).strip().lower(): l for l in leads}
    entries = []
    for r in records:
        if r.category != HUMAN or r.classification != ReplyClass.POSITIVE.value:
            continue
        lead = lead_by_email.get(r.lead_email, {})
        entries.append({
            "name": str(lead.get("name", "")).strip(),
            "company": str(lead.get("company", "")).strip(),
            "email": r.lead_email,
            "linkedin": str(lead.get("linkedin", "")).strip(),
            "reply_excerpt": r.snippet[:500],
            "thread_link": gmail_link(r.message_id),
            "reason": r.classification_reason,
            "stage": "replied",  # see src/stages.py
        })
    return entries


def sync_replies(sheets, *, since: date | None = None, classify: bool = True,
                 dry_run: bool = False, sender=None) -> dict:
    """Scan the mailbox, then persist what came back to the Sheet.

    Writes the `Replies` tab (rebuilt each run — it's derived data) and updates
    each matched lead's `status` / `replied_at` on the `Leads` tab. Positive
    replies not yet on `Hot Leads` are added there, and the board gets one email
    listing them. Since only newly added rows are announced, a lead is announced
    once, ever.
    """
    drafts = sheets.book.worksheet("Drafts").get_all_records()
    leads = sheets.book.worksheet("Leads").get_all_records()

    our_message_ids = {
        str(d.get("message_id", "")).strip()
        for d in drafts if str(d.get("message_id", "")).strip()
    }
    sent_emails = {
        str(d.get("lead_email", "")).strip().lower()
        for d in drafts if str(d.get("sent_at", "")).strip() and d.get("lead_email")
    }
    sent_emails.update(
        str(l.get("email", "")).strip().lower()
        for l in leads if str(l.get("sent_at", "")).strip() and l.get("email")
    )
    sent_emails.discard("")
    sent_subjects = {
        normalize_subject(str(d.get("subject", "")))
        for d in drafts if str(d.get("sent_at", "")).strip() and d.get("subject")
    }
    sent_subjects.discard("")

    if since is None:
        sent_dates = []
        for d in drafts:
            raw = str(d.get("sent_at", "")).strip()
            if raw:
                try:
                    sent_dates.append(datetime.fromisoformat(raw.replace("Z", "+00:00")).date())
                except ValueError:
                    pass
        # A day of slack so a reply that beat the clock isn't missed.
        since = (min(sent_dates) - timedelta(days=1)) if sent_dates else (
            datetime.now(timezone.utc).date() - timedelta(days=90)
        )

    scan = scan_mailbox(
        since=since,
        our_message_ids=our_message_ids,
        sent_emails=sent_emails,
        sent_subjects=sent_subjects,
    )
    records = dedupe(scan.records)
    log.info(
        "Matched %d responses from %d scanned messages (%d human, %d auto, %d bounced)",
        len(records), scan.scanned,
        sum(1 for r in records if r.category == HUMAN),
        sum(1 for r in records if r.category == AUTO_REPLY),
        sum(1 for r in records if r.category == BOUNCE),
    )

    if classify:
        classify_sentiment(records)
    keyword_unsubs = apply_unsubscribe_keywords(records)
    if keyword_unsubs:
        log.info("Labeled %d replies 'unsubscribe' by keyword", keyword_unsubs)
    to_suppress = suppression_rows(records)

    if dry_run:
        for r in records:
            print(f"{r.category:11s} {r.classification or '-':11s} {r.lead_email:45s} {r.subject[:60]}")
        log.info("[DRY RUN] would add up to %d Suppression rows", len(to_suppress))
        return _summary(records, scan)

    sheets.replace_replies(records)

    # Mirror onto Leads so the status column tells the truth at a glance.
    updates: dict[str, dict] = {}
    for r in records:
        if r.category == BOUNCE:
            updates[r.lead_email] = {"status": LeadStatus.BOUNCED.value}
        elif r.category == HUMAN:
            updates[r.lead_email] = {
                "status": LeadStatus.HOT.value
                if r.classification == ReplyClass.POSITIVE.value
                else LeadStatus.REPLIED.value,
                "replied_at": r.received_at.isoformat(timespec="seconds"),
            }
        else:  # auto-reply: the mail landed, but they haven't answered yet
            continue
    changed = sheets.bulk_update_leads(updates)
    log.info("Updated %d lead rows from inbox scan", changed)

    # Suppression is the permanent do-not-contact list; Leads can be archived
    # between campaigns, so bounces and unsubscribes have to land here too.
    added = sheets.add_suppressions(to_suppress)
    log.info("Added %d Suppression rows (%d bounces/unsubscribes seen)", added, len(to_suppress))

    new_hot = sheets.new_hot_leads(_hot_lead_entries(records, leads))
    if new_hot:
        from .brief import build_brief, load_index
        from .summary import send_hot_lead_alert

        # A call-prep brief per lead, for the alert and the Hot Leads tab.
        # build_brief never raises; without Gemini it leaves out the AI part.
        index = load_index()
        lead_by_email = {str(l.get("email", "")).strip().lower(): l for l in leads}
        for entry in new_hot:
            entry["brief"] = build_brief(entry, lead_by_email.get(entry["email"], {}), index)
        try:
            sheets.ensure_headers("Hot Leads")  # adds the `brief` column to older tabs
        except Exception as exc:
            log.warning("Could not check the Hot Leads header row: %s", exc)

        # Alert before writing: the tab is what marks a lead as announced, so a
        # failed send leaves it off and the next scan tries again.
        send_hot_lead_alert(new_hot, sheet_id=sheets.sheet_id, sender=sender)
        sheets.append_hot_leads(new_hot)
    log.info("Added %d new hot leads", len(new_hot))

    # Record any stage the board changed on Hot Leads since the last run.
    try:
        from .stages import sync_stages

        sync_stages(sheets)
    except Exception as exc:
        log.warning("Stage sync failed (non-fatal): %s", exc)
    return _summary(records, scan)


def _summary(records: list[ReplyRecord], scan: ScanResult) -> dict:
    from collections import Counter

    return {
        "scanned": scan.scanned,
        "matched": len(records),
        "human": sum(1 for r in records if r.category == HUMAN),
        "auto_reply": sum(1 for r in records if r.category == AUTO_REPLY),
        "bounce": sum(1 for r in records if r.category == BOUNCE),
        "by_classification": dict(
            Counter(r.classification for r in records if r.classification)
        ),
    }
