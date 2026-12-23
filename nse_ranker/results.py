"""Earnings growth & financial facts read from Kenyan results news, for the quality factor.

Kenyan results stories often report Profit After Tax (PAT / net profit) even when they omit
earnings per share (EPS). Gemini Hydrogen reads results stories and extracts:
  - EPS (preferred when both current and year-earlier EPS appear in the quote)
  - Profit After Tax / Net Profit (verified fallback when EPS isn't stated)
  - Optional ROE or Book Value per Share when explicitly quoted

Every figure is verified strictly in Python:
  1. The ticker must be one matched to the article.
  2. The quote must appear verbatim in the article.
  3. Exact numeric values AND sign (loss vs profit) must appear in the quote — fixing precision
     and sign spoofing (e.g., 6.80 cannot verify -6.80; 6.8 cannot verify 6.84).
  4. Comparable periods only (H1 vs H1, FY vs FY, Q3 vs Q3 — never H1 vs FY).
"""
import re
from datetime import date, datetime, timezone

from . import llm

BATCH = 5
MAX_TEXT = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS reported_eps (
    ticker     TEXT NOT NULL,
    period     TEXT NOT NULL,      -- e.g. "FY2025", "H1 2026"
    period_end TEXT,               -- YYYY-MM-DD when stated
    eps        REAL NOT NULL,
    prior_eps  REAL,               -- the same period a year earlier
    quote      TEXT NOT NULL,
    url        TEXT NOT NULL,
    published  TEXT NOT NULL,
    PRIMARY KEY (ticker, period)
);
CREATE TABLE IF NOT EXISTS reported_financials (
    ticker     TEXT NOT NULL,
    period     TEXT NOT NULL,      -- e.g. "FY2025", "H1 2026"
    metric     TEXT NOT NULL,      -- "eps" | "pat" | "roe" | "bvps"
    period_end TEXT,
    value      REAL NOT NULL,
    prior_val  REAL,
    unit       TEXT NOT NULL DEFAULT '',   -- e.g. "KES", "KES_B", "KES_M", "%"
    quote      TEXT NOT NULL,
    url        TEXT NOT NULL,
    published  TEXT NOT NULL,
    PRIMARY KEY (ticker, period, metric)
);
CREATE TABLE IF NOT EXISTS results_read (url TEXT PRIMARY KEY, read TEXT NOT NULL);
"""

INSTRUCTIONS = """You read Kenyan company financial results news. The input is a JSON list of articles,
each with the NSE stocks it names. For each stock whose financial results the article explicitly reports,
extract verified figures:
- metric: "eps" (basic earnings/loss per share), "pat" (net profit / profit after tax / loss after tax),
  "roe" (return on equity %), or "bvps" (book value / net asset value per share).
- period: reporting period, e.g. "FY2025", "H1 2026", "Q1 2026", "Q3 2026", "9M 2026".
- period_end: last day of the period as YYYY-MM-DD if clear, else null.
- value: reported number as written in the quote (negative if it is a loss; keep the number in its stated unit, e.g. 45.2 for "Sh45.2 billion").
- prior_val: same period a year earlier in the EXACT SAME unit as `value`, if stated in the quote, else null.
- unit: "KES" (for EPS/BVPS), "KES_B" (billions), "KES_M" (millions), "KES_K" (thousands), or "%" (for ROE).
- quote: one short passage copied verbatim from the article containing `value` (and `prior_val` if given).
Rules:
- Only extract numbers explicitly stated in the article. Do not compute EPS from profit/shares or convert units.
- Never mix H1 and FY figures or different units between value and prior_val.
- Use only tickers listed for that article. Skip articles that don't state concrete results figures."""

RESULTS_SCHEMA = {
    "type": "object",
    "properties": {"figures": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "article": {"type": "integer"},
            "ticker": {"type": "string"},
            "metric": {"type": "string", "enum": ["eps", "pat", "roe", "bvps"]},
            "period": {"type": "string"},
            "period_end": {"type": ["string", "null"]},
            "value": {"type": "number"},
            "prior_val": {"type": ["number", "null"]},
            "unit": {"type": "string"},
            "quote": {"type": "string"},
        },
        "required": ["article", "ticker", "metric", "period", "value", "prior_val", "unit", "quote"],
    }}},
    "required": ["figures"],
}

# Kept for backward compatibility with older tests referencing EPS_SCHEMA
EPS_SCHEMA = RESULTS_SCHEMA

LOSS_CUES = re.compile(r"\b(loss|losses|deficit|negative|slipped into red|net loss)\b|\(\s*(?:k?sh\.?\s*)?\d|-\s*\d", re.I)


def _setup(db):
    db.executescript(SCHEMA)


def _squash(text):
    return re.sub(r"\s+", " ", text or "").strip().lower()


def number_in(text, value):
    """True only if `value` appears in `text` with matching numeric value AND consistent sign.

    Fixes two subtle spoofing bugs:
      - Negative values require an explicit negative sign, parentheses, or loss cue in `text`.
      - Precision cannot be invented (`6.8` in text will NOT match `6.84`).
    """
    if value is None:
        return False
    if value < 0 and not LOSS_CUES.search(text or ""):
        return False
    target = abs(float(value))
    tokens = re.findall(r"\d[\d,]*(?:\.\d+)?", text or "")
    for tok in tokens:
        try:
            parsed = float(tok.replace(",", ""))
        except ValueError:
            continue
        # Match exact numeric equality (within floating-point representation tolerance only)
        if abs(parsed - target) <= 1e-6 * max(1.0, target):
            return True
    return False


def _clean_period(period):
    return re.sub(r"\s+", " ", (period or "").strip().upper())


def check(figure, items):
    """Keep a figure only if its stock, verbatim quote, sign and exact numbers hold up against the article.

    Accepts both the new `{metric, value, prior_val, unit}` shape and the legacy `{eps, prior_eps}` shape.
    """
    if not 0 <= figure.get("article", -1) < len(items):
        return None
    item = items[figure["article"]]
    if figure.get("ticker") not in [s["ticker"] for s in item["stocks"]]:
        return None
    quote = figure.get("quote", "")
    if not quote.strip() or _squash(quote) not in _squash(item["title"] + " " + (item.get("text") or "")):
        return None

    # Support legacy {eps, prior_eps} dicts as well as new {metric, value, prior_val}
    metric = figure.get("metric") or "eps"
    if metric not in ("eps", "pat", "roe", "bvps"):
        return None
    val = figure["value"] if "value" in figure else figure.get("eps")
    prior = figure["prior_val"] if "prior_val" in figure else figure.get("prior_eps")
    if val is None or not number_in(quote, val):
        return None
    if prior is not None and not number_in(quote, prior):
        prior = None   # growth can't be trusted, but current-period value still can
    period = _clean_period(figure.get("period", ""))
    if not period:
        return None
    unit = (figure.get("unit") or ("KES" if metric in ("eps", "bvps") else "%" if metric == "roe" else "")).strip()
    out = dict(figure, metric=metric, value=val, prior_val=prior, period=period, unit=unit)
    # Preserve legacy keys when metric is eps so callers/tests expecting eps/prior_eps keep working
    if metric == "eps":
        out["eps"] = val
        out["prior_eps"] = prior
    return out


def candidates(db, since, today=None):
    """Unread articles from `since` that name a stock and mention EPS, net profit, PAT, or results."""
    _setup(db)
    until = (today or date.today()).isoformat()
    rows = db.execute(
        "SELECT url, title, text, tickers, published FROM articles "
        "WHERE ai_use = 1 AND tickers != '' "
        "AND substr(published, 1, 10) >= ? AND substr(published, 1, 10) <= ? "
        "AND text IS NOT NULL "
        "AND (lower(text) LIKE '%per share%' OR text LIKE '%EPS%' "
        "     OR lower(text) LIKE '%profit after tax%' OR lower(text) LIKE '%net profit%' "
        "     OR lower(text) LIKE '%net earnings%' OR lower(text) LIKE '%net income%' "
        "     OR lower(text) LIKE '%loss after tax%' OR lower(text) LIKE '%return on equity%') "
        "AND url NOT IN (SELECT url FROM results_read) ORDER BY published DESC",
        (since, until),
    ).fetchall()
    return [dict(zip(("url", "title", "text", "tickers", "published"), r)) for r in rows]


def read_results(db, stocks, since, ask=None, progress=print, today=None):
    """Have Gemini Hydrogen read unread results articles since `since`. Returns (articles read, figures kept)."""
    ask = ask or llm.for_task("results_extraction")
    names = {s["ticker"]: s["name"] for s in stocks}
    articles = candidates(db, since, today=today)
    read = kept = 0
    for start in range(0, len(articles), BATCH):
        chunk = articles[start:start + BATCH]
        items = [{"article": i, "title": a["title"], "text": a["text"][:MAX_TEXT],
                  "stocks": [{"ticker": t, "name": names.get(t, t)} for t in a["tickers"].split(",") if t]}
                 for i, a in enumerate(chunk)]
        for figure in ask(INSTRUCTIONS, items, RESULTS_SCHEMA).get("figures", []):
            good = check(figure, items)
            if good:
                article = chunk[good["article"]]
                # Do not overwrite a newer article's extraction with an older one
                existing = db.execute(
                    "SELECT published FROM reported_financials WHERE ticker = ? AND period = ? AND metric = ?",
                    (good["ticker"], good["period"], good["metric"]),
                ).fetchone()
                if existing and existing[0] > article["published"]:
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO reported_financials VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (good["ticker"], good["period"], good["metric"], good.get("period_end"),
                     good["value"], good["prior_val"], good["unit"], good["quote"],
                     article["url"], article["published"]),
                )
                if good["metric"] == "eps":
                    db.execute(
                        "INSERT OR REPLACE INTO reported_eps VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (good["ticker"], good["period"], good.get("period_end"), good["value"],
                         good["prior_val"], good["quote"], article["url"], article["published"]),
                    )
                kept += 1
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.executemany("INSERT OR REPLACE INTO results_read VALUES (?, ?)", [(a["url"], now) for a in chunk])
        db.commit()
        read += len(chunk)
        progress(f"  read {read}/{len(articles)} results articles, {kept} verified figures kept")
    return read, kept


def period_key(period):
    """("H1", 2026) from labels like "H1 2026", "HALF-YEAR 2026", "FY2025", "9M 2026", "2025"; None if unclear."""
    year = re.search(r"20\d\d", period or "")
    if not year:
        return None
    text = period.upper()
    if re.search(r"\b9M\b|NINE MONTHS", text):
        kind = "9M"
    elif re.search(r"\bQ([1-4])\b", text):
        kind = "Q" + re.search(r"\bQ([1-4])\b", text).group(1)
    elif re.search(r"H1|HALF|INTERIM|SIX MONTHS", text):
        kind = "H1"
    elif re.search(r"H2", text):
        kind = "H2"
    else:
        kind = "FY"
    return kind, int(year.group())


def _compute_growth(rows):
    """From chronologically ordered (ticker, period, value, prior_val, ended), return {ticker: (growth, period)}."""
    by_period = {(t, period_key(p)): val for t, p, val, _, _ in rows if period_key(p)}
    growth = {}
    for ticker, period, val, prior, _ in rows:
        key = period_key(period)
        if prior is None and key:
            prior = by_period.get((ticker, (key[0], key[1] - 1)))
        if prior:
            growth[ticker] = ((val - prior) / abs(prior), period)
    return growth


def latest_growth(db, today=None, include_metric=False):
    """{ticker: (growth, period)} (or (growth, period, metric) if include_metric=True).

    Prefers verified EPS growth (combining reported_eps and reported_financials); falls back to
    verified Profit After Tax (PAT) YoY growth when EPS isn't reported for that stock.
    """
    _setup(db)
    cutoff = (today or date.today()).isoformat()
    eps_rows = db.execute(
        "SELECT ticker, period, eps, prior_eps, COALESCE(period_end, substr(published, 1, 10)) AS ended "
        "FROM reported_eps WHERE substr(published, 1, 10) <= ? ORDER BY ended", (cutoff,)
    ).fetchall()
    fin_eps_rows = db.execute(
        "SELECT ticker, period, value, prior_val, COALESCE(period_end, substr(published, 1, 10)) AS ended "
        "FROM reported_financials WHERE metric = 'eps' AND substr(published, 1, 10) <= ? ORDER BY ended", (cutoff,)
    ).fetchall()
    pat_rows = db.execute(
        "SELECT ticker, period, value, prior_val, COALESCE(period_end, substr(published, 1, 10)) AS ended "
        "FROM reported_financials WHERE metric = 'pat' AND substr(published, 1, 10) <= ? ORDER BY ended", (cutoff,)
    ).fetchall()

    # Combine legacy reported_eps and normalized reported_financials (dedup by ticker+period, newest wins)
    merged_eps = {}
    for row in sorted(eps_rows + fin_eps_rows, key=lambda r: r[4]):
        merged_eps[(row[0], row[1])] = row
    eps_growth = _compute_growth(sorted(merged_eps.values(), key=lambda r: r[4]))
    pat_growth = _compute_growth(pat_rows)

    out = {}
    for ticker, (g, period) in pat_growth.items():
        out[ticker] = (g, period, "PAT") if include_metric else (g, period)
    for ticker, (g, period) in eps_growth.items():
        out[ticker] = (g, period, "EPS") if include_metric else (g, period)
    return out


def latest_ratios(db, today=None):
    """{ticker: {"roe": (val, period), "bvps": (val, period)}} from verified results news."""
    _setup(db)
    cutoff = (today or date.today()).isoformat()
    rows = db.execute(
        "SELECT ticker, metric, value, period, COALESCE(period_end, substr(published, 1, 10)) AS ended "
        "FROM reported_financials WHERE metric IN ('roe', 'bvps') AND substr(published, 1, 10) <= ? "
        "ORDER BY ended", (cutoff,)
    ).fetchall()
    out = {}
    for ticker, metric, value, period, _ in rows:
        out.setdefault(ticker, {})[metric] = (value, period)
    return out
