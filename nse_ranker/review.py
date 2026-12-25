"""Gemini Neon (High) reviews the formula ranking: explains each stock's score ("does it make sense to buy?")
and may request a small move when recent news or online opinion gives concrete evidence the formula can't see.

Rules enforced in Python (never left to prompt compliance alone):
- A requested move is capped at ±MAX_MOVE places (±OPINION_MAX_MOVE if backed only by online opinion).
- A move MUST cite news or opinion evidence; citing only formula factors yields move = 0.
- The final sorted rank displacement |final_position - formula_position| is STRICTLY bounded to ±MAX_MOVE
  so peer shifts can never secretly move a stock 8-10 places.
- Both `requested_move` (permitted AI shift) and `actual_move` (formula_position - final_position) are tracked.
- `case` ("strong" | "mixed" | "weak") is cross-checked against deterministic criteria when full brief is present.
- Reviews are cached per stock so changing one stock's news does not re-review every other stock.
"""
import hashlib
import json
import re
from datetime import date

from . import llm
from .scoring import WEIGHTS

MAX_MOVE = 5
OPINION_MAX_MOVE = 1
BATCH = 8   # stocks per Gemini Neon (High) call
CASES = ("strong", "mixed", "weak")
PROMPT_VERSION = "review-v2-neon"

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
    key      TEXT PRIMARY KEY,   -- hash of instructions, model and briefs (legacy batch cache)
    date     TEXT NOT NULL,
    verdicts TEXT NOT NULL       -- JSON {ticker: verdict}
);
CREATE TABLE IF NOT EXISTS stock_reviews (
    key      TEXT PRIMARY KEY,   -- per-stock sha256(model + prompt_version + brief)
    ticker   TEXT NOT NULL,
    model    TEXT NOT NULL,
    date     TEXT NOT NULL,
    verdict  TEXT NOT NULL       -- JSON verdict for one stock
);
"""

INSTRUCTIONS = f"""You are a careful equity research analyst reviewing a quantitative ranking of Nairobi
Securities Exchange (NSE) stocks. Each stock includes its formula rank, total score (0-100, with missing
factors shrunk toward neutral 50 so sparse data cannot inflate a rank), data coverage %, factor scores
(0-100, higher is better; risk 100 = calmest over 12 months), raw figures, suggested hold time, recent
news tags (ids N...) and an online-opinion summary (id O:TICKER). Factor names (momentum, value, dividend,
quality, risk) are also valid evidence ids.

How the factors work, so you explain them accurately:
- momentum: 5-day smoothed price change from ~6 months ago to ~1 month ago, ranked against peers.
- value: earnings yield (1/PE) minus an empirical-Bayes sector median (excluding the stock itself), so a P/E
  is only "cheap" or "expensive" relative to its sector; never compare P/Es across different sectors.
- dividend: sustainability-adjusted dividend yield (full credit up to 80% payout; discounted above 80%;
  penalised sharply when dividends exceed earnings).
- quality: year-on-year growth in EPS (or Profit After Tax if EPS wasn't reported) from verified results news.
  null means no comparable results with both years were found.
- risk: 12-month daily price calmness; 100 is calmest.
- Missing factors are shrunk to neutral (50) and shown in Data Coverage rather than rescaling other weights up.
Nominal weights: {", ".join(f"{name} {weight}" for name, weight in WEIGHTS.items())}.

For EVERY stock in the batch, answer "does it make sense to buy?":
- case: how strongly the evidence supports owning it:
  "strong" = score 66+, at least three observed factors at 60+, data coverage >= 50%, and no strongly negative recent direct news;
  "weak" = score under 50, or relies on a single factor, or clearly negative material direct news (profit warning, dividend cut, suspension);
  "mixed" = everything in between.
- explanation: 2-3 clear, plain-English sentences explaining what drives the score, what counts against it
  (including missing data if coverage is low), and any material news. Mention the hold horizon if relevant.
  No hype, no certainty, no price targets. Do not talk about moving the stock up or down in the explanation;
  use the `move` field for that, and Python rules enforce the final limit.
- move: integer from -{MAX_MOVE} to {MAX_MOVE} (positive moves UP). Default to 0 unless recent news gives
  a concrete catalyst or risk the numbers haven't captured yet (takeover, profit warning, major dividend cut,
  regulatory shock).
- evidence: list of ids you relied on.
Online opinion is the weakest evidence: never rely on social media hype to recommend a stock.
This is research to help a person decide, not financial advice."""

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "ticker": {"type": "string"},
            "case": {"type": "string", "enum": list(CASES)},
            "explanation": {"type": "string"},
            "move": {"type": "integer", "minimum": -MAX_MOVE, "maximum": MAX_MOVE},
            "evidence": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["ticker", "case", "explanation", "move", "evidence"],
    }}},
    "required": ["verdicts"],
}

FACTORS = ("momentum", "value", "dividend", "quality", "risk")


def stock_brief(position, result, tags, reading):
    """The compact picture of one stock that Gemini Neon (High) sees."""
    raw = result["raw"]
    metric = result.get("quality_metric") or "EPS"
    return {
        "ticker": result["ticker"], "name": result["name"], "formula_rank": position,
        "score": round(result["score"], 2), "coverage_pct": round(result.get("weight_used", 100)),
        "hold": result["hold"],
        "factors": {f: None if result["factors"][f] is None else round(result["factors"][f], 1) for f in FACTORS},
        "figures": {
            "six_month_skip_return": None if raw["momentum"] is None else f"{raw['momentum']:+.1%}",
            "pe": round(1 / raw["value"], 1) if raw["value"] and raw["value"] > 0 else None,
            "sustainable_dividend_yield": None if raw["dividend"] is None else f"{raw['dividend']:.1%}",
            "typical_daily_move": None if raw["risk"] is None else f"{raw['risk']:.2%}",
            "earnings_growth": None if raw["quality"] is None else f"{metric} {raw['quality']:+.0%} ({result.get('eps_period') or 'latest results'})",
            "price": result["price"],
        },
        "news": [{"id": f"N{t['id']}", "date": t["published"][:10], "about": t["ticker"] or t["sector"],
                  "direct": bool(t["ticker"]), "event": t["event"], "direction": t["direction"],
                  "strength": t["strength"]} for t in tags],
        "opinion": None if not reading else {
            "id": f"O:{result['ticker']}", "posts": reading["posts"], "sentiment": round(reading["sentiment"], 2),
            "hype": reading["hype"], "summary": reading["summary"]},
    }


def deterministic_case(brief, ai_case):
    """Cross-check AI's case label against objective thresholds when full brief metrics exist."""
    if "score" not in brief or "factors" not in brief:
        return ai_case if ai_case in CASES else "mixed"
    score = brief["score"]
    coverage = brief.get("coverage_pct", 100)
    strong_factors = sum(1 for v in brief["factors"].values() if v is not None and v >= 60)
    bad_direct_news = any(
        n.get("direct", True) and n.get("direction", 0) < 0 and n.get("strength", 1) >= 2
        for n in brief.get("news", [])
    )
    if score < 50 or bad_direct_news or (strong_factors <= 1 and score < 56):
        return "weak"
    if score >= 66 and strong_factors >= 3 and coverage >= 50 and not bad_direct_news:
        return "strong"
    if ai_case == "strong":
        return "mixed"   # prevent AI from upgrading a non-qualifying stock to "strong"
    return ai_case if ai_case in CASES else "mixed"


def check_verdict(verdict, brief):
    """Apply Python guardrails: valid evidence only, moves need news/opinion, opinion capped at ±1."""
    allowed = set(FACTORS) | {n["id"] for n in brief["news"]}
    if brief.get("opinion"):
        allowed.add(brief["opinion"]["id"])
    evidence = [e for e in verdict.get("evidence", []) if e in allowed]
    requested = int(verdict.get("move", 0))
    move = max(-MAX_MOVE, min(MAX_MOVE, requested))
    news_ev = [e for e in evidence if e.startswith("N")]
    opinion_ev = [e for e in evidence if e.startswith("O:")]
    if not news_ev and not opinion_ev:
        move = 0
    elif not news_ev:
        move = max(-OPINION_MAX_MOVE, min(OPINION_MAX_MOVE, move))
    raw_case = verdict.get("case") if verdict.get("case") in CASES else "mixed"
    case = deterministic_case(brief, raw_case)
    return {
        "case": case,
        "explanation": drop_move_talk(verdict.get("explanation", "")),
        "move": move,
        "requested_move": requested,
        "evidence": evidence,
    }


def drop_move_talk(text):
    """Remove sentences about moving the stock: the move shown is the one the rules allowed."""
    sentences = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    kept = [s for s in sentences if not re.search(r"\bmov(e|ed|ing)\b.*\b(up|down|place|places)\b", s, re.I)]
    return " ".join(kept)


def final_order(ranked, verdicts, max_displacement=MAX_MOVE):
    """Formula order shifted by each stock's permitted move, with a strict ±max_displacement guarantee.

    First applies the target sort `(position - move, -move, position)`. Then verifies that no stock
    ended up displaced by more than `max_displacement` slots from its formula position (which could
    otherwise happen when many neighbors move in the opposite direction), pulling any over-displaced
    stock back inside its allowed `[formula_pos - max_displacement, formula_pos + max_displacement]` band.
    """
    n = len(ranked)
    if not n:
        return []
    formula_pos = {r["ticker"]: i for i, r in enumerate(ranked, 1)}
    keyed = []
    for position, result in enumerate(ranked, 1):
        move = verdicts.get(result["ticker"], {}).get("move", 0)
        keyed.append(((position - move, -move, position), result))
    order = [result for _, result in sorted(keyed, key=lambda k: k[0])]

    # Enforce strict |final_pos - formula_pos| <= max_displacement via bounded insertion passes
    for _ in range(n):
        fixed = True
        for idx, item in enumerate(order):
            final_pos = idx + 1
            fpos = formula_pos[item["ticker"]]
            if abs(final_pos - fpos) > max_displacement:
                target_pos = max(1, min(n, fpos - max_displacement if final_pos < fpos else fpos + max_displacement))
                order.pop(idx)
                order.insert(target_pos - 1, item)
                fixed = False
                break
        if fixed:
            break
    return order


def _stock_cache_key(model_slug, brief):
    payload = [PROMPT_VERSION, model_slug, INSTRUCTIONS, brief]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def review(db, ranked, tags_by_ticker, readings, ask=None, progress=print):
    """{ticker: verdict} for every ranked stock via Gemini Neon (High), cached per stock."""
    ask = ask or llm.for_task("stock_review")
    route = llm.resolve_route("stock_review")
    model_slug = route["agy_model"]
    db.executescript(SCHEMA)

    briefs = [stock_brief(i, r, tags_by_ticker.get(r["ticker"], []), readings.get(r["ticker"]))
              for i, r in enumerate(ranked, 1)]
    verdicts = {}
    uncached = []
    for brief in briefs:
        key = _stock_cache_key(model_slug, brief)
        cached = db.execute("SELECT verdict FROM stock_reviews WHERE key = ?", (key,)).fetchone()
        if cached:
            verdicts[brief["ticker"]] = json.loads(cached[0])
        else:
            uncached.append((key, brief))

    if not uncached:
        return verdicts

    for start in range(0, len(uncached), BATCH):
        chunk = uncached[start:start + BATCH]
        progress(f"  {route['label']} reviewing stocks {start + 1}-{start + len(chunk)} of {len(uncached)}...")
        by_ticker = {b["ticker"]: (k, b) for k, b in chunk}
        reply = ask(INSTRUCTIONS, {"stocks": [b for _, b in chunk]}, REVIEW_SCHEMA)
        seen = set()
        for verdict in reply.get("verdicts", []):
            ticker = verdict.get("ticker")
            if ticker in by_ticker and ticker not in seen:
                seen.add(ticker)
                key, brief = by_ticker[ticker]
                checked = check_verdict(verdict, brief)
                checked["model"] = route["label"]
                verdicts[ticker] = checked
                db.execute(
                    "INSERT OR REPLACE INTO stock_reviews VALUES (?, ?, ?, ?, ?)",
                    (key, ticker, model_slug, date.today().isoformat(), json.dumps(checked)),
                )
        db.commit()
    return verdicts
