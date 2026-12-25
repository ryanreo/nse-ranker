# nse-ranker

Live: https://nse-watchlist.netlify.app (updated after each export and deploy)

A transparent, open-methodology research tool that ranks Nairobi Securities Exchange (NSE) stocks using public market data, Kenyan financial news, and Gemini AI verification.

> Research tool only. It ranks stocks using public data, formulas, and AI-verified summaries; it is not financial advice. Always check with a CMA-licensed investment adviser before investing.

## What it does
1. **Prices:** historical NSE daily prices (2007–2026 H1 from Mendeley Data CC BY 4.0, with non-exchange weekend sessions quarantined) plus 2026+ daily closes from EODHD and `afx.kwayisi.org`.
2. **News & Results:** reads Kenyan financial news (Kenyan Wall Street, Capital FM Business, The Standard, and Business Daily headlines) and uses **Gemini Hydrogen** to tag events and extract verified YoY EPS / Profit After Tax (PAT) results with verbatim quote checking.
3. **Online Opinion (lowest weight, 3%):** summarises anonymized Reddit (`r/nsekenya`, `r/Kenya`, `r/nairobi`) and X investment posts with small-sample shrinkage and a 50% hype discount.
4. **Scoring Model (v2):** 7 transparent factors with neutral-prior shrinkage (missing factors take 50 instead of inflating remaining weights), empirical-Bayes sector-relative Value, sustainability-adjusted Dividend yield, smoothed 6–1m Momentum, and 12-month calm Risk.
5. **AI Review & Guardrails:** **Gemini Neon (High)** explains every stock's score and may shift a rank by at most ±5 places (hard-capped in Python) only when verified news gives a concrete catalyst or risk the formula can't see.
6. **Interactive Web Dashboard & Ziidi Trader Tools:** includes a dedicated **How We Calculate** walkthrough (live per-stock arithmetic trace), **Backtest (2008–2026)** evidence, **Ziidi Trader** availability badges (`WSAB` Banking Index ETF + NSE shares), and an interactive **Ziidi Fee & CBK T-Bill Break-Even Calculator**.

Full plan: [docs/PLAN.md](docs/PLAN.md) · Backtest results: [docs/BACKTEST.md](docs/BACKTEST.md)

## Usage
```
python -m nse_ranker watchlist          # the 73 NSE instruments, Ziidi status & ranking eligibility
python -m nse_ranker prices history     # load 2007-2026 H1 daily prices from Mendeley (CC BY 4.0)
python -m nse_ranker prices eodhd       # fill recent 2026+ days from EODHD (needs EODHD_API_KEY in .env)
python -m nse_ranker prices recent      # last ~2 weeks + EPS/DPS from afx (1 stock a minute)
python -m nse_ranker prices update      # today's closes from afx, after 15:30 Nairobi time
python -m nse_ranker prices status      # what's stored
python -m nse_ranker fundamentals fetch # official FY EPS/DPS & YoY growth from AfricanFinancials (non-AI)
python -m nse_ranker news fetch         # read the news sources in news.toml (run daily)
python -m nse_ranker news fetch --backfill   # also older pages, last 30 days
python -m nse_ranker news show KCB      # one stock's news; without a ticker, mentions per stock
python -m nse_ranker news tag           # Gemini Hydrogen reads and tags new articles
python -m nse_ranker news results       # results stories (last 400 days) -> verified EPS / PAT growth
python -m nse_ranker opinion fetch      # Reddit and X posts per stock, summarised by Gemini Hydrogen
python -m nse_ranker rank               # ranked list with Gemini Neon (High) review (--top N, --no-save, --no-ai)
python -m nse_ranker export             # write ranking, calculations & backtest JSON for the dashboard (--push for Supabase)
python -m nse_ranker serve              # open the dashboard on http://localhost:8000
python -m nse_ranker site --deploy      # rebuild and publish https://nse-watchlist.netlify.app
python -m nse_ranker backtest           # leak-free 2008-2026 backtest + Ziidi hysteresis simulation
python -m unittest                      # unit & regression tests
```

Prices, articles, and caches are stored in `data/nse.sqlite` (gitignored).

### Gemini AI Routing (Zero Claude Dependency)
All AI calls run through [nse_ranker/llm.py](nse_ranker/llm.py) using the **`agy` CLI** (Antigravity account, no Claude subscription needed), with an optional direct **Gemini Developer API** fallback when `GEMINI_API_KEY` is set in `.env` or environment variables:

| Task | Default `agy` Model | API Fallback Model | Purpose |
|---|---|---|---|
| News tagging | `gemini-4-hydrogen-medium` | `gemini-4-hydrogen` | Tag stock/sector events with verbatim quote verification |
| Results extraction | `gemini-4-hydrogen-medium` | `gemini-4-hydrogen` | Extract EPS, PAT, ROE & BVPS with exact sign & precision checks |
| Online opinion | `gemini-4-hydrogen-low` | `gemini-4-hydrogen` | Summarise anonymized Reddit/X investment chatter & flag hype |
| Final stock review | `gemini-4-neon-high` | `gemini-4-neon` | Write plain-English thesis & check material catalysts (≤ ±5 rank cap) |

Environment overrides:
- `NSE_AI_BACKEND`: `auto` (default: `agy` CLI, then Gemini API if `GEMINI_API_KEY` is set), `agy`, or `api`.
- `NSE_GEMINI_MODEL`: override extraction model slug.
- `NSE_REVIEW_MODEL`: override review model slug.

### Supabase and the Dashboard
The static site deploys cleanly to Netlify (`python -m nse_ranker site --deploy`) using exported JSON files under `reports/dashboard/` (`ranking.json`, `calculations.json`, `backtest.json`, `prices.json`, `stats.json`, `news.json`, `articles.json`, `posts.json`, `not_ranked.json`, `method.json`, `stocks.json`).
Optional Supabase sync (`export --push`) needs `SUPABASE_URL` and `SUPABASE_SECRET_KEY` in `.env` (never committed); migrations live in `supabase/migrations/`.

## Data credits
- Historical prices 2007–2026 H1: Wanjawa, B., *Kenya Nairobi Securities Exchange (NSE) All Stocks Prices*, Mendeley Data (including 2026 H1 DOI `10.17632/hvmhnp7f9r.1`), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- Recent 2026+ prices: [EODHD](https://eodhd.com/) end-of-day API (`sources/eodhd.py` repairs 10×/100× cent slips) and [afx.kwayisi.org](https://afx.kwayisi.org/nse/) (60s crawl delay).
- Macro benchmark: Central Bank of Kenya (CBK) weekly Treasury Bill auction results.
- Ziidi Trader execution reference: Safaricom M-PESA Ziidi Trader / Kestrel Capital (EA) Limited.
