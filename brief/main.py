"""Command line entry point.

    python -m brief run [--mode auto|daily|weekly] [--dry-run] [--out brief.html]
    python -m brief doctor      # check moomoo, Claude API, Gmail and price data without sending anything
    python -m brief score       # update the scoring ledger and print the scorecard
    python -m brief keygen      # create an Ed25519 key pair for the moomoo AppKey
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ledger, research, review, trends
from .config import ROOT, load_config, load_theses, secret
from .emailer import day_change, render_html, render_text, send
from .moomoo_client import Holding, MoomooClient, generate_ed25519_keypair
from .prices import YahooPrices
from .tickers import is_option, normalize_code

log = logging.getLogger("brief")
DATA = ROOT / "data"


def _now(cfg: dict) -> datetime:
    return datetime.now(ZoneInfo(cfg.get("timezone", "Asia/Singapore")))


def _portfolio(cfg: dict, warnings: list[str]) -> tuple[list[Holding], list[dict], bool]:
    try:
        mm = MoomooClient(secret("MOOMOO_APP_KEY"), secret("MOOMOO_PRIVATE_KEY"), cfg["moomoo"]["base_url"])
        holdings, w1 = mm.holdings()
        watchlist, w2 = mm.watchlist_codes(cfg["moomoo"].get("watchlist_groups") or ["All"])
        warnings += w1 + w2
        ok = True
    except Exception as e:  # noqa: BLE001 - the email should still go out
        log.exception("moomoo failed")
        warnings.append(f"Couldn't read moomoo ({type(e).__name__}: {e}). Used fallback_tickers from config.yaml.")
        holdings = [Holding(normalize_code(c), "", 0, None, None, None, None, "", "")
                    for c in cfg.get("fallback_tickers", [])]
        watchlist, ok = [], False

    options = [h.code for h in holdings if is_option(h.code)]
    if options:
        warnings.append(f"Skipped {len(options)} option position(s); the brief covers stocks and ETFs only.")
    holdings = sorted((h for h in holdings if not is_option(h.code)),
                      key=lambda h: -(h.market_val or 0))
    held = {h.code for h in holdings}
    watchlist = [w for w in watchlist if w["code"] not in held and not is_option(w["code"])]

    cap = int(cfg["budget"].get("max_tickers", 25))
    if len(holdings) + len(watchlist) > cap:
        warnings.append(f"Only the first {cap} names (largest holdings first) were researched; "
                        f"raise budget.max_tickers in config.yaml to cover more.")
    holdings = holdings[:cap]
    watchlist = watchlist[: max(0, cap - len(holdings))]
    return holdings, watchlist, ok


def _append_run(record: dict) -> None:
    path = DATA / "runs.csv"
    new = not path.exists()
    DATA.mkdir(exist_ok=True)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(record))
        if new:
            w.writeheader()
        w.writerow(record)


def cmd_run(args, client=None, provider=None) -> int:
    cfg = load_config()
    now = _now(cfg)
    today = now.date()
    weekly = args.mode == "weekly" or (args.mode == "auto" and now.weekday() == 0)
    edition = "Weekly" if weekly else "Daily"
    warnings: list[str] = []

    # The schedule fires several times each morning because GitHub can delay or drop a scheduled run;
    # those runs pass --skip-if-sent, so whichever starts first sends and the rest stop here.
    if getattr(args, "skip_if_sent", False) and not args.dry_run and (DATA / "briefs" / f"{today}.json").exists():
        print(f"Today's brief ({today}) was already sent; skipping.")
        return 0

    holdings, watchlist, moomoo_ok = _portfolio(cfg, warnings)
    theses = load_theses()
    horizons = cfg["scoring"]["horizons_days"]
    provider = provider or YahooPrices()

    ledger_path = DATA / "ledger.csv"
    rows = ledger.load(ledger_path)
    try:
        ledger.update_scores(rows, provider, today, horizons)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"Scoring skipped today ({type(e).__name__}).")
    card = ledger.scorecard_lines(ledger.scorecard(rows, horizons))
    show_card = weekly and today.day <= 7  # first Monday of the month
    try:
        trend_data = trends.for_holdings(holdings, provider, today, cfg["scoring"])
    except Exception as e:  # noqa: BLE001 - the brief goes out without the trends table
        log.warning("Trends failed: %s", e)
        trend_data = {}
        warnings.append(f"Price trends unavailable today ({type(e).__name__}).")
    day_source = cfg.get("day_change_source", "yahoo")
    for h in holdings:  # side by side, to check moomoo's figure against the app before switching to it
        yahoo = day_change(h, trend_data.get(h.code), "yahoo")
        log.info("Day change check %s: moomoo today_pl_val=%s | yahoo=%s (email uses %s)", h.code,
                 "n/a" if h.today_pl_val is None else f"{h.today_pl_val:+.2f}",
                 "n/a" if yahoo is None else f"{yahoo[0]:+.2f}" + (f" since {yahoo[2]:%d %b}" if yahoo[2] else ""),
                 day_source)

    sender = to = password = None
    if not args.dry_run:
        sender, password = secret("GMAIL_ADDRESS"), secret("GMAIL_APP_PASSWORD")
        to = secret("EMAIL_TO", required=False) or sender

    try:
        if client is None:
            import anthropic
            client = anthropic.Anthropic(api_key=secret("ANTHROPIC_API_KEY"), max_retries=3)
        notes, sources, usage = research.gather(client, cfg, holdings, watchlist, theses, today, weekly)
        cut = [k for k, v in notes.items() if "research was cut off" in v]
        if cut:
            warnings.append(f"Some research was cut short today ({', '.join(cut)}), so news coverage may be "
                            f"incomplete. Raise models.research_max_tokens in config.yaml if this keeps happening.")
        brief = research.synthesize(client, cfg, holdings, watchlist, theses, notes, sources, usage, today, weekly,
                                    trends=trend_data)
        # Evaluation gate: check every claim against what the brief was written from; escalate the doubtful.
        corpus = research.synth_prompt(cfg, holdings, watchlist, theses, notes, sources, today, weekly, trend_data)
        review_warning = review.run(client, cfg, brief, corpus, usage)
        if review_warning:
            warnings.append(review_warning)
    except Exception as e:
        log.exception("Brief generation failed")
        if not args.dry_run:
            send(sender, password, to, f"{edition} brief FAILED · {today:%a %d %b}",
                 f"<p>Today's brief failed: {type(e).__name__}: {str(e)[:300]}</p>"
                 f"<p>Check the GitHub Actions log for details.</p>",
                 f"Today's brief failed: {type(e).__name__}: {str(e)[:300]}")
        raise

    cost = usage.cost(cfg["pricing"])
    title = f"{edition} brief · {today:%a %d %b %Y}"
    meta = {
        "title": title,
        "warnings": warnings,
        "scorecard": card if show_card else [],
        "footer": (f"Run cost about US${cost:.2f} · {usage.searches} web searches · "
                   f"{cfg['models']['research']} + {cfg['models']['synthesis']}"),
        "trends": trend_data,
        "day_source": day_source,
    }
    names = {w["code"]: w["name"] for w in watchlist if w.get("name")}  # holdings bring their own
    html = render_html(brief, sources.as_dict(), holdings, meta, names)
    text = render_text(brief, holdings, names, trend_data, day_source)
    subject = f"{title} · {brief.get('headline', '')}"[:150]

    new_rows = ledger.flags_from_brief(brief, today, cfg["scoring"])
    try:
        ledger.attach_prices(new_rows, provider, today)
    except Exception as e:  # noqa: BLE001
        log.warning("Could not record flag prices: %s", e)

    if args.dry_run:
        out = Path(args.out or (DATA / "preview.html"))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html, encoding="utf-8")
        (out.parent / "preview-notes.json").write_text(  # the research the brief was written from
            json.dumps({"notes": notes, "sources": sources.as_dict()}, indent=2), encoding="utf-8")
        print(f"Dry run: wrote {out} | cost ~US${cost:.2f} | {usage.searches} searches | "
              f"{len(new_rows)} flags (not logged)")
        return 0

    send(sender, password, to, subject, html, text)
    ledger.save(ledger_path, rows + new_rows, horizons)
    (DATA / "briefs").mkdir(parents=True, exist_ok=True)
    (DATA / "briefs" / f"{today.isoformat()}.json").write_text(
        json.dumps({"brief": brief, "sources": sources.as_dict(), "warnings": warnings, "notes": notes},
                   indent=2),
        encoding="utf-8")
    _append_run({"date": today.isoformat(), "edition": edition.lower(), "moomoo_ok": moomoo_ok,
                 "holdings": len(holdings), "watchlist": len(watchlist), "searches": usage.searches,
                 "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                 "cost_usd": f"{cost:.4f}", "flags": len(new_rows)})
    print(f"Sent to {to} | cost ~US${cost:.2f} | {usage.searches} searches | {len(new_rows)} flags logged")
    return 0


def cmd_doctor(_args) -> int:
    cfg = load_config()
    failures = 0

    def check(name, fn):
        nonlocal failures
        try:
            result = fn()
            print(f"[ OK ] {name}")
            for line in result or []:
                print(f"       {line}")
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")

    def moomoo():
        mm = MoomooClient(secret("MOOMOO_APP_KEY"), secret("MOOMOO_PRIVATE_KEY"), cfg["moomoo"]["base_url"])
        lines = mm.doctor()
        items, warns = mm.watchlist_codes(cfg["moomoo"].get("watchlist_groups") or ["All"])
        lines.append(f"watchlist names in {cfg['moomoo'].get('watchlist_groups')}: {len(items)}")
        return lines + [f"WARN {w}" for w in warns]

    def claude():
        import anthropic
        c = anthropic.Anthropic(api_key=secret("ANTHROPIC_API_KEY"))
        out = []
        for role in ("research", "synthesis"):
            model = cfg["models"][role]
            c.messages.create(model=model, max_tokens=5, messages=[{"role": "user", "content": "ping"}])
            out.append(f"{role} model {model} responds")
        return out

    def gmail():
        import smtplib
        import ssl
        address, password = secret("GMAIL_ADDRESS"), secret("GMAIL_APP_PASSWORD")
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as s:
            s.login(address, password.replace(" ", ""))
        return [f"login OK; briefs go to {secret('EMAIL_TO', required=False) or address}"]

    def prices():
        today = _now(cfg).date()
        from datetime import timedelta
        hist = YahooPrices().history(["VOO"], today - timedelta(days=10), today)
        if not hist.get("VOO"):
            raise RuntimeError("no VOO prices returned")
        d, p = hist["VOO"][-1]
        return [f"VOO last close {p:.2f} on {d}"]

    check("moomoo API (read-only key)", moomoo)
    check("Claude API", claude)
    check("Gmail sending", gmail)
    check("Price data (Yahoo Finance, used for scoring)", prices)
    print("\nAll checks passed." if not failures else f"\n{failures} check(s) failed. See SETUP.md troubleshooting.")
    return 1 if failures else 0


def cmd_score(_args) -> int:
    cfg = load_config()
    horizons = cfg["scoring"]["horizons_days"]
    path = DATA / "ledger.csv"
    rows = ledger.load(path)
    filled = ledger.update_scores(rows, YahooPrices(), _now(cfg).date(), horizons)
    ledger.save(path, rows, horizons)
    print(f"Updated {filled} score(s) across {len(rows)} flags.")
    for line in ledger.scorecard_lines(ledger.scorecard(rows, horizons)) or ["Nothing old enough to score yet."]:
        print(" ", line)
    return 0


def cmd_keygen(_args) -> int:
    keys = ROOT / "keys"
    keys.mkdir(exist_ok=True)
    private_pem, public_pem, public_raw = generate_ed25519_keypair()
    (keys / "moomoo_private_key.pem").write_text(private_pem)
    (keys / "moomoo_public_key.pem").write_text(public_pem)
    print("Created keys/moomoo_private_key.pem and keys/moomoo_public_key.pem (the keys/ folder is git-ignored).\n")
    print("Upload this PUBLIC key in the moomoo Console (try the PEM first; if it wants a raw key, use the second):\n")
    print(public_pem)
    print(f"Raw base64: {public_raw}\n")
    print("Paste the whole PRIVATE key file into the GitHub Secret MOOMOO_PRIVATE_KEY.")
    print("Then store it in a password manager and delete the local file. Never commit it.")
    return 0


def cli(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="brief", description="Daily investment brief")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="generate and email the brief")
    run.add_argument("--mode", choices=["auto", "daily", "weekly"], default="auto",
                     help="auto = weekly edition on Mondays (Singapore time), daily otherwise")
    run.add_argument("--dry-run", action="store_true", help="write HTML to a file instead of emailing")
    run.add_argument("--out", help="output path for --dry-run (default data/preview.html)")
    run.add_argument("--skip-if-sent", action="store_true",
                     help="do nothing if today's brief was already sent (used by the backup schedule times)")
    sub.add_parser("doctor", help="check every connection without sending anything")
    sub.add_parser("score", help="update scores and print the scorecard")
    sub.add_parser("keygen", help="create an Ed25519 key pair for moomoo")
    args = p.parse_args(argv)
    return {"run": cmd_run, "doctor": cmd_doctor, "score": cmd_score, "keygen": cmd_keygen}[args.command](args)


if __name__ == "__main__":
    sys.exit(cli())
