import base64
import hashlib
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from brief.moomoo_client import (MoomooClient, MoomooError, _extract_securities, build_signing_string,
                                 generate_ed25519_keypair, load_private_key, sign, unwrap)


def test_signing_string_matches_moomoo_doc_example():
    # Example from open.moomoo.com/api/overview/getting-started (GET, no body).
    s = build_signing_string(1782357937000, "get", "/api/v1.0/quote/trading-days",
                             "market=HK&start=2025-12-22&end=2025-12-26")
    assert s == "1782357937000\nGET\n/api/v1.0/quote/trading-days\nmarket=HK&start=2025-12-22&end=2025-12-26\n"


def test_signing_string_hashes_body():
    body = b'{"code_list":["US.AAPL"]}'
    s = build_signing_string(1, "POST", "/p", "", body)
    assert s.endswith("\n" + hashlib.sha256(body).hexdigest())
    assert s.split("\n")[3] == ""  # empty query keeps its line


def test_ed25519_signature_verifies():
    priv_pem, pub_pem, raw = generate_ed25519_keypair()
    key = load_private_key(priv_pem)
    sig = base64.b64decode(sign(key, b"hello"))
    serialization.load_pem_public_key(pub_pem.encode()).verify(sig, b"hello")
    assert len(base64.b64decode(raw)) == 32


def test_private_key_with_literal_newlines_and_raw_seed():
    priv_pem, _, _ = generate_ed25519_keypair()
    assert isinstance(load_private_key(priv_pem.replace("\n", "\\n")), ed25519.Ed25519PrivateKey)
    seed = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    assert isinstance(load_private_key(base64.b64encode(seed).decode()), ed25519.Ed25519PrivateKey)


def test_rsa_signature_is_sha256_pkcs1v15():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sig = base64.b64decode(sign(key, b"msg"))
    key.public_key().verify(sig, b"msg", padding.PKCS1v15(), hashes.SHA256())


def test_unwrap_both_envelopes_and_errors():
    assert unwrap({"s": "ok", "d": {"accounts": []}}) == {"accounts": []}
    assert unwrap({"ret_code": 0, "ret_msg": "success", "data": {"x": 1}}) == {"x": 1}
    with pytest.raises(MoomooError) as e:
        unwrap({"ret_code": -9, "ret_msg": "permission_denied"})
    assert e.value.code == -9
    with pytest.raises(MoomooError) as e:
        unwrap({"code": -12006, "message": "WebAPI authentication failed"}, 401)
    assert e.value.code == -12006


def test_extract_securities_handles_shapes():
    assert _extract_securities({"security_list": [{"code": "US.AAPL", "name": "Apple", "stock_type": "STOCK"}]}) == [
        {"code": "US.AAPL", "name": "Apple", "stock_type": "STOCK"}]
    nested = {"list": [{"basic": {"security": {"market": 1, "code": "00700"}, "name": "Tencent"}}]}
    assert _extract_securities(nested) == [{"code": "HK.00700", "name": "Tencent", "stock_type": ""}]
    assert _extract_securities([{"code": "nvda"}]) == [{"code": "US.NVDA", "name": "", "stock_type": ""}]


class FakeSession:
    """Records requests and replays canned responses keyed by path."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, headers=None, data=None, timeout=None):
        self.calls.append(SimpleNamespace(method=method, url=url, headers=headers, data=data))
        path = url.split("webapi.moomoo.com", 1)[1].split("?", 1)[0]
        payload, status = self.routes[path].pop(0) if isinstance(self.routes[path], list) else self.routes[path]
        headers = {}
        if isinstance(payload, dict) and "_headers" in payload:
            headers = payload.pop("_headers")
        return SimpleNamespace(status_code=status, json=lambda: payload, text=str(payload), headers=headers)

    def get(self, url, timeout=None):
        return SimpleNamespace(json=lambda: {"ret_code": 0, "data": {"server_time_ms": 4_000_000_000_000}})


def _client(routes):
    priv_pem, pub_pem, _ = generate_ed25519_keypair()
    sess = FakeSession(routes)
    return MoomooClient("app-key-1", priv_pem, session=sess), sess, serialization.load_pem_public_key(pub_pem.encode())


def test_request_headers_and_signature():
    routes = {"/api/v1.0/quote/user-security-group": ({"ret_code": 0, "data": {"group_list": [
        {"group_name": "All", "group_type": "SYSTEM"}]}}, 200)}
    client, sess, pub = _client(routes)
    assert client.watchlist_groups()[0]["group_name"] == "All"
    call = sess.calls[0]
    h = call.headers
    assert h["X-Api-Key"] == "app-key-1" and not h["Authorization"].startswith("Bearer")
    assert call.url.endswith("?group_type=ALL")
    expected = build_signing_string(int(h["X-Timestamp"]), "GET", "/api/v1.0/quote/user-security-group",
                                    "group_type=ALL")
    pub.verify(base64.b64decode(h["Authorization"]), expected.encode())  # raises if wrong


def test_holdings_merge_across_accounts():
    pos = lambda qty, cost: {"s": "ok", "d": [{"code": "US.NVDA", "stock_name": "NVIDIA", "qty": qty,
                                              "cost_price": cost, "cost_price_valid": True, "pl_ratio": "5",
                                              "market_val": "100", "currency": "USD"}]}
    routes = {
        "/api/v1.0/accounts/authorized_trd_accs": ({"s": "ok", "d": {"accounts": [
            {"account_id": 281756476993717634, "security_firm": "FUTUSG"},
            {"account_id": 281756479194114175, "security_firm": "FUTUSG"}]}}, 200),
        "/api/v1.0/accounts/281756476993717634/positions": (pos("10", "100"), 200),
        "/api/v1.0/accounts/281756479194114175/positions": (pos("30", "200"), 200),
    }
    client, _, _ = _client(routes)
    holdings, warns = client.holdings()
    assert not warns and len(holdings) == 1
    h = holdings[0]
    assert h.qty == 40 and h.cost_price == pytest.approx(175) and h.pl_ratio is None
    assert h.pl_val is None  # moomoo sent no pl_val; the email computes it from cost and market value


def test_holdings_keep_moomoo_pl_amount():
    pos = lambda pl: {"s": "ok", "d": [{"code": "US.NVDA", "qty": "10", "cost_price": "100", "today_pl_val": "7.5",
                                       "unrealized_pl": "40", "realized_pl": "10",
                                       "pl_ratio": "5", "pl_val": pl, "market_val": "1050", "currency": "USD"}]}
    routes = {
        "/api/v1.0/accounts/authorized_trd_accs": ({"s": "ok", "d": {"accounts": [
            {"account_id": 1, "security_firm": "FUTUSG"}, {"account_id": 2, "security_firm": "FUTUSG"}]}}, 200),
        "/api/v1.0/accounts/1/positions": (pos("50"), 200),
        "/api/v1.0/accounts/2/positions": (pos("-20.5"), 200),
    }
    client, _, _ = _client(routes)
    (h,), _ = client.holdings()
    assert h.pl_val == pytest.approx(29.5)  # summed across accounts
    assert h.today_pl_val == pytest.approx(15.0)  # moomoo's "gain or loss today", summed too
    assert h.unrealized_pl == pytest.approx(80.0) and h.realized_pl == pytest.approx(20.0)


def test_clock_skew_triggers_one_retry():
    routes = {"/api/v1.0/quote/user-security-group": [
        ({"code": -12006, "message": "WebAPI authentication failed"}, 401),
        ({"ret_code": 0, "data": {"group_list": []}}, 200)]}
    client, sess, _ = _client(routes)
    assert client.watchlist_groups() == []
    assert len(sess.calls) == 2 and client.clock_offset_ms != 0


def test_new_code_message_envelope():
    assert unwrap({"code": 0, "message": "success", "data": {"accounts": [1]}}) == {"accounts": [1]}
    with pytest.raises(MoomooError) as e:
        unwrap({"code": -11, "message": "rate limited"})
    assert e.value.code == -11
    assert unwrap({"server_time_ms": "1782971427455"}) == {"server_time_ms": "1782971427455"}


def test_rate_limit_in_http_200_is_retried_with_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr("brief.moomoo_client.time.sleep", lambda s: sleeps.append(s))
    routes = {"/api/v1.0/quote/user-security-group": [
        ({"ret_code": -11, "ret_msg": "rate limited", "_headers": {"Retry-After": "3"}}, 200),
        ({"ret_code": -11, "ret_msg": "rate limited"}, 200),
        ({"ret_code": 0, "data": {"group_list": [{"group_name": "All"}]}}, 200)]}
    client, sess, _ = _client(routes)
    assert client.watchlist_groups() == [{"group_name": "All"}]
    assert sleeps == [3.0, 2.0] and len(sess.calls) == 3


def test_watchlist_uses_documented_shape_and_skips_derivatives():
    doc_example = {"ret_code": 0, "ret_msg": "success", "data": {"security_list": [
        {"code": "US.SPY260526C735000", "name": "SPY 260526 735.00C", "stock_type": "DRVT"},
        {"code": "US.SPY", "name": "SPDR S&P 500 ETF", "stock_type": "ETF"},
        {"code": "SG.D05", "name": "DBS", "stock_type": "STOCK"},
        {"code": "HK.800000", "name": "Hang Seng Index", "stock_type": "IDX"}]}}
    routes = {
        "/api/v1.0/quote/user-security-group": ({"ret_code": 0, "data": {"group_list": [
            {"group_name": "All", "group_type": "SYSTEM"}]}}, 200),
        "/api/v1.0/quote/user-security": (doc_example, 200)}
    client, sess, _ = _client(routes)
    items, warns = client.watchlist_codes(["All"])
    assert [i["code"] for i in items] == ["US.SPY", "SG.D05"] and not warns
    assert sess.calls[-1].url.endswith("user-security?group_name=All")
    missing, warns = client.watchlist_codes(["Tech"])
    assert missing == [] and "not found" in warns[0]


def test_doctor_reports_each_stage():
    routes = {
        "/api/v1.0/quote/trading-days": ({"ret_code": 0, "data": {"trading_days": []}}, 200),
        "/api/v1.0/accounts/authorized_trd_accs": ({"s": "ok", "d": {"accounts": [
            {"account_id": 281756476993717634, "security_firm": "FUTUSG", "acc_type": "cash",
             "enable_market": [1, 2, 6]}]}}, 200),
        "/api/v1.0/accounts/281756476993717634/positions": ({"s": "ok", "d": []}, 200),
        "/api/v1.0/quote/user-security-group": ({"ret_code": 0, "data": {"group_list": [
            {"group_name": "All", "group_type": "SYSTEM"}]}}, 200),
    }
    client, _, _ = _client(routes)
    out = "\n".join(client.doctor())
    assert "signed request accepted" in out and "broker=FUTUSG" in out and "markets=HK,US,SG" in out
    assert "...7634" in out and "281756476993717634" not in out  # account number masked
    assert "WARN no FUTUSG" not in out


def test_doctor_separates_signature_failure():
    routes = {"/api/v1.0/quote/trading-days": [({"code": -12006, "message": "auth failed"}, 401)] * 2}
    client, _, _ = _client(routes)
    client.server_offset_ms = lambda: 0  # clock fine, so the signature itself is the problem
    with pytest.raises(MoomooError, match="public key is wrong"):
        client.doctor()


def test_doctor_lists_todays_pl_for_checking_against_the_app():
    routes = {
        "/api/v1.0/quote/trading-days": ({"ret_code": 0, "data": {"trading_days": []}}, 200),
        "/api/v1.0/accounts/authorized_trd_accs": ({"s": "ok", "d": {"accounts": [
            {"account_id": 1, "security_firm": "FUTUSG"}]}}, 200),
        "/api/v1.0/accounts/1/positions": ({"s": "ok", "d": [
            {"code": "SG.D05", "stock_name": "DBS", "qty": "100", "cost_price": "72.00", "market_val": "6666",
             "today_pl_val": "90", "currency": "SGD"},
            {"code": "US.MU", "stock_name": "Micron", "qty": "2", "cost_price": "1150.00", "market_val": "1415.4",
             "currency": "USD"}]}, 200),
        "/api/v1.0/quote/user-security-group": ({"ret_code": 0, "data": {"group_list": []}}, 200),
    }
    client, _, _ = _client(routes)
    out = "\n".join(client.doctor())
    assert "today's P/L (moomoo): DBS +90.00 SGD, Micron n/a" in out
    assert "P/L split (moomoo): DBS cost 72.00, P/L n/a, unrealized n/a, realized n/a" in out
