"""Ticker helpers: moomoo codes ("US.NVDA", "HK.00700", "SG.D05") <-> Yahoo Finance symbols."""
from __future__ import annotations

import re

KNOWN_MARKETS = {"US", "HK", "SG", "SH", "SZ", "JP", "MY", "AU", "CA"}
YAHOO_SUFFIX = {"SG": ".SI", "SH": ".SS", "SZ": ".SZ", "JP": ".T", "MY": ".KL", "AU": ".AX", "CA": ".TO"}
_OPTION_RE = re.compile(r"\d{6}[CP]\d+$")  # e.g. US.AAPL260116C200000


def normalize_code(raw: str, default_market: str = "US") -> str:
    """Return a moomoo-style code. 'nvda' -> 'US.NVDA', 'HK.00700' stays as is."""
    s = (raw or "").strip().upper().replace(" ", "")
    if "." in s:
        market = s.split(".", 1)[0]
        if market in KNOWN_MARKETS:
            return s
    return f"{default_market}.{s}"


def display(code: str) -> str:
    """'US.NVDA' -> 'NVDA'."""
    return code.split(".", 1)[1] if "." in code else code


def market(code: str) -> str:
    return code.split(".", 1)[0] if "." in code else "US"


def is_option(code: str) -> bool:
    return bool(_OPTION_RE.search(code))


def to_yahoo(code: str) -> str | None:
    """Map a moomoo code to a Yahoo Finance symbol, or None if unsupported."""
    if is_option(code) or "." not in code:
        return None
    mkt, sym = code.split(".", 1)
    if mkt == "US":
        return sym.replace(".", "-")  # BRK.B -> BRK-B
    if mkt == "HK":
        return f"{int(sym):04d}.HK" if sym.isdigit() else None
    suffix = YAHOO_SUFFIX.get(mkt)
    return f"{sym}{suffix}" if suffix else None
