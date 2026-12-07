"""Orchestrator CLI.

Commands, and the GitHub Actions workflows that run them:

  prepare  — 06:00 CT M-F (prepare.yml)
      1. Source leads: the Alumni/Prospects Sheet tabs plus Apollo discovery
         (DISCOVERY_PROFILES_PER_RUN breadth profiles, rotated daily)
      2. Dedupe against existing Leads, LinkedIn URLs and the suppression list
      3. Score, then fill THREE quotas — ALUMNI_TARGET_SHARE of the batch to UIUC
         alumni, ENTERPRISE_TARGET_SHARE to big well-known companies, the rest
         to other discovery. Apollo emails are revealed only for the leads
         actually selected. A quota that comes up short backfills the others.
      4. Draft the batch via Gemini (batched, see draft.py)
      5. Write Leads + Drafts, pre-approved when AUTO_APPROVE is set
      6. Log the run's sourcing stats to the `Runs` tab
      7. With ENABLE_FOLLOW_UPS=1, draft one follow-up for each eligible lead
         (follow_up.py)
      8. Refresh the Sheet's Dashboard tab

  send     — 10:00 CT M-F (send.yml)
      1. Read approved-but-unsent rows from Drafts
      2. Skip anyone already contacted (dedupe guard) and anyone suppressed
      3. Send each via Gmail SMTP, throttled, up to DAILY_SEND_CAP
      4. Update Leads.status -> sent, write message IDs
      5. Email a daily summary, then scan the inbox (`replies`)

  replies  — read-only IMAP scan: records replies, auto-replies and bounces
  remind   — email the board Hot Leads that need follow-through (runs after `replies` in send.yml)
  follow-ups — who would get a follow-up today, and why not (read-only);
               --expire-stale [--apply] retires the old unsent backlog
  report   — build the standalone HTML dashboard in dashboard/
  stats    — refresh the Sheet's Dashboard tab
  bootstrap— create the Sheet tabs + headers

`prepare --dry-run` uses fictional leads and never accesses Sheets or sourcing
services. Without GEMINI_API_KEY it renders templates offline; with a key it
uses Gemini. `send --dry-run` still requires Sheets and sender settings.
"""
from __future__ import annotations

import argparse
import itertools
import logging
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv

from .dashboard import write_dashboard
from .draft import draft_for_leads, draft_offline_for_leads, org_address_configured
from .follow_up import prepare_follow_ups
from .deliverability import held_error
from .models import Lead, LeadSource, LeadStatus
from .past_projects import PastProjectIndex
from .scoring import Scorer
from .sheets import MissingLeadRowsError, SheetClient
from .sourcing.apollo import (
    ApolloClient, ApolloRevealError, Candidate, bulk_reveal, candidate_from_contact, configured_api_keys, load_profiles,
    enterprise_profiles, pick_profiles_for_today, search_fresh_candidates,
)
from .sourcing.enterprise import enterprise_candidates, load_targets
from .sourcing.hunter import HunterClient
from .sourcing.cube_alumni import fetch_alumni_leads
from .summary import send_daily_summary
from .template import TemplateRouter
from .companies import CompanyRegistry, email_domain, normalize_company
from .env import env_flag, env_float, env_int, env_str
from .campaign import alumni_target_share, enterprise_target_share
from .schedule import blackout_reason, describe_send_window, in_send_window, now_ct
from .templates import unsubscribe_mailto

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
log = logging.getLogger("cube.main")


def _sender_identity() -> tuple[str, str]:
    return (
        env_str("SENDER_NAME", "Sujan Sriram"),
        env_str("SENDER_PHONE", "—"),
    )


def _alumni_share() -> float:
    """Fraction of each day's batch reserved for UIUC alumni (rest is discovery).

    Default 0.35: alumni still convert best, but the whole point of the Spring
    2027 push is breadth — founders, Chicago businesses and big companies. Retune via alumni_target_share in config/campaign.yaml.
    """
    return alumni_target_share()


def _auto_approve() -> bool:
    """Whether `prepare` should mark its drafts approved without a human.

    Off by default — the Sheet's `approved` column stays the gate. Turned on for
    the Spring 2027 campaign (AUTO_APPROVE=1 in the prepare workflow) so the
    daily batch goes out unattended. The send job's own guards still apply:
    the suppression list, the already-contacted dedupe, and DAILY_SEND_CAP.
    """
    return env_flag("AUTO_APPROVE")


def _company_dedupe() -> bool:
    """Whether to enforce one-company-one-conversation (COMPANY_DEDUPE, default on)."""
    return env_flag("COMPANY_DEDUPE", default=True)


def _enterprise_share() -> float:
    """Fraction of each day's batch reserved for big, well-known companies.

    Default 0.35. Without a reserved share the Illinois and startup scoring
    bonuses meant big companies only got through on leftover slots.
    """
    return enterprise_target_share()


def _discovery_profile_count() -> int:
    """How many Apollo breadth profiles to search per run."""
    return max(1, env_int("DISCOVERY_PROFILES_PER_RUN", 3))


def _reveal_budget(target: int) -> int:
    """Apollo reveals (1 credit each) allowed per prepare run.

    REVEAL_BUDGET_PER_LEAD (default 2) times the daily target: some reveals
    find no email and some resolve to an already-contacted domain, so filling
    the target takes more than one credit per lead.
    """
    return max(1, round(target * max(1.0, env_float("REVEAL_BUDGET_PER_LEAD", 2.0))))


class _Selector:
    """Walks a scored queue and takes the first N contactable leads.

    Apollo emails are revealed here and ONLY here — one credit per candidate —
    in bulk (10 per call) and only for people we are actually about to email.
    One instance is shared across the alumni and discovery queues so the reveal
    budget is enforced across the whole run, not per queue.
    """

    def __init__(self, *, apollo, sheets, scorer, known, suppression, contacted, budget,
                 companies=None, hunter=None, sponsor_companies=None):
        self.apollo = apollo
        # Fallback for people Apollo can't reveal (see sourcing/hunter.py).
        self.hunter = hunter
        self.sheets = sheets
        self.scorer = scorer
        self.known = known
        self.suppression = suppression
        self.contacted = contacted
        self.budget = budget
        # Companies already contacted (plus any claimed earlier in this run).
        self.companies = companies
        # Independent of ordinary company dedupe; never claim selected leads here.
        self.sponsor_companies = sponsor_companies
        self.revealed: dict[int, Lead | None] = {}
        self.reveals = 0
        self.reveals_found = 0
        self.alumni_attempted = 0
        self.alumni_found = 0
        # Set once an Apollo lookup fails outright (plan, credits on every key):
        # no further lookups this run, but already-known leads can still be taken.
        self.reveal_failed = False
        self._cursors: dict[int, int] = {}

    def take(self, queue: list, slots: int) -> list[Lead]:
        """Pull up to `slots` usable leads off `queue`, resuming where the last
        call on that queue stopped (so backfill never re-walks the same people)."""
        picked: list[Lead] = []
        if slots <= 0:
            return picked
        idx = self._cursors.get(id(queue), 0)
        while len(picked) < slots and idx < len(queue):
            # Size each batch to what we still need (+2 for ones that get
            # filtered out), capped at 10 per call. Only actual reveal calls
            # consume the budget; known emails and cached results remain usable.
            batch = min(10, (slots - len(picked)) + 2)
            window = queue[idx:idx + batch]
            self._reveal(window)
            for it in window:
                if len(picked) >= slots:
                    break
                idx += 1  # leave unused window entries for quota backfill
                lead = it if isinstance(it, Lead) else self.revealed.get(id(it))
                if lead is None:
                    continue  # no email revealed
                email_lc = lead.email.lower()
                if email_lc in self.known or email_lc in self.suppression:
                    continue
                if self.sponsor_companies is not None and self.sponsor_companies.seen(lead.company):
                    log.info("Skipping %s: sponsor company", email_lc)
                    continue
                # Second company check, now that the email (and so the domain) is
                # known — this catches what the name alone can't, e.g. "PwC" vs
                # "PricewaterhouseCoopers" both resolving to pwc.com.
                if self.companies is not None and self.companies.seen(lead.company, lead.email):
                    log.info("Skipping %s: %s already contacted", email_lc, lead.company)
                    continue
                excluded, reason = self.scorer.is_excluded(lead, self.suppression, self.contacted)
                if excluded:
                    log.info("Skipping %s: %s", email_lc, reason)
                    continue
                if isinstance(it, Candidate):
                    lead.score = it.score
                # Claim the address and the company so nothing later in this run
                # — including the other quota — takes either again.
                self.known.add(email_lc)
                if self.companies is not None:
                    self.companies.claim(lead.company, lead.email)
                picked.append(lead)
        self._cursors[id(queue)] = idx
        return picked

    def _reveal(self, window: list) -> None:
        # Filtering on the company name BEFORE the reveal is the whole point: an
        # already-contacted company costs us nothing instead of a credit. The
        # `batch_seen` set extends that within the window itself — two founders
        # at the same new company would otherwise both be revealed, and the
        # second rejected immediately afterwards.
        to_reveal: list[Candidate] = []
        batch_seen: set[str] = set()
        for it in window:
            if not isinstance(it, Candidate) or id(it) in self.revealed:
                continue
            if self.companies is not None and self.companies.seen(it.company):
                continue
            if self.sponsor_companies is not None and self.sponsor_companies.seen(it.company):
                continue
            key = normalize_company(it.company)
            if key and key in batch_seen:
                continue
            if key:
                batch_seen.add(key)
            to_reveal.append(it)
        to_reveal = to_reveal[:max(0, self.budget - self.reveals)]
        if not to_reveal:
            return
        results: list[Lead | None] = []
        if self.apollo is not None and not self.reveal_failed:
            self._apollo_reveal(to_reveal, results)
        if self.hunter is not None:
            self._hunter_reveal(to_reveal[len(results):])

    def _apollo_reveal(self, to_reveal: list[Candidate], results: list) -> None:
        try:
            found = bulk_reveal(self.apollo, to_reveal)
        except ApolloRevealError as exc:
            # Leave the unresolved people alone: marking them NOT_FOUND would
            # skip them forever over what was an account problem, not a miss.
            log.error("Apollo email lookup failed; no more lookups this run: %s", exc)
            self.reveal_failed = True
            results.extend(exc.done)
        else:
            results.extend(found)
        for cand, lead in zip(to_reveal, results):
            self.revealed[id(cand)] = lead
            self.reveals_found += 1 if lead else 0
            # Cache the lookup back to the Alumni tab so we never re-spend a
            # credit on this person: their email (or NOT_FOUND if unresolved).
            if cand.ref is not None:
                self.alumni_attempted += 1
                self.alumni_found += 1 if lead else 0
                try:
                    self.sheets.set_alumni_email(
                        cand.ref, lead.email if lead else self.sheets.NOT_FOUND_MARKER
                    )
                except Exception as exc:
                    log.warning("Alumni write-back failed for row %s: %s", cand.ref, exc)
        self.reveals += len(results)

    def _hunter_reveal(self, cands: list[Candidate]) -> None:
        """Hunter needs a full name; Apollo discovery hits only carry a masked
        last name, so in practice this covers the Alumni tab. Misses are free
        and are NOT written back as NOT_FOUND: Apollo may still find them."""
        for cand in cands:
            first, last = cand.person.get("first_name"), cand.person.get("last_name")
            if not (first and last) and not cand.linkedin:
                continue
            email = self.hunter.find_email(first or "", last or "", cand.company, cand.linkedin)
            if not email:
                continue
            try:
                lead = Lead(
                    name=cand.name, title=cand.title, company=cand.company, email=email,
                    linkedin=cand.linkedin, industry=cand.industry, location=cand.location,
                    is_uiuc_alum=cand.is_uiuc_alum, is_cube_member=cand.is_cube_member,
                    source=cand.source, date_added=datetime.now(timezone.utc),
                )
            except ValueError:
                continue  # Hunter returned something EmailStr rejects
            self.revealed[id(cand)] = lead
            if cand.ref is not None:
                try:
                    self.sheets.set_alumni_email(cand.ref, email)
                except Exception as exc:
                    log.warning("Alumni write-back failed for row %s: %s", cand.ref, exc)


# ---------------- prepare ----------------

def _select_quotas(selector, alumni_queue, enterprise_queue, discovery_queue,
                   target, alumni_slots, enterprise_slots):
    """Fill quotas, then hand unused slots to the remaining contactable pools."""
    alumni = selector.take(alumni_queue, alumni_slots)
    enterprise = selector.take(enterprise_queue, enterprise_slots)
    discovery = selector.take(discovery_queue, target - len(alumni) - len(enterprise))
    short = target - len(alumni) - len(enterprise) - len(discovery)
    if short > 0:
        enterprise += selector.take(enterprise_queue, short)
    short = target - len(alumni) - len(enterprise) - len(discovery)
    if short > 0:
        alumni += selector.take(alumni_queue, short)
    return alumni, enterprise, discovery


def cmd_prepare(dry_run: bool, force: bool = False) -> int:
    if not dry_run and not force:
        today = now_ct().date()
        reason = blackout_reason(today)
        if reason is not None:
            log.info(
                "Blackout on %s (%s) — nothing to prepare. Use --force to prepare now.",
                today, reason,
            )
            return 0

    # CAN-SPAM: every email needs a real postal address, and it deliberately has
    # no code default (the repo is public). Stop before spending Apollo credits.
    if not dry_run and not org_address_configured():
        log.error(
            "ORG_PHYSICAL_ADDRESS is not set — refusing to prepare outreach without "
            "a postal address in the footer. Set the GitHub secret and re-run."
        )
        return 1

    target = env_int("DAILY_PREPARE_TARGET", 15)
    sheets = None if dry_run else SheetClient()
    if not dry_run:
        sheets.bootstrap()

    # The workflow fires at several slots a day because GitHub's cron runs
    # hours late; only the first one that gets through drafts (schedule.py).
    if not dry_run and not force:
        prepared_today, _ = sheets.drafts_activity_today()
        if prepared_today:
            log.info(
                "Already prepared %d drafts today (Central time) — nothing to do. "
                "Use --force to prepare another batch.", prepared_today,
            )
            return 0

    suppression = set() if dry_run else sheets.get_suppression_emails()
    known = set() if dry_run else sheets.get_known_emails()
    known_li = set() if dry_run else sheets.get_known_linkedins()
    contacted = {} if dry_run else sheets.get_contacted_dates()
    # One company, one conversation: every company already in Leads (or listed
    # by hand on the Companies tab) is off the table. See companies.py.
    if dry_run:
        companies = CompanyRegistry()
    else:
        companies = CompanyRegistry.from_rows(
            sheets.book.worksheet("Leads").get_all_records(),
            sheets.fetch_company_rows(),
        ) if _company_dedupe() else None
    if companies is not None:
        log.info("Company dedupe on: %d companies already contacted", len(companies))
    sponsor_companies = CompanyRegistry()
    sponsor_emails: set[str] = set()
    if not dry_run and env_str("SPONSORSHIP_SHEET_ID", ""):
        try:
            sponsor_companies, sponsor_emails = sheets.fetch_sponsorship_exclusions()
        except Exception as exc:
            log.warning("Sponsorship Sheet could not be read; continuing without cross-bot exclusions: %s", exc)
        else:
            suppression.update(sponsor_emails)
            log.info(
                "cross-bot: %d sponsor companies, %d people excluded",
                len(sponsor_companies), len(sponsor_emails),
            )
    scorer = Scorer()
    past_index = PastProjectIndex.load()
    past_kw = {kw.lower() for p in past_index.projects for kw in p.keywords}

    # 1) Source. `sheet_leads` already have emails (no cost). `candidates` need an
    #    Apollo enrichment to reveal the email — these come from the pasted Alumni
    #    tab (looked up by name+company / LinkedIn) and from Apollo discovery. We
    #    only spend a credit on the ones we actually select (step 3).
    apollo: ApolloClient | None = ApolloClient() if (not dry_run and configured_api_keys()) else None
    hunter: HunterClient | None = (
        HunterClient(max_credits=env_int("HUNTER_MAX_CREDITS_PER_RUN", target))
        if (not dry_run and env_str("HUNTER_API_KEY", "")) else None
    )
    sheet_leads: list[Lead] = []
    candidates: list[Candidate] = []
    profiles_used: list[str] = []  # today's Apollo discovery profiles, for the Runs log
    if dry_run:
        log.info("[DRY RUN] skipping live sourcing — using fixtures")
        sheet_leads = _dry_run_fixture_leads()
    else:
        # Free sheet leads that already include an email.
        sheet_leads.extend(sheets.fetch_prospect_leads())
        from .sheets import load_service_account_info
        sheet_leads.extend(fetch_alumni_leads(load_service_account_info()))

        # UIUC alumni you paste into the Alumni tab (from LinkedIn's Alumni tool).
        # Rows with an email are ready; rows with just name+company get their email
        # looked up via Apollo. All are flagged alumni and rank first.
        alum_leads, alum_contacts = sheets.fetch_alumni_targets()
        sheet_leads.extend(alum_leads)
        if alum_contacts and (apollo or hunter):
            for c in alum_contacts:
                ref = c.pop("_row", None)
                candidates.append(
                    candidate_from_contact(**c, is_uiuc_alum=True, source=LeadSource.ALUMNI_INPUT, ref=ref)
                )
        elif alum_contacts:
            log.warning("%d alumni rows need an email lookup, but APOLLO_API_KEY is unset", len(alum_contacts))

        # Apollo discovery — the non-alumni half of the batch. We search SEVERAL
        # profiles per run (rotating which ones lead) rather than one: a single
        # profile's top hits are mostly people we already emailed, so one profile
        # cannot reliably fill the discovery quota once the pipeline has run for
        # a while. Searching costs no credits — only the reveals do.
        #
        # Each profile is paged until it yields enough people we have NOT
        # already reached (see search_fresh_candidates): page 1 of every profile
        # is used up, and only ever reading page 1 is what held runs to ~10
        # leads against a target of 15.
        if apollo:
            profiles = load_profiles()
            day_index = datetime.now(timezone.utc).timetuple().tm_yday

            def is_fresh(c: Candidate) -> bool:
                li = (c.linkedin or "").strip().lower()
                if li and li in known_li:
                    return False
                if sponsor_companies.seen(c.company):
                    return False
                return companies is None or not companies.seen(c.company)

            # Generous headroom per profile: many fresh people still have no
            # email on file, and the quotas backfill each other.
            want = max(50, target * 2)
            max_pages = env_int("APOLLO_MAX_SEARCH_PAGES", 10)

            def search(profile: dict) -> list[Candidate]:
                return search_fresh_candidates(apollo, profile, is_fresh, want, max_pages)

            for profile in pick_profiles_for_today(profiles, day_index, count=_discovery_profile_count()):
                log.info("Apollo discovery profile: %s", profile["name"])
                profiles_used.append(profile["name"])
                try:
                    candidates.extend(search(profile))
                except Exception as exc:
                    # One bad profile (bad filter, transient 5xx) must not cost us
                    # the whole day's discovery pool.
                    log.warning("Apollo search failed for %s: %s", profile["name"], exc)

            # Big, well-known companies — their own quota, searched every run.
            if _enterprise_share() > 0:
                for profile in enterprise_profiles(profiles):
                    profiles_used.append(profile["name"])
                    try:
                        candidates.extend(search(profile))
                    except Exception as exc:
                        log.warning("Apollo search failed for %s: %s", profile["name"], exc)
                try:
                    found, searched = enterprise_candidates(
                        apollo, companies, day_index,
                        env_int("ENTERPRISE_COMPANIES_PER_RUN", 12),
                    )
                    candidates.extend(found)
                    profiles_used.append(f"enterprise_targets({len(searched)})")
                except Exception as exc:
                    log.warning("Enterprise target search failed: %s", exc)
        else:
            log.info("APOLLO_API_KEY not set — sourcing from the sheet sources only")

    # 2) Pre-reveal filtering (no Apollo credits spent). Drop anyone already in
    #    the pipeline by LinkedIn; Sheet leads (email already known) also get the
    #    full email-based exclusions now.
    pool: list = list(sheet_leads) + list(candidates)
    filtered: list = []
    for item in pool:
        li = (getattr(item, "linkedin", None) or "").strip().lower()
        if li and li in known_li:
            continue
        if sponsor_companies.seen(getattr(item, "company", None)):
            continue
        if companies is not None and companies.seen(
            getattr(item, "company", None), getattr(item, "email", None)
        ):
            continue  # already pitched this company
        if isinstance(item, Lead):
            if item.email.lower() in known:
                continue
            excluded, reason = scorer.is_excluded(item, suppression, contacted)
            if excluded:
                log.info("Skipping %s: %s", item.email.lower(), reason)
                continue
        filtered.append(item)

    # 3) Score, then fill two SEPARATE quotas — alumni and everyone else.
    #
    #    This used to be one alumni-first sort over a single queue, which starved
    #    non-alumni completely: any day the Alumni tab held >= `target` people,
    #    every slot went to alumni and Apollo discovery contributed zero. Quotas
    #    guarantee the outreach reaches founders, Chicago businesses and big
    #    tech/consulting every day, not just on days the alumni bench runs dry.
    for item in filtered:
        item.score = scorer.score(item, past_kw)

    def is_enterprise(x) -> bool:
        return not x.is_uiuc_alum and getattr(x, "is_enterprise", False)

    alumni_queue = sorted(
        (x for x in filtered if x.is_uiuc_alum), key=lambda x: x.score, reverse=True
    )
    # Big companies. Alternate between sources (the named list and each
    # enterprise profile) so the Illinois scoring bonus can't hand every slot
    # to Chicago HQs. Within a source, people Apollo already has an email for
    # go first, so the reveal credit is rarely wasted.
    by_source: dict[str, list] = {}
    for x in filtered:
        if is_enterprise(x):
            by_source.setdefault(x.source, []).append(x)
    for q in by_source.values():
        q.sort(key=lambda x: (bool(x.person.get("has_email")), x.score), reverse=True)
    enterprise_queue = [
        x for group in itertools.zip_longest(*by_source.values()) for x in group if x is not None
    ]
    # Same has_email-first ordering as the enterprise queue: a reveal on
    # someone Apollo has no email for burns a credit for nothing.
    discovery_queue = sorted(
        (x for x in filtered if not x.is_uiuc_alum and not is_enterprise(x)),
        key=lambda x: (bool(getattr(x, "person", {}).get("has_email")), x.score),
        reverse=True,
    )
    alumni_slots = round(target * _alumni_share())
    enterprise_slots = min(target - alumni_slots, round(target * _enterprise_share()))
    discovery_slots = target - alumni_slots - enterprise_slots

    selector = _Selector(
        apollo=apollo, sheets=sheets, scorer=scorer, known=known,
        suppression=suppression, contacted=contacted, budget=_reveal_budget(target),
        companies=companies, hunter=hunter, sponsor_companies=sponsor_companies,
    )
    # Whichever pool runs short hands its unused slots to the other, so a thin
    # alumni bench never costs us total volume.
    alumni_picked, enterprise_picked, discovery_picked = _select_quotas(
        selector, alumni_queue, enterprise_queue, discovery_queue,
        target, alumni_slots, enterprise_slots,
    )

    def short() -> int:
        return target - len(alumni_picked) - len(enterprise_picked) - len(discovery_picked)

    # Apollo couldn't reveal emails (no credits, or a plan without the API):
    # fill what's left from the big-company list via Hunter's Domain Search,
    # which returns people and their emails together.
    if short() > 0 and hunter is not None and (apollo is None or selector.reveal_failed):
        # Domain Search stops after finding the requested number of companies.
        # Remove sponsors first so they cannot consume credits or that count
        # before the selector rejects them. Keep ordinary dedupe optional.
        hunter_targets = load_targets()
        hunter_targets = {
            **hunter_targets,
            "companies": [
                t for t in hunter_targets.get("companies") or []
                if not sponsor_companies.seen(t["name"])
            ],
        }
        extra = hunter.enterprise_leads(
            hunter_targets, companies, datetime.now(timezone.utc).timetuple().tm_yday, short(),
        )
        for lead in extra:
            lead.score = scorer.score(lead, past_kw)
        enterprise_picked += selector.take(extra, short())
    top: list[Lead] = alumni_picked + enterprise_picked + discovery_picked
    reveals, reveals_found = selector.reveals, selector.reveals_found
    alumni_attempted, alumni_found = selector.alumni_attempted, selector.alumni_found

    log.info(
        "Selected %d leads: %d alumni (%d slots) + %d big-company (%d slots) + "
        "%d discovery (%d slots); %d Apollo reveals used",
        len(top), len(alumni_picked), alumni_slots,
        len(enterprise_picked), enterprise_slots,
        len(discovery_picked), discovery_slots, reveals,
    )
    if hunter is not None:
        log.info("Hunter: %d emails found, %d credits used", hunter.found, hunter.credits_used)

    sender_name, sender_phone = ("Jane Doe", "202-555-0100") if dry_run else _sender_identity()

    # 4) Draft
    pairs = []
    if top:
        router = TemplateRouter()
        offline = dry_run and not env_str("GEMINI_API_KEY", "")
        if dry_run:
            print("\n[OFFLINE PREVIEW] Local templates; no Gemini calls." if offline else
                  "\n[DRY RUN] Gemini preview of fictional leads; no Sheet access.")
            _print_selection_report(
                [("alumni", alumni_picked), ("enterprise", enterprise_picked),
                 ("discovery (non-alumni)", discovery_picked)], router, past_index,
            )
        draft_leads = draft_offline_for_leads if offline else draft_for_leads
        pairs = draft_leads(top, router, past_index, sender_name, sender_phone)
        log.info("Generated %d drafts", len(pairs))
        # Every lead here already cost an Apollo credit to reveal, so a drafting
        # shortfall is wasted spend, not just a smaller batch. Say so loudly.
        if len(pairs) < len(top):
            log.error(
                "DRAFTING SHORTFALL: %d of %d selected leads produced no draft "
                "(their Apollo credits are spent). Usually Gemini rate limits — "
                "raise GEMINI_MIN_INTERVAL_SECONDS or lower DAILY_PREPARE_TARGET.",
                len(top) - len(pairs), len(top),
            )
    else:
        log.info("No new leads to draft today (follow-ups may still be due)")

    if dry_run:
        if not top:
            print("\nSelection report: no fixture leads selected.")
        for lead, draft in pairs:
            print(f"\n---\nTO: {lead.email}\nSUBJECT: {draft.subject}\n\n{draft.body}\n")
        return 0

    # 5) Write to Sheet
    auto_approve = _auto_approve()
    leads_to_write = []
    drafts_to_write = []
    for lead, draft in pairs:
        draft.approved = auto_approve
        lead.status = LeadStatus.DRAFTED
        leads_to_write.append(lead)
        drafts_to_write.append(draft)
    sheets.append_leads(leads_to_write)
    sheets.append_drafts(drafts_to_write)

    # Extend the running company list so tomorrow's run skips these outright.
    if _company_dedupe() and leads_to_write:
        added = sheets.record_companies(
            {
                "company": lead.company,
                "normalized": normalize_company(lead.company),
                "domain": email_domain(lead.email),
                "source": lead.source,
            }
            for lead in leads_to_write if normalize_company(lead.company)
        )
        log.info("Company list: %d new companies recorded", added)

    # Sourcing telemetry for the dashboards — how many credits we spent and how
    # many of them actually produced an email.
    sheets.log_run(
        profile=", ".join(profiles_used),
        candidates_seen=len(candidates),
        reveals_attempted=reveals,
        emails_found=reveals_found,
        alumni_attempted=alumni_attempted,
        alumni_found=alumni_found,
        leads_selected=len(top),
        drafts_created=len(drafts_to_write),
        drafts_failed=len(top) - len(pairs),
        cross_bot_sponsor_companies=len(sponsor_companies),
        cross_bot_people=len(sponsor_emails),
    )

    # 6) Follow-ups are OFF by default — every slot goes to reaching NEW people;
    #    re-emailing is handled manually. Set ENABLE_FOLLOW_UPS=1 to re-enable.
    follow_ups: list = []
    if env_flag("ENABLE_FOLLOW_UPS"):
        # Rules in src/follow_up.py; never let a follow-up problem cost the
        # day's new outreach, which is already written above.
        try:
            follow_ups = prepare_follow_ups(sheets, sender_name, auto_approve=auto_approve)
        except Exception:
            log.exception("Follow-up preparation failed")

    # 7) Approval. With AUTO_APPROVE the rows are already ticked and the next
    #    send run mails them; otherwise a human sets `approved`=yes in the Sheet.
    sheet_url = f"https://docs.google.com/spreadsheets/d/{sheets.sheet_id}/edit"
    if auto_approve:
        log.info(
            "Wrote %d new drafts (+%d follow-ups), AUTO-APPROVED — the next send run "
            "mails them with no review step: %s",
            len(drafts_to_write), len(follow_ups), sheet_url,
        )
    else:
        log.info(
            "Wrote %d new drafts (+%d follow-ups) to the Drafts tab. Set 'approved'=yes "
            "on the rows to send, then `send` mails them: %s",
            len(drafts_to_write), len(follow_ups), sheet_url,
        )
    _refresh_dashboard(sheets)
    return 0


def _refresh_dashboard(sheets: SheetClient) -> None:
    """Refresh the Dashboard tab; never let a stats error fail the main job."""
    try:
        write_dashboard(sheets)
    except Exception as exc:
        log.warning("Dashboard refresh failed (non-fatal): %s", exc)


# ---------------- send ----------------

def _bounce_breaker(sheets):
    """Measure recent bounces and decide; None if the Sheet couldn't be read
    (a measuring problem must not stop the day's outreach)."""
    from . import deliverability as dv

    settings = dv.Settings.from_env()
    try:
        leads, drafts, replies = sheets.deliverability_rows()
    except Exception as exc:
        log.warning("Bounce circuit breaker could not read the Sheet; sending normally: %s", exc)
        return None
    window = dv.bounce_window(leads, drafts, replies, days=settings.window_days)
    decision = dv.decide(window, settings)
    log.info(
        "Bounce rate, last %d days: %s (%d of %d initial sends)",
        window.days, "n/a" if window.overall.rate is None else f"{window.overall.rate:.1%}",
        window.overall.bounced, window.overall.sent,
    )
    source_of = {
        str(l.get("email", "")).strip().lower(): str(l.get("source", "")).strip() or "unknown"
        for l in leads
    }
    decision.held_by_email = {
        e: (src, decision.held_sources[src])
        for e, src in source_of.items() if src in decision.held_sources
    }
    decision.settings = settings
    return decision


def _alert_bounce_pause(sheets, decision) -> None:
    """Email the board once per pause (ledgered on the Reminders tab)."""
    from . import deliverability as dv
    from .summary import send_bounce_pause_alert

    try:
        history = sheets.get_reminder_history()
        if not dv.pause_alert_due(history, now_ct().date(), decision.window.days):
            return
        send_bounce_pause_alert(dv.summary(decision, decision.settings), sheet_id=sheets.sheet_id)
        sheets.append_reminders([(dv.PAUSE_LEDGER_EMAIL, dv.PAUSE_LEDGER_TYPE)])
    except Exception:
        log.exception("Bounce pause alert failed")


def cmd_send(dry_run: bool, force: bool = False) -> int:
    # GitHub's cron runs hours late, so the workflow fires at several slots
    # (and right after prepare); only runs inside business hours send.
    if not dry_run and not force:
        now = now_ct()
        if not in_send_window(now):
            reason = blackout_reason(now.date())
            log.info(
                "Outside the send window (%s)%s — leaving drafts for a later run. "
                "Use --force to send now.", describe_send_window(now),
                f"; blackout reason: {reason}" if reason is not None else "",
            )
            return 0

    # DAILY_SEND_CAP is per day, not per run, now that send runs several times.
    cap = env_int("DAILY_SEND_CAP", 10)
    sheets = SheetClient()
    _, sent_today = sheets.drafts_activity_today()
    remaining = max(0, cap - sent_today)

    # Approval is the `approved` column in the Drafts tab (set it to yes/TRUE).
    if not dry_run:
        # A fallback send slot can beat that day's prepare (which bootstraps),
        # and writing send_attempts past the tab's last column would fail the
        # whole bookkeeping batch, sent_at included.
        try:
            sheets.ensure_headers("Drafts")
        except Exception as exc:
            log.warning("Could not check the Drafts header row: %s", exc)
    approved = sheets.list_approved_pending()
    # Guard: never email anyone already contacted (skip duplicate approved drafts),
    # and dedupe within this batch — protects against double-sends.
    already = sheets.get_sent_emails()
    # Re-check suppression right before mailing: someone may have unsubscribed,
    # bounced, or been added by hand since `prepare` drafted them.
    suppressed = {e.strip().lower() for e in sheets.get_suppression_emails()}
    draft_updates = {}
    lead_updates = {}
    sent_messages = []
    queue: list = []
    seen: set[str] = set()
    skipped_suppressed = 0

    # Bounce circuit breaker (src/deliverability.py): too many recent bounces
    # pauses sending, and a source that's gone bad is held. --force skips it.
    held_source_of: dict[str, tuple[str, float]] = {}
    held = 0
    if approved and not force:
        breaker = _bounce_breaker(sheets)
        if breaker is not None and breaker.paused:
            log.warning("Bounce circuit breaker is OPEN: %s. Sending nothing this run; "
                        "send --force overrides.", breaker.reason)
            if not dry_run:
                _alert_bounce_pause(sheets, breaker)
            return 0
        if breaker is not None and breaker.held_sources:
            log.warning("Bounce circuit breaker: %s", breaker.reason)
            held_source_of = breaker.held_by_email

    for row_idx, draft in approved:
        el = draft.lead_email.strip().lower()
        # Only first emails can bounce on a bad source; a follow-up goes to an
        # address that already took our mail.
        if not draft.is_follow_up and el in held_source_of:
            draft_updates[row_idx] = {"send_error": held_error(*held_source_of[el])}
            held += 1
            continue
        # Applies to follow-ups too — an unsubscribe always wins.
        if el in suppressed:
            log.info("Skipping %s: on the suppression list", draft.lead_email)
            draft_updates[row_idx] = {"send_error": "skipped: suppressed"}
            skipped_suppressed += 1
            continue
        # Follow-ups are intentionally to already-contacted leads — let them through.
        if not draft.is_follow_up and (el in already or el in seen):
            log.info("Skipping %s: already contacted (duplicate draft)", draft.lead_email)
            draft_updates[row_idx] = {"send_error": "skipped: lead already contacted"}
            continue
        seen.add(el)
        queue.append((row_idx, draft))
    log.info(
        "%d approved; %d skipped as suppressed; %d held by the bounce breaker; "
        "%d to send after dedupe (daily cap %d, %d already sent today)",
        len(approved), skipped_suppressed, held, len(queue), cap, sent_today,
    )

    from .gmail_send import GmailSender, is_permanent_recipient_error
    sender = GmailSender()
    # The info packet now travels as a link in the email body (see draft.py),
    # so outreach no longer carries a PDF attachment.
    unsub = unsubscribe_mailto()

    sent_count = 0
    gave_up = 0
    max_attempts = max(1, env_int("MAX_SEND_ATTEMPTS", 3))
    follow_up_count = 0
    # Continue the send batch before bookkeeping so a Sheets failure cannot
    # interrupt later sends. This keeps Sheets calls constant, but a hard stop
    # before the writes leaves ALL accepted sends in this run unrecorded.
    # New outreach first: follow-ups only get the cap slots left over. sorted()
    # is stable, so each group keeps its Sheet order.
    queue.sort(key=lambda item: item[1].is_follow_up)
    for row_idx, draft in queue[:remaining]:
        try:
            msg_id, thread_id = sender.send(
                to=draft.lead_email,
                subject=draft.subject,
                body=draft.body,
                in_reply_to=draft.in_reply_to,
                dry_run=dry_run,
                unsubscribe_mailto=unsub,
            )
        except Exception as exc:
            log.exception("Send failed for %s: %s", draft.lead_email, exc)
            attempts = draft.send_attempts + 1
            permanent = is_permanent_recipient_error(exc)
            draft_updates[row_idx] = {
                "send_error": (("permanent: " if permanent else "") + str(exc))[:500],
                "send_attempts": attempts,
            }
            if not permanent and attempts >= max_attempts:
                gave_up += 1
            continue

        if dry_run:
            log.info("[DRY RUN] would mark sent: %s", draft.lead_email)
        else:
            now = datetime.now(timezone.utc)
            draft_updates[row_idx] = {"sent_at": now, "message_id": msg_id, "send_error": ""}
            fields = {
                "status": (LeadStatus.FOLLOWED_UP if draft.is_follow_up else LeadStatus.SENT).value,
                "thread_id": thread_id, "message_id": msg_id,
            }
            fields["last_follow_up_at" if draft.is_follow_up else "sent_at"] = now
            lead_updates.setdefault(draft.lead_email.strip().lower(), {}).update(fields)
            sent_messages.append((row_idx, draft.lead_email, now, msg_id))
        sent_count += 1
        if draft.is_follow_up:
            follow_up_count += 1

    unrecorded = []
    write_failed = False
    if not dry_run:
        for tab, write in (
            ("Drafts", lambda: sheets.bulk_update_drafts(draft_updates)),
            ("Leads", lambda: sheets.bulk_update_leads(lead_updates, require_all=True)),
        ):
            try:
                write()
            except Exception as exc:
                write_failed = True
                log.exception("%s bookkeeping failed", tab)
                for row, email, timestamp, message_id in sent_messages:
                    if isinstance(exc, MissingLeadRowsError) and email.strip().lower() not in exc.emails:
                        continue  # Matching Leads rows were written successfully.
                    detail = (f"{email}; Drafts row {row}; sent {timestamp.isoformat()}; "
                              f"message ID {message_id}; not confirmed in {tab}")
                    log.error("Sent but not recorded: %s", detail)
                    unrecorded.append(detail)

    log.info("Sent %d emails (%d follow-ups)", sent_count, follow_up_count)
    log.info("%d drafts gave up after %d attempts", gave_up, max_attempts)
    if not dry_run and (sent_count or gave_up):
        try:
            drafts_pending = len(sheets.list_approved_pending())
        except Exception:
            log.exception("Could not read pending drafts for summary")
            drafts_pending = None
        try:
            send_daily_summary(
                sent_count=sent_count, follow_ups=follow_up_count,
                drafts_pending=drafts_pending, unrecorded=unrecorded,
                sheet_id=sheets.sheet_id, gave_up=gave_up, max_attempts=max_attempts,
            )
        except Exception:
            log.exception("Daily summary failed")
            write_failed = True
        _refresh_dashboard(sheets)
    return 1 if write_failed else 0


# ---------------- replies ----------------

def cmd_replies(dry_run: bool, since: str | None, classify: bool) -> int:
    """Read the sending mailbox and record what came back.

    Read-only on the mailbox; writes the `Replies` tab, the matching
    `status` / `replied_at` cells on Leads, and new positive replies to
    `Hot Leads` (emailing the board about them).
    """
    from datetime import date

    from .replies import sync_replies

    since_date = date.fromisoformat(since) if since else None
    sheets = SheetClient()
    summary = sync_replies(sheets, since=since_date, classify=classify, dry_run=dry_run)
    log.info(
        "Inbox scan: %d matched — %d replies, %d auto-replies, %d bounced (%d scanned)",
        summary["matched"], summary["human"], summary["auto_reply"],
        summary["bounce"], summary["scanned"],
    )
    if summary["by_classification"]:
        log.info("Reply sentiment: %s", summary["by_classification"])
    if not dry_run:
        _refresh_dashboard(sheets)
    return 0


# ---------------- remind ----------------

def cmd_remind(dry_run: bool, force: bool = False, sheets=None, sender=None) -> int:
    """Email the board (and any owner who is an email address) the Hot Leads
    that need a nudge from us. Never contacts the prospect. See follow_through.py."""
    from .follow_through import by_owner, digest_subject, due_reminders, format_digest
    from .schedule import blackout_days

    today = now_ct().date()
    blackouts = blackout_days()
    if not dry_run and not force and (today.weekday() >= 5 or today in blackouts):
        log.info("%s is not a business day; no reminders. Use --force to send anyway.", today)
        return 0

    sheets = sheets or SheetClient()
    reminders = due_reminders(
        sheets.get_hot_leads(),
        sheets.get_replies(),
        sheets.get_reminder_history(),
        today,
        blackouts,
        reply_owed_days=env_int("REMIND_REPLY_OWED_DAYS", 2),
    )
    log.info("%d follow-through reminders due", len(reminders))
    if not reminders:
        return 0

    sheet_url = f"https://docs.google.com/spreadsheets/d/{sheets.sheet_id}/edit"
    board = env_str("DIGEST_RECIPIENT", "") or env_str("GMAIL_ADDRESS", "")
    messages = [(board, reminders)] + [
        (owner, items) for owner, items in by_owner(reminders).items() if owner != board.lower()
    ]
    if dry_run:
        for to, items in messages:
            print(f"To: {to or '(DIGEST_RECIPIENT unset)'}\nSubject: {digest_subject(items)}\n")
            print(format_digest(items, sheet_url), end="\n\n")
        return 0

    if sender is None:
        from .gmail_send import GmailSender
        sender = GmailSender(send_interval_seconds=0)
    # The board digest first, then the ledger, so a failed owner email can't
    # make the board get the same digest again on the next run.
    sender.send(to=board, subject=digest_subject(reminders), body=format_digest(reminders, sheet_url))
    sheets.append_reminders((r.email, r.reason) for r in reminders)
    failed = 0
    for to, items in messages[1:]:
        try:
            sender.send(to=to, subject=digest_subject(items), body=format_digest(items, sheet_url))
        except Exception:
            log.exception("Owner reminder to %s failed", to)
            failed += 1
    return 1 if failed else 0


# ---------------- report ----------------

def cmd_follow_ups(expire_stale: bool, older_than_days: int, apply: bool) -> int:
    """Read-only follow-up report, or the one-off stale-draft cleanup."""
    from .follow_up import (
        DEFAULT_AFTER_BUSINESS_DAYS, EXPIRED_ERROR, check_leads, report, stale_follow_ups,
    )
    from .schedule import blackout_days

    sheets = SheetClient()
    today = now_ct().date()
    drafts = sheets.book.worksheet("Drafts").get_all_records()
    if expire_stale:
        rows = stale_follow_ups(drafts, today=today, older_than_days=older_than_days)
        print(f"{len(rows)} unsent follow-up drafts prepared more than {older_than_days} days ago")
        if not apply:
            print("Dry run: nothing written. Re-run with --apply to mark them expired.")
            return 0
        sheets.bulk_update_drafts({r: {"approved": "FALSE", "send_error": EXPIRED_ERROR} for r in rows})
        print(f"Marked {len(rows)} drafts expired (rows kept; send skips them)")
        return 0
    checks = check_leads(
        sheets.book.worksheet("Leads").get_all_records(), drafts, sheets.get_replies(),
        sheets.get_suppression_emails(), today=today, blackouts=blackout_days(),
        after_business_days=max(1, env_int("FOLLOW_UP_AFTER_BUSINESS_DAYS",
                                           DEFAULT_AFTER_BUSINESS_DAYS)),
    )
    print(report(checks))
    if not env_flag("ENABLE_FOLLOW_UPS"):
        print("\nENABLE_FOLLOW_UPS is off, so prepare drafts none of these.")
    return 0


def cmd_report(out_dir: str, open_browser: bool) -> int:
    from .report import build_report

    sheets = SheetClient()
    # Stage changes made on Hot Leads since the last replies run, so the
    # pipeline section is current. Never blocks the report.
    try:
        from .stages import sync_stages

        sync_stages(sheets)
    except Exception as exc:
        log.warning("Stage sync failed (non-fatal): %s", exc)
    path = build_report(sheets, out_dir=out_dir)
    log.info("Dashboard written to %s", path)
    if open_browser:
        import webbrowser

        webbrowser.open(path.resolve().as_uri())
    return 0


# ---------------- dry-run fixture ----------------

def _print_selection_report(groups, router, past_index) -> None:
    """Explain the real selector's choices before displaying preview drafts."""
    print("Selection report:")
    for quota, leads in groups:
        for lead in leads:
            template = router.route(lead.industry).value
            if lead.is_cube_member:
                template = f"cube_member ({template})"
            query = f"{lead.industry or ''} {lead.title or ''} {lead.company or ''}"
            matches = past_index.top_matches(query, k=2)
            projects = "; ".join(f"{p.client} ({p.semester})" for p in matches) or "none"
            print(f"  {lead.name}: quota={quota}; score={lead.score:.2f}; "
                  f"template={template}; projects={projects}")


def _dry_run_fixture_leads():
    """A handful of fake leads so `prepare --dry-run` works without Apollo."""
    from .models import Lead
    # Fictional people only — this repo is public, so fixtures must never name
    # real contacts or link real LinkedIn profiles. Each company uses a distinct
    # reserved example.com subdomain so company-domain dedupe stays exercised.
    return [
        Lead(
            name="Jordan Example",
            title="Managing Director",
            company="Example Health Systems",
            email="jordan.example@health.example.com",
            industry="Healthcare",
            location="Chicago, Illinois",
            is_uiuc_alum=True,
            schools=["University of Illinois Urbana-Champaign"],
            source=LeadSource.FIXTURE,
        ),
        Lead(
            name="Casey Sample",
            title="Managing Partner",
            company="Sample Ventures",
            email="casey.sample@ventures.example.com",
            industry="Venture Capital",
            location="Chicago, Illinois",
            is_uiuc_alum=True,
            is_cube_member=True,
            source=LeadSource.FIXTURE,
        ),
        Lead(
            name="Riley Placeholder",
            title="CEO & Founder",
            company="Placeholder Software",
            email="riley.placeholder@software.example.com",
            industry="Computer Software",
            location="San Francisco, CA",
            is_uiuc_alum=True,
            source=LeadSource.FIXTURE,
        ),
        Lead(
            name="Avery Demo",
            title="Founder",
            company="Demo Mobile Studio",
            email="avery.demo@mobile.example.com",
            industry="Mobile SaaS",
            location="Chicago, Illinois",
            source=LeadSource.FIXTURE,
        ),
        Lead(
            name="Morgan Fiction",
            title="Director of Engineering",
            company="Fiction Robotics",
            email="morgan.fiction@robotics.example.com",
            industry="Robotics",
            location="Champaign, Illinois",
            source=LeadSource.FIXTURE,
        ),
        Lead(
            name="Taylor Placeholder",
            title="Managing Director",
            company="Placeholder Finance",
            email="taylor.placeholder@finance.example.com",
            industry="Financial Services",
            location="Chicago, Illinois",
            source=LeadSource.FIXTURE,
        ),
        Lead(
            name="Jamie Sample",
            title="Founder",
            company="Sample Cloud Tools",
            email="jamie.sample@cloud.example.com",
            industry="Computer Software",
            location="Austin, Texas",
            source=LeadSource.FIXTURE,
        ),
    ]


# ---------------- entrypoint ----------------

def main() -> int:
    # Load a local .env for dev runs. No-op in GitHub Actions (no .env file there);
    # load_dotenv never overrides env vars already set, so CI secrets win.
    load_dotenv()
    parser = argparse.ArgumentParser(prog="cube-outreach")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="Source + draft today's outreach batch")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="Prepare even on blackout dates or if today's batch exists")
    p = sub.add_parser("send", help="Send approved drafts + check replies + digest")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="Send even on blackout dates or outside business hours")
    p = sub.add_parser("bootstrap", help="Create Sheet tabs + headers")
    p = sub.add_parser("stats", help="Refresh the Dashboard tab with current metrics")
    p = sub.add_parser("replies", help="Scan the mailbox for replies/bounces (read-only)")
    p.add_argument("--dry-run", action="store_true", help="Print what was found; write nothing")
    p.add_argument("--since", help="Only scan mail on/after this date (YYYY-MM-DD)")
    p.add_argument("--no-classify", action="store_true", help="Skip Gemini sentiment labelling")
    p = sub.add_parser("remind", help="Email the board Hot Leads that need follow-through")
    p.add_argument("--dry-run", action="store_true", help="Print the reminder emails; send and write nothing")
    p.add_argument("--force", action="store_true", help="Run even on a weekend or blackout date")
    p = sub.add_parser("follow-ups", help="Show who would get a follow-up today (writes nothing)")
    p.add_argument("--expire-stale", action="store_true",
                   help="Mark old unsent follow-up drafts as expired (dry run unless --apply)")
    p.add_argument("--older-than-days", type=int, default=7,
                   help="With --expire-stale: only drafts prepared more than N days ago")
    p.add_argument("--apply", action="store_true", help="With --expire-stale: actually write")
    p = sub.add_parser("report", help="Build the standalone HTML metrics dashboard")
    p.add_argument("--out", default="dashboard", help="Output directory (default: dashboard/)")
    p.add_argument("--open", action="store_true", help="Open the dashboard in a browser when done")
    args = parser.parse_args()

    if args.cmd == "prepare":
        return cmd_prepare(dry_run=args.dry_run, force=args.force)
    if args.cmd == "send":
        return cmd_send(dry_run=args.dry_run, force=args.force)
    if args.cmd == "bootstrap":
        sheets = SheetClient()
        sheets.bootstrap()
        log.info("Sheet bootstrapped")
        return 0
    if args.cmd == "stats":
        write_dashboard(SheetClient())
        return 0
    if args.cmd == "replies":
        return cmd_replies(
            dry_run=args.dry_run, since=args.since, classify=not args.no_classify
        )

    if args.cmd == "remind":
        return cmd_remind(dry_run=args.dry_run, force=args.force)
    if args.cmd == "follow-ups":
        return cmd_follow_ups(args.expire_stale, args.older_than_days, args.apply)
    if args.cmd == "report":
        return cmd_report(out_dir=args.out, open_browser=args.open)
    return 1


if __name__ == "__main__":
    sys.exit(main())
