"""Two-stage pipeline: a cheap model searches and takes notes, a stronger model writes the brief.

Stage 1 (research model + web search): three calls - portfolio news, global markets, trending stocks.
Stage 2 (synthesis model, no tools): turns the notes into a structured brief via a forced tool call,
so the output is machine-readable (for the email template and the scoring ledger).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from .tickers import display, market, normalize_code

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- prompts

RESEARCH_SYSTEM = """You gather news for a long-term individual investor's morning brief.
Use web search. Report facts with dates. Be concise.
Do not give opinions or recommendations; a later step does the analysis.
If you find nothing material for a security, write "nothing material" rather than padding.
Ignore articles that only describe a price move without a cause, sponsored content and stock-promotion sites."""

PORTFOLIO_PROMPT = """Today is {today} (Singapore time). Lookback window: {lookback}.

Find MATERIAL news for the securities below. Material means: earnings or guidance changes, M&A,
major customers or contracts won or lost, regulatory or legal action, product failures or recalls,
management departures, accounting or governance problems, capital raises or dilution, dividend
changes, analyst rating changes with stated reasons, and sector or policy news that directly hits
the company.

Holdings (search these first):
{holdings}

Themes the investor tracks (several holdings ride on the same trend; also search for news that
moves the shared trend, e.g. big tech AI spending plans or chip prices for an AI theme):
{themes}

Watchlist:
{watchlist}

Budget: about {searches} searches. Combine names in one search where sensible. Broad index ETFs
only need news if something affects the fund itself; otherwise skip them.

Output one block per security:
CODE - Name
- [date] what happened (one or two sentences, facts only)
or
CODE - nothing material"""

MACRO_PROMPT = """Today is {today} (Singapore time). Lookback window: {lookback}.

Find the 5-8 most market-moving global developments in the window: central bank decisions and
speeches, inflation and jobs data, bond yields, major index moves and their stated causes,
geopolitics, trade policy, commodities, and anything affecting USD/SGD.
For each: date, what happened, the market reaction if reported. Facts only.{week_ahead}"""

WEEK_AHEAD_ADDON = """

Also list the key scheduled events for the coming week: central bank meetings, major data
releases, and earnings dates for these companies: {tickers}."""

RADAR_PROMPT = """Today is {today} (Singapore time).

Find which stocks individual investors and financial media are discussing most in the last few
days: for example Reddit investing communities, StockTwits trending lists, "most active" or
"trending" pages, and financial news. Exclude these, which the investor already holds or watches:
{exclude}.

For up to 6 names give: ticker and exchange, company name, why it is being discussed, rough market
cap, whether the company is profitable, and how much the stock has already moved recently.
Say clearly when the attention comes mainly from social media rather than company news."""

SYNTH_SYSTEM = """You write a morning investment brief for one person: a long-term investor based in
Singapore who reads it at 9am and, if anything, acts at the next market open. They do not trade intraday.

Rules:
1. The default is no action. On most days most holdings have nothing material; say so briefly.
2. Judge news against the investor's thesis (why they own it). Classify each holding as
   THESIS_BROKEN, THESIS_WEAKENED, NO_CHANGE or THESIS_STRENGTHENED. Use BROKEN only when the
   news removes the main reason to own it.
3. Never tell the reader to buy or sell. Write "what to check": concrete questions or data to look
   at before deciding.
4. Say when news is probably already in the price (for example it broke during the last US session
   or after hours), so the reader doesn't expect to trade ahead of it.
5. Purchase price and profit/loss are context only. Never suggest acting because a position is up
   or down; that is anchoring.
6. Use ONLY the research notes provided. Do not add facts, figures or dates from memory. If the
   notes are thin or conflict, say so in data_gaps.
7. Cite source ids exactly as given (e.g. "S3"). Leave source_ids empty if a point has no source.
8. Radar names are not recommendations. Be blunt about hype, losses, and how much has already moved.
9. Be concise: one or two sentences per field.
10. Use the exact security codes given (e.g. "US.NVDA") in code fields. For radar names use the same
    format with a market prefix: US., HK., SG., SH., SZ., JP.
11. In sentences, call companies by their usual name (DBS, OCBC, NVIDIA), never by code (D05, O39)."""

SYNTH_PROMPT = """Date: {today}. Edition: {edition}.

HOLDINGS (code | name | thesis | average price paid | P/L% | price trend):
{holdings}

THEMES (name: holdings that share the trend):
{themes}

WATCHLIST:
{watchlist}

RESEARCH NOTES - PORTFOLIO NEWS:
{portfolio_notes}

RESEARCH NOTES - GLOBAL MARKETS:
{macro_notes}

RESEARCH NOTES - TRENDING STOCKS:
{radar_notes}

SOURCES:
{sources}

Write the brief by calling the submit_brief tool exactly once; do not reply with text. Include every holding.
The price trend is measured from daily closes, not a forecast. When it shows something notable, write
a trend_note that links it to the news or the thesis (or says the notes don't explain it); a
"momentum" thesis treats falling below the 200-day average as the uptrend weakening.
For each theme listed, add one themes entry: the overall trend today and one effect line per holding
in it (they can be affected differently). Leave themes empty if none are listed. For the watchlist, include only names
with material news. At most {max_macro} macro points and {max_radar} radar names.{weekly_note}"""

_STRS = {"type": "array", "items": {"type": "string"}}

BRIEF_TOOL = {
    "name": "submit_brief",
    "description": "Submit the structured morning brief.",
    "input_schema": {
        "type": "object",
        "properties": {
            "headline": {"type": "string", "description": "One sentence: the single most important thing "
                         "for this investor today. If nothing material, say so plainly."},
            "holdings": {"type": "array", "items": {"type": "object", "properties": {
                "code": {"type": "string"},
                "status": {"type": "string", "enum": ["THESIS_BROKEN", "THESIS_WEAKENED", "NO_CHANGE",
                                                       "THESIS_STRENGTHENED"]},
                "what_happened": {"type": "string"},
                "why_it_matters": {"type": "string"},
                "what_to_check": {"type": "string"},
                "priced_in": {"type": "string", "description": "Whether the market has likely reacted already."},
                "trend_note": {"type": "string", "description": "Only if the trend data shows something "
                               "notable (an unusual move, below its 200-day average, far behind the market): "
                               "one sentence linking it to the news or the thesis. Otherwise empty."},
                "source_ids": _STRS}, "required": ["code", "status", "what_happened"]}},
            "watchlist": {"type": "array", "items": {"type": "object", "properties": {
                "code": {"type": "string"},
                "signal": {"type": "string", "enum": ["RISK", "OPPORTUNITY", "INFO"]},
                "what_happened": {"type": "string"},
                "what_to_check": {"type": "string"},
                "source_ids": _STRS}, "required": ["code", "signal", "what_happened"]}},
            "macro": {"type": "array", "items": {"type": "object", "properties": {
                "point": {"type": "string"}, "source_ids": _STRS}, "required": ["point"]}},
            "radar": {"type": "array", "items": {"type": "object", "properties": {
                "code": {"type": "string"},
                "name": {"type": "string"},
                "why_trending": {"type": "string"},
                "makes_money": {"type": "string", "enum": ["YES", "NO", "UNCLEAR"]},
                "already_moved": {"type": "string"},
                "caution": {"type": "string"},
                "source_ids": _STRS}, "required": ["code", "why_trending", "makes_money"]}},
            "week_ahead": {"type": "array", "items": {"type": "object", "properties": {
                "when": {"type": "string"}, "event": {"type": "string"},
                "relevance": {"type": "string"}, "source_ids": _STRS}, "required": ["when", "event"]}},
            "suggested_theses": {"type": "array", "description": "Only for holdings with no recorded thesis.",
                                 "items": {"type": "object", "properties": {
                                     "code": {"type": "string"}, "thesis": {"type": "string"}},
                                     "required": ["code", "thesis"]}},
            "themes": {"type": "array", "description": "One entry per theme listed in THEMES.",
                       "items": {"type": "object", "properties": {
                           "name": {"type": "string"},
                           "trend": {"type": "string", "enum": ["STRENGTHENING", "WEAKENING", "MIXED",
                                                                "NO_CHANGE"]},
                           "overall": {"type": "string", "description": "What today's news means for the "
                                       "shared trend, in one or two sentences."},
                           "effects": {"type": "array", "items": {"type": "object", "properties": {
                               "code": {"type": "string"},
                               "effect": {"type": "string", "description": "How this holding in particular "
                                          "is affected, in one sentence."}},
                               "required": ["code", "effect"]}},
                           "source_ids": _STRS}, "required": ["name", "trend", "overall", "effects"]}},
            "data_gaps": {"type": "string", "description": "What you could not verify or found thin."},
        },
        "required": ["headline", "holdings", "watchlist", "macro", "radar", "suggested_theses", "themes"],
    },
}


def _close_objects(node):
    """Strict tool use requires additionalProperties: false on every object in the schema."""
    if isinstance(node, dict):
        if node.get("type") == "object":
            node["additionalProperties"] = False
        for v in node.values():
            _close_objects(v)
    elif isinstance(node, list):
        for v in node:
            _close_objects(v)


# strict: the API guarantees the input matches the schema, so "required" sections can't be skipped.
_close_objects(BRIEF_TOOL["input_schema"])
BRIEF_TOOL["strict"] = True


# ---------------------------------------------------------------- bookkeeping

@dataclass
class Sources:
    """Numbered source list (S1, S2, ...) shared by all research calls."""
    items: list[tuple[str, str]] = field(default_factory=list)  # (url, title)
    _index: dict[str, str] = field(default_factory=dict)

    def add(self, url: str, title: str = "") -> str:
        if url not in self._index:
            self.items.append((url, title or url))
            self._index[url] = f"S{len(self.items)}"
        return self._index[url]

    def as_dict(self) -> dict[str, tuple[str, str]]:
        return {f"S{i + 1}": item for i, item in enumerate(self.items)}

    def render(self) -> str:
        return "\n".join(f"S{i + 1}: {t} - {u}" for i, (u, t) in enumerate(self.items)) or "(none)"


@dataclass
class UsageLog:
    calls: list[tuple[str, int, int, int]] = field(default_factory=list)  # model, in, out, searches

    def add(self, model: str, usage) -> None:
        inp = sum(int(getattr(usage, k, 0) or 0) for k in
                  ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        out = int(getattr(usage, "output_tokens", 0) or 0)
        stu = getattr(usage, "server_tool_use", None)
        searches = int(getattr(stu, "web_search_requests", 0) or 0) if stu else 0
        self.calls.append((model, inp, out, searches))

    @property
    def input_tokens(self) -> int:
        return sum(c[1] for c in self.calls)

    @property
    def output_tokens(self) -> int:
        return sum(c[2] for c in self.calls)

    @property
    def searches(self) -> int:
        return sum(c[3] for c in self.calls)

    def cost(self, pricing: dict) -> float:
        total = 0.0
        for model, inp, out, searches in self.calls:
            p = pricing.get(model, {})
            over = inp > 100_000 and "input_over_100k" in p
            total += inp / 1e6 * (p["input_over_100k"] if over else p.get("input", 0))
            total += out / 1e6 * (p["output_over_100k"] if over else p.get("output", 0))
            total += searches * pricing.get("web_search_per_1000", 10.0) / 1000
        return round(total, 4)


# ---------------------------------------------------------------- calls

def _search_call(client, model: str, tool_type: str, prompt: str, max_uses: int,
                 sources: Sources, usage: UsageLog, max_tokens: int = 16000, label: str = "research",
                 effort: str = "low") -> str:
    """Run one research call with web search; return notes with [S#] markers for cited sources.
    max_tokens covers the model's thinking as well as its notes: at 4000 every call ran out before writing
    anything (seen live, Nov 2026). Low effort keeps the thinking short; the analysis happens later."""
    messages = [{"role": "user", "content": prompt}]
    blocks, used, out_tokens, in_tokens, peak_in, resp = [], 0, 0, 0, 0, None
    for _ in range(3):  # server tools can pause long turns; continue at most twice
        remaining = max_uses - used  # keep the search budget across continuations
        tools = [{"type": tool_type, "name": "web_search", "max_uses": max(1, remaining)}]
        resp = client.messages.create(model=model, max_tokens=max_tokens, system=RESEARCH_SYSTEM,
                                      messages=messages, tools=tools, output_config={"effort": effort})
        usage.add(model, resp.usage)
        used += usage.calls[-1][3]
        out_tokens += usage.calls[-1][2]
        in_tokens += usage.calls[-1][1]
        peak_in = max(peak_in, usage.calls[-1][1])  # pricing tier is per request: >100k input costs 5x
        blocks.extend(resp.content)
        if resp.stop_reason != "pause_turn" or used >= max_uses:
            break
        messages = [messages[0], {"role": "assistant", "content": resp.content}]
    parts = []
    for b in blocks:
        if getattr(b, "type", None) != "text":
            continue
        ids = []
        for c in getattr(b, "citations", None) or []:
            url = getattr(c, "url", None)
            if url:
                ids.append(sources.add(url, getattr(c, "title", "") or ""))
        marker = (" [" + ", ".join(dict.fromkeys(ids)) + "]") if ids else ""
        parts.append(b.text + marker)
    notes = "".join(parts).strip()
    if getattr(resp, "stop_reason", None) == "max_tokens":  # never let a cut-off look like "no news"
        log.warning("Research %s was cut off at max_tokens=%d", label, max_tokens)
        notes = (notes + "\n\n(NOTE: research was cut off here; coverage is incomplete.)" if notes else
                 "(research was cut off before any notes were written; this coverage is missing, not empty)")
    notes = notes or "(no notes returned)"
    log.info("Research %s: stop_reason=%s searches=%d input_tokens=%d peak_request_input=%d output_tokens=%d "
             "notes_chars=%d", label, getattr(resp, "stop_reason", None), used, in_tokens, peak_in, out_tokens,
             len(notes))
    return notes


def theme_lines(cfg: dict, only: set[str] | None = None) -> str:
    """config.yaml `themes:` ({name: [codes]}) as 'AI spending: NVDA, MU' lines, optionally limited to `only`."""
    lines = []
    for name, codes in (cfg.get("themes") or {}).items():
        codes = [normalize_code(str(c)) for c in codes]
        codes = [c for c in codes if only is None or c in only]
        if codes:
            lines.append(f"{name}: {', '.join(display(c) for c in codes)}")
    return "\n".join(lines) or "(none)"


def gather(client, cfg: dict, holdings, watchlist: list[dict], theses: dict, today: date,
           weekly: bool) -> tuple[dict[str, str], Sources, UsageLog]:
    models, budget = cfg["models"], cfg["budget"]
    tool_type = models.get("web_search_tool", "web_search_20250305")
    room = {"max_tokens": int(models.get("research_max_tokens", 16000)),
            "effort": models.get("research_effort", "low")}
    sources, usage = Sources(), UsageLog()
    today_s = today.strftime("%A %d %B %Y")
    lookback = ("the past 3 days (the weekend) plus the past week's biggest stories" if weekly
                else "the past 36 hours, i.e. since before the previous US market close")

    macro_n = int(budget.get("macro_searches", 4))
    radar_n = int(budget.get("radar_searches", 4))
    portfolio_n = max(4, int(budget["max_searches_per_run"]) - macro_n - radar_n)

    h_lines = "\n".join(f"{h.code} - {h.name}" for h in holdings) or "(none)"
    w_lines = "\n".join(f"{w['code']} - {w.get('name', '')}" for w in watchlist) or "(none)"
    all_codes = [h.code for h in holdings] + [w["code"] for w in watchlist]

    # Holdings and watchlist get separate calls: search results pile up inside one request, and Haiku 5.5
    # bills a request's whole input at 5x once it passes 100k tokens. Same total searches, holdings first.
    watch_n = (max(2, portfolio_n // 3) if holdings else portfolio_n) if watchlist else 0
    hold_n = portfolio_n - watch_n
    parts = []
    # Holdings are split per market too (seen live: one 8-search holdings call peaked at 129k input tokens).
    # Each market gets a share of the searches by its number of holdings, and only its own themes.
    groups: dict[str, list] = {}
    for h in holdings:
        groups.setdefault(market(h.code), []).append(h)
    left = hold_n
    for i, (mkt, group) in enumerate(groups.items()):
        n = left if i == len(groups) - 1 else max(1, round(hold_n * len(group) / len(holdings)))
        left -= n
        parts.append(_search_call(
            client, models["research"], tool_type,
            PORTFOLIO_PROMPT.format(today=today_s, lookback=lookback,
                                    holdings="\n".join(f"{h.code} - {h.name}" for h in group),
                                    themes=theme_lines(cfg, {h.code for h in group}),
                                    watchlist="(researched separately)", searches=n),
            n, sources, usage, label=f"holdings {mkt}", **room))
    if watchlist:
        parts.append(_search_call(
            client, models["research"], tool_type,
            PORTFOLIO_PROMPT.format(today=today_s, lookback=lookback, holdings="(none)", themes="(none)",
                                    watchlist=w_lines, searches=watch_n),
            watch_n, sources, usage, label="watchlist", **room))
    notes = {"portfolio": "\n\n".join(parts) or "(no holdings or watchlist)"}
    notes["macro"] = _search_call(
        client, models["research"], tool_type,
        MACRO_PROMPT.format(today=today_s, lookback=lookback, week_ahead=(
            WEEK_AHEAD_ADDON.format(tickers=", ".join(display(h.code) for h in holdings) or "none")
            if weekly else "")),
        macro_n, sources, usage, label="macro", **room)
    notes["radar"] = _search_call(
        client, models["research"], tool_type,
        RADAR_PROMPT.format(today=today_s, exclude=", ".join(display(c) for c in all_codes) or "none"),
        radar_n, sources, usage, label="radar", **room)
    return notes, sources, usage


def synthesize(client, cfg: dict, holdings, watchlist: list[dict], theses: dict, notes: dict,
               sources: Sources, usage: UsageLog, today: date, weekly: bool,
               trends: dict | None = None) -> dict:
    prompt = synth_prompt(cfg, holdings, watchlist, theses, notes, sources, today, weekly, trends)
    model = cfg["models"]["synthesis"]
    # Current models (Sonnet 5.5, Opus 5.5, ...) reject a forced tool_choice ("tool"/"any") with a 400,
    # so ask for the tool call in the prompt and nudge once if the model answers in plain text.
    # max_tokens is a ceiling shared by thinking and the brief; streaming is required at this size.
    messages = [{"role": "user", "content": prompt}]
    resp = None
    for _ in range(2):
        with client.messages.stream(model=model, max_tokens=64000, system=SYNTH_SYSTEM, messages=messages,
                                    tools=[BRIEF_TOOL], tool_choice={"type": "auto"}) as stream:
            resp = stream.get_final_message()
        usage.add(model, resp.usage)
        block = next((b for b in resp.content if getattr(b, "type", None) == "tool_use"
                      and getattr(b, "name", "submit_brief") == "submit_brief"), None)
        log.info("Synthesis: stop_reason=%s output_tokens=%s brief=%s", resp.stop_reason,
                 getattr(resp.usage, "output_tokens", "?"),
                 None if block is None else {k: (len(v) if isinstance(v, list) else type(v).__name__)
                                             for k, v in dict(block.input).items()})
        if resp.stop_reason == "max_tokens":  # a cut-off tool call parses to a partial brief
            break
        if block is not None:
            return clean_brief(dict(block.input), holdings, sources, cfg)
        if resp.stop_reason not in ("end_turn", "stop_sequence"):  # refusal etc.: a nudge won't help
            break
        messages += [{"role": "assistant", "content": resp.content},
                     {"role": "user", "content": "Submit the brief now by calling the submit_brief tool. "
                                                 "Do not reply with text."}]
    raise RuntimeError(f"Synthesis returned no brief (stop_reason={resp.stop_reason})")


def synth_prompt(cfg: dict, holdings, watchlist: list[dict], theses: dict, notes: dict, sources: Sources,
                 today: date, weekly: bool, trends: dict | None = None) -> str:
    """Everything the brief is written from: holdings data, price trends, research notes and sources.
    The review step checks the brief against exactly this text."""
    from .trends import prompt_line

    def fmt(v, suffix=""):
        return "n/a" if v is None else f"{v:,.2f}{suffix}"

    trends = trends or {}

    def cost_text(h):
        from .emailer import avg_price_paid
        avg = avg_price_paid(h)
        if avg is not None and avg <= 0.005:
            return "no cost basis (e.g. shares received free; a tiny position)"
        return f"{fmt(avg)} {h.currency}"

    h_lines = "\n".join(
        f"{h.code} | {h.name} | {theses.get(h.code, 'NO THESIS RECORDED')} | "
        f"{cost_text(h)} | {fmt(h.pl_ratio, '%')} | "
        f"{prompt_line(trends[h.code]) if h.code in trends else 'no price data'}" for h in holdings) or "(none)"
    w_lines = "\n".join(f"{w['code']} | {w.get('name', '')}" for w in watchlist) or "(none)"
    prompt = SYNTH_PROMPT.format(
        today=today.strftime("%A %d %B %Y"),
        edition="WEEKLY (Monday: weekend recap + week ahead)" if weekly else "DAILY",
        holdings=h_lines, watchlist=w_lines, themes=theme_lines(cfg),
        portfolio_notes=notes["portfolio"], macro_notes=notes["macro"], radar_notes=notes["radar"],
        sources=sources.render(), max_macro=5, max_radar=int(cfg["budget"].get("max_radar_names", 3)),
        weekly_note=" Fill week_ahead from the notes." if weekly else " Leave week_ahead empty.")
    return prompt


def clean_brief(brief: dict, holdings, sources: Sources, cfg: dict) -> dict:
    """Defensive clean-up: valid source ids, normalized codes, caps, every holding present."""
    valid = set(sources.as_dict())
    for theme in brief.get("themes") or []:
        for effect in theme.get("effects") or []:
            effect["code"] = normalize_code(effect["code"])
    for key in ("holdings", "watchlist", "macro", "radar", "week_ahead", "suggested_theses", "themes"):
        items = brief.get(key) or []
        for item in items:
            if "source_ids" in item:
                item["source_ids"] = [s for s in item["source_ids"] if s in valid]
            if item.get("code"):
                item["code"] = normalize_code(item["code"])
        brief[key] = items
    brief["macro"] = brief["macro"][:5]
    brief["radar"] = brief["radar"][: int(cfg["budget"].get("max_radar_names", 3))]
    covered = {h["code"] for h in brief["holdings"]}
    for h in holdings:  # the model must not silently drop a holding
        if h.code not in covered:
            brief["holdings"].append({"code": h.code, "status": "NO_CHANGE",
                                      "what_happened": "Not covered in today's research.", "source_ids": []})
    brief.setdefault("headline", "Morning brief")
    brief.setdefault("data_gaps", "")
    return brief
