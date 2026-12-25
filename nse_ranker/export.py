"""Write the ranking, full calculation traces, backtest evidence, and supporting tables as JSON for the dashboard.

Each file goes to reports/dashboard/ (not committed) and is bundled into site/data/ by `site --deploy`.
"""
import hashlib
import html
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median, pstdev

from . import backtest, insights, llm, opinion, scoring, store
from .ranking import HOLD_PERIODS
from .watchlist import load_watchlist

OUT_DIR = Path(__file__).parent.parent / "reports" / "dashboard"
PRICE_DAYS = 365
TRADING_YEAR = 252
POST_CHARS = 600

# Dated Kenyan macro & retail execution reference constants (shown transparently on How We Calculate)
KENYA_BENCHMARKS = {
    "as_of": "2026-12-14",
    "source": "Central Bank of Kenya (CBK Treasury Bill Auction 14 Dec 2026)",
    "tbill_91d": 0.08749,
    "tbill_91d_effective": 0.0904,
    "tbill_182d": 0.088082,
    "tbill_364d": 0.089871,
    "ziidi": {
        "launch_date": "2026-02-10",
        "broker_partner": "Kestrel Capital (EA) Limited",
        "min_shares": 1,
        "tx_limit_kes": 250000,
        "daily_limit_kes": 500000,
        "central_rate_per_side": backtest.ZIIDI_RATE,             # 1.48%
        "conservative_rate_per_side": backtest.ZIIDI_CONSERVATIVE_RATE,  # 1.84%
        "standard_broker_rate_per_side": 0.021,                   # 2.10%
        "stamp_per_10k_kes": backtest.ZIIDI_STAMP_PER_10K,        # KES 2 per KES 10,000
        "fee_breakdown": [
            {"label": "Brokerage commission (reported Ziidi central)", "pct": 1.14},
            {"label": "CMA transaction levy", "pct": 0.12},
            {"label": "NSE transaction levy", "pct": 0.12},
            {"label": "CDSC transaction levy", "pct": 0.08},
            {"label": "CMA investor compensation fund", "pct": 0.01},
            {"label": "CDSC guarantee fund", "pct": 0.01},
        ],
    },
}

FACTOR_INFO = {
    "momentum": {
        "factor": "Momentum",
        "measures": "5-day smoothed price return from ~6 months ago to ~1 month ago",
        "formula": "G(t-21) / G(t-126) - 1, where G is a 5-session geometric mean close; ranked 0-100 across peers",
        "why_nse": "Skipping the last month avoids NSE short-term reversals; 5-day smoothing prevents one thin closing print from distorting a stock's rank (+97 bps/yr out-of-sample gain).",
        "edge_cases": "Requires > 126 trading sessions; newly listed counters (e.g. KPC, FMLY) stay neutral (50) until history builds.",
        "backtested": True,
    },
    "value": {
        "factor": "Value",
        "measures": "Earnings yield (EPS / Price) vs. an empirical-Bayes sector benchmark",
        "formula": "EY_i - m_s*, where m_s* = (n/(n+5))*median(sector peers excluding i) + (5/(n+5))*market_median",
        "why_nse": "Kenyan banks trade at very different P/Es than telcos or tea firms. Leave-one-out empirical-Bayes shrinkage compares peers fairly even in small sectors.",
        "edge_cases": "Loss-makers get negative earnings yield (never ignored). Foreign-currency reporters (BKG in RWF, UMME in UGX) and impossible yields (>50%) are marked missing -> neutral 50.",
        "backtested": False,
    },
    "dividend": {
        "factor": "Dividend",
        "measures": "Sustainability-adjusted dividend yield, penalising >80% and >100% payout ratios",
        "formula": "(DPS/Price) * min(1, EPS/(1.25*DPS)) / (1 + max(0, DPS/EPS - 1)); ranked 0-100",
        "why_nse": "Income matters deeply on the NSE (competing with ~9% Kenyan T-bills), but raw high yields are often traps right before a cut. Full credit requires <= 80% payout.",
        "edge_cases": "Loss-makers (EPS <= 0) score 0% sustainable yield. Stocks paying >100% of earnings are heavily discounted instead of rewarded.",
        "backtested": False,
    },
    "quality": {
        "factor": "Quality",
        "measures": "Year-on-year growth in EPS (or verified Net Profit / PAT fallback) from results news",
        "formula": "(Current - PriorYear) / |PriorYear| for matching periods (H1 vs H1, FY vs FY); ranked 0-100",
        "why_nse": "Profitability growth separates genuine bargains from value traps. Accepting verified PAT when articles omit per-share EPS raises NSE coverage substantially.",
        "edge_cases": "Gemini Hydrogen extracts numbers with verbatim quotes; Python verifies exact numeric values, signs (loss vs profit), and matching periods before storing.",
        "backtested": False,
    },
    "risk": {
        "factor": "Risk",
        "measures": "12-month daily price calmness (lower volatility scores higher)",
        "formula": "Inverse percentile of population std dev of daily returns over up to 252 trading sessions (min 60)",
        "why_nse": "The single most reliable backtested factor on the NSE (2008-2026): steady blue-chips beat jumpy counters after costs across both 2008-2016 and 2017-2026.",
        "edge_cases": "Newer listings use 60-251 available sessions. We also compute 12m downside volatility, max drawdown, and days-to-exit for extra visibility.",
        "backtested": True,
    },
    "news": {
        "factor": "News",
        "measures": "Event-deduplicated Kenyan business news rated by Gemini Hydrogen, halving every 14 days",
        "formula": "50 + 50 * tanh(sum(weight * confirm * direction * strength * 0.5^(age/14)) / 3)",
        "why_nse": "Captures results, dividends, CBK rates, and regulatory shocks quickly. Deduplicating repeated coverage within 5 days prevents syndicated copies from saturating the score.",
        "edge_cases": "Sector news counts 0.5x vs direct stock news (1.0x). Every tag requires a verbatim quote in the article. Business Daily text is never sent to AI (headlines only).",
        "backtested": False,
    },
    "opinion": {
        "factor": "Online opinion",
        "measures": "Reddit & X investment sentiment summarised by Gemini Hydrogen, shrunk for small samples",
        "formula": "50 + 50 * sentiment * (posts / (posts + 6)) * (0.5 if hype else 1.0)",
        "why_nse": "Lowest weight (3 of 100) by design: useful as a crowd/hype check, never strong enough to drive a buy case.",
        "edge_cases": "Requires >= 2 investment posts (service complaints ignored) with verbatim quotes. Usernames are never stored. Small samples shrink heavily toward 50.",
        "backtested": False,
    },
}


def _round(value, places=4):
    return None if value is None else round(value, places)


def _clean_text(text):
    """Strip stray markdown emphasis (e.g. **priced in US dollars**) from notes before UI display."""
    if not text:
        return text
    return text.replace("**", "").strip()


def ranking_rows(run):
    by_stock = {s["ticker"]: s for s in load_watchlist()}
    rows = []
    for position, r in enumerate(run["ranked"], 1):
        raw, f = r["raw"], r["factors"]
        verdict = run["verdicts"].get(r["ticker"], {})
        reading = run["readings"].get(r["ticker"])
        stock_cfg = by_stock.get(r["ticker"], {})
        ziidi = stock_cfg.get("ziidi") or {}
        fpos = run["formula_position"][r["ticker"]]
        actual_move = fpos - position
        rows.append({
            "position": position,
            "formula_position": fpos,
            "move": verdict.get("move", 0),
            "requested_move": verdict.get("requested_move", verdict.get("move", 0)),
            "actual_move": actual_move,
            "ticker": r["ticker"],
            "name": r["name"],
            "sector": stock_cfg.get("sector", r.get("sector", "")),
            "score": round(r["score"], 1),
            "raw_available_score": round(r["raw_available_score"], 1) if r.get("raw_available_score") is not None else None,
            "coverage": round(r.get("coverage", 1.0) * 100),
            "case": verdict.get("case"),
            "explanation": verdict.get("explanation"),
            "evidence": ", ".join(verdict.get("evidence", [])),
            "review_model": verdict.get("model"),
            "reasons": " · ".join(r["reasons"]),
            "hold": r["hold"],
            "price": r["price"],
            "price_date": r["price_date"],
            "ret_6m": _round(raw["momentum"]),
            "pe": round(1 / raw["value"], 1) if raw["value"] and raw["value"] > 0 else None,
            "div_yield": _round(raw["dividend"]),
            "daily_move": _round(raw["risk"]),
            "eps_growth": _round(raw["quality"]),
            "eps_period": r.get("eps_period"),
            "quality_metric": r.get("quality_metric"),
            "ziidi_status": ziidi.get("availability", "unknown"),
            "ziidi_note": ziidi.get("note"),
            **{f"f_{name}": None if f[name] is None else round(f[name]) for name in scoring.WEIGHTS},
            "opinion_summary": reading["summary"] if reading else None,
            "opinion_posts": reading["posts"] if reading else None,
        })
    return rows


def calculation_rows(run):
    """Full-precision per-stock calculation trace for the interactive 'How We Calculate' page."""
    by_stock = {s["ticker"]: s for s in load_watchlist()}
    ranked_pos = {r["ticker"]: i for i, r in enumerate(run["ranked"], 1)}
    rows = []
    for r in run["results"]:
        ticker = r["ticker"]
        stock_cfg = by_stock.get(ticker, {})
        verdict = run["verdicts"].get(ticker, {})
        fpos = run["formula_position"].get(ticker)
        pos = ranked_pos.get(ticker)
        rows.append({
            "ticker": ticker,
            "name": r.get("name") or stock_cfg.get("name", ticker),
            "sector": r.get("sector") or stock_cfg.get("sector", ""),
            "status": stock_cfg.get("status", "rank"),
            "currency": stock_cfg.get("currency", "KES"),
            "reports_in": stock_cfg.get("reports_in", "KES"),
            "ziidi": stock_cfg.get("ziidi") or {"availability": "unknown"},
            "model_version": scoring.MODEL_VERSION,
            "price": r.get("price"),
            "price_date": r.get("price_date"),
            "ranked": r["score"] is not None,
            "excluded": r.get("excluded"),
            "position": pos,
            "formula_position": fpos,
            "score": round(r["score"], 4) if r["score"] is not None else None,
            "raw_available_score": round(r["raw_available_score"], 4) if r.get("raw_available_score") is not None else None,
            "weight_used": r.get("weight_used", 0),
            "total_weight": scoring.TOTAL_WEIGHT,
            "coverage_pct": round(r.get("coverage", 0.0) * 100, 1),
            "neutral_prior": scoring.NEUTRAL_PRIOR,
            "liquidity": r.get("liquidity", {}),
            "factors": r.get("trace", {}),
            "hold": r.get("hold"),
            "ai_review": {
                "model": verdict.get("model") or llm.resolve_route("stock_review")["label"],
                "extraction_model": llm.resolve_route("news_tagging")["label"],
                "case": verdict.get("case"),
                "requested_move": verdict.get("requested_move", verdict.get("move", 0)),
                "permitted_move": verdict.get("move", 0),
                "actual_move": (fpos - pos) if (fpos and pos) else 0,
                "evidence": verdict.get("evidence", []),
                "explanation": verdict.get("explanation"),
            },
        })
    return rows


def backtest_payload(db):
    """Build compact empirical backtest + benchmark metadata JSON for the Backtest & Methodology views."""
    data = backtest.load_all(db)
    payload = {
        "model_version": scoring.MODEL_VERSION,
        "benchmarks": KENYA_BENCHMARKS,
        "models": llm.model_summary(),
        "price_factors_tested_weight": sum(backtest.WEIGHTS.values()),
        "total_weight": scoring.TOTAL_WEIGHT,
        "summary": {},
        "splits": {},
        "hysteresis": {},
        "history_range": None,
    }
    if not data:
        return payload
    all_dates = [d for s in data.values() for d in s[0]]
    if len(all_dates) > 5000:
        res = backtest.run(db, first=date(2008, 1, 1), data=data)
        payload["history_range"] = {"first": min(all_dates).isoformat(), "last": max(all_dates).isoformat(),
                                    "tickers": len(data), "months_tested": len(res["periods"])}
        payload["summary"] = {str(k): v for k, v in res["summary"].items()}
        payload["splits"] = {
            name: {str(k): v for k, v in split.items()} for name, split in res["splits"].items()
        }
        payload["hysteresis"] = res["hysteresis"]
    return payload


def price_rows(db, tickers, today):
    since = (today - timedelta(days=PRICE_DAYS)).isoformat()
    return [{"ticker": t, "day": d, "close": c} for t in tickers for d, c, _ in store.history(db, t, since=since)]


def news_rows(db, today):
    return [{"id": f"N{t['id']}", "day": t["published"][:10], "ticker": t["ticker"], "sector": t["sector"],
             "about": t["ticker"] or t["sector"], "event": t["event"], "direction": t["direction"],
             "strength": t["strength"], "quote": t["quote"], "title": t["title"], "url": t["url"]}
            for t in insights.recent_tags(db, today)]


def article_rows(db, today):
    """Every article from the last 30 days that names a stock, one row per (stock, article)."""
    since = (today - timedelta(days=insights.WINDOW_DAYS)).isoformat()
    until = today.isoformat()
    rows = []
    for published, source, title, url, tickers in db.execute(
            "SELECT published, source, title, url, tickers FROM articles "
            "WHERE tickers != '' AND substr(published, 1, 10) >= ? AND substr(published, 1, 10) <= ? "
            "ORDER BY published DESC", (since, until)):
        for ticker in filter(None, tickers.split(",")):
            rows.append({"key": f"{ticker}|{url}", "ticker": ticker, "day": published[:10], "title": title,
                         "source": source, "url": url})
    return rows


def not_ranked_rows(run):
    names = {s["ticker"]: s for s in load_watchlist()}
    rows = [{"ticker": r["ticker"], "name": r["name"], "status": "Thin trading",
             "reason": _clean_text(r["excluded"]),
             "ziidi_status": (names.get(r["ticker"], {}).get("ziidi") or {}).get("availability", "unknown")}
            for r in run["results"] if r["score"] is None]
    for stock in names.values():
        z_status = (stock.get("ziidi") or {}).get("availability", "unknown")
        if stock["status"] == "watch":
            rows.append({"ticker": stock["ticker"], "name": stock["name"], "status": "Watch list",
                         "reason": _clean_text(stock.get("notes")) or "Not ranked: new listing, penny stock, ETF/REIT or few trades",
                         "ziidi_status": z_status})
        elif stock["status"] == "out":
            rows.append({"ticker": stock["ticker"], "name": stock["name"], "status": "Left out",
                         "reason": _clean_text(stock.get("notes")) or "Not an ordinary share",
                         "ziidi_status": z_status})
    return rows


def method_rows():
    return [{
        "factor": FACTOR_INFO[name]["factor"],
        "key": name,
        "weight": weight,
        "measures": FACTOR_INFO[name]["measures"],
        "formula": FACTOR_INFO[name]["formula"],
        "why_nse": FACTOR_INFO[name]["why_nse"],
        "edge_cases": FACTOR_INFO[name]["edge_cases"],
        "backtested": FACTOR_INFO[name]["backtested"],
        "hold": HOLD_PERIODS.get(name),
    } for name, weight in scoring.WEIGHTS.items()]


def stock_rows():
    return [{"ticker": s["ticker"], "name": s["name"], "sector": s["sector"], "type": s["type"],
             "currency": s["currency"], "status": s["status"], "notes": _clean_text(s.get("notes")),
             "ziidi_status": (s.get("ziidi") or {}).get("availability", "unknown")}
            for s in load_watchlist()]


def _truncate_clean(text, limit=POST_CHARS):
    text = html.unescape(text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]).rstrip(" ,.;:-") + "…"


def post_rows(db, today):
    """Posts actually posted in the last opinion.DAYS days: platform, date and text only (no usernames/links)."""
    since = (today - timedelta(days=opinion.DAYS)).isoformat()
    until = today.isoformat()
    rows = []
    for ticker, platform, posted, text in db.execute(
            "SELECT ticker, platform, posted, text FROM opinion_posts "
            "WHERE posted IS NOT NULL AND substr(posted, 1, 10) >= ? AND substr(posted, 1, 10) <= ? "
            "ORDER BY ticker, posted DESC", (since, until)):
        key = hashlib.sha1(f"{ticker}|{platform}|{text}".encode()).hexdigest()[:16]
        rows.append({"id": key, "ticker": ticker, "platform": platform, "posted": posted,
                     "text": _truncate_clean(text, POST_CHARS)})
    return rows


def _return(closes, days):
    return closes[-1] / closes[-1 - days] - 1 if len(closes) > days and closes[-1 - days] else None


def _max_drawdown(closes):
    peak, worst = closes[0], 0.0
    for close in closes:
        peak = max(peak, close)
        worst = min(worst, close / peak - 1)
    return worst


def stats_rows(db, ranking, news, articles, posts, today):
    """Per-stock analysis worked out from stored prices, the ranking, news and posts. No AI, no fetching."""
    since = (today - timedelta(days=420)).isoformat()
    by_sector = {}
    for r in ranking:
        by_sector.setdefault(r["sector"], []).append(r)
    rows = []
    for r in ranking:
        history = store.history(db, r["ticker"], since=since)
        closes = [c for _, c, _ in history]
        year = closes[-TRADING_YEAR:]
        returns = [b / a - 1 for a, b in zip(year, year[1:]) if a]
        downside_yr = (math.sqrt(mean(min(0.0, x) ** 2 for x in returns)) * TRADING_YEAR ** 0.5) if len(returns) > 20 else None
        traded_value, traded_share = scoring.liquidity(history)
        dte = scoring.days_to_exit(traded_value)
        peers = sorted(by_sector[r["sector"]], key=lambda p: -p["score"])
        pes = [p["pe"] for p in peers if p["pe"] is not None]
        yields = [p["div_yield"] for p in peers if p["div_yield"] is not None]
        own_news = [n for n in news if n["ticker"] == r["ticker"]]
        own_posts = [p for p in posts if p["ticker"] == r["ticker"]]
        rows.append({
            "ticker": r["ticker"],
            **{f"ret_{m}m": _round(_return(closes, days)) for m, days in ((1, 21), (3, 63), (6, 126), (12, 252))},
            "high_52w": max(year) if year else None, "low_52w": min(year) if year else None,
            "from_high": _round(closes[-1] / max(year) - 1) if year else None,
            "ma50": _round(mean(closes[-50:]), 2) if len(closes) >= 50 else None,
            "ma200": _round(mean(closes[-200:]), 2) if len(closes) >= 200 else None,
            "volatility_yr": _round(pstdev(returns) * TRADING_YEAR ** 0.5) if len(returns) > 20 else None,
            "downside_vol_yr": _round(downside_yr),
            "max_drawdown_12m": _round(_max_drawdown(year)) if year else None,
            "traded_value_60d": round(traded_value), "traded_days_share": _round(traded_share, 3),
            "days_to_exit_50k": _round(dte, 1) if dte is not None else None,
            "sector_rank": [p["ticker"] for p in peers].index(r["ticker"]) + 1, "sector_size": len(peers),
            "sector_median_pe": _round(median(pes), 1) if pes else None,
            "sector_median_yield": _round(median(yields)) if yields else None,
            "news_good": sum(1 for n in own_news if n["direction"] > 0),
            "news_bad": sum(1 for n in own_news if n["direction"] < 0),
            "news_neutral": sum(1 for n in own_news if n["direction"] == 0),
            "articles_30d": sum(1 for a in articles if a["ticker"] == r["ticker"]),
            "posts_reddit": sum(1 for p in own_posts if p["platform"] == "Reddit"),
            "posts_x": sum(1 for p in own_posts if p["platform"] == "X"),
        })
    return rows


def build_all(db, run, today=None, include_backtest=True):
    """Every table and metadata payload the dashboard uses, as {name: rows_or_dict}."""
    today = today or date.today()
    ranking = ranking_rows(run)
    news, articles, posts = news_rows(db, today), article_rows(db, today), post_rows(db, today)
    out = {
        "ranking": ranking,
        "calculations": calculation_rows(run),
        "prices": price_rows(db, [r["ticker"] for r in run["ranked"]], today),
        "news": news,
        "articles": articles,
        "posts": posts,
        "stats": stats_rows(db, ranking, news, articles, posts, today),
        "not_ranked": not_ranked_rows(run),
        "method": method_rows(),
        "stocks": stock_rows(),
    }
    if include_backtest:
        out["backtest"] = backtest_payload(db)
    return out


def write_all(db, run, today=None, out_dir=OUT_DIR, include_backtest=True):
    """Write every dataset as a JSON file. Returns {name: (path, row count)}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    files = build_all(db, run, today, include_backtest=include_backtest)
    written = {}
    for name, rows in files.items():
        path = out_dir / f"{name}.json"
        path.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        written[name] = (path, len(rows) if isinstance(rows, list) else 1)
    stamp = {
        "exported": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model_version": scoring.MODEL_VERSION,
        "ai_models": llm.model_summary(),
        "files": {name: count for name, (_, count) in written.items()},
    }
    (out_dir / "export.json").write_text(json.dumps(stamp, indent=1), encoding="utf-8")
    return written
