"""Read-only client for moomoo's HTTP OpenAPI using API-key request signing.

Signing follows moomoo's docs (open.moomoo.com/api/overview/getting-started, "Method 2"):

    string_to_sign = "\\n".join([timestamp_ms, METHOD, path, query_string, sha256_hex(body) or ""])
    headers: X-Api-Key, X-Timestamp (ms), X-Nonce, Authorization = base64(signature)  # no "Bearer"

Ed25519 signs the string directly; RSA uses SHA256 + PKCS#1 v1.5.

This client deliberately has no order methods. Create the AppKey without trading
permission as well, so a bug or a confused model can never place an order.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from .tickers import normalize_code

log = logging.getLogger(__name__)

AUTH_FAILED = -12006  # signature rejected or clock more than 5s off
# Rate limits often come back as HTTP 200 with a business code (-11), so check the body too.
# -13 = a dependency is temporarily unavailable. Docs: open.moomoo.com/api/overview/rate-limit
RETRYABLE = {-11, -13, -12011, -12301}  # -12301 = gateway timeout
BLOCKED = -12009  # permission not granted to this key (e.g. trade read)
WATCHLIST_TYPES = {"STOCK", "ETF"}  # skip options, warrants, futures, indices, bonds
ENABLE_MARKET = {1: "HK", 2: "US", 4: "CN", 5: "Futures", 6: "SG", 7: "Crypto", 8: "AU", 9: "Forex",
                 10: "Bond", 11: "MY", 12: "CA", 14: "Fund", 15: "JP", 16: "Notes", 17: "Events", 18: "KR"}

# Futu/moomoo QotMarket enum, only used if the watchlist returns {"market": n, "code": "..."}.
_MARKET_ENUM = {1: "HK", 11: "US", 21: "SH", 22: "SZ", 31: "SG", 41: "JP", 51: "AU", 61: "MY", 71: "CA"}


class MoomooError(RuntimeError):
    def __init__(self, message: str, code: int | None = None, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


# ---------------------------------------------------------------- signing

def build_signing_string(
    timestamp_ms: int, method: str, path: str, query_string: str = "", body: bytes | None = None
) -> str:
    body_part = hashlib.sha256(body).hexdigest() if body else ""
    return "\n".join([str(timestamp_ms), method.upper(), path, query_string or "", body_part])


def load_private_key(text: str):
    """Accept a PEM key, a base64 32-byte Ed25519 seed, or base64 DER."""
    text = text.strip().replace("\\n", "\n")  # secrets pasted with literal \n
    if "BEGIN" in text:
        return serialization.load_pem_private_key(text.encode(), password=None)
    raw = base64.b64decode(text)
    if len(raw) == 32:
        return ed25519.Ed25519PrivateKey.from_private_bytes(raw)
    return serialization.load_der_private_key(raw, password=None)


def sign(private_key, message: bytes) -> str:
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        signature = private_key.sign(message)
    elif isinstance(private_key, rsa.RSAPrivateKey):
        signature = private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    else:
        raise MoomooError(f"Unsupported key type {type(private_key).__name__}; use Ed25519 or RSA.")
    return base64.b64encode(signature).decode()


def generate_ed25519_keypair() -> tuple[str, str, str]:
    """Return (private_pem, public_pem, public_raw_base64)."""
    key = ed25519.Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    pub = key.public_key()
    public_pem = pub.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    public_raw = base64.b64encode(
        pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    return private_pem, public_pem, public_raw


# ---------------------------------------------------------------- responses

def _error_code(payload) -> int | None:
    if not isinstance(payload, dict):
        return None
    for key in ("ret_code", "code", "error_code", "err_code"):
        value = payload.get(key)
        if isinstance(value, (int, str)) and str(value).lstrip("-").isdigit() and int(value) != 0:
            return int(value)
    return None


def unwrap(payload, http_status: int = 200):
    """moomoo uses several envelopes: trading {"s": "ok", "d": ...}, quotes {"ret_code": 0, "data": ...},
    and a newer {"code": 0, "message": ..., "data": ...}. Bare objects (e.g. server-time) pass through."""
    if isinstance(payload, dict):
        if "s" in payload:
            if payload["s"] == "ok":
                return payload.get("d")
            raise MoomooError(f"moomoo error: {payload}", _error_code(payload), http_status)
        if "ret_code" in payload:
            if int(payload["ret_code"]) == 0:
                return payload.get("data")
            raise MoomooError(
                f"moomoo error {payload['ret_code']}: {payload.get('ret_msg')}",
                int(payload["ret_code"]),
                http_status,
            )
        code = payload.get("code")
        if ("message" in payload or "data" in payload) and str(code).lstrip("-").isdigit():
            if int(code) == 0:
                return payload.get("data")
            raise MoomooError(f"moomoo error {code}: {payload.get('message')}", int(code), http_status)
    if http_status >= 400 or _error_code(payload) is not None:
        raise MoomooError(f"moomoo HTTP {http_status}: {str(payload)[:300]}", _error_code(payload), http_status)
    return payload


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = _find_key(v, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key(v, key)
            if found is not None:
                return found
    return None


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_securities(data) -> list[dict]:
    """The watchlist response shape isn't fully documented; find the list of securities."""
    items = data
    if isinstance(data, dict):
        items = next(
            (v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)), []
        )
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        sec = item.get("security") or (item.get("basic") or {}).get("security")
        if isinstance(sec, dict) and sec.get("code"):
            mkt = _MARKET_ENUM.get(sec.get("market"), "")
            code = f"{mkt}.{sec['code']}" if mkt else sec["code"]
        if not code:
            continue
        name = item.get("name") or item.get("stock_name") or (item.get("basic") or {}).get("name") or ""
        out.append({"code": normalize_code(str(code)), "name": name,
                    "stock_type": str(item.get("stock_type") or "").upper()})
    return out


# ---------------------------------------------------------------- client

@dataclass
class Holding:
    code: str
    name: str
    qty: float
    cost_price: float | None
    price: float | None
    pl_ratio: float | None  # percent, e.g. 3.06 means +3.06%
    market_val: float | None
    currency: str
    security_type: str
    pl_val: float | None = None  # profit/loss amount in `currency`, when moomoo sends it
    today_pl_val: float | None = None  # moomoo's "gain or loss today", in `currency`
    unrealized_pl: float | None = None  # paper gain on the shares still held
    realized_pl: float | None = None    # profit already taken by selling shares


class MoomooClient:
    def __init__(self, app_key: str, private_key_text: str, base_url: str = "https://webapi.moomoo.com",
                 session: requests.Session | None = None, timeout: int = 20):
        self.app_key = app_key
        self._key = load_private_key(private_key_text)
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        self.timeout = timeout
        self.clock_offset_ms = 0

    def _request(self, method: str, path: str, params: dict | None = None, json_body=None):
        query = urlencode(params or {}, doseq=True)  # the exact string is both sent and signed
        body = (
            json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode()
            if json_body is not None else None
        )
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        clock_synced = False
        for attempt in range(4):
            ts = int(time.time() * 1000) + self.clock_offset_ms
            headers = {
                "X-Api-Key": self.app_key,
                "X-Timestamp": str(ts),
                "X-Nonce": secrets.token_hex(16),  # per docs, the nonce is sent but not signed
                "Authorization": sign(self._key, build_signing_string(ts, method, path, query, body).encode()),
            }
            if body is not None:
                headers["Content-Type"] = "application/json"
            resp = self.session.request(method.upper(), url, headers=headers, data=body, timeout=self.timeout)
            try:
                payload = resp.json()
            except ValueError:
                payload = resp.text[:500]
            try:
                return unwrap(payload, resp.status_code)
            except MoomooError as e:
                if e.code == AUTH_FAILED and not clock_synced:
                    clock_synced = True
                    if self._sync_clock():
                        continue
                retryable = e.code in RETRYABLE or resp.status_code == 429
                if retryable and attempt < 3 and method.upper() == "GET":  # never retry writes
                    time.sleep(self._retry_delay(resp, attempt))
                    continue
                raise
        raise MoomooError(f"moomoo request kept failing: {path}")

    @staticmethod
    def _retry_delay(resp, attempt: int) -> float:
        """Retry-After if given (minimum 1s), otherwise 1, 2, 4 seconds."""
        try:
            return max(1.0, float((getattr(resp, "headers", None) or {}).get("Retry-After")))
        except (TypeError, ValueError):
            return float(2 ** attempt)

    def server_offset_ms(self) -> int | None:
        """Server clock minus local clock, in ms (None if unavailable)."""
        try:
            r = self.session.get(f"{self.base_url}/api/v1.0/server-time", timeout=self.timeout)
            return int(_find_key(r.json(), "server_time_ms")) - int(time.time() * 1000)
        except Exception:  # noqa: BLE001 - best effort
            return None

    def _sync_clock(self) -> bool:
        """Correct for clock drift using the server time; True if a correction was applied."""
        offset = self.server_offset_ms()
        if offset is None:
            return False
        self.clock_offset_ms = offset
        log.info("moomoo clock offset %d ms", offset)
        return abs(offset) > 1000

    # ---- endpoints (all GET, all read-only)

    def trading_days(self, market: str, start: str, end: str):
        """moomoo's own 'first request' check for a new AppKey."""
        return self._request("GET", "/api/v1.0/quote/trading-days",
                             {"market": market, "start": start, "end": end})

    def accounts(self) -> list[dict]:
        data = self._request("GET", "/api/v1.0/accounts/authorized_trd_accs")
        accs = data.get("accounts", []) if isinstance(data, dict) else (data or [])
        for a in accs:
            a["account_id"] = str(a.get("account_id"))  # can exceed float precision; keep as string
        return accs

    def positions(self, acc_id: str) -> list[dict]:
        data = self._request("GET", f"/api/v1.0/accounts/{acc_id}/positions")
        if isinstance(data, dict):
            data = data.get("positions") or data.get("list") or []
        return data or []

    def watchlist_groups(self) -> list[dict]:
        data = self._request("GET", "/api/v1.0/quote/user-security-group", {"group_type": "ALL"})
        return (data or {}).get("group_list", []) if isinstance(data, dict) else []

    def watchlist(self, group_name: str) -> list[dict]:
        data = self._request("GET", "/api/v1.0/quote/user-security", {"group_name": group_name})
        return _extract_securities(data)

    # ---- higher level

    def holdings(self) -> tuple[list[Holding], list[str]]:
        warnings: list[str] = []
        merged: dict[str, Holding] = {}
        for acc in self.accounts():
            try:
                rows = self.positions(acc["account_id"])
            except MoomooError as e:
                warnings.append(f"Positions unavailable for account ending {acc['account_id'][-4:]}: {e}")
                continue
            for r in rows:
                qty = _num(r.get("qty")) or 0.0
                if qty == 0 or not r.get("code"):
                    continue
                code = normalize_code(str(r["code"]))
                cost = _num(r.get("cost_price")) if r.get("cost_price_valid", True) else None
                pl = _num(r.get("pl_ratio")) if r.get("pl_ratio_valid", True) else None
                pl_val = _num(r.get("pl_val")) if r.get("pl_val_valid", True) else None
                h = Holding(code, r.get("stock_name") or "", qty, cost, _num(r.get("nominal_price")),
                            pl, _num(r.get("market_val")), r.get("currency") or "",
                            r.get("security_type") or "", pl_val, _num(r.get("today_pl_val")),
                            _num(r.get("unrealized_pl")), _num(r.get("realized_pl")))
                if code in merged:  # same stock in two accounts: combine
                    old = merged[code]
                    total = old.qty + h.qty
                    if old.cost_price is not None and h.cost_price is not None and total:
                        old.cost_price = (old.cost_price * old.qty + h.cost_price * h.qty) / total
                    old.qty = total
                    old.market_val = (old.market_val or 0) + (h.market_val or 0)
                    old.pl_val = (old.pl_val + h.pl_val
                                  if old.pl_val is not None and h.pl_val is not None else None)
                    for f in ("today_pl_val", "unrealized_pl", "realized_pl"):
                        a, b = getattr(old, f), getattr(h, f)
                        setattr(old, f, a + b if a is not None and b is not None else None)
                    old.pl_ratio = None  # mixed; avoid a misleading number
                else:
                    merged[code] = h
        return list(merged.values()), warnings

    def watchlist_codes(self, groups: list[str]) -> tuple[list[dict], list[str]]:
        warnings: list[str] = []
        available = {g.get("group_name") for g in self.watchlist_groups()}
        seen: dict[str, dict] = {}
        skipped = 0
        for g in groups:
            if available and g not in available:
                warnings.append(f"Watchlist group '{g}' not found. Available: {sorted(available)}")
                continue
            for item in self.watchlist(g):
                if item.get("stock_type") and item["stock_type"] not in WATCHLIST_TYPES:
                    skipped += 1
                    continue
                seen.setdefault(item["code"], item)
        if skipped:
            log.info("Skipped %d watchlist items that aren't stocks or ETFs", skipped)
        return list(seen.values()), warnings

    def doctor(self) -> list[str]:
        """Human-readable connectivity check, in the order moomoo's docs suggest. Masks account numbers."""
        from datetime import date, timedelta

        lines = []
        offset = self.server_offset_ms()
        lines.append("WARN couldn't read moomoo server time" if offset is None else
                     f"OK  clock offset vs moomoo: {offset} ms (must be within 5000)")
        today = date.today()
        try:
            self.trading_days("US", (today - timedelta(days=7)).isoformat(), today.isoformat())
            lines.append("OK  signed request accepted (AppKey + private key + signature all work)")
        except MoomooError as e:
            raise MoomooError(f"Signed test request rejected ({e}). AppKey ID, private key or uploaded "
                              f"public key is wrong. Account checks skipped.", e.code) from e
        try:
            accs = self.accounts()
        except MoomooError as e:
            if e.code == BLOCKED:
                raise MoomooError("Signature works, but this AppKey isn't allowed to read accounts "
                                  "(-12009). Enable trade READ permission for the key.", e.code) from e
            raise
        lines.append(f"OK  authorized trading accounts: {len(accs)}")
        for a in accs:
            markets = ",".join(ENABLE_MARKET.get(m, str(m)) for m in a.get("enable_market") or [])
            lines.append(
                f"    account ...{a['account_id'][-4:]}  broker={a.get('security_firm')}  "
                f"type={a.get('acc_type')}  markets={markets}"
            )
        if not any(str(a.get("security_firm", "")).upper() == "FUTUSG" for a in accs):
            lines.append("WARN no FUTUSG (moomoo Singapore) account in the list; check the AppKey's account access")
        holdings, warns = self.holdings()
        lines.append(f"OK  holdings found: {len(holdings)} ({', '.join(h.code for h in holdings[:10])})")
        if holdings:  # to compare with the app before trusting it for the email's day change
            lines.append("    today's P/L (moomoo): " + ", ".join(
                f"{h.name or h.code} " + (f"{h.today_pl_val:+,.2f} {h.currency}" if h.today_pl_val is not None
                                          else "n/a") for h in holdings))

            def amt(x):
                return "n/a" if x is None else f"{x:+,.2f}"

            lines.append("    P/L split (moomoo): " + "; ".join(
                f"{h.name or h.code} cost {'n/a' if h.cost_price is None else f'{h.cost_price:,.2f}'}, "
                f"P/L {amt(h.pl_val)}, unrealized {amt(h.unrealized_pl)}, realized {amt(h.realized_pl)}"
                for h in holdings))
        lines += [f"WARN {w}" for w in warns]
        groups = self.watchlist_groups()
        lines.append("OK  watchlist groups: " + ", ".join(
            f"{g.get('group_name')} ({g.get('group_type')})" for g in groups))
        return lines
