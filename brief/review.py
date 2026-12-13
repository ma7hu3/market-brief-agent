"""Evaluation gate and escalation: check the brief's claims before it is emailed.

1. Number check (code, free): every figure shown with $, % or decimals must appear in the material the
   brief was written from. Misses are handed to the reviewer as suspects.
2. Review (Sonnet): each item's factual claims are judged against that
   material as SUPPORTED / PARTLY_SUPPORTED / UNSUPPORTED / CONTRADICTED.
3. Escalation: anything not fully supported is marked on its card and listed under "Needs your review", along
   with every "thesis broken" call, which is the reader's decision, not the model's. Nothing is silently
   dropped, and if the review can't run the brief still goes out with a warning saying so.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

REVIEW_SYSTEM = """You check an investment brief before it is emailed to the investor.
You get the SOURCE MATERIAL the brief was written from (holdings data, price trends, research notes,
source list) and the brief's items, each with a [ref].
For each item, judge only its factual claims (events, figures, dates, who said what) against the source
material. Opinions, interpretation and suggestions of what to check are not claims.
Verdicts: SUPPORTED (every claim is in the source), PARTLY_SUPPORTED (a claim is missing or stretched),
UNSUPPORTED (the main claim is not in the source), CONTRADICTED (the source says otherwise).
issue: empty for SUPPORTED; otherwise one short sentence naming the exact claim and what the source says or
lacks. An automatic check lists figures it could not find; confirm or clear each one.
Submit one check per item by calling the submit_review tool once; do not reply with text."""

REVIEW_TOOL = {
    "name": "submit_review",
    "description": "Submit a verdict for every brief item.",
    "strict": True,
    "input_schema": {
        "type": "object", "additionalProperties": False, "required": ["checks"],
        "properties": {"checks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["ref", "verdict", "issue"],
            "properties": {
                "ref": {"type": "string"},
                "verdict": {"type": "string",
                            "enum": ["SUPPORTED", "PARTLY_SUPPORTED", "UNSUPPORTED", "CONTRADICTED"]},
                "issue": {"type": "string"}}}}},
    },
}

_NUM = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")


def _items(brief: dict):
    """(ref, label, item, text to check) for every factual item in the brief."""
    def join(item, *fields):
        return " ".join(str(item[f]) for f in fields if item.get(f))

    for h in brief.get("holdings", []):
        yield (f"holdings:{h['code']}", h["code"], h,
               join(h, "what_happened", "why_it_matters", "priced_in", "trend_note"))
    for w in brief.get("watchlist", []):
        yield f"watchlist:{w['code']}", w["code"], w, join(w, "what_happened")
    for i, m in enumerate(brief.get("macro", []), 1):
        yield f"macro:{i}", f"Global markets #{i}", m, join(m, "point")
    for r in brief.get("radar", []):
        yield f"radar:{r['code']}", r["code"], r, join(r, "why_trending", "already_moved", "caution")
    for t in brief.get("themes", []):
        effects = " ".join(f"{e.get('code')}: {e.get('effect', '')}" for e in t.get("effects") or [])
        yield f"theme:{t.get('name')}", f"Theme: {t.get('name')}", t, f"{t.get('overall', '')} {effects}".strip()


def _value(token: str) -> tuple[float, int]:
    digits = token.strip("$%").replace(",", "")
    return float(digits), len(digits.split(".")[1]) if "." in digits else 0


def number_suspects(brief: dict, corpus: str) -> dict[str, list[str]]:
    """Figures in the brief (shown with $, % or decimals) that don't appear in the corpus at the precision
    shown: '4.5%' matches '4.53%', but '12.7%' must be there."""
    known = [abs(_value(t)[0]) for t in _NUM.findall(corpus)]
    out = {}
    for ref, _, _, text in _items(brief):
        missing = []
        for token in _NUM.findall(text):
            if not ("$" in token or "%" in token or "." in token):
                continue  # plain integers: counts, dates, years
            value, decimals = _value(token)
            tolerance = 0.5 * 10 ** -decimals + 1e-9
            if not any(abs(abs(value) - k) <= tolerance for k in known) and token not in missing:
                missing.append(token)
        if missing:
            out[ref] = missing
    return out


def _llm_review(client, cfg: dict, brief: dict, corpus: str, suspects: dict, usage) -> list[dict]:
    lines = []
    for ref, _, _, text in _items(brief):
        hint = (f"\n  Figures the automatic check could not find in the source: {', '.join(suspects[ref])}"
                if ref in suspects else "")
        lines.append(f"[{ref}]\n  {text}{hint}")
    prompt = (f"SOURCE MATERIAL (everything the brief was written from):\n{corpus}\n\n"
              f"BRIEF ITEMS TO CHECK:\n" + "\n".join(lines))
    model = cfg["models"].get("review") or cfg["models"]["synthesis"]
    resp = client.messages.create(model=model, max_tokens=16000, system=REVIEW_SYSTEM,
                                  messages=[{"role": "user", "content": prompt}], tools=[REVIEW_TOOL],
                                  tool_choice={"type": "auto"})
    usage.add(model, resp.usage)
    block = next((b for b in resp.content if getattr(b, "type", None) == "tool_use"
                  and getattr(b, "name", None) == "submit_review"), None)
    if block is None or resp.stop_reason == "max_tokens":
        raise RuntimeError(f"review returned no verdicts (stop_reason={resp.stop_reason})")
    return list(dict(block.input).get("checks") or [])


def apply(brief: dict, issues: dict[str, str]) -> None:
    """Mark items with their issue and build the 'Needs your review' list."""
    escalations = []
    for ref, label, item, _ in _items(brief):
        if ref in issues:
            item["review_issue"] = issues[ref]
            code = label if ref.split(":")[0] in ("holdings", "watchlist", "radar") else None
            escalations.append({"ref": ref, "code": code, "label": label, "reason": issues[ref]})
    for h in brief.get("holdings", []):
        if h.get("status") == "THESIS_BROKEN":
            escalations.append({"ref": f"holdings:{h['code']}", "code": h["code"], "label": h["code"],
                                "reason": "Marked 'thesis broken'. Whether to act is your call, not the brief's: "
                                          "check the sources first."})
    brief["escalations"] = escalations


def run(client, cfg: dict, brief: dict, corpus: str, usage) -> str | None:
    """Review the brief in place. Returns a warning for the email if the review itself couldn't run."""
    suspects = number_suspects(brief, corpus)
    try:
        checks = _llm_review(client, cfg, brief, corpus, suspects, usage)
    except Exception as e:  # noqa: BLE001 - the brief still goes out, with the gap stated
        log.warning("Review failed: %s", e)
        apply(brief, {ref: f"These figures weren't found in the research it was based on: {', '.join(nums)}."
                      for ref, nums in suspects.items()})
        brief["review"] = {"ran": False, "error": f"{type(e).__name__}: {e}"[:300]}
        return (f"The quality check didn't run today ({type(e).__name__}), so claims in this brief are "
                f"unverified. Figures not found in the research are marked for review.")
    issues = {c["ref"]: c.get("issue") or c["verdict"].replace("_", " ").lower()
              for c in checks if c.get("verdict") != "SUPPORTED"}
    apply(brief, issues)
    brief["review"] = {"ran": True, "checks": checks, "number_suspects": suspects}
    log.info("Review: %d items checked, %d need review", len(checks), len(brief["escalations"]))
    return None
