# Backtest (v2 — Leak-Free 2008–2026 Audit)

Run with `python -m nse_ranker backtest`. Results below are from **23 December 2026** (incorporating the joint Gemini Neon + GPT-6.3 Astra audit fixes and Mendeley Data 2007–2026 H1).

## What was tested (and what was fixed)
Only the **price-based factors** — smoothed 6–1m Momentum (15) and 12-month calm Risk (20) — have 19 years of daily NSE history (35 of the 100 nominal weight points), plus the liquidity gate (≥ 30 sessions, ≥ KES 100,000/day, ≥ 50% active sessions). Historical point-in-time EPS, dividends, and Kenyan news do not go back to 2008.

**Methodological repairs applied in v2:**
1. **Weekend / calendar quarantine:** non-exchange dates (including a corrupted Saturday session on **9 May 2015** containing 70 anomalous rows where ABSA, KCB, and SCOM jumped 45%–50% and snapped back Monday) are excluded automatically.
2. **Zero future-selection bias:** top-fifth and bottom-fifth memberships are **frozen strictly from formation-day scores** before checking any forward price, split jump, or delisting.
3. **Next-day volume-gated execution:** signals formed on day $t$ execute on the first strictly subsequent session ($> t$) with positive volume ($V > 0$).
4. **Realistic Ziidi Trader retail fees:** modeled with the reported **1.48% proportional + KES 2 per KES 10,000 stamp** per side (~3.04% round-trip on KES 10k–20k), plus a conservative **1.84% per side** (~3.7% RT) stress check — replacing the legacy flat 2% assumption.
5. **Statistical rigor:** reports Newey-West HAC t-statistics (accounting for overlapping windows) and portfolio fill rates.

## Leak-Free Cohort Results (Jan 2008 – Nov 2026, Smoothed 6–1m Momentum 15 : 12m Calm Risk 20)

| Hold | Months | Top 1/5 | NSE Avg | Edge (Top − Avg) | Beat Avg | Rank IC | NW t-stat | Top after Ziidi (~3.0%) | Fill |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 month | 226 | +0.8% | +0.3% | +0.5% | 56% | 0.08 | 2.39 | −2.2% | 100% |
| 3 months | 224 | +2.4% | +0.9% | +1.5% | 62% | 0.11 | 3.49 | −0.6% | 100% |
| 6 months | 221 | +4.2% | +2.1% | +2.1% | 67% | 0.12 | 2.29 | +1.2% | 99% |
| **12 months** | **215** | **+9.5%** | **+5.3%** | **+4.2%** | **69%** | **0.15** | **2.91** | **+6.4%** | **98%** |

Compared with the original v1 baseline (`mom 6–1m` single-day endpoints + `6m` volatility):
- 12-month edge jumped from **+2.8% → +4.2%** (+140 bps/yr; +113 bps/yr strictly out-of-sample in 2017–2026).
- Rank IC rose from **0.11 → 0.15** and 12-month hit rate rose from **62% → 69%**.
- **Short holds (<6 months) lose money after Ziidi fees** (−2.2% at 1 month, −0.6% at 3 months). Only **6–12+ month holds** clear Kenyan retail trading costs cleanly.

## Realistic Portfolio Simulation with Rank-Buffer Hysteresis (Ziidi Fees)

Replacing a top-5 portfolio every month whenever ranks shuffle generates ~1.8×/yr turnover and pays heavy NSE charges. Adding a **45% rank buffer** (buy top 5, keep holding until a stock drops out of the top 45% of ranked stocks) slashes turnover by **~78%**:

| Portfolio Rule (Top 5, KES 20k/position) | Net CAGR | Equal-Wt NSE | Net Alpha | Sharpe | Max Drawdown | Annual Turnover |
|---|---:|---:|---:|---:|---:|---:|
| No buffer (replace monthly, 2008–2026) | +4.84% | +2.38% | +2.46%/yr | — | — | 1.8× / yr |
| **45% rank buffer (2008–2026, Ziidi 1.48%+stamp)** | **+5.54%** | **+2.38%** | **+3.17%/yr** | **0.37** | **−50%** | **0.4× / yr** |
| **45% rank buffer (2017–2026 out-of-sample)** | **+7.44%** | **+5.79%** | **+1.65%/yr** | **0.48** | — | **0.4× / yr** |

## Limits
- **Price returns only:** cash dividends are excluded, which understates total returns on high-yielding NSE banks and Safaricom (often adding 5%–10%+ annually before withholding tax).
- **35 of 100 weight points tested:** historical point-in-time fundamentals (Value, Dividend, Quality) and Kenyan news/opinion are not backtested over 2008–2025; prospective tracking begins from live 2026–2027 runs.
- **Small market:** 13–50 eligible counters per month (top fifth = 3–10 stocks), with high Banking-sector concentration.
- **Not financial advice:** past performance does not guarantee future returns.
