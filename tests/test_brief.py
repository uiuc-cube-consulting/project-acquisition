"""Issue #55: the call-prep brief. The model is always mocked."""
from src import brief
from src.models import PastProject
from src.past_projects import PastProjectIndex

LEAD = {
    "name": "Robin Example", "title": "VP Operations", "company": "Acme Freight Co",
    "industry": "logistics and supply chain", "location": "Chicago, IL",
    "company_stage": "Series B", "is_uiuc_alum": "TRUE",
    "email": "robin@acme.example.com", "linkedin": "https://linkedin.example/in/robin",
    "score": "0.9", "status": "hot",
}
ENTRY = {
    "name": "Robin Example", "company": "Acme Freight Co", "email": "robin@acme.example.com",
    "reply_excerpt": "Thanks for reaching out. We've been meaning to look at our routing costs; happy to chat.",
    "reason": "wants a call",
}
INDEX = PastProjectIndex([
    PastProject(semester="FA25", client="Past Client A", keywords=["Supply Chain", "Logistics"],
                deliverables="Mapped warehouse flows and modeled routing cost savings."),
    PastProject(semester="SP25", client="Past Client B", keywords=["Social Media Marketing"],
                deliverables="Ran a TikTok campaign for a product launch."),
])


def good_model(**kwargs):
    good_model.calls.append(kwargs)
    return {
        "project_ideas": ["Model routing costs by lane.", "Benchmark carrier rates.",
                          "Survey shippers on service gaps.", "A fourth idea that must be dropped."],
        "questions": [f"Question {i}?" for i in range(1, 8)],
    }


good_model.calls = []


def test_brief_has_every_section_with_model():
    good_model.calls.clear()
    text = brief.build_brief(ENTRY, LEAD, INDEX, generate=good_model)
    for heading in ("WHO", "WHAT THEY SAID", "RELEVANT PAST WORK", "ANGLES AND QUESTIONS"):
        assert heading in text
    assert "Robin Example · VP Operations · Acme Freight Co" in text
    assert "UIUC alum" in text and "Series B" in text
    assert "routing costs" in text
    assert "Past Client A (FA25)" in text and "shares Supply Chain, Logistics" in text
    assert "A fourth idea" not in text            # capped at 3 ideas
    assert "Question 5?" in text and "Question 6?" not in text  # capped at 5 questions


def test_prompt_contains_only_lead_row_fields():
    good_model.calls.clear()
    brief.build_brief(ENTRY, LEAD, INDEX, generate=good_model)
    [call] = good_model.calls
    prompt = call["prompt"]
    for k in brief.PROMPT_FIELDS:
        assert LEAD[k] in prompt
    # Nothing that identifies the person, and no other row fields.
    for secret in ("robin@acme.example.com", "linkedin.example", "Robin Example", "0.9", "hot"):
        assert secret not in prompt
    assert "Use ONLY the facts given" in call["system"]


def test_output_is_trimmed():
    def verbose(**_):
        return {"project_ideas": ["x" * 5000] * 3, "questions": ["y" * 5000] * 5}

    text = brief.build_brief({**ENTRY, "reply_excerpt": "z" * 5000}, LEAD, INDEX, generate=verbose)
    assert len(text) <= brief.MAX_BRIEF_CHARS
    assert max(len(line) for line in text.splitlines()) <= max(brief.MAX_ITEM_CHARS, brief.EXCERPT_CHARS) + 10
    assert "x" * (brief.MAX_ITEM_CHARS + 1) not in text


def test_model_failure_keeps_the_rest():
    def broken(**_):
        raise RuntimeError("401 API key not valid")

    text = brief.build_brief(ENTRY, LEAD, INDEX, generate=broken)
    assert "Unavailable" in text
    assert "Past Client A" in text and "routing costs" in text


def test_model_garbage_keeps_the_rest():
    text = brief.build_brief(ENTRY, LEAD, INDEX, generate=lambda **_: ["not", "a", "dict"])
    assert "Unavailable" in text


def test_no_key_means_no_model_call(monkeypatch):
    import src.llm as llm

    def boom(**_):
        raise AssertionError("must not call the model without a key")

    monkeypatch.setattr(llm, "generate_json", boom)
    text = brief.build_brief(ENTRY, LEAD, INDEX)
    assert "Unavailable" in text


def test_missing_lead_row_and_index_still_brief():
    text = brief.build_brief(ENTRY, {}, None, generate=lambda **_: {})
    assert "Acme Freight Co" in text
    assert "no close match" in text


def test_never_raises(monkeypatch):
    monkeypatch.setattr(brief, "_build", lambda *a: 1 / 0)
    assert brief.build_brief(ENTRY, LEAD, INDEX) == ""


def test_alert_includes_brief(monkeypatch):
    from src.summary import send_hot_lead_alert

    class Sender:
        def send(self, **kwargs):
            self.kwargs = kwargs

    sender = Sender()
    entry = {**ENTRY, "linkedin": "", "thread_link": "",
             "brief": brief.build_brief(ENTRY, LEAD, INDEX, generate=good_model)}
    monkeypatch.setenv("GMAIL_ADDRESS", "bot@example.com")
    send_hot_lead_alert([entry], sheet_id="fake", sender=sender)
    assert "CALL-PREP BRIEF" in sender.kwargs["body"]
    assert "Model routing costs by lane." in sender.kwargs["body"]


def test_past_work_one_per_client_and_strong_matches_first():
    index = PastProjectIndex([
        PastProject(semester="FA25", client="A", keywords=["Logistics"], deliverables="Routing."),
        PastProject(semester="SP25", client="A", keywords=["Logistics"], deliverables="Routing again."),
        PastProject(semester="SP24", client="B", keywords=["Supply Chain"], deliverables="Inventory."),
        PastProject(semester="FA23", client="C", keywords=["Fashion"], deliverables="Logistics-free."),
    ])
    matches = brief.past_matches(LEAD, index)
    assert sorted(p.client for p, _ in matches) == ["A", "B"]  # one per client, C (no shared keyword) left out
    loose_only = PastProjectIndex([
        PastProject(semester="FA23", client="C", keywords=["Fashion"], deliverables="supply chain notes"),
        PastProject(semester="FA22", client="D", keywords=["Food"], deliverables="supply chain logistics"),
    ])
    assert len(brief.past_matches(LEAD, loose_only)) <= 1
