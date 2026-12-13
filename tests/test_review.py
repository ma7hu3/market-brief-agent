"""Evaluation gate and escalation: check each claim against what the brief was written from."""
from types import SimpleNamespace

from brief import review

CORPUS = """HOLDINGS: US.MU | Micron | 1,150.00 USD | last close (25 Nov) -4.5% on the day
RESEARCH NOTES: [Nov 25] Micron fell 4.53% to $601.25 after TrendForce said Chinese cloud firms cut orders. [S4]
Dell raised FY2027 revenue guidance to $202 billion from $192 billion. [S6]"""


def _brief():
    return {
        "headline": "h",
        "holdings": [
            {"code": "US.MU", "status": "THESIS_WEAKENED", "what_happened": "Micron fell 4.5% to $601.25.",
             "why_it_matters": "Memory demand risk."},
            {"code": "US.DELL", "status": "THESIS_STRENGTHENED",
             "what_happened": "Dell raised guidance to $202 billion, a 12.7% jump in profit."},
            {"code": "US.NVDA", "status": "THESIS_BROKEN", "what_happened": "x"},
        ],
        "watchlist": [], "radar": [], "themes": [],
        "macro": [{"point": "Treasury yields hit 4.95%."}],
    }


def test_number_check_flags_figures_missing_from_the_source():
    suspects = review.number_suspects(_brief(), CORPUS)
    assert "holdings:US.MU" not in suspects  # 4.5% matches 4.53% at the precision shown; $601.25 is there
    assert suspects["holdings:US.DELL"] == ["12.7%"]  # $202 is there, 12.7% is not
    assert suspects["macro:1"] == ["4.95%"]


def _client(checks=None, fail=False):
    calls = []

    def create(**kw):
        calls.append(kw)
        if fail:
            raise RuntimeError("overloaded")
        block = SimpleNamespace(type="tool_use", name="submit_review", input={"checks": checks or []})
        return SimpleNamespace(content=[block], stop_reason="tool_use",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1, iterations=None))

    return SimpleNamespace(messages=SimpleNamespace(create=create)), calls


CFG = {"models": {"synthesis": "s", "review": "claude-sonnet-5-5"}}


def test_review_verdicts_become_escalations():
    from brief.research import UsageLog
    client, calls = _client([
        {"ref": "holdings:US.MU", "verdict": "SUPPORTED", "issue": ""},
        {"ref": "holdings:US.DELL", "verdict": "PARTLY_SUPPORTED",
         "issue": "The 12.7% profit jump is not in the research notes."},
        {"ref": "macro:1", "verdict": "UNSUPPORTED", "issue": "No source gives a 4.95% yield."},
    ])
    brief = _brief()
    assert review.run(client, CFG, brief, CORPUS, UsageLog()) is None
    prompt = calls[0]["messages"][0]["content"]
    assert CORPUS in prompt and "[holdings:US.DELL]" in prompt and "12.7%" in prompt.split("[holdings:US.DELL]")[1]
    assert calls[0]["model"] == "claude-sonnet-5-5"
    assert "review_issue" not in brief["holdings"][0]
    assert brief["holdings"][1]["review_issue"] == "The 12.7% profit jump is not in the research notes."
    assert brief["macro"][0]["review_issue"] == "No source gives a 4.95% yield."
    refs = [e["ref"] for e in brief["escalations"]]
    assert refs == ["holdings:US.DELL", "macro:1", "holdings:US.NVDA"]  # thesis broken: always your call
    assert brief["escalations"][1]["label"] == "Global markets #1"


def test_review_failure_falls_back_to_the_number_check_and_says_so():
    from brief.research import UsageLog
    client, _ = _client(fail=True)
    brief = _brief()
    warning = review.run(client, CFG, brief, CORPUS, UsageLog())
    assert "quality check didn't run" in warning
    assert "12.7%" in brief["holdings"][1]["review_issue"]
    assert {e["ref"] for e in brief["escalations"]} == {"holdings:US.DELL", "macro:1", "holdings:US.NVDA"}


def test_review_without_a_verdict_counts_as_a_failure():
    from brief.research import UsageLog

    def create(**kw):
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="All fine.")], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1, iterations=None))

    warning = review.run(SimpleNamespace(messages=SimpleNamespace(create=create)), CFG, _brief(), CORPUS,
                         UsageLog())
    assert warning and "quality check didn't run" in warning
