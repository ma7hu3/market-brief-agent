"""Log every directional flag, then score it against a benchmark 30 and 90 days later.

A flag is a claim about the future ("thesis weakened" implies "may underperform"). Recording the
price at flag time and checking the excess return later shows whether the brief's leanings carry
any signal, or whether it should be read as a plain news digest.
"""
from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path

from .prices import PriceProvider, close_on_or_after, close_on_or_before
from .tickers import market, to_yahoo

BASE_FIELDS = ["date", "code", "yahoo", "bucket", "signal", "detail", "price", "bench", "bench_price"]

HOLDING_SIGNAL = {"THESIS_BROKEN": "NEGATIVE", "THESIS_WEAKENED": "NEGATIVE",
                  "THESIS_STRENGTHENED": "POSITIVE"}
WATCH_SIGNAL = {"RISK": "NEGATIVE", "OPPORTUNITY": "POSITIVE"}


def fields(horizons: list[int]) -> list[str]:
    extra = []
    for h in horizons:
        extra += [f"ret_{h}", f"bench_ret_{h}", f"excess_{h}"]
    return BASE_FIELDS + extra


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save(path: Path, rows: list[dict], horizons: list[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = fields(horizons)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


def benchmark_for(code: str, scoring_cfg: dict) -> str:
    return (scoring_cfg.get("benchmark_by_market") or {}).get(market(code), scoring_cfg.get("benchmark", "VOO"))


def flags_from_brief(brief: dict, today: date, scoring_cfg: dict) -> list[dict]:
    rows = []

    def add(code, bucket, signal, detail):
        yahoo = to_yahoo(code)
        if yahoo:
            rows.append({"date": today.isoformat(), "code": code, "yahoo": yahoo, "bucket": bucket,
                         "signal": signal, "detail": (detail or "")[:200],
                         "bench": benchmark_for(code, scoring_cfg)})

    for h in brief.get("holdings", []):
        if h.get("status") in HOLDING_SIGNAL:
            add(h["code"], "holding", HOLDING_SIGNAL[h["status"]], h.get("what_happened"))
    for w in brief.get("watchlist", []):
        if w.get("signal") in WATCH_SIGNAL:
            add(w["code"], "watchlist", WATCH_SIGNAL[w["signal"]], w.get("what_happened"))
    for r in brief.get("radar", []):
        add(r["code"], "radar", "RADAR", r.get("why_trending"))
    return rows


def attach_prices(rows: list[dict], provider: PriceProvider, today: date) -> None:
    """Record the latest close (the price when the flag was raised) for new rows."""
    tickers = {r["yahoo"] for r in rows} | {r["bench"] for r in rows}
    hist = provider.history(sorted(tickers), today - timedelta(days=10), today)
    for r in rows:
        p = close_on_or_before(hist.get(r["yahoo"], []), today)
        b = close_on_or_before(hist.get(r["bench"], []), today)
        r["price"] = f"{p[1]:.4f}" if p else ""
        r["bench_price"] = f"{b[1]:.4f}" if b else ""


def update_scores(rows: list[dict], provider: PriceProvider, today: date, horizons: list[int]) -> int:
    """Fill in returns for flags whose horizon has passed. Returns how many cells were filled."""
    due = [(r, h) for r in rows for h in horizons
           if not r.get(f"excess_{h}") and date.fromisoformat(r["date"]) + timedelta(days=h) <= today]
    if not due:
        return 0
    start = min(date.fromisoformat(r["date"]) for r, _ in due) - timedelta(days=10)
    tickers = {r["yahoo"] for r, _ in due} | {r["bench"] for r, _ in due}
    hist = provider.history(sorted(tickers), start, today)
    filled = 0
    for r, h in due:
        d0 = date.fromisoformat(r["date"])
        s, b = hist.get(r["yahoo"], []), hist.get(r["bench"], [])
        p0 = float(r["price"]) if r.get("price") else (close_on_or_before(s, d0) or (None, None))[1]
        b0 = float(r["bench_price"]) if r.get("bench_price") else (close_on_or_before(b, d0) or (None, None))[1]
        p1, b1 = close_on_or_after(s, d0 + timedelta(days=h)), close_on_or_after(b, d0 + timedelta(days=h))
        if not (p0 and b0 and p1 and b1):
            continue
        ret, bret = p1[1] / p0 - 1, b1[1] / b0 - 1
        r[f"ret_{h}"], r[f"bench_ret_{h}"], r[f"excess_{h}"] = f"{ret:.4f}", f"{bret:.4f}", f"{ret - bret:.4f}"
        filled += 1
    return filled


def scorecard(rows: list[dict], horizons: list[int]) -> list[dict]:
    """One line per (signal, horizon): count, hit rate, average excess return."""
    out = []
    for signal in ("NEGATIVE", "POSITIVE", "RADAR"):
        for h in horizons:
            ex = [float(r[f"excess_{h}"]) for r in rows if r.get("signal") == signal and r.get(f"excess_{h}")]
            if not ex:
                continue
            hits = (sum(e < 0 for e in ex) if signal == "NEGATIVE" else
                    sum(e > 0 for e in ex) if signal == "POSITIVE" else None)
            out.append({"signal": signal, "horizon": h, "n": len(ex),
                        "hit_rate": None if hits is None else hits / len(ex),
                        "avg_excess": sum(ex) / len(ex)})
    return out


def scorecard_lines(card: list[dict]) -> list[str]:
    label = {"NEGATIVE": "Risk flags (should lag benchmark)",
             "POSITIVE": "Positive flags (should beat benchmark)",
             "RADAR": "Radar names (hype check)"}
    lines = []
    for c in card:
        hit = "" if c["hit_rate"] is None else f", right {c['hit_rate']:.0%} of the time"
        lines.append(f"{label[c['signal']]}, {c['horizon']}d: {c['n']} scored{hit}, "
                     f"average vs benchmark {c['avg_excess']:+.1%}")
    if lines and max(c["n"] for c in card) < 20:
        lines.append("Fewer than 20 scored flags: too small a sample to mean much yet.")
    return lines
