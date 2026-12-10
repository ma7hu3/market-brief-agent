"""Trend measures: change vs the market, 200-day average, distance from the 52-week high, unusual moves."""
from datetime import date, timedelta

import pytest

from brief import trends
from brief.moomoo_client import Holding

TODAY = date(2026, 11, 24)


def series(values, end=TODAY):
    """Weekday closes ending at `end`, oldest first."""
    out, d = [], end
    for v in reversed(values):
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        out.append((d, float(v)))
        d -= timedelta(days=1)
    return list(reversed(out))


def test_uptrend_measures():
    s = series([100 + i for i in range(300)])  # steady climb, last close 399
    b = series([100 + i * 0.5 for i in range(300)])
    t = trends.compute(s, b, TODAY)
    assert t.last == 399
    assert t.from_high == 0  # at its high
    assert t.vs_200d == pytest.approx(399 / (sum(range(200, 400)) / 200) - 1)  # above its 200-day average
    assert t.chg_1m > 0 and t.bench_1m > 0 and t.chg_1m > t.bench_1m
    assert t.chg_1y > 0 and not t.unusual


def test_ma200_uses_exactly_200_closes():
    s = series([10.0] * 100 + [20.0] * 200)
    t = trends.compute(s, [], TODAY)
    assert t.vs_200d == pytest.approx(0)  # last 200 closes are all 20
    assert t.bench_1m is None and t.bench_1y is None


def test_off_the_high_and_below_average():
    s = series([100.0] * 150 + [150.0] * 50 + [90.0] * 100)
    t = trends.compute(s, [], TODAY)
    assert t.from_high == pytest.approx(90 / 150 - 1)
    assert t.vs_200d < 0


def test_unusual_move_flag():
    calm = [100 + (0.5 if i % 2 else -0.5) for i in range(80)]
    t = trends.compute(series(calm + [110.0]), [], TODAY)
    assert t.unusual and t.move_1d == pytest.approx(110 / calm[-1] - 1)
    assert not trends.compute(series(calm + [calm[-1] + 0.5]), [], TODAY).unusual


def test_short_or_missing_history():
    t = trends.compute(series([100.0] * 30), [], TODAY)
    assert t.vs_200d is None and t.chg_1y is None and not t.unusual
    assert trends.compute([], [], TODAY) is None


def test_for_holdings_maps_codes_and_benchmarks():
    calls = []

    class Prices:
        def history(self, tickers, start, end):
            calls.append((sorted(tickers), start, end))
            return {t: series([100 + i for i in range(300)]) for t in tickers}

    holdings = [Holding("SG.D05", "DBS", 1, 1, 1, 0, 1, "SGD", "STOCK"),
                Holding("US.NVDA", "NVIDIA", 1, 1, 1, 0, 1, "USD", "STOCK")]
    cfg = {"benchmark": "VOO", "benchmark_by_market": {"SG": "ES3.SI"}}
    out = trends.for_holdings(holdings, Prices(), TODAY, cfg)
    assert set(out) == {"SG.D05", "US.NVDA"}
    assert calls[0][0] == ["D05.SI", "ES3.SI", "NVDA", "VOO"]
    assert (TODAY - calls[0][1]).days >= 365 + 30  # enough history for a 1-year change and 200 trading days
    assert out["SG.D05"].bench == "ES3.SI" and out["US.NVDA"].bench == "VOO"


def test_prompt_line_is_plain_english():
    t = trends.compute(series([100.0] * 150 + [150.0] * 50 + [90.0] * 99 + [80.0]), series([100.0] * 300), TODAY)
    line = trends.prompt_line(t)
    assert "1M" in line and "market" in line and "200-day average" in line and "52-week high" in line
    assert "unusual move" in line


def test_yahoo_retries_tickers_that_came_back_empty():
    from brief.prices import YahooPrices

    calls = []

    class Flaky(YahooPrices):
        @staticmethod
        def _download(tickers, start, end, threads):
            calls.append((list(tickers), threads))
            if threads:  # the parallel batch loses one ticker, as with "database is locked"
                return {t: ([] if t == "S63.SI" else [(TODAY, 1.0)]) for t in tickers}
            return {t: [(TODAY, 2.0)] for t in tickers}

    out = Flaky().history(["D05.SI", "S63.SI"], TODAY, TODAY)
    assert out == {"D05.SI": [(TODAY, 1.0)], "S63.SI": [(TODAY, 2.0)]}
    assert calls == [(["D05.SI", "S63.SI"], True), (["S63.SI"], False)]


def test_previous_close_and_day_change():
    t = trends.compute(series([100.0, 102.0, 99.0]), [], TODAY)
    assert t.prev_close == 102.0 and t.last == 99.0
    assert t.move_1d == pytest.approx(99 / 102 - 1)
    assert "last close" in trends.prompt_line(t) and "-2.9%" in trends.prompt_line(t)


def test_prev_date_and_gap_detection():
    # Yahoo dropped Monday 23 Nov for every SGX stock: the "day" change then really spans Fri 20 -> Tue 24.
    s = [(date(2026, 11, 19), 67.34), (date(2026, 11, 20), 66.11), (date(2026, 11, 24), 66.61)]
    t = trends.compute(s, [], TODAY)
    assert t.prev_date == date(2026, 11, 20)
    assert trends.day_gap_since(t) == date(2026, 11, 20)
    normal = trends.compute([(date(2026, 11, 20), 1.0), (date(2026, 11, 23), 1.1)], [], date(2026, 11, 23))
    assert trends.day_gap_since(normal) is None  # Friday -> Monday is a normal day
