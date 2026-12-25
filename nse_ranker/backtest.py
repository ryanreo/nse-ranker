"""Leak-free historical backtest of the price-based score on NSE history (2008-2026).

Only momentum and risk can be tested over 18+ years: we have daily prices back to 2007 (Mendeley Data
CC BY 4.0), but not point-in-time historical EPS/dividends, and news/opinion only exist going forward.
So this tests 35 of the 100 nominal weight points.

Strict methodology (Neon + Astra audit fixes):
  1. Weekend / non-exchange sessions (e.g. corrupted Saturday 9 May 2015) are quarantined.
  2. Formation ranks & top-fifth/bottom-fifth portfolios are FROZEN strictly from data <= formation day
     BEFORE inspecting any forward price (zero future-selection bias).
  3. Execution assumes next positive-volume trading session STRICTLY AFTER the signal date (no same-close
     trading, no zero-volume fills).
  4. Reports both standard cohort returns (1, 3, 6, 12 months) with Newey-West t-statistics AND realistic
     rank-buffer hysteresis portfolio simulation under Ziidi Trader stepped fees (~1.48% + KES 2/10k per
     side ≈ 3.0% round-trip on KES 10k) and conservative (1.84% per side) / legacy (2% RT) benchmarks.
"""
import math
from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from statistics import mean, pstdev

from . import scoring

HORIZONS = (1, 3, 6, 12)        # months
GROUP_SHARE = 0.2               # top and bottom fifth
ROUND_TRIP_COST = 0.0304        # Ziidi Trader central estimate on KES 10k-20k (1.48% + stamp each side)
LEGACY_ROUND_TRIP_COST = 0.02   # legacy flat 2% reference
ZIIDI_RATE = 0.0148             # 1.14% brokerage + 0.34% CMA/NSE/CDSC levies per side
ZIIDI_CONSERVATIVE_RATE = 0.0184
ZIIDI_STAMP_PER_10K = 2.0       # KES 2 per KES 10,000 or fraction
MAX_DAILY_MOVE = 0.45           # bigger one-day moves are usually bonus issues or splits in unadjusted prices
STALE_DAYS = 14                 # a stock must have traded with positive volume within this window
LOOKBACK_ROWS = scoring.RISK_DAYS + 10
WEIGHTS = {"momentum": scoring.WEIGHTS["momentum"], "risk": scoring.WEIGHTS["risk"]}


def ziidi_fee(consideration, rate=ZIIDI_RATE, stamp_per_10k=ZIIDI_STAMP_PER_10K):
    """Estimated one-side Ziidi Trader fee in KES (1.48% proportional + KES 2 per KES 10k stamp)."""
    if consideration <= 0:
        return 0.0
    return consideration * rate + stamp_per_10k * math.ceil(consideration / 10000.0)


def add_months(day, months):
    year, month = divmod(day.month - 1 + months, 12)
    return date(day.year + year, month + 1, 1)


def load_all(db):
    """{ticker: (dates, closes, volumes)} for every stock (not indices), quarantining weekend rows."""
    data = {}
    for ticker, day_s, close, volume in db.execute(
            "SELECT ticker, date, close, volume FROM prices WHERE ticker NOT LIKE '^%' ORDER BY ticker, date"):
        day = date.fromisoformat(day_s)
        if day.weekday() >= 5:   # quarantine non-exchange weekend sessions (e.g. Saturday 2015-05-09)
            continue
        dates, closes, volumes = data.setdefault(ticker, ([], [], []))
        dates.append(day)
        closes.append(close)
        volumes.append(volume)
    return data


def rows_until(series, day):
    """[(date, close, volume)] up to and including `day`, enough for 12-month volatility & momentum."""
    dates, closes, volumes = series
    end = bisect_right(dates, day)
    start = max(0, end - LOOKBACK_ROWS)
    return list(zip(dates[start:end], closes[start:end], volumes[start:end]))


def price_on_or_after(series, day, limit_days=STALE_DAYS, strict_after=False, require_volume=False):
    """First close on/after (or strictly after) `day` within `limit_days`, optionally requiring volume > 0."""
    dates, closes, volumes = series
    i = bisect_right(dates, day) if strict_after else bisect_left(dates, day)
    while i < len(dates) and (dates[i] - day).days <= limit_days:
        if closes[i] and closes[i] > 0 and (not require_volume or volumes[i] > 0):
            return closes[i]
        i += 1
    return None


def traded_price_after(series, day, strict_after=True, limit_days=STALE_DAYS):
    """(date, close) of first positive-volume session strictly after (or >=) `day` within `limit_days`."""
    dates, closes, volumes = series
    i = bisect_right(dates, day) if strict_after else bisect_left(dates, day)
    while i < len(dates) and (dates[i] - day).days <= limit_days:
        if volumes[i] > 0 and closes[i] and closes[i] > 0:
            return dates[i], closes[i]
        i += 1
    return None, None


def has_jump(series, start, end):
    """True if any one-day move between start and end is bigger than MAX_DAILY_MOVE."""
    dates, closes, _ = series
    i, j = bisect_left(dates, start), bisect_right(dates, end)
    return any(a and abs(b / a - 1) > MAX_DAILY_MOVE for a, b in zip(closes[max(i, 1) - 1:j], closes[max(i, 1):j]))


def spearman(xs, ys):
    """Rank correlation between two equal-length lists (ties get average ranks)."""
    def ranks(values):
        order = sorted(range(len(values)), key=lambda k: values[k])
        result = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            for k in range(i, j + 1):
                result[order[k]] = (i + j) / 2
            i = j + 1
        return result
    rx, ry = ranks(xs), ranks(ys)
    mx, my = mean(rx), mean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    var = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return cov / var if var else 0.0


def newey_west_tstat(series, lag=11):
    """HAC (Newey-West) t-statistic for overlapping holding-period excess returns."""
    n = len(series)
    if n < 6:
        return 0.0
    m = mean(series)
    e = [x - m for x in series]
    var = sum(x * x for x in e) / n
    for l in range(1, min(lag, n - 1) + 1):
        w = 1.0 - l / (lag + 1)
        var += 2 * w * sum(e[t] * e[t - l] for t in range(l, n)) / n
    se = math.sqrt(max(var, 1e-12) / n)
    return m / se


def score_on(data, day, weights=WEIGHTS):
    """{ticker: (score, momentum score, risk score)} for stocks rankable on `day`, using data <= day."""
    raw_m, raw_r = {}, {}
    for ticker, series in data.items():
        rows = rows_until(series, day)
        if not rows or (day - rows[-1][0]).days > STALE_DAYS or scoring.liquidity_problem(rows):
            continue
        traded = [d for d, _, v in rows[-scoring.LIQUIDITY_DAYS:] if v > 0]
        if not traded or (day - traded[-1]).days > STALE_DAYS:
            continue
        if has_jump(series, rows[0][0], day):
            continue
        m, r = scoring.momentum(rows), scoring.volatility(rows)
        if m is not None and r is not None:
            raw_m[ticker], raw_r[ticker] = m, r
    m_scores = scoring.percentile_scores(raw_m)
    r_scores = scoring.percentile_scores(raw_r, higher_is_better=False)
    total = sum(weights.values())
    return {t: ((weights.get("momentum", 0) * m_scores[t] + weights.get("risk", 0) * r_scores[t]) / total,
                m_scores[t], r_scores[t])
            for t in m_scores}


def run(db, first=date(2008, 1, 1), last=None, min_stocks=10, data=None, weights=WEIGHTS):
    """Leak-free monthly backtest. Returns {"periods", "summary", "splits", "hysteresis"}.

    Freezes top-fifth / bottom-fifth membership strictly from formation-day scores BEFORE looking at
    forward prices, and enters on the next positive-volume trading session strictly after formation.
    """
    data = data or load_all(db)
    newest = max(series[0][-1] for series in data.values())
    last = last or newest
    periods = []
    monthly_panels = []
    day = date(first.year, first.month, 1)
    while day <= last:
        scores = score_on(data, day, weights)
        if len(scores) >= min_stocks:
            # FREEZE formation ranking strictly before checking any future prices
            ranked_all = sorted(scores, key=lambda t: -scores[t][0])
            size = max(1, round(len(ranked_all) * GROUP_SHARE))
            top_frozen = ranked_all[:size]
            bot_frozen = ranked_all[-size:]

            # Next positive-volume trading session strictly after formation day
            entries = {}
            for t in ranked_all:
                ed, ep = traded_price_after(data[t], day, strict_after=True)
                if ed and ep:
                    entries[t] = (ed, ep)

            period = {"date": day.isoformat(), "stocks": len(scores), "horizons": {}}
            fwd_1m = {}
            for months in HORIZONS:
                end = add_months(day, months)
                if end > newest:
                    continue
                returns = {}
                for ticker, (ed, ep) in entries.items():
                    xd, xp = traded_price_after(data[ticker], end, strict_after=False)
                    if xd and xp and not has_jump(data[ticker], ed, xd):
                        returns[ticker] = xp / ep - 1
                if months == 1:
                    fwd_1m = returns
                top_vals = [returns[t] for t in top_frozen if t in returns]
                bot_vals = [returns[t] for t in bot_frozen if t in returns]
                common = [t for t in ranked_all if t in returns]
                if not top_vals or len(common) < min_stocks:
                    continue
                period["horizons"][months] = {
                    "top": mean(top_vals),
                    "bottom": mean(bot_vals) if bot_vals else mean(returns.values()),
                    "all": mean(returns[t] for t in common),
                    "ic": spearman([scores[t][0] for t in common], [returns[t] for t in common]),
                    "top_tickers": [t for t in top_frozen if t in returns],
                    "fill_rate": len(top_vals) / len(top_frozen),
                    "end_date": end.isoformat(),
                }
            if period["horizons"]:
                periods.append(period)
            if fwd_1m:
                monthly_panels.append({"date": day, "ranked": ranked_all, "entries": entries, "fwd_1m": fwd_1m})
        day = add_months(day, 1)

    train_p = [p for p in periods if all(h["end_date"] <= "2016-12-31" for h in p["horizons"].values())
               or p["date"] <= "2015-12-31"]
    eval_p = [p for p in periods if p["date"] >= "2017-01-01"]
    return {
        "periods": periods,
        "summary": summarise(periods),
        "splits": {
            "train_2008_2016": summarise(train_p, max_end="2016-12-31"),
            "eval_2017_2026": summarise(eval_p),
        },
        "hysteresis": {
            "no_buffer_ziidi": simulate_hysteresis(monthly_panels, keep_frac=0.20, rate=ZIIDI_RATE),
            "buffered_ziidi": simulate_hysteresis(monthly_panels, keep_frac=0.45, rate=ZIIDI_RATE),
            "buffered_conservative": simulate_hysteresis(monthly_panels, keep_frac=0.45, rate=ZIIDI_CONSERVATIVE_RATE),
            "buffered_eval_2017_2026": simulate_hysteresis(monthly_panels, keep_frac=0.45, rate=ZIIDI_RATE, start_year=2017),
        },
    }


def simulate_hysteresis(panels, top_n=5, keep_frac=0.45, rate=ZIIDI_RATE, stamp=ZIIDI_STAMP_PER_10K,
                        trade_size=20000.0, start_year=2008):
    """Realistic portfolio simulation with rank-buffer hysteresis and Ziidi Trader stepped charges."""
    held = set()
    eq = bench_eq = 1.0
    peak_eq = 1.0
    max_dd = 0.0
    prets, brets, turnovers = [], [], []
    leg_fee_frac = ziidi_fee(trade_size, rate=rate, stamp_per_10k=stamp) / trade_size

    for panel in panels:
        if panel["date"].year < start_year:
            continue
        ranked = panel["ranked"]
        rets = panel["fwd_1m"]
        if len(ranked) < 10 or len(rets) < 10:
            continue
        keep_cut = max(top_n, int(math.ceil(len(ranked) * keep_frac)))
        keep_set = set(ranked[:keep_cut])
        new_held = [t for t in held if t in keep_set]
        for t in ranked:
            if len(new_held) >= top_n:
                break
            if t not in new_held and t in panel["entries"]:
                new_held.append(t)
        nhs = set(new_held)
        sold = held - nhs
        bought = nhs - held
        cost = (len(sold) + len(bought)) * leg_fee_frac / max(len(nhs), 1)
        one_way_to = 0.5 * (len(sold) + len(bought)) / max(len(nhs), 1)
        valid = [rets[t] for t in nhs if t in rets]
        if valid:
            pr = mean(valid) - cost
            br = mean(rets.values())
            eq *= 1 + pr
            bench_eq *= 1 + br
            peak_eq = max(peak_eq, eq)
            max_dd = min(max_dd, eq / peak_eq - 1)
            prets.append(pr)
            brets.append(br)
            turnovers.append(one_way_to)
            held = nhs
    if len(prets) < 6:
        return {}
    yrs = len(prets) / 12.0
    cagr = eq ** (1 / yrs) - 1
    bcagr = bench_eq ** (1 / yrs) - 1
    sharpe = (mean(prets) / pstdev(prets)) * math.sqrt(12) if pstdev(prets) else 0.0
    return {
        "months": len(prets),
        "cagr": round(cagr, 4),
        "bench_cagr": round(bcagr, 4),
        "net_alpha": round(cagr - bcagr, 4),
        "sharpe": round(sharpe, 2),
        "max_drawdown": round(max_dd, 4),
        "annual_turnover": round(mean(turnovers) * 12, 2),
        "one_side_fee_pct": round(leg_fee_frac, 4),
        "keep_frac": keep_frac,
    }


def summarise(periods, max_end=None):
    """Per horizon: average returns, hit rates, Newey-West t-stat, and returns after Ziidi costs."""
    summary = {}
    for months in HORIZONS:
        rows = [
            p["horizons"][months] for p in periods
            if months in p["horizons"] and (not max_end or p["horizons"][months].get("end_date", "") <= max_end)
        ]
        if not rows:
            continue
        top, bottom, avg = [r["top"] for r in rows], [r["bottom"] for r in rows], [r["all"] for r in rows]
        edges = [t - a for t, a in zip(top, avg)]
        summary[months] = {
            "periods": len(rows),
            "first": next(p["date"] for p in periods if months in p["horizons"]),
            "top": mean(top), "bottom": mean(bottom), "all": mean(avg),
            "edge": mean(edges),
            "top_after_costs": mean(top) - ROUND_TRIP_COST,
            "all_after_costs": mean(avg) - ROUND_TRIP_COST,
            "top_after_legacy_costs": mean(top) - LEGACY_ROUND_TRIP_COST,
            "top_beat_all": sum(t > a for t, a in zip(top, avg)) / len(rows),
            "top_beat_bottom": sum(t > b for t, b in zip(top, bottom)) / len(rows),
            "ic": mean(r["ic"] for r in rows),
            "nw_t": round(newey_west_tstat(edges, lag=max(1, months - 1)), 2),
            "fill_rate": round(mean(r.get("fill_rate", 1.0) for r in rows), 3),
        }
    return summary
