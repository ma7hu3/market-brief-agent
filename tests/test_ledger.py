from datetime import date, timedelta

from brief import ledger
from brief.tickers import normalize_code, to_yahoo

CFG = {"benchmark": "VOO", "benchmark_by_market": {"HK": "2800.HK", "SG": "ES3.SI"}}


class FakePrices:
    """Linear prices: stock rises `drift` per day from 100, benchmark flat-ish at +0.1/day."""

    def __init__(self, drifts):
        self.drifts = drifts

    def history(self, tickers, start, end):
        out = {}
        for t in tickers:
            d, series, i = start, [], 0
            while d <= end:
                if d.weekday() < 5:
                    series.append((d, 100 + self.drifts.get(t, 0.1) * (d - date(2026, 1, 1)).days))
                d += timedelta(days=1)
            out[t] = series
        return out


def test_ticker_mapping():
    assert to_yahoo("US.BRK.B") == "BRK-B"
    assert to_yahoo("HK.00700") == "0700.HK"
    assert to_yahoo("SG.D05") == "D05.SI"
    assert to_yahoo("US.AAPL260116C200000") is None
    assert normalize_code("nvda") == "US.NVDA" and normalize_code("HK.00700") == "HK.00700"


def test_flags_from_brief_maps_signals_and_benchmarks():
    brief = {
        "holdings": [{"code": "US.NVDA", "status": "THESIS_WEAKENED", "what_happened": "x"},
                     {"code": "US.VOO", "status": "NO_CHANGE", "what_happened": "y"}],
        "watchlist": [{"code": "HK.00700", "signal": "OPPORTUNITY", "what_happened": "z"},
                      {"code": "US.AMD", "signal": "INFO", "what_happened": "w"}],
        "radar": [{"code": "SG.D05", "why_trending": "hype"}],
    }
    rows = ledger.flags_from_brief(brief, date(2026, 3, 2), CFG)
    assert [(r["code"], r["signal"], r["bench"]) for r in rows] == [
        ("US.NVDA", "NEGATIVE", "VOO"), ("HK.00700", "POSITIVE", "2800.HK"), ("SG.D05", "RADAR", "ES3.SI")]


def test_scoring_and_scorecard(tmp_path):
    prices = FakePrices({"NVDA": -0.5, "AMD": 1.0, "VOO": 0.1})
    rows = [
        {"date": "2026-03-02", "code": "US.NVDA", "yahoo": "NVDA", "bucket": "holding", "signal": "NEGATIVE",
         "bench": "VOO"},
        {"date": "2026-03-02", "code": "US.AMD", "yahoo": "AMD", "bucket": "watchlist", "signal": "POSITIVE",
         "bench": "VOO"},
        {"date": "2026-05-25", "code": "US.AMD", "yahoo": "AMD", "bucket": "watchlist", "signal": "POSITIVE",
         "bench": "VOO"},  # too recent for 30d on the scoring date below
    ]
    ledger.attach_prices(rows, prices, date(2026, 3, 2))
    filled = ledger.update_scores(rows, prices, date(2026, 6, 10), [30, 90])
    assert filled == 4  # two old rows x two horizons
    assert float(rows[0]["excess_30"]) < 0 < float(rows[1]["excess_30"])
    assert rows[2].get("excess_30", "") == ""
    card = ledger.scorecard(rows, [30, 90])
    neg30 = next(c for c in card if c["signal"] == "NEGATIVE" and c["horizon"] == 30)
    assert neg30["hit_rate"] == 1.0 and neg30["n"] == 1
    lines = ledger.scorecard_lines(card)
    assert any("too small a sample" in line for line in lines)

    path = tmp_path / "ledger.csv"
    ledger.save(path, rows, [30, 90])
    again = ledger.load(path)
    assert again[0]["excess_30"] == rows[0]["excess_30"]
    assert ledger.update_scores(again, prices, date(2026, 6, 10), [30, 90]) == 0  # nothing left to fill
