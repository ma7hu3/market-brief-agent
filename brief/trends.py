"""Price-trend measures for each holding, from Yahoo Finance daily closes (free, no API key).

Four measures, each answering one question a long-term holder actually asks:
  change over 1 month and 1 year vs the market  -> is it the stock, or the whole market?
  price vs its 200-day average                   -> is the long-term uptrend intact?
  distance from the 52-week high                 -> how far has it fallen from the top?
  unusual move on the last close                 -> did something happen?
They describe the past; they are prompts to check the news and the thesis, not predictions.
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass
from datetime import date, timedelta

from .ledger import benchmark_for
from .prices import Series, close_on_or_before
from .tickers import to_yahoo

log = logging.getLogger(__name__)

UNUSUAL_Z = 2.5          # a day's move this many standard deviations from normal counts as unusual
MIN_DAILY_SD = 0.005     # floor, so a stock that barely moved for weeks doesn't flag every wiggle
HISTORY_DAYS = 420       # enough for a 1-year change and 200 trading days


@dataclass
class Trend:
    last: float
    prev_close: float | None  # the close before `last`, for the day change
    prev_date: date | None
    last_date: date
    chg_1m: float | None      # fractions: 0.05 = +5%
    chg_1y: float | None
    vs_200d: float | None     # last close vs 200-day average
    from_high: float | None   # last close vs 52-week high (0 or negative)
    move_1d: float | None
    unusual: bool
    bench: str = ""
    bench_1m: float | None = None
    bench_1y: float | None = None


def _change(s: Series, days: int) -> float | None:
    last_d, last = s[-1]
    past = close_on_or_before(s, last_d - timedelta(days=days))
    return last / past[1] - 1 if past and past[1] else None


def compute(s: Series, bench: Series, today: date) -> Trend | None:
    s = [p for p in s if p[0] <= today]
    if not s:
        return None
    last_d, last = s[-1]
    closes = [v for _, v in s]
    year = [v for d, v in s if d > last_d - timedelta(days=365)]
    vs_200d = last / (sum(closes[-200:]) / 200) - 1 if len(closes) >= 200 else None
    move, unusual = None, False
    if len(closes) >= 2:
        move = last / closes[-2] - 1
    if len(closes) >= 62:
        rets = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 61, len(closes) - 1)]
        sd = max(statistics.pstdev(rets), MIN_DAILY_SD)
        unusual = abs(move) / sd >= UNUSUAL_Z
    bench = [p for p in bench if p[0] <= today]
    return Trend(last=last, prev_close=closes[-2] if len(closes) >= 2 else None,
                 prev_date=s[-2][0] if len(s) >= 2 else None, last_date=last_d,
                 chg_1m=_change(s, 30), chg_1y=_change(s, 365),
                 vs_200d=vs_200d, from_high=last / max(year) - 1 if year else None,
                 move_1d=move, unusual=unusual,
                 bench_1m=_change(bench, 30) if bench else None,
                 bench_1y=_change(bench, 365) if bench else None)


def for_holdings(holdings, provider, today: date, scoring_cfg: dict) -> dict[str, Trend]:
    """{moomoo code: Trend} for every holding Yahoo has prices for; missing data is simply left out."""
    symbols = {h.code: to_yahoo(h.code) for h in holdings}
    benches = {h.code: benchmark_for(h.code, scoring_cfg) for h in holdings}
    wanted = sorted({s for s in symbols.values() if s} | set(benches.values()))
    if not wanted:
        return {}
    hist = provider.history(wanted, today - timedelta(days=HISTORY_DAYS), today)
    out = {}
    for code, sym in symbols.items():
        t = compute(hist.get(sym) or [], hist.get(benches[code]) or [], today) if sym else None
        if t:
            t.bench = benches[code]
            out[code] = t
    return out


def day_gap_since(t: Trend) -> date | None:
    """The previous close's date when it isn't the weekday before the last close, else None.
    Yahoo sometimes drops a day for a whole exchange (seen: SGX on 23 Nov 2026); a public holiday also
    shows up here. Either way the "day" change then spans more than one day, so the email says since when."""
    if t.prev_date is None:
        return None
    expected = t.last_date - timedelta(days=1)
    while expected.weekday() >= 5:
        expected -= timedelta(days=1)
    return t.prev_date if t.prev_date < expected else None


def _pct(x: float) -> str:
    return f"{x:+.1%}"


def prompt_line(t: Trend) -> str:
    """The same numbers in words, for the model writing the brief."""
    parts = []
    if t.move_1d is not None:
        gap = day_gap_since(t)
        parts.append(f"last close ({t.last_date:%d %b}) {_pct(t.move_1d)} "
                     + (f"since the {gap:%d %b} close" if gap else "on the day"))
    for label, chg, bench in (("1M", t.chg_1m, t.bench_1m), ("1Y", t.chg_1y, t.bench_1y)):
        if chg is not None:
            parts.append(f"{label} {_pct(chg)}" + (f" (market {_pct(bench)})" if bench is not None else ""))
    if t.vs_200d is not None:
        parts.append(f"{abs(t.vs_200d):.1%} {'above' if t.vs_200d >= 0 else 'below'} its 200-day average")
    if t.from_high is not None:
        parts.append("at its 52-week high" if t.from_high > -0.005 else f"{-t.from_high:.1%} below its 52-week high")
    if t.unusual and t.move_1d is not None:
        parts.append(f"unusual move on last close ({t.last_date:%d %b}): {_pct(t.move_1d)}")
    return ", ".join(parts) or "no price data"
