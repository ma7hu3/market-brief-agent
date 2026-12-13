"""Render the brief as an HTML email (inline styles, phone-friendly) and send it through Gmail SMTP."""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from html import escape
from urllib.parse import urlparse

from .tickers import display, market
from .trends import day_gap_since

# ---------------------------------------------------------------- theme (dark)
# One place for every colour. Surfaces and ink follow a validated dark data-viz palette; every text colour
# clears 4.5:1 on CARD (checked: INK 15.1, INK_2 9.7, MUTED 4.8, UP 6.9, DOWN 6.4, WARN 9.5, LINK 6.2).
# Gains/losses always carry a +/- sign and statuses an icon, so nothing relies on red vs green alone.
PAGE = "#0d0d0d"       # behind everything
CARD = "#1a1a19"       # cards, tables, tiles
CARD_2 = "#232321"     # table header row
LINE = "#2c2c2a"       # hairlines inside cards and tables
EDGE = "#383835"       # card borders
INK = "#f0efec"        # headings, key numbers
INK_2 = "#c3c2b7"      # body text
MUTED = "#898781"      # labels, footnotes
UP = "#3dba3d"         # gains, thesis strengthened
DOWN = "#f07a7a"       # losses, thesis broken
WARN = "#fab219"       # thesis weakened, risk, warnings
LINK = "#5b9cf0"


def _tint(color: str, alpha: float = 0.16, base: str = CARD) -> str:
    """Solid hex for `color` at `alpha` over `base` (email clients handle solid colours best)."""
    c, b = color.lstrip("#"), base.lstrip("#")
    return "#" + "".join(f"{round(int(c[i:i + 2], 16) * alpha + int(b[i:i + 2], 16) * (1 - alpha)):02x}"
                         for i in (0, 2, 4))


# label, icon, colour: the icon keeps the meaning without colour
STATUS_STYLE = {
    "THESIS_BROKEN": ("Thesis broken", "&#10005;", DOWN),
    "THESIS_WEAKENED": ("Thesis weakened", "&#9660;", WARN),
    "THESIS_STRENGTHENED": ("Thesis strengthened", "&#9650;", UP),
    "NO_CHANGE": ("No change", "&#9679;", INK_2),
}
SIGNAL_STYLE = {"RISK": ("Risk", "&#9660;", WARN), "OPPORTUNITY": ("Opportunity", "&#9650;", UP),
                "INFO": ("Info", "&#9679;", INK_2)}
STATUS_ORDER = ["THESIS_BROKEN", "THESIS_WEAKENED", "THESIS_STRENGTHENED", "NO_CHANGE"]
TREND_STYLE = {"WEAKENING": ("Weakening", "&#9660;", WARN), "MIXED": ("Mixed", "&#9670;", INK_2),
               "STRENGTHENING": ("Strengthening", "&#9650;", UP), "NO_CHANGE": ("No change", "&#9679;", INK_2)}

FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
NUMS = "font-variant-numeric:tabular-nums;"
H2 = (f"{FONT}font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:{INK_2};"
      f"margin:32px 0 10px;padding-bottom:8px;border-bottom:1px solid {EDGE};")
P = f"{FONT}font-size:14px;line-height:1.55;color:{INK_2};margin:4px 0;"
SMALL = f"{FONT}font-size:12px;line-height:1.5;color:{MUTED};margin:4px 0;"


def _pill(label: str, icon: str, color: str) -> str:
    return (f'<span style="{FONT}font-size:11px;font-weight:600;color:{color};background:{_tint(color)};'
            f'padding:2px 8px;border-radius:10px;white-space:nowrap;">{icon}&nbsp;{escape(label)}</span>')


def _signed(x: float | None) -> str:
    """Colour for a signed number."""
    return INK_2 if x is None else (UP if x >= 0 else DOWN)


def _cites(ids: list[str], sources: dict) -> str:
    links = []
    for sid in ids or []:
        if sid in sources:
            url, _ = sources[sid]
            links.append(f'<a href="{escape(url)}" style="color:{LINK};text-decoration:none;">{sid[1:]}</a>')
    return f' <span style="{SMALL}">[{", ".join(links)}]</span>' if links else ""


def _field(label: str, value: str | None) -> str:
    if not value:
        return ""
    return f'<p style="{P}"><span style="color:{MUTED};">{escape(label)}:</span> {escape(value)}</p>'


def _bg(color: str) -> str:
    """Background that Gmail's dark-mode colour inversion leaves alone (the gradient trick)."""
    return f"background-color:{color};background-image:linear-gradient({color},{color});"


def _card(title: str, pill: str, body: str, accent: str) -> str:
    return (f'<div style="{_bg(CARD)}border:1px solid {EDGE};border-left:3px solid {accent};border-radius:10px;'
            f'padding:12px 14px;margin:10px 0;">'
            f'<p style="{FONT}font-size:15px;font-weight:600;color:{INK};margin:0 0 6px;">'
            f'{escape(title)} &nbsp;{pill}</p>{body}</div>')


def _namer(holdings: list | None, names: dict | None):
    """Company name for a code (moomoo's name for holdings, plus any extra names), else the bare code."""
    known = {**(names or {}), **{h.code: h.name for h in holdings or [] if h.name}}
    return lambda code: known.get(code) or display(code)


def _pl_amount(h) -> float | None:
    """moomoo's own P/L amount if sent, else market value minus what was paid."""
    if h.pl_val is not None:
        return h.pl_val
    if h.market_val is not None and h.cost_price is not None:
        return h.market_val - h.qty * h.cost_price
    return None


def day_change(h, tr, day_source: str = "yahoo"):
    """(amount, fraction, since_date, previous_value) for one holding, or None.
    day_source "moomoo": moomoo's own "gain or loss today" (today_pl_val), if it sent one.
    Otherwise Yahoo: shares x (latest close - previous close); since_date is set when Yahoo's previous
    close isn't from the previous weekday (a missing day or a holiday)."""
    # moomoo resets "today" per market when its trading day starts, so 0.00 means "not traded yet today"
    # (seen live: US positions at 15:18 SGT). Fall back to Yahoo then; a truly flat day is ~0 there too.
    if day_source == "moomoo" and h.today_pl_val:
        prev_value = (h.market_val or 0) - h.today_pl_val
        return h.today_pl_val, (h.today_pl_val / prev_value if prev_value > 0 else None), None, prev_value
    if tr and tr.prev_close:
        return (h.qty * (tr.last - tr.prev_close), tr.last / tr.prev_close - 1, day_gap_since(tr),
                h.qty * tr.prev_close)
    return None


def avg_price_paid(h) -> float | None:
    """Average price actually paid per share still held: (market value - unrealized P/L) / shares.
    moomoo's cost_price is a *diluted* cost: lowered by profits already taken (dividends, partial sales),
    so it can even go negative. Fall back to it only when the unrealized figure is missing."""
    if h.unrealized_pl is not None and h.market_val is not None and h.qty:
        return (h.market_val - h.unrealized_pl) / h.qty
    return h.cost_price


def positions_summary(holdings: list, trends: dict | None = None,
                      day_source: str = "yahoo") -> tuple[list[dict], dict[str, dict]]:
    """One row per holding plus totals per currency (no FX conversion, so SGD and USD stay separate).
    Each row also gets the day change (see day_change) when there is data for it."""
    trends = trends or {}
    rows, totals = [], {}
    for h in holdings:
        # No usable cost basis (shares received free, or a diluted cost at/below zero): show the P/L amount
        # but keep the row out of the cost/P&L totals, or the total % becomes nonsense.
        avg = avg_price_paid(h)
        excluded = avg is not None and avg <= 0.005
        cost = h.qty * avg if avg is not None and not excluded else None
        pl = _pl_amount(h)
        pl_pct = pl / cost * 100 if pl is not None and cost else None  # vs what was actually paid
        dc = day_change(h, trends.get(h.code), day_source)
        day, day_pct, since, prev_value = dc if dc else (None, None, None, None)
        rows.append({"code": h.code, "qty": h.qty, "avg": avg, "cost": cost, "pl": pl,
                     "pl_pct": pl_pct, "ccy": h.currency, "excluded": excluded, "realized": h.realized_pl,
                     "day": day, "day_pct": day_pct, "day_since": since})
        if cost is not None and pl is not None:
            t = totals.setdefault(h.currency, {})
            t["cost"] = t.get("cost", 0.0) + cost
            t["pl"] = t.get("pl", 0.0) + pl
        if day is not None:  # the day change doesn't depend on the cost basis, so every row counts
            t = totals.setdefault(h.currency, {})
            t["day"] = t.get("day", 0.0) + day
            t["_prev_value"] = t.get("_prev_value", 0.0) + prev_value
            if since:
                t["day_since"] = min(since, t.get("day_since", since))
    for t in totals.values():
        prev = t.pop("_prev_value", None)
        if prev:
            t["day_pct"] = t["day"] / prev
    return rows, totals


def _qty(q: float) -> str:
    return f"{q:,.0f}" if float(q).is_integer() else f"{q:,.4f}".rstrip("0")


def _pl_text(pl: float | None, pct: float | None) -> str:
    if pl is None:
        return "n/a"
    return f"{pl:+,.2f}" + (f" ({pct:+.1f}%)" if pct is not None else "")


def _total_pct(t: dict) -> float | None:
    return t["pl"] / t["cost"] * 100 if t.get("cost", 0) > 0 and "pl" in t else None


def _day_text(day: float | None, day_pct: float | None) -> str:
    return _pl_text(day, None if day_pct is None else day_pct * 100)


def _close_dates(holdings: list, trends: dict) -> str:
    """'SG 24 Nov, US 23 Nov': which close the day change ends on, per market."""
    by_market = {}
    for h in holdings:
        if h.code in trends:
            by_market.setdefault(market(h.code), trends[h.code].last_date)
    return ", ".join(f"{m} {d:%d %b}" for m, d in by_market.items())


def _table_styles():
    """Cell styles shared by the positions and trends tables (sized to fit a ~375px phone screen)."""
    td = (f"{FONT}{NUMS}font-size:12px;line-height:1.35;color:{INK_2};padding:7px 4px;"
          f"border-bottom:1px solid {LINE};vertical-align:top;")
    th = (f"{FONT}font-size:10px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:{MUTED};"
          f"padding:8px 4px;border-bottom:1px solid {EDGE};text-align:right;white-space:nowrap;")
    return td, th


def _stack(td: str, main: str, sub: str = "", color: str = INK_2, sub_color: str = MUTED, bold: bool = False) -> str:
    """A right-aligned number cell: main value, with a smaller second line under it."""
    weight = "700" if bold else "600"
    return (f'<td style="{td}text-align:right;white-space:nowrap;">'
            f'<span style="color:{color};font-weight:{weight};">{main}</span>'
            + (f'<br><span style="font-size:11px;font-weight:500;color:{sub_color};">{sub}</span>' if sub else "")
            + '</td>')


def _name_cell(td: str, name: str, bold: bool = False, sub: str = "") -> str:
    weight = "700" if bold else "600"
    return (f'<td style="{td}text-align:left;color:{INK};font-weight:{weight};">{escape(name)}'
            + (f'<br><span style="font-size:11px;font-weight:500;color:{MUTED};">{sub}</span>' if sub else "")
            + '</td>')


def _realized_text(r) -> str:
    """'realized +38.00' when dividends or sales have added profit (hidden when it rounds to zero)."""
    x = r.get("realized")
    return "" if x is None or abs(x) < 0.005 else f"realized {x:+,.2f}"


def _panel_open() -> str:
    return (f'<div style="{_bg(CARD)}border:1px solid {EDGE};border-radius:10px;padding:2px 8px 4px;">'
            '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;">')


def _positions_html(holdings: list, lab, trends: dict | None = None, day_source: str = "yahoo") -> str:
    rows, totals = positions_summary(holdings, trends, day_source)
    if not rows:
        return ""
    has_day = any(r["day"] is not None for r in rows)
    td, th = _table_styles()

    def day_cell(day, frac, since, bold=False):
        if not has_day:
            return ""
        if day is None:
            return _stack(td, "n/a")
        sub = ("" if frac is None else f'<span style="color:{_signed(day)};">{frac:+.1%}</span>')
        if since:
            sub += ("<br>" if sub else "") + f"since {since:%d %b}"
        return _stack(td, f"{day:+,.2f}", sub, _signed(day), MUTED, bold)

    def pl_cell(pl, pct, bold=False):
        if pl is None:
            return _stack(td, "n/a")
        return _stack(td, f"{pl:+,.2f}", "" if pct is None else f"{pct:+.1f}%", _signed(pl), _signed(pl), bold)

    out = [f'<h2 style="{H2}">Your positions</h2>', _panel_open(),
           f'<tr><th style="{th}text-align:left;">Stock</th><th style="{th}">Bought</th>'
           + (f'<th style="{th}">Day</th>' if has_day else "") + f'<th style="{th}">P/L</th></tr>']
    for r in rows:
        avg = "n/a" if r["avg"] is None else "0.00" if r["excluded"] else f"{r['avg']:,.2f}"
        cost = "n/a*" if r["excluded"] else "n/a" if r["cost"] is None else f"{r['cost']:,.2f}"
        out.append('<tr>' + _name_cell(td, lab(r["code"]), sub=_realized_text(r))
                   + _stack(td, f"{_qty(r['qty'])} @ {avg}", "no cost*" if r["excluded"] else f"{cost} {escape(r['ccy'])}")
                   + day_cell(r["day"], r["day_pct"], r["day_since"]) + pl_cell(r["pl"], r["pl_pct"]) + '</tr>')
    for ccy, t in totals.items():
        cost = f'{t["cost"]:,.2f}' if "cost" in t else "n/a"
        out.append(f'<tr style="{_bg(CARD_2)}">' + _name_cell(td, f"Total {ccy}", bold=True)
                   + _stack(td, cost, "total cost", INK, MUTED, bold=True)
                   + day_cell(t.get("day"), t.get("day_pct"), t.get("day_since"), bold=True)
                   + pl_cell(t.get("pl"), _total_pct(t), bold=True) + '</tr>')
    out.append('</table></div>')
    note = ("Bought = shares @ the average price paid per share. P/L = since you bought: the paper gain on "
            "shares held plus any realized profit (dividends and sales, shown under the name); % is against "
            "what you paid. Totals are per currency (no exchange-rate conversion).")
    if has_day:
        note += (" Day = today's P/L from moomoo (or, where moomoo has none, the latest close vs the one before)."
                 if day_source == "moomoo" else
                 f" Day = the latest close vs the close before it ({_close_dates(holdings, trends)}).")
    if any(r["excluded"] for r in rows):
        note += (" * no cost basis (e.g. shares received free, or more profit taken than was paid), so that "
                 "row is left out of the cost and P/L totals.")
    out.append(f'<p style="{SMALL}">{escape(note)}</p>')
    return "".join(out)


BENCH_NAMES = {"ES3.SI": "STI ETF", "VOO": "S&P 500 (VOO)", "2800.HK": "Hang Seng (2800.HK)"}


def _chg_text(chg, bench) -> tuple[str, str]:
    main = "n/a" if chg is None else f"{chg:+.1%}"
    return main, ("" if bench is None else f"mkt {bench:+.1%}")


def _ma_text(vs_200d) -> str:
    if vs_200d is None:
        return "n/a"
    return f"{abs(vs_200d):.1%} {'above' if vs_200d >= 0 else 'below'}"


def _high_text(from_high) -> str:
    if from_high is None:
        return "n/a"
    return "at high" if from_high > -0.005 else f"{from_high:+.1%}"


def _trend_rows(holdings: list, trends: dict) -> list:
    return [(h, trends[h.code]) for h in holdings if h.code in trends]


def _trends_html(holdings: list, trends: dict, brief: dict, lab) -> str:
    rows = _trend_rows(holdings, trends or {})
    if not rows:
        return ""
    td, th = _table_styles()

    def chg_cell(chg, bench):
        main, mkt = _chg_text(chg, bench)
        return _stack(td, main, mkt, _signed(chg))

    def ma_cell(vs):
        if vs is None:
            return _stack(td, "n/a")
        arrow = "&#9650;" if vs >= 0 else "&#9660;"  # above / below the average
        return _stack(td, f"{arrow} {abs(vs):.1%}", "above" if vs >= 0 else "below", _signed(vs))

    out = [f'<h2 style="{H2}">Trends</h2>', _panel_open(),
           f'<tr><th style="{th}text-align:left;">Stock</th><th style="{th}">1M</th><th style="{th}">1Y</th>'
           f'<th style="{th}">vs 200d</th><th style="{th}">From high</th></tr>']
    for h, t in rows:
        out.append('<tr>' + _name_cell(td, lab(h.code)) + chg_cell(t.chg_1m, t.bench_1m)
                   + chg_cell(t.chg_1y, t.bench_1y) + ma_cell(t.vs_200d)
                   + _stack(td, _high_text(t.from_high), "52 weeks") + '</tr>')
    out.append('</table></div>')

    notes = {item["code"]: item.get("trend_note") for item in brief.get("holdings", []) if item.get("trend_note")}
    bullets = []
    for h, t in rows:  # one bullet per stock: the unusual move (if any) and the brief's note together
        parts = []
        if t.unusual and t.move_1d is not None:
            parts.append(f'<span style="color:{WARN};">&#9889; Unusual move of {t.move_1d:+.1%} on '
                         f'{t.last_date:%d %b}</span>, much bigger than its normal daily swing.')
        if notes.get(h.code):
            parts.append(escape(notes[h.code]))
        if parts:
            bullets.append(f'<b style="color:{INK};">{escape(lab(h.code))}</b>: ' + " ".join(parts))
    if bullets:
        out.append(f'<ul style="margin:8px 0;padding-left:18px;">'
                   + "".join(f'<li style="{P}margin:6px 0;">{b}</li>' for b in bullets) + '</ul>')
    benches = sorted({t.bench for _, t in rows if t.bench})
    out.append(f'<p style="{SMALL}">1M / 1Y = change over 1 month / 1 year; mkt = the market over the same '
               f'period ({escape(", ".join(BENCH_NAMES.get(b, b) for b in benches))}). vs 200d = price vs its '
               f'200-day average; below it is the usual sign a long-term uptrend has weakened. From high = vs the '
               f'52-week high. These describe the past; they are not forecasts.</p>')
    return "".join(out)


_DOC_OPEN = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark">'
    '<style>:root{color-scheme:dark;supported-color-schemes:dark;}</style></head>'
    f'<body bgcolor="{PAGE}" style="margin:0;padding:0;{_bg(PAGE)}">'
    f'<div style="{_bg(PAGE)}width:100%;"><div style="max-width:640px;margin:0 auto;padding:20px 16px 28px;">')
_DOC_CLOSE = '</div></div></body></html>'


def _review_note(item: dict) -> str:
    """The reviewer's note on a card whose claims weren't fully supported by the research."""
    if not item.get("review_issue"):
        return ""
    return (f'<p style="{P}{_bg(_tint(WARN, 0.10))}border-radius:6px;padding:6px 10px;margin-top:8px;">'
            f'<span style="color:{WARN};font-weight:600;">&#9888; Needs your review:</span> '
            f'{escape(item["review_issue"])}</p>')


def _review_html(brief: dict, lab) -> str:
    """Escalations: claims the quality check couldn't confirm, and calls that are the reader's to make."""
    items = brief.get("escalations") or []
    if not items:
        return ""
    lis = "".join(f'<li style="{P}margin:6px 0;"><b style="color:{INK};">'
                  f'{escape(lab(e["code"]) if e.get("code") else e["label"])}</b>: {escape(e["reason"])}</li>'
                  for e in items)
    return (f'<h2 style="{H2}color:{WARN};">&#9888; Needs your review</h2>'
            f'<div style="{_bg(_tint(WARN, 0.06))}border:1px solid {_tint(WARN, 0.35)};border-radius:10px;'
            f'padding:6px 12px 6px 4px;"><ul style="margin:4px 0;padding-left:22px;">{lis}</ul>'
            f'<p style="{SMALL}margin:2px 0 4px 18px;">Checked against the research the brief was written from. '
            f'Verify these before relying on them.</p></div>')


def _glance_html(brief: dict, holdings: list, trends: dict, day_source: str) -> str:
    """Top strip: day change and overall P/L per currency, then a one-line count of what needs a look."""
    _, totals = positions_summary(holdings, trends, day_source)
    tiles = []
    for ccy, t in totals.items():
        day, day_pct = t.get("day"), t.get("day_pct")
        big = "n/a" if day is None else f"{day:+,.2f}"
        pct = "&nbsp;" if day_pct is None else f"{day_pct:+.1%}"
        when = f"since {t['day_since']:%d %b}" if t.get("day_since") else "today"
        pl = t.get("pl")
        overall = "n/a" if pl is None else _pl_text(pl, _total_pct(t))
        label = f"{FONT}font-size:10px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:{MUTED};"
        # Same five lines in every tile, so tiles line up whatever the numbers.
        tiles.append(
            f'<td style="padding:4px;vertical-align:top;width:{100 // max(len(totals), 1)}%;">'
            f'<div style="{_bg(CARD)}border:1px solid {EDGE};border-radius:10px;padding:10px 12px;">'
            f'<p style="{label}margin:0;">{escape(ccy)} &middot; {when}</p>'
            f'<p style="{FONT}{NUMS}font-size:22px;font-weight:700;line-height:1.2;color:{_signed(day)};'
            f'margin:4px 0 0;white-space:nowrap;">{big}</p>'
            f'<p style="{FONT}{NUMS}font-size:13px;font-weight:600;color:{_signed(day)};margin:0;">{pct}</p>'
            f'<p style="{label}margin:10px 0 0;">Overall P/L</p>'
            f'<p style="{FONT}{NUMS}font-size:13px;font-weight:600;color:{_signed(pl)};margin:2px 0 0;'
            f'white-space:nowrap;">{overall}</p></div></td>')
    out = []
    if tiles:
        out.append('<table role="presentation" cellpadding="0" cellspacing="0" '
                   'style="width:100%;border-collapse:separate;">'
                   f'<tr>{"".join(tiles)}</tr></table>')
    counts = {}
    for item in brief.get("holdings", []):
        counts[item.get("status")] = counts.get(item.get("status"), 0) + 1
    unusual = sum(1 for h in holdings if trends.get(h.code) and trends[h.code].unusual)
    chips = []
    for status, word in (("THESIS_BROKEN", "thesis broken"), ("THESIS_WEAKENED", "thesis weakened"),
                         ("THESIS_STRENGTHENED", "thesis strengthened")):
        if counts.get(status):
            _, icon, color = STATUS_STYLE[status]
            chips.append(f'<span style="color:{color};">{icon} {counts[status]} {word}</span>')
    if unusual:
        chips.append(f'<span style="color:{WARN};">&#9889; {unusual} unusual move{"s" if unusual > 1 else ""}</span>')
    if brief.get("escalations"):
        chips.append(f'<span style="color:{WARN};">&#9888; {len(brief["escalations"])} to review</span>')
    if not chips:
        chips.append(f'<span style="color:{INK_2};">&#9679; No thesis flags today</span>')
    out.append(f'<p style="{FONT}font-size:13px;font-weight:600;margin:10px 0 0;">'
               + f' <span style="color:{EDGE};">&middot;</span> '.join(chips) + '</p>')
    return "".join(out)


def render_html(brief: dict, sources: dict, holdings: list, meta: dict, names: dict | None = None) -> str:
    by_code = {h.code: h for h in holdings}
    lab = _namer(holdings, names)
    day_source = meta.get("day_source", "yahoo")
    out = [_DOC_OPEN,
           f'<p style="{FONT}font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase;'
           f'color:{MUTED};margin:0 0 6px;">{escape(meta["title"])}</p>',
           f'<p style="{FONT}font-size:21px;font-weight:650;line-height:1.35;color:{INK};margin:0 0 16px;">'
           f'{escape(brief.get("headline", ""))}</p>',
           _glance_html(brief, holdings, meta.get("trends") or {}, day_source)]

    for w in meta.get("warnings", []):
        out.append(f'<p style="{P}{_bg(_tint(WARN, 0.10))}border:1px solid {_tint(WARN, 0.35)};border-radius:8px;'
                   f'padding:8px 12px;"><span style="color:{WARN};">&#9888;</span> {escape(w)}</p>')

    out.append(_review_html(brief, lab))

    # Holdings
    out.append(f'<h2 style="{H2}">Your holdings</h2>')
    items = sorted(brief.get("holdings", []), key=lambda h: STATUS_ORDER.index(h.get("status", "NO_CHANGE")))
    quiet = []
    for h in items:
        if h.get("status") == "NO_CHANGE" and not h.get("why_it_matters"):
            quiet.append(h["code"])
            continue
        label, icon, color = STATUS_STYLE.get(h.get("status"), STATUS_STYLE["NO_CHANGE"])
        hold = by_code.get(h["code"])
        name = lab(h["code"])
        body = (f'<p style="{P}">{escape(h.get("what_happened", ""))}{_cites(h.get("source_ids"), sources)}</p>'
                + _field("Why it matters", h.get("why_it_matters"))
                + _field("What to check", h.get("what_to_check"))
                + _field("Priced in already", h.get("priced_in")) + _review_note(h))
        # Cards show only the day change; overall P/L lives in the positions table.
        dc = day_change(hold, (meta.get("trends") or {}).get(h["code"]), day_source) if hold else None
        if dc:
            amount, frac, since, _ = dc
            change = f"{amount:+,.2f} {hold.currency}" + (f" ({frac:+.1%})" if frac is not None else "")
            from_moomoo = day_source == "moomoo" and bool(hold.today_pl_val)
            line = (f"Day {change} today (moomoo)" if from_moomoo else
                    f"{change} since the {since:%d %b} close" if since else f"Day {change} vs the previous close")
            body += (f'<p style="{SMALL}{NUMS}margin-top:8px;padding-top:8px;border-top:1px solid {LINE};">'
                     f'<span style="color:{_signed(amount)};font-weight:600;">{escape(line)}</span></p>')
        out.append(_card(name, _pill(label, icon, color), body, color))
    if quiet:
        out.append(f'<p style="{P}"><span style="color:{MUTED};">No material news:</span> '
                   f'{escape(", ".join(lab(c) for c in quiet))}</p>')
    if not items:
        out.append(f'<p style="{P}">No holdings found.</p>')

    # Themes: several holdings riding on one trend
    if brief.get("themes"):
        out.append(f'<h2 style="{H2}">Themes</h2>')
        for t in brief["themes"]:
            label, icon, color = TREND_STYLE.get(t.get("trend"), TREND_STYLE["NO_CHANGE"])
            effects = "".join(f'<li style="{P}"><b style="color:{INK};">{escape(lab(e["code"]))}</b>: '
                              f'{escape(e.get("effect", ""))}</li>'
                              for e in t.get("effects") or [])
            body = (f'<p style="{P}">{escape(t.get("overall", ""))}{_cites(t.get("source_ids"), sources)}</p>'
                    + (f'<ul style="margin:4px 0;padding-left:18px;">{effects}</ul>' if effects else "")
                    + _review_note(t))
            out.append(_card(t.get("name", "Theme"), _pill(label, icon, color), body, color))

    out.append(_positions_html(holdings, lab, meta.get("trends"), day_source))
    out.append(_trends_html(holdings, meta.get("trends") or {}, brief, lab))

    # Watchlist
    if brief.get("watchlist"):
        out.append(f'<h2 style="{H2}">Watchlist</h2>')
        for w in brief["watchlist"]:
            label, icon, color = SIGNAL_STYLE.get(w.get("signal"), SIGNAL_STYLE["INFO"])
            body = (f'<p style="{P}">{escape(w.get("what_happened", ""))}{_cites(w.get("source_ids"), sources)}</p>'
                    + _field("What to check", w.get("what_to_check")) + _review_note(w))
            out.append(_card(lab(w["code"]), _pill(label, icon, color), body, color))

    # Macro
    if brief.get("macro"):
        out.append(f'<h2 style="{H2}">Global markets</h2><ul style="margin:0;padding-left:18px;">')
        for m in brief["macro"]:
            out.append(f'<li style="{P}">{escape(m.get("point", ""))}{_cites(m.get("source_ids"), sources)}'
                       f'{_review_note(m)}</li>')
        out.append("</ul>")

    # Week ahead
    if brief.get("week_ahead"):
        out.append(f'<h2 style="{H2}">Week ahead</h2><ul style="margin:0;padding-left:18px;">')
        for e in brief["week_ahead"]:
            rel = f' <span style="color:{MUTED};">({escape(e["relevance"])})</span>' if e.get("relevance") else ""
            out.append(f'<li style="{P}"><b style="color:{INK};">{escape(e.get("when", ""))}</b> '
                       f'{escape(e.get("event", ""))}{rel}'
                       f'{_cites(e.get("source_ids"), sources)}</li>')
        out.append("</ul>")

    # Radar
    if brief.get("radar"):
        out.append(f'<h2 style="{H2}">On the radar <span style="color:{WARN};font-weight:500;">'
                   f'(not checked, not a recommendation)</span></h2>')
        for r in brief["radar"]:
            money = {"YES": "Profitable", "NO": "Not profitable", "UNCLEAR": "Profitability unclear"}.get(
                r.get("makes_money"), "")
            title = f"{r['name']} ({display(r['code'])})" if r.get("name") else display(r["code"])
            body = (f'<p style="{P}">{escape(r.get("why_trending", ""))}{_cites(r.get("source_ids"), sources)}</p>'
                    + _field("Already moved", r.get("already_moved"))
                    + _field("Caution", r.get("caution")) + _review_note(r))
            out.append(_card(title, _pill(money, "&#9679;", INK_2), body, MUTED))

    # Scorecard
    if meta.get("scorecard"):
        out.append(f'<h2 style="{H2}">Scorecard: are the flags any good?</h2>')
        for line in meta["scorecard"]:
            out.append(f'<p style="{P}">{escape(line)}</p>')

    # Suggested theses
    if brief.get("suggested_theses"):
        out.append(f'<h2 style="{H2}">Write down why you own these</h2>'
                   f'<p style="{SMALL}">No thesis recorded in theses.yaml. Drafts to edit, not facts:</p>')
        for t in brief["suggested_theses"]:
            out.append(f'<p style="{P}"><b style="color:{INK};">{escape(lab(t["code"]))}</b>: '
                       f'{escape(t.get("thesis", ""))}</p>')

    # Footer
    if brief.get("data_gaps"):
        out.append(f'<p style="{SMALL}margin-top:24px;"><b>Gaps:</b> {escape(brief["data_gaps"])}</p>')
    if sources:
        out.append(f'<p style="{SMALL}margin-top:16px;"><b>Sources</b></p>')
        for sid, (url, title) in sources.items():
            domain = urlparse(url).netloc.replace("www.", "")
            out.append(f'<p style="{SMALL}margin:1px 0;">{sid[1:]}. <a href="{escape(url)}" '
                       f'style="color:{LINK};text-decoration:none;">{escape(title[:90])}</a> ({escape(domain)})</p>')
    out.append(f'<p style="{SMALL}margin-top:24px;border-top:1px solid {EDGE};padding-top:12px;">'
               f'{escape(meta.get("footer", ""))}</p>' + _DOC_CLOSE)
    return "".join(out)


def render_text(brief: dict, holdings: list | None = None, names: dict | None = None,
                trends: dict | None = None, day_source: str = "yahoo") -> str:
    lab = _namer(holdings, names)
    lines = [brief.get("headline", "")]
    if brief.get("escalations"):
        lines += ["", "NEEDS YOUR REVIEW"] + [
            f"- {lab(e['code']) if e.get('code') else e['label']}: {e['reason']}" for e in brief["escalations"]]
    lines += ["", "HOLDINGS"]
    for h in brief.get("holdings", []):
        lines.append(f"- {lab(h['code'])} [{h.get('status')}]: {h.get('what_happened', '')}")
        if h.get("what_to_check"):
            lines.append(f"  Check: {h['what_to_check']}")
    if brief.get("themes"):
        lines += ["", "THEMES"]
        for t in brief["themes"]:
            lines.append(f"- {t.get('name', 'Theme')} [{t.get('trend')}]: {t.get('overall', '')}")
            lines += [f"  {lab(e['code'])}: {e.get('effect', '')}" for e in t.get("effects") or []]
    rows, totals = positions_summary(holdings or [], trends, day_source)
    if rows:
        lines += ["", "YOUR POSITIONS (P/L since you bought; day = "
                  + ("today's P/L from moomoo)" if day_source == "moomoo" else "latest close vs the one before)")]
        for r in rows:
            bought = f" at {r['avg']:,.2f} {r['ccy']}" if r["avg"] is not None else ""
            cost = f", cost {r['cost']:,.2f}" if r["cost"] is not None else ""
            day = (f", day {_day_text(r['day'], r['day_pct'])}"
                   + (f" since {r['day_since']:%d %b}" if r["day_since"] else "")) if r["day"] is not None else ""
            lines.append(f"- {lab(r['code'])}: {_qty(r['qty'])} shares{bought}{cost}{day}, "
                         f"P/L {_pl_text(r['pl'], r['pl_pct'])}"
                         + (f", {_realized_text(r)}" if _realized_text(r) else "")
                         + (" (no cost basis; not in cost/P&L totals)" if r["excluded"] else ""))
        for ccy, t in totals.items():
            cost = f"cost {t['cost']:,.2f}" if "cost" in t else "cost n/a"
            day = (f", day {_day_text(t['day'], t.get('day_pct'))}"
                   + (f" since {t['day_since']:%d %b}" if t.get("day_since") else "")) if "day" in t else ""
            lines.append(f"- Total {ccy}: {cost}{day}, P/L {_pl_text(t.get('pl'), _total_pct(t))}")
    trend_rows = _trend_rows(holdings or [], trends or {})
    if trend_rows:
        notes = {i["code"]: i.get("trend_note") for i in brief.get("holdings", []) if i.get("trend_note")}
        lines += ["", "TRENDS (mkt = the market over the same period)"]
        for h, t in trend_rows:
            m1, mk1 = _chg_text(t.chg_1m, t.bench_1m)
            y1, mky = _chg_text(t.chg_1y, t.bench_1y)
            lines.append(f"- {lab(h.code)}: 1M {m1}" + (f" ({mk1})" if mk1 else "") + f", 1Y {y1}"
                         + (f" ({mky})" if mky else "") + f", {_ma_text(t.vs_200d)} 200-day avg, "
                         + f"from 52w high {_high_text(t.from_high)}")
            if t.unusual and t.move_1d is not None:
                lines.append(f"  Unusual move of {t.move_1d:+.1%} on {t.last_date:%d %b}")
            if notes.get(h.code):
                lines.append(f"  {notes[h.code]}")
    if brief.get("watchlist"):
        lines += ["", "WATCHLIST"] + [f"- {lab(w['code'])} [{w.get('signal')}]: {w.get('what_happened', '')}"
                                      for w in brief["watchlist"]]
    if brief.get("macro"):
        lines += ["", "GLOBAL MARKETS"] + [f"- {m.get('point', '')}" for m in brief["macro"]]
    if brief.get("radar"):
        lines += ["", "ON THE RADAR (not checked)"] + [
            f"- {r['name'] + ' (' + display(r['code']) + ')' if r.get('name') else display(r['code'])}: "
            f"{r.get('why_trending', '')}"
                                                       for r in brief["radar"]]
    return "\n".join(lines)


def send(sender: str, app_password: str, to: str, subject: str, html: str, text: str) -> None:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as s:
        s.login(sender, app_password.replace(" ", ""))
        s.send_message(msg)
