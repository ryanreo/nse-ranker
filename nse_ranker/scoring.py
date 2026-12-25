"""Turn prices, fundamentals, news and opinion into transparent factor scores and one composite score.

Joint Neon + Astra v2 model (backtested leak-free on 2008-2026 H1 NSE history):
  - Liquidity gate: requires at least 30 sessions (last 60 window), >= KES 100,000 avg daily traded
    value, and trades on >= 50% of sessions (fixes single-observation pass bug).
  - Momentum (15): 5-day geometric-mean smoothed 6-to-1-month return (cuts thin-market print noise;
    +97 bps/yr out-of-sample 2017-2026 edge over raw endpoints).
  - Value (20): earnings yield (EPS/price) minus an empirical-Bayes leave-one-out sector benchmark
    m_s* = (n/(n+5))*m_sector + (5/(n+5))*m_market (smooth transition for small sectors).
  - Dividend (20): sustainability-adjusted yield (full credit <= 80% payout; smoothly discounted
    above 80%; penalized above 100% payout to filter NSE yield traps).
  - Quality (15): YoY EPS growth (or verified PAT growth fallback) from Kenyan results news.
  - Risk (20): 12-month calm daily volatility (fallback to 60-251 days for newer listings; +113 bps/yr
    out-of-sample edge combined with smoothed momentum).
  - News (7): event-deduplicated Kenyan news rated by Gemini Hydrogen, halving every 14 days.
  - Online opinion (3): Reddit & X investment sentiment with sample-size shrinkage & hype discount.
  - Missing-factor neutrality: unobserved factors shrink to neutral (50) instead of rescaling remaining
    weights to 100%, so sparse-data stocks can't artificially jump ahead of well-covered stocks. Both the
    neutral-shrunk score (primary) and available-only average + exact data coverage % are exported.
"""
import math
from statistics import mean, median, pstdev

MODEL_VERSION = "nse-v2-2026.12"

WEIGHTS = {
    "momentum": 15,
    "value": 20,
    "dividend": 20,
    "quality": 15,
    "risk": 20,
    "news": 7,
    "opinion": 3,   # online chatter: lowest weight, never decides a ranking
}
TOTAL_WEIGHT = sum(WEIGHTS.values())
NEUTRAL_PRIOR = 50.0

# Liquidity gate: only rank stocks you could actually buy and sell.
LIQUIDITY_DAYS = 60
MIN_LIQUIDITY_SESSIONS = 30   # prevents 1-observation new entries from bypassing the gate
MIN_TRADED_VALUE = 100_000    # KES a day, on average
MIN_TRADED_SHARE = 0.5        # traded on at least half of those sessions

MOMENTUM_LOOKBACK = 126       # ~6 months of trading sessions
MOMENTUM_SKIP = 21            # skip most recent ~1 month (short-term reversal noise)
MOMENTUM_SMOOTH = 5           # 5-session geometric-mean anchor to damp thin closing prints
RISK_DAYS = 252               # ~12 months of daily volatility (empirically strongest on NSE)
MIN_RISK_DAYS = 60            # newer listings still score once they have ~3 months of history
SECTOR_SHRINK_K = 5.0         # empirical-Bayes shrinkage prior strength for sector medians
MIN_SECTOR_PEERS = 3          # legacy constant kept for compatibility/reference

# Sanity ceilings: above these, unverified figures are almost certainly a currency/unit error.
# Officially corroborated filings (verified=True, e.g. KPLC FY2026 KES 12.81 / 20.50 = 62.5%)
# are allowed up to MAX_VERIFIED_EARNINGS_YIELD and flagged in the value trace.
MAX_EARNINGS_YIELD = 0.50     # P/E under 2 (unverified feeds)
MAX_VERIFIED_EARNINGS_YIELD = 1.00
MAX_DIVIDEND_YIELD = 0.25


# ---- Raw measures. `rows` is [(date, close, volume), ...], oldest first. ----

def _geo_mean(prices):
    if not prices or any(p is None or p <= 0 for p in prices):
        return None
    return math.exp(sum(math.log(p) for p in prices) / len(prices))


def liquidity(rows):
    """(average KES traded a day, share of days with any trades) over the last 60 sessions."""
    recent = rows[-LIQUIDITY_DAYS:]
    if not recent:
        return 0.0, 0.0
    traded_value = sum(close * volume for _, close, volume in recent) / len(recent)
    traded_share = sum(1 for _, _, volume in recent if volume > 0) / len(recent)
    return traded_value, traded_share


def days_to_exit(traded_value, position_kes=50_000, participation=0.05):
    """Estimated trading days to exit `position_kes` at `participation` of average daily volume."""
    if not traded_value or traded_value <= 0:
        return None
    return position_kes / (participation * traded_value)


def liquidity_problem(rows):
    """None if the stock trades enough to rank, otherwise a short plain-English reason why not."""
    recent = rows[-LIQUIDITY_DAYS:]
    if len(recent) < MIN_LIQUIDITY_SESSIONS:
        return f"short history: only {len(recent)} trading sessions (need {MIN_LIQUIDITY_SESSIONS})"
    value, share = liquidity(rows)
    if value < MIN_TRADED_VALUE:
        return f"thin trading: KES {value:,.0f} a day (need {MIN_TRADED_VALUE:,})"
    if share < MIN_TRADED_SHARE:
        return f"trades on only {share:.0%} of sessions"
    return None


def momentum_detail(rows):
    """5-day geometric smoothed return from ~6 months ago to ~1 month ago, plus trace metadata.

    Falls back to single-day endpoints when 127-130 sessions exist so borderline histories still score.
    """
    n = len(rows)
    if n <= MOMENTUM_LOOKBACK:
        return None, {}
    if n >= MOMENTUM_LOOKBACK + MOMENTUM_SMOOTH:
        start_slice = rows[-MOMENTUM_LOOKBACK - MOMENTUM_SMOOTH:-MOMENTUM_LOOKBACK]
        end_slice = rows[-MOMENTUM_SKIP - MOMENTUM_SMOOTH:-MOMENTUM_SKIP]
        start_p = _geo_mean([r[1] for r in start_slice])
        end_p = _geo_mean([r[1] for r in end_slice])
        method = "5-day geometric mean"
        start_date, end_date = start_slice[-1][0], end_slice[-1][0]
    else:
        start_row = rows[-1 - MOMENTUM_LOOKBACK]
        end_row = rows[-1 - MOMENTUM_SKIP]
        start_p, end_p = start_row[1], end_row[1]
        method = "single-session endpoint"
        start_date, end_date = start_row[0], end_row[0]
    if not start_p or not end_p or start_p <= 0:
        return None, {}
    ret = end_p / start_p - 1
    return ret, {
        "method": method,
        "start_date": str(start_date),
        "end_date": str(end_date),
        "start_price": round(start_p, 4),
        "end_price": round(end_p, 4),
    }


def momentum(rows):
    """Smoothed price return from ~6 months ago to ~1 month ago. None if insufficient history."""
    return momentum_detail(rows)[0]


def volatility_detail(rows):
    """Daily return volatility over up to 12 months (252 sessions), plus downside semi-deviation."""
    closes = [close for _, close, _ in rows[-RISK_DAYS - 1:]]
    if len(closes) <= MIN_RISK_DAYS:
        return None, {}
    returns = [b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0]
    if len(returns) < MIN_RISK_DAYS:
        return None, {}
    vol = pstdev(returns)
    downside = math.sqrt(mean(min(0.0, r) ** 2 for r in returns))
    return vol, {
        "sessions": len(returns),
        "daily_vol": round(vol, 6),
        "annual_vol": round(vol * math.sqrt(252), 4),
        "downside_daily_vol": round(downside, 6),
    }


def volatility(rows):
    """Standard deviation of daily returns over up to ~12 months. Lower is calmer."""
    return volatility_detail(rows)[0]


def earnings_yield(eps, price, verified=False):
    """EPS / price: the inverse of P/E, so it still works for loss-makers (goes negative).

    Unverified feeds reject earnings yields > 50% (blocks currency/unit slips like RWF/KES).
    Corroborated issuer disclosures (verified=True) are permitted up to 100% (e.g. KPLC P/E ~1.6x).
    """
    ceiling = MAX_VERIFIED_EARNINGS_YIELD if verified else MAX_EARNINGS_YIELD
    if eps is None or not price or price <= 0 or eps / price > ceiling:
        return None
    return eps / price


def covered_yield_detail(eps, dps, price):
    """Sustainability-adjusted dividend yield plus payout diagnostic trace.

    - Verified zero dividend (dps == 0): 0.0 even when EPS is unavailable (sustainable yield is 0%).
    - Unknown dividend (dps is None): None (defaults to neutral 50 rather than penalizing missing data).
    - Payout <= 80%: full credit for dividend yield (cover multiplier = 1.0).
    - Payout 80%-100%: smoothly scaled by eps / (1.25 * dps) to reward dividend buffer.
    - Payout > 100%: additional penalty 1 / (1 + (payout - 1)) to filter NSE dividend traps.
    - Loss-makers (eps <= 0): 0.0 (unearned dividend).
    """
    if dps is None or not price or price <= 0 or dps < 0:
        return None, {}
    if dps == 0:
        return 0.0, {
            "raw_yield": 0.0,
            "payout_ratio": 0.0 if (eps is not None and eps > 0) else None,
            "cover_multiplier": 1.0,
            "sustainable_yield": 0.0,
            "verified_zero": True,
        }
    if eps is None:
        return None, {}
    raw_yield = dps / price
    if eps <= 0:
        return 0.0, {
            "raw_yield": round(raw_yield, 5),
            "payout_ratio": None,
            "cover_multiplier": 0.0,
            "sustainable_yield": 0.0,
        }
    payout = dps / eps
    cover_mult = min(1.0, eps / (1.25 * dps))
    overpay_penalty = 1.0 / (1.0 + max(0.0, payout - 1.0))
    sustainable = raw_yield * cover_mult * overpay_penalty
    if sustainable > MAX_DIVIDEND_YIELD:
        return None, {}
    return sustainable, {
        "raw_yield": round(raw_yield, 5),
        "payout_ratio": round(payout, 3),
        "cover_multiplier": round(cover_mult * overpay_penalty, 3),
        "sustainable_yield": round(sustainable, 5),
    }


def covered_yield(eps, dps, price):
    """Sustainability-adjusted dividend yield. 0 for loss-makers, None if missing or data error."""
    return covered_yield_detail(eps, dps, price)[0]


def eps_growth(eps_changes):
    """Change between the last two different EPS figures seen. None until results change."""
    if len(eps_changes) < 2:
        return None
    old, new = eps_changes[-2][1], eps_changes[-1][1]
    if not old:
        return None
    return (new - old) / abs(old)


# ---- Turning raw measures into 0-100 scores ----

def percentile_details(raw, higher_is_better=True):
    """{ticker: number or None} -> {ticker: {"score", "below", "equal", "n"}}.

    The best gets 100, the worst 0, ties share a score. A single observation gets 50.
    """
    values = {t: v for t, v in raw.items() if v is not None}
    n = len(values)
    if n == 0:
        return {}
    if n == 1:
        return {t: {"score": 50.0, "below": 0, "equal": 1, "n": 1} for t in values}
    ordered = sorted(values.values(), reverse=not higher_is_better)
    out = {}
    for ticker, value in values.items():
        below = sum(1 for v in ordered if (v < value if higher_is_better else v > value))
        equal = ordered.count(value)
        score = 100.0 * (below + (equal - 1) / 2.0) / (n - 1)
        out[ticker] = {"score": score, "below": below, "equal": equal, "n": n}
    return out


def percentile_scores(raw, higher_is_better=True):
    """{ticker: number or None} -> {ticker: 0-100}. Stocks with None are left out."""
    return {t: d["score"] for t, d in percentile_details(raw, higher_is_better=higher_is_better).items()}


def relative_to_sector_detail(raw, sectors, shrink_k=SECTOR_SHRINK_K):
    """Empirical-Bayes leave-one-out sector adjustment, returning (relative dict, benchmark trace).

    For each stock i in sector s, computes:
      m_s* = (n_peers / (n_peers + k)) * median(sector peers excluding i) + (k / (n_peers + k)) * market_median
      relative[i] = raw[i] - m_s*
    Avoids self-inclusion bias and discontinuous jumps when a sector crosses 3 stocks.
    """
    values = {t: v for t, v in raw.items() if v is not None}
    if not values:
        return {}, {}
    market = median(values.values())
    relative, meta = {}, {}
    for ticker, value in values.items():
        sec = sectors[ticker]
        other_peers = [v for t, v in values.items() if t != ticker and sectors[t] == sec]
        n_peers = len(other_peers)
        if n_peers > 0:
            sec_med = median(other_peers)
            w_sec = n_peers / (n_peers + shrink_k)
            bench = w_sec * sec_med + (1.0 - w_sec) * market
        else:
            sec_med = None
            w_sec = 0.0
            bench = market
        relative[ticker] = value - bench
        meta[ticker] = {
            "sector": sec,
            "sector_peers": n_peers,
            "sector_median_ey": round(sec_med, 5) if sec_med is not None else None,
            "market_median_ey": round(market, 5),
            "sector_weight": round(w_sec, 3),
            "benchmark_ey": round(bench, 5),
            "relative_ey": round(value - bench, 5),
        }
    return relative, meta


def relative_to_sector(raw, sectors):
    """Subtract each stock's empirical-Bayes sector benchmark so banks compare smoothly with banks."""
    return relative_to_sector_detail(raw, sectors)[0]


def score_all(stocks):
    """Score a list of stocks, returning best first with full calculation traces.

    Composite score uses neutral-prior shrinkage (missing factors = 50.0) so sparse-data stocks
    cannot artificially inflate their score by rescaling 2-3 factors to 100%. Both `score` (shrunk),
    `raw_available_score` (available-factors-only), `coverage` (0-1), and per-factor `trace` are returned.
    """
    ranked, excluded = [], []
    for stock in stocks:
        problem = liquidity_problem(stock["rows"])
        (excluded if problem else ranked).append((stock, problem))
    ranked = [stock for stock, _ in ranked]

    price = {s["ticker"]: s["rows"][-1][1] for s in ranked}
    sectors = {s["ticker"]: s["sector"] for s in ranked}

    mom_raw, mom_meta = {}, {}
    risk_raw, risk_meta = {}, {}
    div_raw, div_meta = {}, {}
    val_raw, qual_raw, news_raw, opin_raw = {}, {}, {}, {}
    liq_meta = {}

    for s in ranked:
        t = s["ticker"]
        p = price[t]
        tval, tshare = liquidity(s["rows"])
        liq_meta[t] = {
            "sessions_60d": min(len(s["rows"]), LIQUIDITY_DAYS),
            "traded_value_60d": round(tval),
            "traded_days_share": round(tshare, 4),
            "days_to_exit_50k": round(days_to_exit(tval), 2) if days_to_exit(tval) is not None else None,
        }
        mom_raw[t], mom_meta[t] = momentum_detail(s["rows"])
        risk_raw[t], risk_meta[t] = volatility_detail(s["rows"])
        val_raw[t] = earnings_yield(s.get("eps"), p, verified=bool(s.get("eps_verified")))
        div_raw[t], div_meta[t] = covered_yield_detail(s.get("eps"), s.get("dps"), p)
        qual_raw[t] = s["eps_growth"] if s.get("eps_growth") is not None else eps_growth(s.get("eps_changes", []))
        news_raw[t] = s.get("news")
        opin_raw[t] = s.get("opinion")

    val_rel, val_meta = relative_to_sector_detail(val_raw, sectors)

    raw = {
        "momentum": mom_raw,
        "value": val_raw,
        "dividend": div_raw,
        "quality": qual_raw,
        "risk": risk_raw,
        "news": news_raw,
        "opinion": opin_raw,
    }
    p_details = {
        "momentum": percentile_details(mom_raw, higher_is_better=True),
        "value": percentile_details(val_rel, higher_is_better=True),
        "dividend": percentile_details(div_raw, higher_is_better=True),
        "quality": percentile_details(qual_raw, higher_is_better=True),
        "risk": percentile_details(risk_raw, higher_is_better=False),
    }
    factor_scores = {
        name: {t: d["score"] for t, d in det.items()} for name, det in p_details.items()
    }
    factor_scores["news"] = {t: v for t, v in news_raw.items() if v is not None}
    factor_scores["opinion"] = {t: v for t, v in opin_raw.items() if v is not None}

    results = []
    for stock in ranked:
        ticker = stock["ticker"]
        factors = {name: factor_scores[name].get(ticker) for name in WEIGHTS}
        used = {name: s for name, s in factors.items() if s is not None}
        weight_used = sum(WEIGHTS[name] for name in used)
        coverage = weight_used / TOTAL_WEIGHT if TOTAL_WEIGHT else 0.0

        # Primary score: missing factors take neutral prior (50.0) so missing data cannot inflate rank
        shrunk_score = (
            sum(WEIGHTS[name] * (factors[name] if factors[name] is not None else NEUTRAL_PRIOR)
                for name in WEIGHTS) / TOTAL_WEIGHT
            if weight_used else None
        )
        available_only_score = (
            sum(WEIGHTS[name] * s for name, s in used.items()) / weight_used
            if weight_used else None
        )

        # Build exact per-factor calculation trace for the How We Calculate page
        factor_trace = {}
        for name, nom_w in WEIGHTS.items():
            fscore = factors[name]
            observed = fscore is not None
            used_score = fscore if observed else NEUTRAL_PRIOR
            contrib = nom_w * used_score / TOTAL_WEIGHT
            avail_contrib = (nom_w * fscore / weight_used) if (observed and weight_used) else None
            entry = {
                "observed": observed,
                "raw": raw[name][ticker],
                "score": round(fscore, 4) if observed else None,
                "effective_score": round(used_score, 4),
                "nominal_weight": nom_w,
                "contribution": round(contrib, 4),
                "available_only_contribution": round(avail_contrib, 4) if avail_contrib is not None else None,
            }
            if name in p_details and ticker in p_details[name]:
                pd = p_details[name][ticker]
                entry["peer_below"] = pd["below"]
                entry["peer_equal"] = pd["equal"]
                entry["peer_count"] = pd["n"]
            if name == "momentum":
                entry["meta"] = mom_meta.get(ticker, {})
            elif name == "risk":
                entry["meta"] = risk_meta.get(ticker, {})
            elif name == "value":
                entry["meta"] = {
                    **val_meta.get(ticker, {}),
                    "eps": stock.get("eps"),
                    "price": price[ticker],
                    "pe": round(1 / val_raw[ticker], 2) if val_raw[ticker] and val_raw[ticker] > 0 else None,
                    "exceptional_ey": bool(val_raw[ticker] is not None and val_raw[ticker] > MAX_EARNINGS_YIELD),
                    "verified_filing": bool(stock.get("eps_verified")),
                }
            elif name == "dividend":
                entry["meta"] = {
                    **div_meta.get(ticker, {}),
                    "dps": stock.get("dps"),
                    "eps": stock.get("eps"),
                    "price": price[ticker],
                }
            elif name == "quality":
                entry["meta"] = {
                    "metric": stock.get("quality_metric") or ("EPS" if qual_raw[ticker] is not None else None),
                    "period": stock.get("eps_period"),
                }
            factor_trace[name] = entry

        results.append({
            "ticker": ticker,
            "score": shrunk_score,
            "raw_available_score": available_only_score,
            "coverage": coverage,
            "factors": factors,
            "raw": {name: raw[name][ticker] for name in raw},
            "weight_used": weight_used,
            "liquidity": liq_meta[ticker],
            "trace": factor_trace,
            "excluded": None,
        })
    results.sort(key=lambda r: -(r["score"] or 0))
    for stock, problem in excluded:
        tval, tshare = liquidity(stock["rows"])
        results.append({
            "ticker": stock["ticker"],
            "score": None,
            "raw_available_score": None,
            "coverage": 0.0,
            "factors": {},
            "raw": {},
            "weight_used": 0,
            "liquidity": {
                "sessions_60d": min(len(stock["rows"]), LIQUIDITY_DAYS),
                "traded_value_60d": round(tval),
                "traded_days_share": round(tshare, 4),
                "days_to_exit_50k": None,
            },
            "trace": {},
            "excluded": problem,
        })
    return results
