"""Apollo People Search wrapper.

API docs: https://docs.apollo.io/reference/people-api-search

Two phases, on purpose, to conserve Apollo credits:

  1. `search_candidates` hits `/v1/mixed_people/api_search` (People API Search,
     which requires a *master* API key on a paid plan). The search does NOT
     consume credits and returns no emails; we turn each result into a
     lightweight `Candidate` (no email yet).
  2. After the orchestrator scores + selects the few candidates we'll actually
     email, `bulk_reveal` resolves their emails via `/v1/people/bulk_match`
     (Bulk People Enrichment, up to 10 per call), falling back to
     `/v1/people/match` one at a time on plans without bulk access. THIS is what
     costs credits, one per matched person, so we only spend on leads we
     actually contact. Only the work email (`person["email"]`) is used, so we
     never ask for personal emails: Apollo says revealing them may cost extra.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import requests
import yaml

from ..models import Lead

log = logging.getLogger(__name__)

APOLLO_BASE = "https://api.apollo.io/api/v1"
UIUC_SCHOOLS = {
    "university of illinois urbana-champaign",
    "university of illinois at urbana-champaign",
    "university of illinois",
}


def _is_uiuc(schools: Iterable[str]) -> bool:
    """True if any school string points to UIUC.

    Apollo's education data is sourced from LinkedIn, so this is effectively the
    LinkedIn cross-check. We match the Urbana-Champaign campus specifically (not
    UIC / UIS) plus the "UIUC" shorthand, tolerant of comma/hyphen variants.
    """
    for s in schools:
        t = (s or "").lower()
        if t.strip() in UIUC_SCHOOLS:
            return True
        if "illinois" in t and any(c in t for c in ("urbana", "champaign", "uiuc")):
            return True
        if "uiuc" in t.split():
            return True
    return False


# Tried in order: when the current key's account runs out of credits, the client
# switches to the next one for the rest of the run.
API_KEY_ENVS = ("APOLLO_API_KEY", "APOLLO2_API_KEY")


def configured_api_keys() -> list[tuple[str, str]]:
    """(env var name, key) for each Apollo key that is actually set. Stripped so
    a missing GitHub secret (exported as "") counts as unset."""
    keys = [(n, os.environ.get(n, "").strip()) for n in API_KEY_ENVS]
    return [(n, k) for n, k in keys if k]


class ApolloRevealError(RuntimeError):
    """An email lookup failed outright (plan, auth, credits), as opposed to
    Apollo answering that it has no match. Callers must not record the people
    in a failed lookup as NOT_FOUND. `done` holds the results that did come
    back before the failure, aligned to the start of the request."""

    def __init__(self, message: str, done: list | None = None) -> None:
        super().__init__(message)
        self.done = done or []


def _api_inaccessible(r: requests.Response) -> bool:
    # Free plans get 403 API_INACCESSIBLE on bulk_match, but can still use the
    # single-person people/match endpoint.
    return r.status_code == 403 and "API_INACCESSIBLE" in r.text


def _out_of_credits(r: requests.Response) -> bool:
    # Apollo reports an exhausted plan as 422 "insufficient credits" (sometimes 402).
    return r.status_code == 402 or (r.status_code == 422 and "credit" in r.text.lower())


class ApolloClient:
    def __init__(self, api_key: str | None = None) -> None:
        self.api_keys = [("api_key", api_key)] if api_key else configured_api_keys()
        if not self.api_keys:
            raise KeyError("APOLLO_API_KEY")
        # Keys (by index) whose plan doesn't include bulk_match.
        self._bulk_blocked: set[int] = set()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Cache-Control": "no-cache",
                "Content-Type": "application/json",
            }
        )
        self._use_key(0)

    def _use_key(self, idx: int) -> None:
        self._key_idx = idx
        self.key_name, self.api_key = self.api_keys[idx]
        self.session.headers["X-Api-Key"] = self.api_key

    def _post(self, path: str, **kwargs: Any) -> requests.Response:
        """POST, failing over to the next configured key when the current
        account is out of credits. Nothing is charged on a credit failure, so
        retrying the same request on the fallback key is safe."""
        while True:
            r = self.session.post(f"{APOLLO_BASE}/{path}", **kwargs)
            if not _out_of_credits(r) or self._key_idx + 1 >= len(self.api_keys):
                return r
            prev = self.key_name
            self._use_key(self._key_idx + 1)
            log.warning("Apollo key %s is out of credits (%s); switching to %s",
                        prev, r.status_code, self.key_name)

    def search_people(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        # People Search API (api_search): filters go in the query string; list
        # values use a [] suffix. Returns minimal records (id + firmographics);
        # name/email/education come from a later bulk_match enrichment.
        query: dict[str, Any] = {}
        for k, v in params.items():
            if isinstance(v, (list, tuple)):
                query[f"{k}[]"] = list(v)
            else:
                query[k] = v
        r = self._post("mixed_people/api_search", params=query, timeout=30)
        r.raise_for_status()
        return r.json().get("people", [])

    def bulk_match(
        self, people: list[dict[str, Any]], reveal_personal_emails: bool = False
    ) -> list[dict[str, Any] | None]:
        """Reveal emails for up to 10 people in one call (Apollo Bulk People
        Enrichment, /people/bulk_match). Costs 1 credit per matched person.
        Returns enriched person dicts aligned to `people` (None where no match).
        Raises ApolloRevealError if the lookup itself fails.

        Falls back to one people/match call per person when the current key's
        plan doesn't include bulk_match (Apollo's Free plan). Same credit cost.

        reveal_personal_emails defaults to False — work emails are what we want
        for B2B outreach, and personal reveals can draw a separate credit pool.
        """
        details: list[dict[str, Any]] = []
        for p in people:
            if p.get("id"):
                details.append({"id": p["id"]})
            elif p.get("linkedin_url"):
                details.append({"linkedin_url": p["linkedin_url"]})
            else:
                details.append({
                    "first_name": p.get("first_name"),
                    "last_name": p.get("last_name"),
                    "organization_name": (p.get("organization") or {}).get("name"),
                })
        if self._key_idx not in self._bulk_blocked:
            payload = {"reveal_personal_emails": reveal_personal_emails, "details": details}
            r = self._post("people/bulk_match", json=payload, timeout=60)
            if r.status_code == 200:
                return r.json().get("matches", [None] * len(people))
            if not _api_inaccessible(r):
                raise ApolloRevealError(f"bulk_match failed ({r.status_code}): {r.text[:300]}")
            log.warning("Apollo bulk_match isn't on %s's plan; looking people up one at a time",
                        self.key_name)
            self._bulk_blocked.add(self._key_idx)

        matches: list[dict[str, Any] | None] = []
        for d in details:
            params = {k: v for k, v in d.items() if v}
            params["reveal_personal_emails"] = str(reveal_personal_emails).lower()
            r = self._post("people/match", params=params, timeout=30)
            if r.status_code != 200:
                raise ApolloRevealError(
                    f"people/match failed ({r.status_code}): {r.text[:300]}", done=matches
                )
            matches.append(r.json().get("person"))
        return matches


def _to_lead(
    person: dict[str, Any], source: str, assume_uiuc: bool = False, is_cube_member: bool = False
) -> Lead | None:
    email = person.get("email")
    if not email or "email_not_unlocked" in email or "domain.com" in email:
        return None

    schools = _parse_schools(person)
    # assume_uiuc: came from a search already filtered to UIUC alumni, so trust
    # that even when Apollo's search payload omits the education array.
    is_uiuc = assume_uiuc or _is_uiuc(schools)

    org = person.get("organization") or {}
    industry = org.get("industry") or person.get("industry")
    location = _parse_location(person)

    return Lead(
        name=person.get("name") or " ".join(
            filter(None, [person.get("first_name"), person.get("last_name")])
        ),
        title=person.get("title"),
        company=org.get("name") or "",
        email=email,
        email_status=person.get("email_status"),
        linkedin=person.get("linkedin_url"),
        industry=industry,
        location=location,
        company_stage=org.get("latest_funding_stage") or org.get("stage"),
        is_uiuc_alum=is_uiuc,
        is_cube_member=is_cube_member,
        schools=schools,
        source=source,
        date_added=datetime.now(timezone.utc),
    )


def load_profiles(path: str | Path = "config/search_profiles.yaml") -> list[dict[str, Any]]:
    return yaml.safe_load(Path(path).read_text())["profiles"]


def discovery_profiles(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Apollo-searchable breadth profiles (everything sheet-sourced or
    UIUC-only is handled elsewhere)."""
    return [
        p for p in profiles
        if p.get("source") != "cube_alumni_sheet" and not p.get("uiuc_only")
        and p.get("tier") != "enterprise"
    ]


def enterprise_profiles(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Big-company search profiles. Searched every run, not rotated, because
    they feed the enterprise quota."""
    return [p for p in profiles if p.get("tier") == "enterprise"]


def pick_profiles_for_today(
    profiles: list[dict[str, Any]], day_index: int, count: int = 3
) -> list[dict[str, Any]]:
    """`count` breadth profiles for today, starting at the daily rotation point.

    Rotating the starting index means every profile leads the batch every few
    days, so no segment is permanently stuck behind the others — while still
    searching enough profiles per run to actually fill the discovery quota.
    """
    pool = discovery_profiles(profiles)
    if not pool:
        return []
    count = max(1, min(count, len(pool)))
    start = day_index % len(pool)
    return [pool[(start + i) % len(pool)] for i in range(count)]


def _parse_location(person: dict[str, Any]) -> str | None:
    return (
        person.get("city")
        and person.get("state")
        and f"{person['city']}, {person['state']}"
    ) or person.get("location_name") or person.get("present_raw_address")


def _parse_schools(person: dict[str, Any]) -> list[str]:
    schools = []
    for ed in person.get("education") or []:
        school = (ed.get("school", {}) or {}).get("name") or ed.get("school_name")
        if school:
            schools.append(school)
    return schools


@dataclass
class Candidate:
    """A pre-reveal search hit. Carries everything scoring needs, but NOT a
    usable email yet — `reveal` unlocks that (and only then spends a credit)."""

    person: dict[str, Any]          # raw Apollo record, kept for the reveal call
    source: str
    enrich: bool
    name: str
    title: str | None
    company: str
    industry: str | None
    location: str | None
    company_stage: str | None
    linkedin: str | None
    apollo_id: str | None
    is_uiuc_alum: bool
    schools: list[str] = field(default_factory=list)
    score: float = 0.0
    ref: int | None = None  # Alumni-tab row index, for writing the email back
    is_cube_member: bool = False
    # From a big-company source (enterprise list or a `tier: enterprise`
    # profile); fills the enterprise quota in `prepare`.
    is_enterprise: bool = False


def _to_candidate(person: dict[str, Any], profile: dict[str, Any]) -> Candidate:
    org = person.get("organization") or {}
    schools = _parse_schools(person)
    return Candidate(
        person=person,
        source=profile["name"],
        enrich=bool(profile.get("enrich")),
        name=person.get("name") or " ".join(
            filter(None, [person.get("first_name"), person.get("last_name")])
        ),
        title=person.get("title"),
        company=org.get("name") or "",
        industry=org.get("industry") or person.get("industry"),
        location=_parse_location(person),
        company_stage=org.get("latest_funding_stage") or org.get("stage"),
        linkedin=person.get("linkedin_url"),
        apollo_id=person.get("id"),
        # uiuc_only profiles are pre-filtered to alumni, so trust that flag even
        # when the search payload omits the education array.
        is_uiuc_alum=bool(profile.get("uiuc_only")) or _is_uiuc(schools),
        schools=schools,
        is_enterprise=profile.get("tier") == "enterprise",
    )


def search_candidates(
    client: ApolloClient,
    profile: dict[str, Any],
    max_results: int = 50,
) -> list[Candidate]:
    """Search only (no credit spend). Returns pre-reveal Candidates."""
    people = client.search_people(profile["params"])
    log.info("Apollo returned %d people for profile %s", len(people), profile["name"])
    return [_to_candidate(p, profile) for p in people[:max_results]]


def search_fresh_candidates(
    client: ApolloClient,
    profile: dict[str, Any],
    is_fresh: Callable[[Candidate], bool],
    want: int,
    max_pages: int = 10,
) -> list[Candidate]:
    """Search only (no credit spend), paging until `want` fresh candidates.

    Apollo ranks a profile the same way every day, so after months of runs
    page 1 is almost entirely people at companies we already emailed (measured
    2026-10-06: 0-6 usable of 50 per profile, vs ~40 on each of pages 2-6).
    Searching is free, so go deeper rather than let the batch come up short.
    Stops early on a short page (end of results).
    """
    params = dict(profile["params"])
    per_page = int(params.get("per_page", 50))
    fresh: list[Candidate] = []
    pages = 0
    for page in range(1, max(1, max_pages) + 1):
        params["page"] = page
        people = client.search_people(params)
        pages = page
        fresh.extend(c for c in (_to_candidate(p, profile) for p in people) if is_fresh(c))
        if len(fresh) >= want or len(people) < per_page:
            break
    log.info(
        "Apollo profile %s: %d fresh candidates from %d page(s)",
        profile["name"], len(fresh), pages,
    )
    return fresh


def candidate_from_contact(
    *,
    name: str,
    company: str = "",
    linkedin: str | None = None,
    title: str | None = None,
    industry: str | None = None,
    location: str | None = None,
    is_uiuc_alum: bool = False,
    is_cube_member: bool = False,
    source: str = "sheet",
    ref: int | None = None,
) -> Candidate:
    """Build a pre-reveal Candidate from a hand-entered contact (name + company,
    optionally a LinkedIn URL). bulk_reveal resolves the email via Apollo
    enrichment — a LinkedIn URL matches best; name + company is the fallback.
    `ref` is the source-sheet row index so the resolved email can be written back."""
    # Strip suffixes/commas and use first + last token (drop middle names) — this
    # matches Apollo's index far better than passing the whole string as last name.
    suffixes = {"jr", "sr", "ii", "iii", "iv", "v", "phd", "md", "mba", "esq"}
    parts = [p for p in name.replace(",", " ").split() if p.lower().strip(".") not in suffixes]
    person: dict[str, Any] = {
        "first_name": parts[0] if parts else "",
        "last_name": parts[-1] if len(parts) > 1 else "",
        "organization": {"name": company},
    }
    if linkedin:
        person["linkedin_url"] = linkedin
    return Candidate(
        person=person, source=source, enrich=True, name=name, title=title,
        company=company or "", industry=industry, location=location,
        company_stage=None, linkedin=linkedin, apollo_id=None,
        is_uiuc_alum=is_uiuc_alum, schools=[], ref=ref, is_cube_member=is_cube_member,
    )


def bulk_reveal(client: ApolloClient, candidates: list[Candidate]) -> list[Lead | None]:
    """Reveal emails for candidates via Apollo bulk_match (10 per call, 1 credit
    per matched person). Returns Lead|None aligned to `candidates`.

    Raises ApolloRevealError if a lookup fails; its `done` then holds the leads
    resolved before the failure, aligned to the start of `candidates`."""
    out: list[Lead | None] = []

    def add(chunk: list[Candidate], matches: list) -> None:
        for cand, person in zip(chunk, matches):
            out.append(
                _to_lead(person, source=cand.source, assume_uiuc=cand.is_uiuc_alum,
                         is_cube_member=cand.is_cube_member)
                if person else None
            )

    for i in range(0, len(candidates), 10):
        chunk = candidates[i:i + 10]
        # Work emails only: _to_lead reads person["email"] and nothing else, and
        # Apollo may charge extra credits for personal emails (see bulk_match).
        try:
            matches = client.bulk_match([c.person for c in chunk])
        except ApolloRevealError as exc:
            add(chunk, exc.done)
            raise ApolloRevealError(str(exc), done=out) from exc
        add(chunk, matches)
    return out
