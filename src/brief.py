"""One-page call-prep brief for a Hot Lead.

When a positive reply lands, whoever takes the call shouldn't start from zero.
The brief gathers what the bot already knows and goes under each lead in the
Hot Lead alert email, and into the `brief` column on the Hot Leads tab:

  * Who: name, title, company, industry, location, UIUC alum or not. All of it
    comes from the lead's row on Leads; no new lookups.
  * What they said: the reply excerpt and the classifier's reason.
  * Relevant past work: the closest past CUBE projects (past_projects.py), each
    with the shared keywords that made it match.
  * Angles and questions: 3 project ideas and 5 discovery questions. This is
    the only part that uses Gemini, and its prompt carries only the fields
    above plus the past-project summaries: no email address, no LinkedIn URL.
    It's told not to state anything about the company that isn't in the prompt,
    and to phrase anything uncertain as a question.

The brief must never block the alert: if Gemini isn't configured or fails,
the brief goes out with the non-AI parts and says the model part is missing.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Callable

from .env import env_str
from .past_projects import PastProjectIndex, _tokenize

log = logging.getLogger(__name__)

# Default to the drafting model: the brief is short, read by a person, and
# worth the better model. GEMINI_BRIEF_MODEL overrides it.
DEFAULT_BRIEF_MODEL = "gemini-2.5-flash"

# Hard caps, so a runaway model reply can't bloat the alert or the Sheet cell.
MAX_IDEAS = 3
MAX_QUESTIONS = 5
MAX_ITEM_CHARS = 220
MAX_BRIEF_CHARS = 3000
EXCERPT_CHARS = 400

# Only these Leads fields ever reach the model (see prompt_fields).
PROMPT_FIELDS = ("title", "company", "industry", "location", "company_stage")

BRIEF_SYSTEM = """You help a student consulting group (CUBE Consulting, University of
Illinois) prepare for a first call with a company that replied to their cold email
offering a semester-long student consulting project.

Return JSON: {"project_ideas": [3 strings], "questions": [5 strings]}

Rules:
- Use ONLY the facts given in the prompt. Do not state anything about the company,
  its products, customers, size, funding or plans that the prompt doesn't say.
- If an idea depends on something you don't know, phrase it as a question or a
  conditional ("If they sell direct to consumers, ...").
- project_ideas: concrete projects a team of 5-8 undergraduates could scope in one
  semester (market research, go-to-market, pricing, product/UX research, data
  analysis, process improvement, software prototypes). One sentence each.
- questions: open discovery questions for the first call, to learn their goals,
  constraints, and what a successful project would look like. One sentence each.
- No greetings, no markdown, no numbering."""


def _s(row: dict, key: str) -> str:
    v = row.get(key)
    return "" if v is None else str(v).strip()


def _truthy(v) -> bool:
    return str(v).strip().lower() in {"true", "yes", "y", "1", "x"}


def _clip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def prompt_fields(lead: dict) -> dict[str, str]:
    """The lead-row fields allowed into the model prompt, blanks dropped."""
    return {k: _s(lead, k) for k in PROMPT_FIELDS if _s(lead, k)}


def past_matches(lead: dict, index: PastProjectIndex | None, k: int = 3) -> list[tuple]:
    """(project, shared keywords) for up to `k` past projects, one per client.
    Projects sharing a declared keyword with the lead come first; if none do,
    only the single closest one is shown, so weak matches don't pad the brief."""
    if index is None:
        return []
    query = " ".join(_s(lead, f) for f in ("industry", "title", "company"))
    q_tokens = set(_tokenize(query))
    strong, loose, clients = [], [], set()
    for p in index.top_matches(query, k=k * 4):
        if p.client in clients:
            continue
        clients.add(p.client)
        shared = [kw for kw in p.keywords if q_tokens & set(_tokenize(kw))]
        (strong if shared else loose).append((p, shared))
    return strong[:k] if strong else loose[:1]


def build_prompt(lead: dict, entry: dict, matches: list[tuple]) -> str:
    lines = ["Company that replied:"]
    for k, v in prompt_fields(lead).items():
        lines.append(f"  {k}: {v}")
    lines.append(f"  is_uiuc_alum: {'yes' if _truthy(lead.get('is_uiuc_alum')) else 'no'}")
    excerpt = _clip(_s(entry, "reply_excerpt"), EXCERPT_CHARS)
    if excerpt:
        lines += ["", "What they wrote back:", f"  {excerpt}"]
    if matches:
        lines += ["", "Similar past CUBE projects:"]
        for p, _ in matches:
            lines.append(f"  - {', '.join(p.keywords)}: {_clip(p.deliverables, 200)}")
    return "\n".join(lines)


def _clean_list(value, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    items = [_clip(str(v), MAX_ITEM_CHARS) for v in value if str(v).strip()]
    return items[:limit]


def model_angles(prompt: str, generate: Callable[..., dict] | None = None) -> tuple[list[str], list[str]] | None:
    """(ideas, questions) from Gemini, or None if it isn't configured or fails."""
    if generate is None:
        if not os.environ.get("GEMINI_API_KEY"):
            log.info("GEMINI_API_KEY unset; the brief goes out without project ideas")
            return None
        from .llm import generate_json as generate
    try:
        out = generate(
            model=env_str("GEMINI_BRIEF_MODEL", DEFAULT_BRIEF_MODEL),
            system=BRIEF_SYSTEM,
            prompt=prompt,
            max_tokens=900,
        )
    except Exception as exc:
        log.warning("Brief generation failed; sending the alert without it: %s", exc)
        return None
    if not isinstance(out, dict):
        return None
    ideas = _clean_list(out.get("project_ideas"), MAX_IDEAS)
    questions = _clean_list(out.get("questions"), MAX_QUESTIONS)
    return (ideas, questions) if ideas or questions else None


def build_brief(entry: dict, lead: dict, index: PastProjectIndex | None,
                generate: Callable[..., dict] | None = None) -> str:
    """The plain-text brief for one hot lead. Never raises."""
    try:
        return _build(entry, lead, index, generate)
    except Exception as exc:  # the alert matters more than the brief
        log.warning("Brief failed for a hot lead: %s", exc)
        return ""


def _build(entry: dict, lead: dict, index, generate) -> str:
    who = [
        _s(lead, "name") or _s(entry, "name"),
        _s(lead, "title"),
        _s(lead, "company") or _s(entry, "company"),
    ]
    out = ["WHO", "  " + " · ".join(filter(None, who))]
    details = [
        f"Industry: {_s(lead, 'industry')}" if _s(lead, "industry") else "",
        f"Location: {_s(lead, 'location')}" if _s(lead, "location") else "",
        f"Stage: {_s(lead, 'company_stage')}" if _s(lead, "company_stage") else "",
        "UIUC alum" if _truthy(lead.get("is_uiuc_alum")) else "Not a known UIUC alum",
    ]
    out.append("  " + " · ".join(filter(None, details)))

    out += ["", "WHAT THEY SAID"]
    excerpt = _clip(_s(entry, "reply_excerpt"), EXCERPT_CHARS)
    out.append(f'  "{excerpt}"' if excerpt else "  (no excerpt)")
    if _s(entry, "reason"):
        out.append(f"  Classifier: {_s(entry, 'reason')}")

    matches = past_matches(lead, index)
    out += ["", "RELEVANT PAST WORK"]
    if matches:
        for p, shared in matches:
            why = f"shares {', '.join(shared)}" if shared else "loose match"
            out.append(f"  - {p.client} ({p.semester}): {_clip(p.deliverables, 140)} [{why}]")
    else:
        out.append("  (no close match in past projects)")

    angles = model_angles(build_prompt(lead, entry, matches), generate)
    out += ["", "ANGLES AND QUESTIONS (AI-suggested: check before the call)"]
    if angles is None:
        out.append("  Unavailable: the model isn't configured or didn't answer.")
    else:
        ideas, questions = angles
        out += ["  Project ideas:"] + [f"    - {i}" for i in ideas]
        out += ["  Discovery questions:"] + [f"    - {q}" for q in questions]

    return _clip_block("\n".join(out), MAX_BRIEF_CHARS)


def _clip_block(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def load_index() -> PastProjectIndex | None:
    try:
        return PastProjectIndex.load()
    except Exception as exc:
        log.warning("Past projects unavailable for briefs: %s", exc)
        return None
