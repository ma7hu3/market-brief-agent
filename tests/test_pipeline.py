"""End-to-end dry run with fake moomoo, fake Claude and fake prices: no network needed."""
from types import SimpleNamespace

import pytest

from brief import main as brief_main
from brief import research
from brief.moomoo_client import Holding
from tests.test_ledger import FakePrices


def usage(i=1000, o=200, s=0):
    return SimpleNamespace(input_tokens=i, output_tokens=o, cache_creation_input_tokens=0,
                           cache_read_input_tokens=0, server_tool_use=SimpleNamespace(web_search_requests=s))


def text(t, urls=()):
    return SimpleNamespace(type="text", text=t,
                           citations=[SimpleNamespace(url=u, title=f"Title {u[-1]}") for u in urls])


BRIEF = {
    "headline": "NVDA guidance cut is the one thing that matters today.",
    "holdings": [
        {"code": "US.NVDA", "status": "THESIS_WEAKENED", "what_happened": "Cut data-centre guidance.",
         "why_it_matters": "Core of the thesis.", "what_to_check": "Next quarter's capex comments.",
         "priced_in": "Fell 8% after hours.", "source_ids": ["S1", "S99"]},
        # US.VOO deliberately omitted: clean_brief must add it back
    ],
    "watchlist": [{"code": "AMD", "signal": "OPPORTUNITY", "what_happened": "New customer.",
                   "source_ids": ["S2"]}],
    "macro": [{"point": f"Point {i}", "source_ids": ["S3"]} for i in range(7)],
    "radar": [{"code": "US.XYZ", "name": "XYZ Corp", "why_trending": "Reddit", "makes_money": "NO",
               "already_moved": "+120% in a month", "caution": "Pure hype."} for _ in range(5)],
    "suggested_theses": [{"code": "US.VOO", "thesis": "Core index holding."}],
}


def is_review(kw) -> bool:
    return any(t.get("name") == "submit_review" for t in kw.get("tools") or [])


def fake_client():
    m = FakeMessages()
    return SimpleNamespace(messages=m)


def is_synthesis(kw) -> bool:
    return any(t.get("name") == "submit_brief" for t in kw.get("tools") or [])


def brief_call(brief=None):
    return SimpleNamespace(content=[SimpleNamespace(type="tool_use", name="submit_brief",
                                                    input=dict(brief or BRIEF))],
                           usage=usage(5000, 1500), stop_reason="tool_use")


class _Stream:
    """Stands in for the SDK's MessageStream context manager."""

    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class FakeMessages:
    def __init__(self):
        self.calls = []

    def stream(self, **kw):
        return _Stream(self.create(**kw))

    def create(self, **kw):
        self.calls.append(kw)
        if is_synthesis(kw):
            return brief_call()
        if is_review(kw):
            return SimpleNamespace(content=[SimpleNamespace(type="tool_use", name="submit_review",
                                                            input={"checks": []})],
                                   usage=usage(), stop_reason="tool_use")
        n = len(self.calls)
        if n == 1:  # first research call pauses once, to exercise continuation
            return SimpleNamespace(content=[text("NVDA cut guidance.", ["https://a.com/1"])],
                                   usage=usage(s=3), stop_reason="pause_turn")
        return SimpleNamespace(content=[text(f"notes {n}", [f"https://b.com/{n}"])],
                               usage=usage(s=2), stop_reason="end_turn")


class FakeMoomoo:
    def __init__(self, *a, **k):
        pass

    def holdings(self):
        return [Holding("US.NVDA", "NVIDIA", 10, 120.0, 150.0, 25.0, 1500.0, "USD", "STOCK"),
                Holding("US.VOO", "Vanguard S&P 500", 5, 400.0, 500.0, 25.0, 2500.0, "USD", "ETF"),
                Holding("US.AAPL260116C200000", "AAPL call", 1, 5.0, 6.0, 20.0, 600.0, "USD", "OPTION")], []

    def watchlist_codes(self, groups):
        return [{"code": "US.AMD", "name": "AMD"}, {"code": "US.NVDA", "name": "NVIDIA"}], []


def test_dry_run_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})  # independent of the real theses.yaml
    client = fake_client()
    out = tmp_path / "preview.html"
    args = SimpleNamespace(mode="weekly", dry_run=True, out=str(out))

    assert brief_main.cmd_run(args, client=client, provider=FakePrices({})) == 0
    html = out.read_text(encoding="utf-8")
    assert "NVDA guidance cut" in html and "Thesis weakened" in html
    assert "Skipped 1 option position" in html
    assert "Week ahead" not in html  # model returned none
    assert html.count("XYZ Corp") == 3  # radar capped at 3
    positions_part = html.split("Your positions")[1]  # overall P/L lives in the table
    assert "+300.00" in positions_part and "+25.0%" in positions_part
    nvda_card = html.split("Thesis weakened")[1].split("Your positions")[0]
    assert "Day " in nvda_card and "vs the previous close" in nvda_card and "P/L" not in nvda_card
    positions = html.split("Your positions")[1].split("Watchlist")[0]
    for cell in ("NVIDIA", "1,200.00", "+300.00", "Vanguard S&amp;P 500", "2,000.00", "+500.00"):
        assert cell in positions
    assert "Total USD" in positions and "3,200.00" in positions and "+800.00" in positions
    assert not (tmp_path / "ledger.csv").exists()  # dry runs never write the ledger

    calls = client.messages.calls
    research_calls = [c for c in calls if not is_synthesis(c) and not is_review(c)]
    assert len(research_calls) == 5  # holdings (paused once) + watchlist + macro + radar
    assert research_calls[1]["messages"][1]["role"] == "assistant"  # continuation after pause_turn
    synth_prompt = calls[-1]["messages"][0]["content"]
    assert "US.NVDA | NVIDIA | NO THESIS RECORDED" in synth_prompt
    assert "US.AMD | AMD" in synth_prompt and "US.NVDA | NVIDIA\n" not in synth_prompt.split("WATCHLIST:")[1]


def test_clean_brief_and_cost():
    src = research.Sources()
    src.add("https://a.com/1", "A")
    cfg = {"budget": {"max_radar_names": 3}}
    holdings = [Holding("US.NVDA", "", 1, None, None, None, None, "", ""),
                Holding("US.VOO", "", 1, None, None, None, None, "", "")]
    b = research.clean_brief({k: (list(v) if isinstance(v, list) else v) for k, v in BRIEF.items()},
                             holdings, src, cfg)
    assert b["holdings"][0]["source_ids"] == ["S1"]  # S99 dropped
    assert {h["code"] for h in b["holdings"]} == {"US.NVDA", "US.VOO"}
    assert len(b["macro"]) == 5 and len(b["radar"]) == 3
    assert b["watchlist"][0]["code"] == "US.AMD"

    u = research.UsageLog()
    u.add("claude-haiku-5-5", usage(200_000, 1000, 10))  # over 100k: higher tier
    u.add("claude-sonnet-5-5", usage(10_000, 2000, 0))
    pricing = {"claude-haiku-5-5": {"input": 0.1, "output": 0.5, "input_over_100k": 0.5, "output_over_100k": 2.5},
               "claude-sonnet-5-5": {"input": 2, "output": 10}, "web_search_per_1000": 10}
    expected = 0.2 * 0.5 + 0.001 * 2.5 + 0.10 + 0.01 * 2 + 0.002 * 10
    assert abs(u.cost(pricing) - round(expected, 4)) < 1e-9


class FakeSynth:
    """Synthesis-only fake: answers with plain text first, then calls submit_brief."""

    def __init__(self, replies):
        self.calls, self.replies = [], list(replies)

    def stream(self, **kw):
        self.calls.append(kw)
        return _Stream(self.replies.pop(0))


def _synth(client):
    src = research.Sources()
    src.add("https://a.com/1", "A")
    cfg = {"models": {"synthesis": "claude-sonnet-5-5"}, "budget": {"max_radar_names": 3}}
    holdings = [Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", "")]
    notes = {"portfolio": "p", "macro": "m", "radar": "r"}
    from datetime import date
    return research.synthesize(client, cfg, holdings, [], {}, notes, src, research.UsageLog(),
                               date(2026, 11, 24), False)


def test_synthesis_never_forces_tool_choice():
    # Claude Sonnet 5.5 (and other current models) reject tool_choice "tool"/"any" with a 400.
    client = SimpleNamespace(messages=FakeSynth([brief_call()]))
    brief = _synth(client)
    assert brief["headline"].startswith("NVDA")
    (call,) = client.messages.calls
    assert call.get("tool_choice", {"type": "auto"})["type"] not in ("tool", "any")


def test_synthesis_nudges_once_when_model_answers_in_text():
    text_reply = SimpleNamespace(content=[text("Here is the brief: ...")], usage=usage(), stop_reason="end_turn")
    client = SimpleNamespace(messages=FakeSynth([text_reply, brief_call()]))
    brief = _synth(client)
    assert brief["headline"].startswith("NVDA")
    first, second = client.messages.calls
    assert second["messages"][1]["role"] == "assistant"
    assert "submit_brief" in second["messages"][2]["content"]


def test_synthesis_gives_up_after_one_nudge():
    text_reply = SimpleNamespace(content=[text("no tool")], usage=usage(), stop_reason="end_turn")
    client = SimpleNamespace(messages=FakeSynth([text_reply, text_reply]))
    import pytest
    with pytest.raises(RuntimeError, match="no brief"):
        _synth(client)
    assert len(client.messages.calls) == 2


def test_synthesis_rejects_a_brief_cut_off_by_max_tokens():
    # A tool call truncated at max_tokens parses to a partial brief (e.g. only headline + holdings).
    # It must fail loudly rather than email a brief with sections silently missing.
    partial = {"headline": "x", "holdings": []}
    cut = SimpleNamespace(content=[SimpleNamespace(type="tool_use", name="submit_brief", input=partial)],
                          usage=usage(5000, 64000), stop_reason="max_tokens")
    client = SimpleNamespace(messages=FakeSynth([cut]))
    import pytest
    with pytest.raises(RuntimeError, match="max_tokens"):
        _synth(client)
    assert len(client.messages.calls) == 1  # a nudge would not help


def test_synthesis_streams_with_room_for_thinking():
    client = SimpleNamespace(messages=FakeSynth([brief_call()]))
    _synth(client)
    assert client.messages.calls[0]["max_tokens"] >= 32000


def test_brief_tool_is_strict_and_closed():
    # Without strict mode the model may skip "required" sections (seen live: only headline + holdings).
    tool = research.BRIEF_TOOL
    assert tool["strict"] is True

    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for v in node.values():
                yield from objects(v)
        elif isinstance(node, list):
            for v in node:
                yield from objects(v)

    found = list(objects(tool["input_schema"]))
    assert len(found) == 9  # top level + 6 section items + theme items + theme effect items
    holding_props = tool["input_schema"]["properties"]["holdings"]["items"]["properties"]
    assert "trend_note" in holding_props
    assert all(o.get("additionalProperties") is False for o in found)
    assert {"watchlist", "macro", "radar", "suggested_theses", "themes"} <= set(tool["input_schema"]["required"])


def test_positions_totals_by_currency_and_text_email():
    from brief.emailer import render_text, positions_summary
    holdings = [Holding("US.NVDA", "NVIDIA", 10, 120.0, 150.0, 25.0, 1500.0, "USD", "STOCK"),
                Holding("SG.D05", "DBS", 100, 40.0, 38.0, -5.0, 3800.0, "SGD", "STOCK", pl_val=-210.0),
                Holding("US.X", "No cost", 1, None, 5.0, None, 5.0, "USD", "STOCK")]
    rows, totals = positions_summary(holdings)
    assert [r["pl"] for r in rows] == [300.0, -210.0, None]  # moomoo's pl_val wins when present
    assert totals == {"USD": {"cost": 1200.0, "pl": 300.0}, "SGD": {"cost": 4000.0, "pl": -210.0}}
    text = render_text({"headline": "h", "holdings": []}, holdings)
    assert "NVIDIA: 10 shares at 120.00 USD, cost 1,200.00, P/L +300.00 (+25.0%)" in text
    assert "Total SGD: cost 4,000.00, P/L -210.00 (-5.2%)" in text


def test_non_positive_cost_is_left_out_of_totals():
    # moomoo can report a zero or negative average cost after profits were taken (seen live: NVDA -0.50).
    from brief.emailer import positions_summary, render_html
    holdings = [Holding("US.NVDA", "NVIDIA", 12, -0.50, 210.0, 0.0, 2520.0, "USD", "STOCK", pl_val=2526.0),
                Holding("US.MU", "Micron", 4, 290.25, 180.0, -38.0, 720.0, "USD", "STOCK")]
    rows, totals = positions_summary(holdings)
    assert rows[0]["cost"] is None and rows[0]["pl"] == 2526.0 and rows[0]["excluded"]
    assert totals == {"USD": {"cost": 1161.0, "pl": -441.0}}
    html = render_html({"headline": "h", "holdings": []}, {}, holdings, {"title": "t", "warnings": [], "footer": ""})
    assert "left out of the cost and P/L totals" in html


THEMES_CFG = {"AI spending": ["US.NVDA", "MU"]}


def test_themes_reach_research_and_synthesis_prompts():
    from datetime import date
    client = fake_client()
    cfg = {"models": {"research": "r", "synthesis": "s"}, "themes": THEMES_CFG,
           "budget": {"max_searches_per_run": 24, "max_radar_names": 3}}
    holdings = [Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", ""),
                Holding("US.MU", "Micron", 1, None, None, None, None, "", "")]
    notes, src, use = research.gather(client, cfg, holdings, [], {}, date(2026, 11, 24), False)
    research.synthesize(client, cfg, holdings, [], {}, notes, src, use, date(2026, 11, 24), False)
    portfolio_prompt = client.messages.calls[0]["messages"][0]["content"]
    synth_prompt = client.messages.calls[-1]["messages"][0]["content"]
    for prompt in (portfolio_prompt, synth_prompt):
        assert "AI spending: NVDA, MU" in prompt


def test_clean_brief_tidies_themes():
    src = research.Sources()
    src.add("https://a.com/1", "A")
    b = research.clean_brief({"headline": "h", "holdings": [], "watchlist": [], "macro": [], "radar": [],
                              "themes": [{"name": "AI spending", "trend": "MIXED", "overall": "o",
                                          "source_ids": ["S1", "S9"],
                                          "effects": [{"code": "NVDA", "effect": "e"}]}]},
                             [], src, {"budget": {"max_radar_names": 3}})
    t = b["themes"][0]
    assert t["source_ids"] == ["S1"] and t["effects"][0]["code"] == "US.NVDA"
    assert research.clean_brief({"headline": "h", "holdings": [], "watchlist": [], "macro": [], "radar": []},
                                [], src, {"budget": {}})["themes"] == []


def test_theme_card_renders_overall_and_each_stock():
    from brief.emailer import render_html, render_text
    brief = {"headline": "h", "holdings": [], "themes": [
        {"name": "AI spending", "trend": "WEAKENING", "overall": "Big tech trimmed AI capex.",
         "effects": [{"code": "US.NVDA", "effect": "Fewer GPU orders."},
                     {"code": "US.MU", "effect": "Less memory demand."}], "source_ids": []}]}
    html = render_html(brief, {}, [], {"title": "t", "warnings": [], "footer": ""})
    section = html.split("Themes")[1]
    assert "AI spending" in section and "Weakening" in section and "Big tech trimmed AI capex." in section
    assert "NVDA" in section and "Fewer GPU orders." in section and "Less memory demand." in section
    text = render_text(brief)
    assert "THEMES" in text and "AI spending [WEAKENING]: Big tech trimmed AI capex." in text
    assert "  NVDA: Fewer GPU orders." in text


def test_email_uses_company_names_not_codes():
    from brief.emailer import render_html, render_text
    holdings = [Holding("SG.D05", "DBS", 10, 70.0, 66.0, -5.7, 660.0, "SGD", "STOCK"),
                Holding("US.NVDA", "NVIDIA", 1, 100.0, 120.0, 20.0, 120.0, "USD", "STOCK"),
                Holding("SG.Z74", "", 1, 3.0, 3.0, 0.0, 3.0, "SGD", "STOCK")]  # no name: fall back to code
    brief = {"headline": "h",
             "holdings": [{"code": "SG.D05", "status": "THESIS_WEAKENED", "what_happened": "x"},
                          {"code": "SG.Z74", "status": "NO_CHANGE", "what_happened": "y"}],
             "themes": [{"name": "AI spending", "trend": "MIXED", "overall": "o",
                         "effects": [{"code": "US.NVDA", "effect": "e"}]}],
             "watchlist": [{"code": "US.AMD", "signal": "INFO", "what_happened": "w"}],
             "radar": [{"code": "US.PANW", "name": "Palo Alto Networks", "why_trending": "t",
                        "makes_money": "YES"}],
             "suggested_theses": [{"code": "SG.D05", "thesis": "s"}]}
    names = {"US.AMD": "Advanced Micro Devices"}
    html = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": ""}, names)
    assert "D05" not in html and "O39" not in html
    assert html.count("DBS") >= 3  # holding card, positions table, suggested thesis
    assert ">NVIDIA</b>: e" in html and "Advanced Micro Devices" in html
    assert "Palo Alto Networks (PANW)" in html  # radar names are new to you, so the code stays as a hint
    assert "Z74" in html  # no name from moomoo: the code is shown
    text = render_text(brief, holdings, names)
    assert "- DBS [THESIS_WEAKENED]" in text and "  NVIDIA: e" in text and "- DBS: 10 shares" in text
    assert "- Advanced Micro Devices [INFO]" in text and "- Palo Alto Networks (PANW):" in text


def _trend(**kw):
    from datetime import date
    from brief.trends import Trend
    base = dict(last=80.0, prev_close=86.1, prev_date=date(2026, 11, 23), last_date=date(2026, 11, 24), chg_1m=-0.12, chg_1y=0.35, vs_200d=-0.061,
                from_high=-0.18, move_1d=-0.071, unusual=True, bench="VOO", bench_1m=0.01, bench_1y=0.12)
    base.update(kw)
    return Trend(**base)


def test_trends_reach_the_synthesis_prompt():
    from datetime import date
    client = SimpleNamespace(messages=FakeSynth([brief_call()]))
    src = research.Sources()
    cfg = {"models": {"synthesis": "s"}, "budget": {"max_radar_names": 3}}
    holdings = [Holding("US.DELL", "Dell", 1, None, None, None, None, "", "")]
    research.synthesize(client, cfg, holdings, [], {}, {"portfolio": "", "macro": "", "radar": ""}, src,
                        research.UsageLog(), date(2026, 11, 24), False, trends={"US.DELL": _trend()})
    prompt = client.messages.calls[0]["messages"][0]["content"]
    assert "US.DELL | Dell |" in prompt and "6.1% below its 200-day average" in prompt
    assert "unusual move" in prompt and "trend_note" in prompt


def test_trends_table_and_notes_render():
    from brief.emailer import render_html, render_text
    holdings = [Holding("US.DELL", "Dell", 1, 100.0, 80.0, -20.0, 80.0, "USD", "STOCK"),
                Holding("SG.D05", "DBS", 1, 70.0, 66.0, -5.0, 66.0, "SGD", "STOCK")]
    brief = {"headline": "h", "holdings": [
        {"code": "US.DELL", "status": "THESIS_WEAKENED", "what_happened": "x",
         "trend_note": "Fell below its 200-day average after the forecast cut."}]}
    tr = {"US.DELL": _trend(), "SG.D05": _trend(chg_1m=0.02, vs_200d=0.04, from_high=0.0, unusual=False,
                                                 bench="ES3.SI", bench_1m=0.01)}
    html = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": "", "trends": tr})
    section = html.split(">Trends<")[1]
    assert "Dell" in section and "DBS" in section
    assert "-12.0%" in section and "mkt +1.0%" in section  # 1M with the market alongside
    assert "&#9660; 6.1%" in section and "&#9650; 4.0%" in section  # below / above the 200-day average
    assert "-18.0%" in section and "at high" in section  # from 52-week high
    assert "Unusual move" in section and "-7.1%" in section
    assert "Fell below its 200-day average after the forecast cut." in section
    text = render_text(brief, holdings, None, tr)
    assert "TRENDS" in text and "Dell: 1M -12.0% (mkt +1.0%), 1Y +35.0% (mkt +12.0%)" in text
    assert "6.1% below 200-day avg" in text


def test_no_trends_no_section():
    from brief.emailer import render_html
    html = render_html({"headline": "h", "holdings": []}, {}, [], {"title": "t", "warnings": [], "footer": ""})
    assert ">Trends<" not in html


def test_dry_run_includes_trends_table(tmp_path, monkeypatch):
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})
    client = fake_client()
    out = tmp_path / "preview.html"
    args = SimpleNamespace(mode="daily", dry_run=True, out=str(out))
    assert brief_main.cmd_run(args, client=client, provider=FakePrices({})) == 0
    html = out.read_text(encoding="utf-8")
    assert ">Trends<" in html and "S&amp;P 500 (VOO)" in html
    synth_prompt = client.messages.calls[-1]["messages"][0]["content"]
    assert "200-day average" in synth_prompt


def test_trends_failure_does_not_stop_the_brief(tmp_path, monkeypatch):
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})

    def boom(*a, **k):
        raise RuntimeError("yahoo down")

    monkeypatch.setattr(brief_main.trends, "for_holdings", boom)
    out = tmp_path / "preview.html"
    args = SimpleNamespace(mode="daily", dry_run=True, out=str(out))
    assert brief_main.cmd_run(args, client=fake_client(),
                              provider=FakePrices({})) == 0
    html = out.read_text(encoding="utf-8")
    assert "Price trends unavailable today" in html and ">Trends<" not in html


def test_day_change_in_positions_cards_and_text():
    from brief.emailer import positions_summary, render_html, render_text
    holdings = [Holding("SG.D05", "DBS", 100, 72.00, 66.66, -8.8, 6666.0, "SGD", "STOCK"),
                Holding("US.NVDA", "NVIDIA", 20, -0.50, 165.0, 0.0, 3300.0, "USD", "STOCK", pl_val=3310.0),
                Holding("US.MU", "Micron", 2, 1150.00, 707.7, -38.1, 1415.4, "USD", "STOCK")]
    tr = {"SG.D05": _trend(last=66.66, prev_close=65.76, move_1d=66.66 / 65.76 - 1, unusual=False),
          "US.NVDA": _trend(last=165.0, prev_close=125.0, move_1d=165 / 125 - 1),
          "US.MU": _trend(last=707.7, prev_close=594.7, move_1d=707.7 / 594.7 - 1)}
    rows, totals = positions_summary(holdings, tr)
    assert rows[0]["day"] == pytest.approx(90.0) and rows[0]["day_pct"] == pytest.approx(66.66 / 65.76 - 1)
    # NVIDIA has no usable cost basis, but its day change still counts.
    assert totals["USD"]["day"] == pytest.approx(20 * 40 + 2 * 113.0)
    assert totals["USD"]["day_pct"] == pytest.approx((20 * 40 + 2 * 113.0) / (20 * 125 + 2 * 594.7))
    brief = {"headline": "h", "holdings": [{"code": "SG.D05", "status": "NO_CHANGE", "what_happened": "x",
                                            "why_it_matters": "y"}]}
    html = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": "", "trends": tr})
    assert "Day +90.00 SGD (+1.4%)" in html  # on the DBS card
    positions = html.split("Your positions")[1].split(">Trends<")[0]
    assert ">Day<" in positions and "+90.00" in positions and "+1.4%" in positions and "+1,026.00" in positions
    text = render_text(brief, holdings, None, tr)
    assert "- DBS: 100 shares at 72.00 SGD, cost 7,200.00, day +90.00 (+1.4%), P/L" in text
    assert "- Total USD: cost 2,300.00, day +1,026.00" in text


def test_positions_without_trends_have_no_day_column():
    from brief.emailer import render_html
    holdings = [Holding("SG.D05", "DBS", 100, 72.00, 66.66, -8.8, 6666.0, "SGD", "STOCK")]
    html = render_html({"headline": "h", "holdings": []}, {}, holdings, {"title": "t", "warnings": [], "footer": ""})
    assert ">Day<" not in html.split("Your positions")[1]


def test_card_shows_day_change_only():
    from brief.emailer import render_html
    holdings = [Holding("SG.D05", "DBS", 100, 72.00, 66.66, -8.8, 6666.0, "SGD", "STOCK")]
    brief = {"headline": "h", "holdings": [{"code": "SG.D05", "status": "THESIS_WEAKENED", "what_happened": "x"}]}
    tr = {"SG.D05": _trend(last=66.66, prev_close=65.76, move_1d=66.66 / 65.76 - 1, unusual=False)}
    card = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": "", "trends": tr}
                       ).split("Thesis weakened")[1].split("Your positions")[0]
    assert "Day +90.00 SGD (+1.4%) vs the previous close" in card
    assert "P/L" not in card and "shares at" not in card
    no_prices = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": ""})
    assert "Day " not in no_prices.split("Thesis weakened")[1].split("Your positions")[0]


def test_day_change_says_since_when_a_day_is_missing():
    from datetime import date
    from brief.emailer import render_html, render_text
    holdings = [Holding("SG.D05", "DBS", 100, 72.00, 66.61, -8.8, 6661.0, "SGD", "STOCK")]
    brief = {"headline": "h", "holdings": [{"code": "SG.D05", "status": "THESIS_WEAKENED", "what_happened": "x"}]}
    tr = {"SG.D05": _trend(last=66.61, prev_close=66.11, prev_date=date(2026, 11, 20),
                           last_date=date(2026, 11, 24), move_1d=66.61 / 66.11 - 1, unusual=False)}
    html = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": "", "trends": tr})
    card = html.split("Thesis weakened")[1].split("Your positions")[0]
    assert "+50.00 SGD (+0.8%) since the 20 Nov close" in card and "Day " not in card
    positions = html.split("Your positions")[1].split(">Trends<")[0]
    assert "since 20 Nov" in positions
    assert "since 20 Nov" in render_text(brief, holdings, None, tr)


def test_day_change_from_moomoo_when_configured():
    from datetime import date
    from brief.emailer import positions_summary, render_html, render_text
    holdings = [Holding("SG.D05", "DBS", 100, 72.00, 66.66, -8.8, 6666.0, "SGD", "STOCK", today_pl_val=90.0),
                Holding("US.MU", "Micron", 2, 1150.00, 707.7, -38.1, 1415.4, "USD", "STOCK")]  # no moomoo figure
    tr = {"SG.D05": _trend(last=66.61, prev_close=66.11, prev_date=date(2026, 11, 20), move_1d=0.0076,
                           unusual=False),
          "US.MU": _trend(last=707.7, prev_close=594.7, move_1d=707.7 / 594.7 - 1, unusual=False)}
    rows, totals = positions_summary(holdings, tr, day_source="moomoo")
    assert rows[0]["day"] == 90.0 and rows[0]["day_pct"] == pytest.approx(90 / 6576)
    assert rows[0]["day_since"] is None  # moomoo's own figure: no Yahoo gap label
    assert rows[1]["day"] == pytest.approx(226.0)  # falls back to Yahoo
    assert totals["SGD"]["day_pct"] == pytest.approx(90 / 6576)
    # Yahoo stays the default.
    assert positions_summary(holdings, tr)[0][0]["day"] == pytest.approx(50.0)

    brief = {"headline": "h", "holdings": [{"code": "SG.D05", "status": "THESIS_WEAKENED", "what_happened": "x"}]}
    meta = {"title": "t", "warnings": [], "footer": "", "trends": tr, "day_source": "moomoo"}
    html = render_html(brief, {}, holdings, meta)
    card = html.split("Thesis weakened")[1].split("Your positions")[0]
    assert "Day +90.00 SGD (+1.4%) today (moomoo)" in card
    assert "P/L from moomoo" in html.split("Your positions")[1]
    assert "day +90.00 (+1.4%)" in render_text(brief, holdings, None, tr, day_source="moomoo")


def test_run_logs_moomoo_and_yahoo_day_change_side_by_side(tmp_path, monkeypatch, caplog):
    import logging
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})
    args = SimpleNamespace(mode="daily", dry_run=True, out=str(tmp_path / "p.html"))
    with caplog.at_level(logging.INFO, logger="brief"):
        brief_main.cmd_run(args, client=fake_client(), provider=FakePrices({}))
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Day change check")]
    assert any("US.NVDA: moomoo today_pl_val=n/a | yahoo=" in m and "email uses yahoo" in m for m in lines)


def test_moomoo_zero_means_not_traded_yet_and_falls_back_to_yahoo():
    # Seen live at 15:18 SGT: every US position showed today_pl_val 0.00 because the US session hadn't opened.
    from brief.emailer import day_change
    h = Holding("US.NVDA", "NVIDIA", 20, -0.5, 165.0, 0.0, 3300.0, "USD", "STOCK", today_pl_val=0.0)
    tr = _trend(last=165.0, prev_close=125.0, move_1d=0.32, unusual=True)
    amount, *_ = day_change(h, tr, "moomoo")
    assert amount == pytest.approx(800.0)


def test_dark_theme_and_at_a_glance_strip():
    from brief import emailer
    holdings = [Holding("SG.D05", "DBS", 100, 72.00, 66.66, -8.8, 6666.0, "SGD", "STOCK"),
                Holding("US.DELL", "Dell", 5, 400.0, 334.9, -16.0, 1674.5, "USD", "STOCK")]
    tr = {"SG.D05": _trend(last=66.66, prev_close=65.76, move_1d=0.0137, unusual=False),
          "US.DELL": _trend(last=334.9, prev_close=277.9, move_1d=0.205, unusual=True)}
    brief = {"headline": "h", "holdings": [
        {"code": "US.DELL", "status": "THESIS_WEAKENED", "what_happened": "x"},
        {"code": "SG.D05", "status": "NO_CHANGE", "what_happened": "y"}]}
    html = emailer.render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": "", "trends": tr})
    assert html.startswith("<!doctype html>") and 'name="color-scheme" content="dark"' in html
    assert f'bgcolor="{emailer.PAGE}"' in html and "#ffffff" not in html.lower()
    glance = html.split("Your holdings")[0]
    assert "SGD &middot; today" in glance and "+90.00" in glance and "Overall P/L" in glance
    assert "1 thesis weakened" in glance and "1 unusual move" in glance
    quiet = emailer.render_html({"headline": "h", "holdings": []}, {}, [], {"title": "t", "warnings": [], "footer": ""})
    assert "No thesis flags today" in quiet


def test_bought_at_is_average_price_paid_and_realized_shows_separately():
    # Real shape seen from moomoo: diluted cost is lowered by dividends; P/L = unrealized + realized.
    from brief.emailer import positions_summary, render_html, render_text
    dbs = Holding("SG.D05", "DBS", 100, 72.70, 66.66, -8.3, 6666.0, "SGD", "STOCK",
                  pl_val=-496.0, unrealized_pl=-534.0, realized_pl=38.0)
    nvda = Holding("US.NVDA", "NVIDIA", 0.08, -0.50, 165.0, 0.0, 13.2, "USD", "STOCK",
                   pl_val=13.26, unrealized_pl=13.22, realized_pl=0.04)  # free fractional share
    rows, totals = positions_summary([dbs, nvda])
    assert rows[0]["avg"] == pytest.approx(72.00)  # (6666 + 534) / 100: what was actually paid per share
    assert rows[0]["cost"] == pytest.approx(7200.0) and rows[0]["pl"] == -496.0
    assert rows[0]["pl_pct"] == pytest.approx(-496 / 7200 * 100)
    assert rows[0]["realized"] == 38.0
    assert rows[1]["excluded"] and "USD" not in totals or "cost" not in totals["USD"]
    html = render_html({"headline": "h", "holdings": []}, {}, [dbs, nvda], {"title": "t", "warnings": [], "footer": ""})
    positions = html.split("Your positions")[1]
    assert "100 @ 72.00" in positions and "realized +38.00" in positions
    assert "average price paid" in positions and "no cost basis" in positions
    text = render_text({"headline": "h", "holdings": []}, [dbs, nvda])
    assert "- DBS: 100 shares at 72.00 SGD, cost 7,200.00, P/L -496.00 (-6.9%), realized +38.00" in text


def test_free_share_shows_zero_price_not_rounding_noise():
    from brief.emailer import render_html
    nvda = Holding("US.NVDA", "NVIDIA", 0.08, -0.50, 165.0, 0.0, 13.2166, "USD", "STOCK",
                   pl_val=13.26, unrealized_pl=13.2174, realized_pl=0.04)  # (13.2166 - 13.2174) / 0.08 = -0.01
    html = render_html({"headline": "h", "holdings": []}, {}, [nvda], {"title": "t", "warnings": [], "footer": ""})
    positions = html.split("Your positions")[1]
    assert "0.08 @ 0.00" in positions and "@ -0.01" not in positions


def test_skip_if_sent_does_nothing_when_todays_brief_exists(tmp_path, monkeypatch):
    # Backup schedule triggers pass --skip-if-sent, so only the first one that runs sends the email.
    from brief.config import load_config
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    today = brief_main._now(load_config()).date()
    (tmp_path / "briefs").mkdir()
    (tmp_path / "briefs" / f"{today.isoformat()}.json").write_text("{}")

    def must_not_run(*a, **k):
        raise AssertionError("should have skipped before touching moomoo")

    monkeypatch.setattr(brief_main, "MoomooClient", must_not_run)
    args = SimpleNamespace(mode="daily", dry_run=False, out=None, skip_if_sent=True)
    assert brief_main.cmd_run(args) == 0


def test_skip_if_sent_still_runs_when_nothing_sent_yet(tmp_path, monkeypatch):
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})
    args = SimpleNamespace(mode="daily", dry_run=True, out=str(tmp_path / "p.html"), skip_if_sent=True)
    assert brief_main.cmd_run(args, client=fake_client(), provider=FakePrices({})) == 0
    assert (tmp_path / "p.html").exists()


def test_research_notes_are_kept_for_checking(tmp_path, monkeypatch, caplog):
    import json
    import logging
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})
    out = tmp_path / "preview.html"
    args = SimpleNamespace(mode="daily", dry_run=True, out=str(out))
    with caplog.at_level(logging.INFO, logger="brief"):
        brief_main.cmd_run(args, client=fake_client(), provider=FakePrices({}))
    saved = json.loads((tmp_path / "preview-notes.json").read_text(encoding="utf-8"))
    assert set(saved["notes"]) == {"portfolio", "macro", "radar"} and "NVDA cut guidance." in saved["notes"]["portfolio"]
    assert saved["sources"]["S1"][0] == "https://a.com/1"
    logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Research ")]
    assert any(m.startswith("Research holdings US: stop_reason=end_turn") and "searches=5" in m for m in logs)


def test_research_calls_get_room_and_low_effort():
    # Seen live: every research call stopped at max_tokens=4000 (thinking used it up) and the holdings
    # notes came back empty. Research now gets a bigger budget and low effort, both from config.
    from datetime import date
    client = fake_client()
    cfg = {"models": {"research": "r", "synthesis": "s"},
           "budget": {"max_searches_per_run": 24, "max_radar_names": 3}}
    holdings = [Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", "")]
    research.gather(client, cfg, holdings, [], {}, date(2026, 11, 25), False)
    for call in client.messages.calls:
        assert call["max_tokens"] >= 16000
        assert call["output_config"] == {"effort": "low"}
    cfg["models"].update(research_max_tokens=12000, research_effort="medium")
    client2 = fake_client()
    research.gather(client2, cfg, holdings, [], {}, date(2026, 11, 25), False)
    assert client2.messages.calls[0]["max_tokens"] == 12000
    assert client2.messages.calls[0]["output_config"] == {"effort": "medium"}


def test_cut_off_research_is_flagged_not_silent(tmp_path, monkeypatch):
    from datetime import date

    class CutOff(FakeMessages):
        def create(self, **kw):
            self.calls.append(kw)
            if is_synthesis(kw):
                return brief_call()
            return SimpleNamespace(content=[], usage=usage(o=16000, s=8), stop_reason="max_tokens")

    notes, _, _ = research.gather(SimpleNamespace(messages=CutOff()),
                                  {"models": {"research": "r"}, "budget": {"max_searches_per_run": 24}},
                                  [Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", "")],
                                  [], {}, date(2026, 11, 25), False)
    assert "research was cut off" in notes["portfolio"]

    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})
    out = tmp_path / "p.html"
    brief_main.cmd_run(SimpleNamespace(mode="daily", dry_run=True, out=str(out)),
                       client=SimpleNamespace(messages=CutOff()), provider=FakePrices({}))
    assert "research was cut short" in out.read_text(encoding="utf-8")


def test_holdings_and_watchlist_researched_in_separate_calls(caplog):
    # Haiku 5.5 bills a request's whole input at 5x once it passes 100k tokens, and search results pile up
    # inside one request, so the old single holdings+watchlist call was billed at the high rate.
    import logging
    from datetime import date
    client = fake_client()
    cfg = {"models": {"research": "r"}, "budget": {"max_searches_per_run": 24}}
    holdings = [Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", "")]
    watchlist = [{"code": "US.AMD", "name": "AMD"}]
    with caplog.at_level(logging.INFO, logger="brief"):
        notes, _, _ = research.gather(client, cfg, holdings, watchlist, {}, date(2026, 11, 26), False)
    prompts = [c["messages"][0]["content"] for c in client.messages.calls]
    holdings_prompt, watch_prompt = prompts[0], prompts[2]  # call 1 paused once, so call 2 is its continuation
    assert "US.NVDA - NVIDIA" in holdings_prompt and "US.AMD" not in holdings_prompt
    assert "US.AMD - AMD" in watch_prompt and "US.NVDA - NVIDIA" not in watch_prompt
    budgets = [c["tools"][0]["max_uses"] for c in (client.messages.calls[0], client.messages.calls[2])]
    assert sum(budgets) == 16 and budgets[0] > budgets[1]  # same total as before, holdings first
    assert "NVDA cut guidance." in notes["portfolio"] and "notes 3" in notes["portfolio"]  # both, combined
    logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Research ")]
    assert any(m.startswith("Research holdings US:") and "input_tokens=2000" in m and "peak_request_input=1000" in m
               for m in logs)
    assert any(m.startswith("Research watchlist:") for m in logs)


def test_no_watchlist_means_no_watchlist_call():
    from datetime import date
    client = fake_client()
    cfg = {"models": {"research": "r"}, "budget": {"max_searches_per_run": 24}}
    research.gather(client, cfg, [Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", "")], [], {},
                    date(2026, 11, 26), False)
    assert len(client.messages.calls) == 4  # holdings (paused once) + macro + radar
    assert client.messages.calls[0]["tools"][0]["max_uses"] == 16


def test_holdings_researched_per_market_with_their_themes():
    # Seen live: one holdings call with 8 searches peaked at 129k input tokens (5x pricing tier).
    # Per-market calls keep each request smaller; a theme goes only to the market holding its stocks.
    from datetime import date
    client = fake_client()
    cfg = {"models": {"research": "r"}, "budget": {"max_searches_per_run": 24},
           "themes": {"AI spending": ["US.NVDA", "US.MU"]}}
    holdings = [Holding("SG.D05", "DBS", 1, None, None, None, None, "", ""),
                Holding("US.NVDA", "NVIDIA", 1, None, None, None, None, "", ""),
                Holding("SG.O39", "OCBC", 1, None, None, None, None, "", ""),
                Holding("US.MU", "Micron", 1, None, None, None, None, "", "")]
    research.gather(client, cfg, holdings, [], {}, date(2026, 11, 26), False)
    firsts = [c for c in client.messages.calls if len(c["messages"]) == 1][:2]  # skip the pause continuation
    sg, us = (c["messages"][0]["content"] for c in firsts)
    assert "SG.D05 - DBS" in sg and "SG.O39 - OCBC" in sg and "US.NVDA" not in sg and "AI spending: " not in sg
    assert "US.NVDA - NVIDIA" in us and "US.MU - Micron" in us and "SG.D05" not in us
    assert "AI spending: NVDA, MU" in us
    assert sum(c["tools"][0]["max_uses"] for c in firsts) == 16


def test_needs_your_review_section_card_note_and_chip():
    from brief.emailer import render_html, render_text
    holdings = [Holding("US.DELL", "Dell", 5, 400.0, 334.9, -16.0, 1674.5, "USD", "STOCK")]
    brief = {"headline": "h",
             "holdings": [{"code": "US.DELL", "status": "THESIS_STRENGTHENED", "what_happened": "x",
                           "why_it_matters": "y", "review_issue": "The 12.7% profit jump is not in the notes."}],
             "macro": [{"point": "Yields hit 4.95%.", "review_issue": "No source gives 4.95%."}],
             "escalations": [{"ref": "holdings:US.DELL", "code": "US.DELL", "label": "US.DELL",
                              "reason": "The 12.7% profit jump is not in the notes."},
                             {"ref": "macro:1", "label": "Global markets #1", "reason": "No source gives 4.95%."}]}
    html = render_html(brief, {}, holdings, {"title": "t", "warnings": [], "footer": ""})
    top, rest = html.split("Your holdings")
    assert "2 to review" in top  # chip in the at-a-glance strip
    section = top.split("Needs your review")[1]
    assert "Dell" in section and "The 12.7% profit jump is not in the notes." in section
    assert "Global markets #1" in section
    card = rest.split("Thesis strengthened")[1].split("Your positions")[0]
    assert "Needs your review:" in card and "12.7%" in card
    assert "No source gives 4.95%." in rest.split("Global markets")[1]
    text = render_text(brief, holdings)
    assert "NEEDS YOUR REVIEW" in text and "- Dell: The 12.7% profit jump is not in the notes." in text


def test_no_escalations_no_review_section():
    from brief.emailer import render_html
    html = render_html({"headline": "h", "holdings": []}, {}, [], {"title": "t", "warnings": [], "footer": ""})
    assert "Needs your review" not in html and "to review" not in html


def test_full_run_reviews_the_brief(tmp_path, monkeypatch):
    monkeypatch.setenv("MOOMOO_APP_KEY", "x")
    monkeypatch.setenv("MOOMOO_PRIVATE_KEY", "x")
    monkeypatch.setattr(brief_main, "MoomooClient", FakeMoomoo)
    monkeypatch.setattr(brief_main, "DATA", tmp_path)
    monkeypatch.setattr(brief_main, "load_theses", lambda: {})
    client = fake_client()
    args = SimpleNamespace(mode="daily", dry_run=True, out=str(tmp_path / "p.html"))
    assert brief_main.cmd_run(args, client=client, provider=FakePrices({})) == 0
    calls = client.messages.calls
    review_calls = [c for c in calls if is_review(c)]
    assert len(review_calls) == 1 and "SOURCE MATERIAL" in review_calls[0]["messages"][0]["content"]
    assert review_calls[0]["model"] == "claude-sonnet-5-5"
