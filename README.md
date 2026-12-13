# Market Brief

A daily investment research agent. Each weekday morning it reads my brokerage holdings, researches
overnight news, checks it against the reason I own each stock, and emails a short brief at 08:30
Singapore time. Every directional call it makes is logged and later scored against the market, so I
can tell whether its judgement is worth anything.

**Stack:** Python · Claude API (Haiku 5.5 for research with web search, Sonnet 5.5 for analysis) ·
moomoo OpenAPI (Ed25519-signed, read-only) · Yahoo Finance · GitHub Actions · Gmail SMTP · pytest (74 tests)

## What the email contains

- **At a glance:** today's change and overall P/L per currency, plus a count of thesis flags and unusual moves.
- **Your holdings:** each stock's news, judged against its written **thesis** as *broken / weakened /
  no change / strengthened*, with what to check and whether the move is already in the price.
- **Themes:** holdings that ride the same trend (e.g. AI spending) assessed together, then per stock.
- **Positions and trends:** shares, average price paid, day change and P/L; 1-month and 1-year change
  against the market, distance from the 200-day average and 52-week high, and unusual moves.
- **Watchlist, global markets, trending stocks**, all with numbered source links.
- **Needs your review:** any claim a second model couldn't match to the research, listed at the top and marked on its card.

## Design decisions

| Decision | Why |
|---|---|
| **Thesis monitor, not a stock picker** | Public news is priced in within minutes; a morning email can't beat that. What it *can* do is flag when the reason for owning something has changed. The default output is "no action." |
| **Graded against the market** | LLM analysis sounds equally confident whether it's right or wrong. A ledger measures each signal type's hit rate and excess return against VOO (or local index ETFs for HK/SG) at 30 and 90 days. |
| **Two-model pipeline** | Haiku runs the web searches and takes notes; Sonnet writes the analysis from those notes only. |
| **Structured output** | Sonnet submits the brief through a `submit_brief` tool with a strict JSON schema, so required sections can't be skipped. The email and the ledger are both built from that data. |
| **Evaluation gate before sending** | A free check first looks for every figure in the brief inside the research it was written from. Then a second Sonnet call checks each item's claims against that same research and returns a verdict per item through a strict tool schema. Anything unsupported is marked on its card and listed under "Needs your review", and a "thesis broken" call is always escalated to me rather than stated as fact. If the review itself fails, the email still goes out, with a warning that it is unverified. In its first live test it caught a view attributed to a named economist that the research notes didn't support. |
| **Grounding and citations** | The analysis may only use the research notes; every point carries source IDs, invalid ones are dropped, and holdings it skips are added back. |
| **Read-only by construction** | The moomoo client has no order methods and the key has no trading permission. |
| **Fails loudly** | If moomoo or price data is down, the brief still goes out with a warning; if research is cut short, the email says so; if generation fails, a failure email is sent instead of silence. |

## Problems found in production, and the fixes

Running it daily surfaced issues that offline tests didn't:

| Symptom | Root cause (from run logs) | Fix |
|---|---|---|
| Every holding reported "no company news" | Research calls hit `max_tokens` while thinking and returned **empty notes**; the code only checked for `pause_turn` | Larger token budget, low effort for research, and cut-offs now flagged in the email instead of passing silently |
| Brief skipped required sections | With `tool_choice: auto` (forced tool use isn't supported on the newer models), the model returned only some fields | Strict tool schema (`additionalProperties: false`), so the API enforces every required section |
| Email arrived hours late or twice | GitHub's cron ran 8–16 hours late daily, and a run after midnight sent the next day's brief early | Triggered by an external scheduler through `workflow_dispatch`; GitHub schedule removed |
| Wrong "day change" for Singapore stocks | Yahoo dropped a trading day for the whole exchange | The email says "since <date>" when the previous close isn't the previous weekday |
| Cost per run higher than expected | Haiku bills a request's whole input at 5× once it passes 100k tokens, and search results pile up inside one request | Logged input tokens per request, split research by market and watchlist: **US$0.47 → US$0.34 per run (−28%)** with the same coverage |

## Architecture

```mermaid
flowchart LR
    A[cron-job.org timer<br/>08:30 SGT Mon-Sat] --> W[GitHub Actions<br/>workflow_dispatch]
    W --> B[moomoo OpenAPI<br/>holdings + watchlist<br/>signed, read-only]
    B --> C[Research: Haiku + web search<br/>holdings per market · watchlist · macro · trending]
    G[Yahoo Finance prices] --> T[Trends<br/>vs market · 200-day avg · 52w high]
    C --> D[Synthesis: Sonnet<br/>strict tool schema → JSON brief]
    T --> D
    D --> R[Review: number check + Sonnet<br/>unsupported claims escalated]
    C -.research notes.-> R
    R --> E[HTML email<br/>Gmail SMTP]
    D --> F[Ledger CSV<br/>flags + prices]
    G --> H[Scoring<br/>30/90-day excess return]
    F --> H --> E
```

## Evaluation

Each flag is logged with the closing price when it was raised. After 30 and 90 days:

- **Risk flags** (thesis weakened/broken, watchlist risk): correct if the stock **lagged** its benchmark.
- **Positive flags**: correct if it **beat** its benchmark.
- **Radar names** (trending stocks): average excess return, to show whether hype names paid off.

| Signal | Horizon | Flags scored | Hit rate | Avg. excess return |
|---|---|---|---|---|
| Risk | 30d | *pending* | | |
| Positive | 30d | *pending* | | |
| Radar | 30d | *pending* | | |

*Results to be filled in once enough flags have aged. A hit rate near 50% means the leanings are noise
and the brief is best read as a news digest. That's a valid finding too.*

## Cost

About **US$0.35–0.40 per run**, including the review: roughly US$0.21 for ~21 web searches, the rest in tokens. Each run
logs its tokens, searches and cost. GitHub Actions use is about 3 minutes a run, inside the free allowance.

## Limitations

- News reaches prices faster than any daily email; this tool is for deliberate decisions, not speed.
- Model summaries can be wrong; every point links to its source so it can be checked.
- Yahoo Finance data (via `yfinance`) is unofficial: used for trends and scoring, and can miss days.
- Small samples: fewer than ~20 scored flags per signal type says little.
- One benchmark per market is a simplification (a semiconductor stock vs. the S&P 500, for example).

## Running it

See [SETUP.md](SETUP.md). Locally:

```bash
pip install -r requirements.txt
python -m pytest              # offline tests: signing, scoring, trends, full pipeline with fakes
python -m brief doctor        # check connections (needs the environment variables in SETUP.md)
python -m brief run --dry-run # build the email to data/preview.html without sending
```

## Layout

```
brief/
  moomoo_client.py   signed read-only API client (Ed25519 / RSA)
  research.py        prompts, web-search research calls, structured synthesis, cost tracking
  review.py          evaluation gate: number check, claim-by-claim review, escalation
  trends.py          price-trend measures (vs market, 200-day average, 52-week high, unusual moves)
  emailer.py         HTML/text rendering (dark theme, phone-width tables) and Gmail sending
  ledger.py          flag logging and benchmark scoring
  prices.py          price history from Yahoo Finance
  main.py            CLI: run · doctor · score · keygen
config.yaml          models, budgets, pricing, benchmarks, themes
theses.yaml          one line per holding: why I own it (examples only in this public copy)
.github/workflows/   daily brief (started externally) + manual connection check
tests/               offline tests
```

*This public copy contains no portfolio data: `data/` and `theses.yaml` are empty templates.
Personal research tool; not financial advice.*
