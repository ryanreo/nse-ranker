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
    ticker        TEXT NOT NULL,
    period        TEXT NOT NULL,      -- e.g. "FY2025", "H1 2026"
    metric        TEXT NOT NULL,      -- "eps" | "pat" | "roe" | "bvps"
    period_end    TEXT,
    value         REAL NOT NULL,
    prior_val     REAL,
    unit          TEXT NOT NULL DEFAULT '',   -- e.g. "KES", "KES_B", "KES_M", "%"
    quote         TEXT NOT NULL,
    url           TEXT NOT NULL,
    published     TEXT NOT NULL,
    yoy_pct       REAL,               -- verified YoY % growth fallback when prior_val isn't quoted
    growth_method TEXT,               -- "raw_pair" | "yoy_pct" | "single"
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
- yoy_pct: explicit year-on-year percentage change (e.g. 18.5 for "rose 18.5%", -12.0 for "fell 12%") ONLY if stated in the quote for this metric (negative for a decline), else null. Never return forecast percentages or percentage-point margin changes.
- unit: "KES" (for EPS/BVPS), "KES_B" (billions), "KES_M" (millions), "KES_K" (thousands), or "%" (for ROE).
- quote: one short passage copied verbatim from the article containing `value` (and `prior_val` or `yoy_pct` if given).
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
            "yoy_pct": {"type": ["number", "null"]},
            "unit": {"type": "string"},
            "quote": {"type": "string"},
        },
        "required": ["article", "ticker", "metric", "period", "value", "prior_val", "unit", "quote"],
    }}},
    "required": ["figures"],
}

# Kept for backward compatibility with older tests referencing EPS_SCHEMA
EPS_SCHEMA = RESULTS_SCHEMA

LOSS_WORDS = re.compile(r"\b(loss|losses|deficit|negative|slipped into red|net loss|loss per share)\b", re.I)
PCT_UP = re.compile(r"\b(rose|grew|jumped|surged|increased|climbed|up|higher|gained|expanded|lifted|soared|advanced|growth\s+of|rise\s+of|increase\s+of|jump\s+of)\b", re.I)
PCT_DOWN = re.compile(r"\b(fell|dropped|declined|slumped|shrank|decreased|down|lower|dipped|contracted|tumbled|plunged|drop\s+of|fall\s+of|decline\s+of|decrease\s+of)\b", re.I)
PCT_REJECT = re.compile(r"\b(percentage\s+points?|basis\s+points?|bps|margin|margins|forecast|projected|expected\s+to|guidance|quarter-on-quarter|qoq|compared\s+to\s+previous\s+quarter)\b", re.I)


def _setup(db):
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(reported_financials)")}
    if "yoy_pct" not in cols:
        db.execute("ALTER TABLE reported_financials ADD COLUMN yoy_pct REAL")
    if "growth_method" not in cols:
        db.execute("ALTER TABLE reported_financials ADD COLUMN growth_method TEXT")


def _squash(text):
    return re.sub(r"\s+", " ", text or "").strip().lower()


def number_in(text, value):
    """True only if `value` appears in `text` with matching exact numeric value AND token-bound sign.

    Fixes precision spoofing (`6.8` cannot verify `6.84`) and sign spoofing (unrelated hyphenated
    dates like `2026-06` cannot verify negative EPS; a negative value needs a minus sign/parentheses
    directly attached to the number or a loss cue near the token).
    """
    if value is None:
        return False
    src = text or ""
    target = abs(float(value))
    for m in re.finditer(r"(?<!\d)(\(?)(-?)(?:k?shs?\.?\s*)?(\d[\d,]*(?:\.\d+)?)(\)?)", src, re.I):
        open_p, minus, num_str, close_p = m.groups()
        # Reject standalone '-' inside a date like 2026-06-30
        if minus and m.start() > 0 and src[m.start() - 1].isdigit():
            minus = ""
        try:
            parsed = float(num_str.replace(",", ""))
        except ValueError:
            continue
        if abs(parsed - target) > 1e-6 * max(1.0, target):
            continue
        if value < 0:
            paren_neg = bool(open_p and close_p)
            # Check loss cue within 45 chars before or 25 chars after this token
            window = src[max(0, m.start() - 45):min(len(src), m.end() + 25)]
            if minus or paren_neg or LOSS_WORDS.search(window):
                return True
        else:
            # Reject matching a negative-marked token for a positive value
            paren_neg = bool(open_p and close_p)
            if minus or paren_neg:
                continue
            return True
    return False


def verify_yoy_pct(quote, yoy_pct, value):
    """Deterministic Python check for percentage-only YoY growth fallback (e.g. 'profit rose 18% to Sh45.8bn').

    Requires positive base (`value > 0`), exact percentage token in quote, matching directional cue,
    and no forecast/QoQ/percentage-point ambiguity. Returns cleaned float percentage or None.
    """
    if yoy_pct is None or value is None or value <= 0:
        return None
    src = quote or ""
    if PCT_REJECT.search(src):
        return None
    target = abs(float(yoy_pct))
    if target > 500:
        return None
    # Require explicit percentage token (%, percent, per cent, Kenyan 'pc')
    found_token = False
    for m in re.finditer(r"(-?\d[\d,]*(?:\.\d+)?)\s*(?:%|per\s*cent|percent|pc\b)", src, re.I):
        try:
            parsed = abs(float(m.group(1).replace(",", "")))
        except ValueError:
            continue
        if abs(parsed - target) <= 1e-4 * max(1.0, target):
            found_token = True
            break
    if not found_token:
        return None
    if yoy_pct > 0 and not PCT_UP.search(src):
        return None
    if yoy_pct < 0 and not PCT_DOWN.search(src):
        return None
    return float(yoy_pct)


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
    yoy_pct = None
    if prior is None and metric in ("eps", "pat") and figure.get("yoy_pct") is not None:
        yoy_pct = verify_yoy_pct(quote, figure.get("yoy_pct"), val)
    growth_method = "raw_pair" if prior is not None else ("yoy_pct" if yoy_pct is not None else "single")
    out = dict(figure, metric=metric, value=val, prior_val=prior, yoy_pct=yoy_pct,
               growth_method=growth_method, period=period, unit=unit)
    # Preserve legacy keys when metric is eps so callers/tests expecting eps/prior_eps keep working
    if metric == "eps":
        out["eps"] = val
        out["prior_eps"] = prior
    return out


def _select_results_text(title, summary, text):
    """Build up to MAX_TEXT chars focusing on sentences mentioning profit, EPS, or results."""
    full = " ".join(filter(None, [summary or "", text or ""])).strip()
    if len(full) <= MAX_TEXT:
        return full
    sents = re.split(r"(?<=[.!?])\s+", full)
    hits = [i for i, s in enumerate(sents)
            if re.search(r"(per share|\bEPS\b|profit|loss|earnings|dividend|return on equity|book value|PAT\b)", s, re.I)]
    if not hits:
        return full[:MAX_TEXT]
    picked, seen = [], set()
    for idx in hits:
        for j in range(max(0, idx - 1), min(len(sents), idx + 2)):
            if j not in seen:
                seen.add(j)
                picked.append(sents[j])
    snippet = " ".join(picked)
    return snippet[:MAX_TEXT] if snippet else full[:MAX_TEXT]


def candidates(db, since, today=None):
    """Unread articles from `since` that name a stock and mention EPS, net profit, PAT, or results."""
    _setup(db)
    until = (today or date.today()).isoformat()
    rows = db.execute(
        "SELECT url, title, summary, text, tickers, published FROM articles "
        "WHERE ai_use = 1 AND tickers != '' "
        "AND substr(published, 1, 10) >= ? AND substr(published, 1, 10) <= ? "
        "AND (COALESCE(text, '') != '' OR COALESCE(summary, '') != '') "
        "AND (lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%per share%' "
        "     OR (COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%EPS%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%profit after tax%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%net profit%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%net earnings%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%net income%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%loss after tax%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%after-tax profit%' "
        "     OR lower(COALESCE(title,'') || ' ' || COALESCE(summary,'') || ' ' || COALESCE(text,'')) LIKE '%return on equity%') "
        "AND url NOT IN (SELECT url FROM results_read) ORDER BY published DESC",
        (since, until),
    ).fetchall()
    return [dict(zip(("url", "title", "summary", "text", "tickers", "published"), r)) for r in rows]


def read_results(db, stocks, since, ask=None, progress=print, today=None):
    """Have Gemini Hydrogen read unread results articles since `since`. Returns (articles read, figures kept)."""
    ask = ask or llm.for_task("results_extraction")
    names = {s["ticker"]: s["name"] for s in stocks}
    articles = candidates(db, since, today=today)
    read = kept = 0
    for start in range(0, len(articles), BATCH):
        chunk = articles[start:start + BATCH]
        items = [{"article": i, "title": a["title"],
                  "text": _select_results_text(a["title"], a.get("summary"), a.get("text")),
                  "stocks": [{"ticker": t, "name": names.get(t, t)} for t in a["tickers"].split(",") if t]}
                 for i, a in enumerate(chunk)]
        for figure in ask(INSTRUCTIONS, items, RESULTS_SCHEMA).get("figures", []):
            good = check(figure, items)
            if good:
                article = chunk[good["article"]]
                # Do not overwrite a newer article's extraction with an older one
                existing = db.execute(
                    "SELECT published, prior_val FROM reported_financials WHERE ticker = ? AND period = ? AND metric = ?",
                    (good["ticker"], good["period"], good["metric"]),
                ).fetchone()
                if existing and existing[0] > article["published"] and (existing[1] is not None or good["prior_val"] is None):
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO reported_financials "
                    "(ticker, period, metric, period_end, value, prior_val, unit, quote, url, published, yoy_pct, growth_method) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (good["ticker"], good["period"], good["metric"], good.get("period_end"),
                     good["value"], good["prior_val"], good["unit"], good["quote"],
                     article["url"], article["published"], good.get("yoy_pct"), good.get("growth_method")),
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
    if re.search(r"\b9M\b|NINE MONTHS?", text):
        kind = "9M"
    elif re.search(r"\bQ([1-4])\b", text):
        kind = "Q" + re.search(r"\bQ([1-4])\b", text).group(1)
    elif re.search(r"H1|HALF|INTERIM|SIX MONTHS?", text):
        kind = "H1"
    elif re.search(r"H2", text):
        kind = "H2"
    else:
        kind = "FY"
    return kind, int(year.group())


_PERIOD_ORDER = {"Q1": 1, "H1": 2, "Q2": 2, "9M": 3, "Q3": 3, "H2": 4, "Q4": 4, "FY": 4}


def _period_rank(period, ended):
    pk = period_key(period)
    if pk:
        kind, yr = pk
        return (yr, _PERIOD_ORDER.get(kind, 0), ended or "")
    return (0, 0, ended or "")


def _is_legacy_snapshot(prior_val, url, quote):
    return (
        prior_val == 1.0
        and ((url or "").startswith("netlify") or "netlify" in (quote or "").lower() or (quote or "").startswith("Hydrated"))
    )


def _compute_growth(rows):
    """From rows of (ticker, period, value, prior_val, ended, unit, yoy_pct, url, quote, metric),
    return list of candidate tuples per ticker with unit-safe cross-article pairing.
    """
    # Unit-safe cross-article lookup: (ticker, period_key, norm_unit) -> value
    by_period = {}
    for t, p, val, _, _, unit, _, url, quote, _ in rows:
        pk = period_key(p)
        if pk and not _is_legacy_snapshot(None, url, quote):
            by_period[(t, pk, (unit or "").upper())] = val

    candidates_out = []
    for ticker, period, val, prior, ended, unit, yoy_pct, url, quote, metric in rows:
        legacy = _is_legacy_snapshot(prior, url, quote)
        pk = period_key(period)
        method_rank = 0
        g = None
        if prior is not None and prior != 0:
            g = (val - prior) / abs(prior)
            method_rank = 2
        elif pk:
            prev_val = by_period.get((ticker, (pk[0], pk[1] - 1), (unit or "").upper()))
            if prev_val:
                g = (val - prev_val) / abs(prev_val)
                method_rank = 2
        if g is None and yoy_pct is not None:
            g = float(yoy_pct) / 100.0
            method_rank = 1
        if g is not None:
            # Sort priority: verified over legacy -> newest reporting period -> EPS over PAT -> raw pair over yoy_pct
            score_key = (
                0 if legacy else 1,
                _period_rank(period, ended),
                1 if metric == "EPS" else 0,
                method_rank,
            )
            candidates_out.append((ticker, score_key, g, period, metric))
    return candidates_out


def latest_growth(db, today=None, include_metric=False):
    """{ticker: (growth, period)} (or (growth, period, metric) if include_metric=True).

    Prefers verified extractions over legacy snapshot ratios, newest reporting period over older
    periods, EPS over PAT within the same period, and exact raw pairs over percentage-only fallbacks.
    """
    _setup(db)
    cutoff = (today or date.today()).isoformat()
    eps_rows = [
        (t, p, v, pv, e, "KES", None, u, q, "EPS")
        for t, p, v, pv, e, u, q in db.execute(
            "SELECT ticker, period, eps, prior_eps, COALESCE(period_end, substr(published, 1, 10)) AS ended, "
            "url, quote FROM reported_eps WHERE substr(published, 1, 10) <= ? ORDER BY ended", (cutoff,)
        ).fetchall()
    ]
    fin_rows = [
        (t, p, v, pv, e, unit, yp, u, q, m.upper())
        for t, p, m, v, pv, e, unit, yp, u, q in db.execute(
            "SELECT ticker, period, metric, value, prior_val, COALESCE(period_end, substr(published, 1, 10)) AS ended, "
            "unit, yoy_pct, url, quote FROM reported_financials "
            "WHERE metric IN ('eps', 'pat') AND substr(published, 1, 10) <= ? ORDER BY ended", (cutoff,)
        ).fetchall()
    ]

    best = {}
    for ticker, score_key, g, period, metric in _compute_growth(eps_rows + fin_rows):
        if ticker not in best or score_key > best[ticker][0]:
            best[ticker] = (score_key, g, period, metric)

    return {
        ticker: (g, period, metric) if include_metric else (g, period)
        for ticker, (_, g, period, metric) in best.items()
    }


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
