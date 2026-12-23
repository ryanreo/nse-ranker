"""Rank the watchlist from stored data, explain each score, and save every run."""
import json
from datetime import date, timedelta

from . import insights, opinion, results, scoring, store
from .watchlist import load_watchlist

HISTORY_DAYS = 420   # enough calendar days for 12-month volatility (252 sessions) plus margin
NEWS_PER_STOCK = 6   # news tags shown to Gemini Neon (High) per stock in the review


def build_inputs(db, today=None):
    """One input dict per "rank" stock, in the shape scoring.score_all() expects.

    Also returns the news tags for each stock and the opinion readings, for the review.
    """
    today = today or date.today()
    since = (today - timedelta(days=HISTORY_DAYS)).isoformat()
    watchlist = [s for s in load_watchlist() if s["status"] == "rank"]
    tags = insights.recent_tags(db, today)
    news = insights.news_scores(tags, watchlist, today)
    readings = opinion.latest(db, today)
    growth = results.latest_growth(db, today, include_metric=True)
    stocks, tags_by_ticker = [], {}
    for stock in watchlist:
        ticker = stock["ticker"]
        # Results in another currency (e.g. Rwandan francs) can't be compared with a KES price.
        # Same-currency YoY earnings growth (Quality) remains valid without FX conversion.
        foreign = stock.get("reports_in", "KES") != "KES"
        fund = {} if foreign else store.latest_fundamentals(db, ticker)
        eps, dps = fund.get("eps"), fund.get("dps")
        g_info = growth.get(ticker)
        stocks.append({
            "ticker": ticker, "name": stock["name"], "sector": stock["sector"],
            "rows": store.history(db, ticker, since=since),
            "eps": eps, "dps": dps, "eps_verified": bool(fund.get("verified")),
            "eps_changes": [],   # never infer growth from snapshot provider switches; use verified results only
            "eps_growth": g_info[0] if g_info else None,
            "eps_period": g_info[1] if g_info else None,
            "quality_metric": g_info[2] if g_info else None,
            "news": news.get(ticker),
            "opinion": opinion.opinion_score(readings[ticker]) if ticker in readings else None,
            "ziidi": stock.get("ziidi") or {},
        })
        direct = [t for t in tags if t["ticker"] == ticker]
        sector = [t for t in tags if t["ticker"] is None and t["sector"] == stock["sector"]]
        tags_by_ticker[ticker] = (direct + sector)[:NEWS_PER_STOCK]
    return [s for s in stocks if s["rows"]], tags_by_ticker, readings


def describe(name, raw, good, quality_metric="EPS"):
    """One factor in plain words. `good` says whether it's a strength or a weakness."""
    if name == "momentum":
        return f"price {raw:+.0%} over 6-to-1 months"
    if name == "value":
        if raw <= 0:
            return "loss-making"
        return f"P/E {1 / raw:.1f}, {'cheap' if good else 'expensive'} for its sector"
    if name == "dividend":
        if not raw:
            return "no sustainable dividend covered by earnings"
        return f"sustainable dividend yield {raw:.1%}" if good else f"sustainable dividend yield only {raw:.1%}"
    if name == "quality":
        return f"{quality_metric or 'EPS'} {raw:+.0%} at the latest results"
    if name == "risk":
        return f"{'calm' if good else 'jumpy'} price over 12 months (typical daily move {raw:.1%})"
    if name == "news":
        return f"recent news {'positive' if good else 'negative'}"
    if name == "opinion":
        return f"online opinion {'positive' if good else 'negative'} (lowest weight)"
    return f"{name} {'positive' if good else 'negative'}"


def reasons(result):
    """Up to three reasons: the two strongest factors (score 60+) and the weakest (40 or less)."""
    scored = sorted((s, name) for name, s in result["factors"].items() if s is not None)
    picks = [(name, True) for s, name in reversed(scored[-2:]) if s >= 60]
    if scored and scored[0][0] <= 40 and scored[0][1] not in [name for name, _ in picks]:
        picks.append((scored[0][1], False))
    metric = result.get("quality_metric") or "EPS"
    return [("+ " if good else "- ") + describe(name, result["raw"][name], good, quality_metric=metric)
            for name, good in picks]


# Each factor tends to pay off over a different time span (docs/RESEARCH.md, R1 & docs/BACKTEST.md):
# momentum, earnings growth and calm prices tend to play out over 6-12 months;
# cheapness and dividends work over 12+ months (covering at least one full dividend cycle).
HOLD_PERIODS = {
    "momentum": "6-12 months",
    "quality": "6-12 months",
    "risk": "6-12 months",
    "value": "12+ months",
    "dividend": "12+ months",
}


def hold_time(result):
    """Suggested holding period: the span of the factors that add the most to this stock's score."""
    shares = {}
    for name, score in result["factors"].items():
        if score is not None and name in HOLD_PERIODS:
            period = HOLD_PERIODS[name]
            shares[period] = shares.get(period, 0) + scoring.WEIGHTS[name] * score
    return max(shares, key=shares.get) if shares else None


def rank(db, today=None):
    """Score every "rank" stock. Returns (results best first, news tags by ticker, opinion readings)."""
    inputs, tags_by_ticker, readings = build_inputs(db, today)
    results_list = scoring.score_all(inputs)
    by_ticker = {s["ticker"]: s for s in inputs}
    for result in results_list:
        stock = by_ticker[result["ticker"]]
        result["name"] = stock["name"]
        result["sector"] = stock["sector"]
        result["price"] = stock["rows"][-1][1]
        result["price_date"] = stock["rows"][-1][0]
        result["eps_period"] = stock.get("eps_period")
        result["quality_metric"] = stock.get("quality_metric") or ("EPS" if result["raw"].get("quality") is not None else None)
        result["ziidi"] = stock.get("ziidi") or {}
        result["reasons"] = reasons(result) if result["score"] is not None else []
        result["hold"] = hold_time(result) if result["score"] is not None else None
    return results_list, tags_by_ticker, readings


def _runs_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS rank_runs (
        run_date TEXT NOT NULL, ticker TEXT NOT NULL, position INTEGER, score REAL,
        factors TEXT, excluded TEXT, PRIMARY KEY (run_date, ticker))""")


def save_run(db, results_list, run_date=None):
    """Keep every ranking so later runs can be compared and the score backtested."""
    run_date = run_date or date.today().isoformat()
    _runs_table(db)
    db.executemany(
        "INSERT OR REPLACE INTO rank_runs VALUES (?, ?, ?, ?, ?, ?)",
        [(run_date, r["ticker"], i if r["score"] is not None else None, r["score"],
          json.dumps(r["factors"]), r["excluded"]) for i, r in enumerate(results_list, 1)],
    )
    db.commit()


def previous_positions(db, before):
    """{ticker: position} from the most recent run before `before` (YYYY-MM-DD), or {}."""
    _runs_table(db)
    last = db.execute("SELECT MAX(run_date) FROM rank_runs WHERE run_date < ?", (before,)).fetchone()[0]
    if not last:
        return {}
    return dict(db.execute(
        "SELECT ticker, position FROM rank_runs WHERE run_date = ? AND position IS NOT NULL", (last,)
    ).fetchall())
