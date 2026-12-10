"""Daily closing prices for scoring. Yahoo Finance via yfinance (free, unofficial).

If Yahoo breaks, only scoring is affected; the brief itself doesn't depend on it.
"""
from __future__ import annotations

import logging
from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from typing import Protocol

log = logging.getLogger(__name__)

Series = list[tuple[date, float]]  # sorted by date


class PriceProvider(Protocol):
    def history(self, tickers: list[str], start: date, end: date) -> dict[str, Series]: ...


class YahooPrices:
    def history(self, tickers: list[str], start: date, end: date) -> dict[str, Series]:
        tickers = sorted({t for t in tickers if t})
        if not tickers:
            return {}
        out = self._download(tickers, start, end, threads=True)
        # Parallel downloads can fail for single tickers (e.g. yfinance's cache: "database is locked").
        # Retry those once, one at a time.
        for t in [t for t in tickers if not out.get(t)]:
            out.update(self._download([t], start, end, threads=False))
        return out

    @staticmethod
    def _download(tickers: list[str], start: date, end: date, threads: bool) -> dict[str, Series]:
        import pandas as pd
        import yfinance as yf

        try:
            df = yf.download(tickers, start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                             auto_adjust=True, progress=False, group_by="ticker", threads=threads)
        except Exception as e:  # noqa: BLE001
            log.warning("Price download failed: %s", e)
            return {t: [] for t in tickers}
        out: dict[str, Series] = {}
        for t in tickers:
            try:
                if isinstance(df.columns, pd.MultiIndex):
                    col = df[t]["Close"] if t in df.columns.get_level_values(0) else df["Close"][t]
                else:
                    col = df["Close"]
                out[t] = [(idx.date(), float(v)) for idx, v in col.dropna().items()]
            except Exception:  # noqa: BLE001
                out[t] = []
        return out


def close_on_or_after(series: Series, d: date) -> tuple[date, float] | None:
    i = bisect_left([s[0] for s in series], d)
    return series[i] if i < len(series) else None


def close_on_or_before(series: Series, d: date) -> tuple[date, float] | None:
    i = bisect_right([s[0] for s in series], d)
    return series[i - 1] if i > 0 else None
