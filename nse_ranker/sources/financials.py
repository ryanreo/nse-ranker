"""Deterministic (non-AI) extractor of official NSE issuer financial highlights from AfricanFinancials.

Honors AfricanFinancials' robots.txt Content-Signal (`search=yes, ai-train=no, use=reference`):
- No prose from AfricanFinancials is ever sent to any AI/LLM model.
- Only structured numerical facts (FY EPS, FY DPS / verified zero dividend, and comparable YoY
  EPS/PAT growth) are parsed deterministically in Python with exact verbatim quote & reference URL.
"""
import html as hmod
import re
from datetime import date

from .. import results as results_mod
from .. import store, web

BASE = "https://africanfinancials.com"
REQUEST_DELAY = 1.2

# Watchlist ticker -> AfricanFinancials company slug where different from ke-<ticker>
SLUGS = {
    "HFCB": "ke-hfck",
    "AMAC": "ke-orch",
    "SMER": "ke-sameer",
}

_CUR = r"(?:k?shs?\.?|kes|ksh\.?|shs?\.?)"
_NUM = r"\d[\d,]*(?:\.\d+)?"
_UNIT = r"(billion|bn|million|mn|m\b|b\b)"
_SCALE = {"billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mn": 1e6, "m": 1e6}


def slug_for(ticker):
    return SLUGS.get(ticker.upper(), f"ke-{ticker.lower()}")


def _blocks(page_html):
    """Extract cleaned <p> and <li> text blocks from an AfricanFinancials document page."""
    clean = re.sub(r"<(script|style|nav|footer|header)[^>]*>.*?</\1>", " ", page_html, flags=re.S | re.I)
    out = []
    for raw in re.findall(r"<(?:p|li)[^>]*>(.*?)</(?:p|li)>", clean, re.S | re.I):
        text = re.sub(r"\s+", " ", hmod.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()
        if not (15 <= len(text) <= 1400):
            continue
        # Skip cross-linked related announcement/article lists at the bottom of the page
        if text.startswith(("Corporate announcement", "Articles ", "Share Price", "Sign up", "Subscribe")):
            continue
        out.append(text)
    return out


def _doc_period(doc_url):
    """Infer ('FY2026', '2026-12-31', is_annual) from a document slug like ke-kplc-2026-ab-00."""
    m = re.search(r"-(202\d)-(ab|ar|pr|ir|ps)-(00|hy|q[1-4]|9m)/?$", doc_url, re.I)
    if not m:
        return None, None, False
    yr, _, span = m.group(1), m.group(2).lower(), m.group(3).lower()
    if span == "00":
        return f"FY{yr}", f"{yr}-12-31", True
    if span == "hy":
        return f"H1 {yr}", f"{yr}-06-30", False
    if span in ("q3", "9m"):
        return f"9M {yr}", f"{yr}-09-30", False
    return f"{span.upper()} {yr}", f"{yr}-03-31", False


def _body_fiscal_year(blocks):
    """Return the most recent reporting year explicitly named in 'year/months/period ended ... 20XX' text.

    Guards against AfricanFinancials occasionally filing an older 2020/2023/2024 abridged PDF under
    a `-2025-ab-00` slug. Returns int year or None if not stated.
    """
    joined = " ".join(blocks)
    hits = [
        int(y) for y in re.findall(
            r"(?:financial\s+year|year|nine\s+months?|six\s+months?|half[- ]year|three\s+months?|period)\s+"
            r"ended[^.\n]{0,45}?(20[12]\d)\b",
            joined, re.I,
        )
    ]
    if hits:
        return max(hits)
    # Fallback: check explicit prior-year comparison ("in 2019", "from ... in 2022") implying report year = prior + 1
    prior_hits = [
        int(y) + 1 for y in re.findall(
            r"(?:down|up|compared\s+to|from)\s+[^.\n]{0,45}?\bin\s+(20[12]\d)\b",
            joined, re.I,
        )
    ]
    return max(prior_hits) if prior_hits else None


def _slug_matches_body(doc_url, blocks):
    """True unless the document body explicitly declares a fiscal year older than the URL slug."""
    m = re.search(r"-(202\d)-", doc_url)
    if not m:
        return True
    slug_yr = int(m.group(1))
    body_yr = _body_fiscal_year(blocks)
    return body_yr is None or body_yr >= slug_yr
def _doc_published(page_html, default_date):
    m = re.search(r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})', page_html) or \
        re.search(r'article:published_time["\'][^>]*content=["\'](\d{4}-\d{2}-\d{2})', page_html, re.I)
    return m.group(1) if m else default_date


def discover_docs(company_html, slug):
    """Return (annual_docs, interim_docs) from a company page, newest & cleanest first."""
    pat = re.compile(rf"https://africanfinancials\.com/document/{re.escape(slug)}-202[56]-[a-z0-9-]+/", re.I)
    seen = list(dict.fromkeys(pat.findall(company_html)))
    # Rank preference: year desc, then audited annual (-ar-00) > abridged (-ab-00) > press release (-pr-00)
    def annual_key(u):
        yr = int(re.search(r"-(202\d)-", u).group(1))
        kind_rank = 3 if "-ar-00" in u else 2 if "-ab-00" in u else 1 if "-pr-00" in u else 0
        return (yr, kind_rank)

    def interim_key(u):
        yr = int(re.search(r"-(202\d)-", u).group(1))
        span_rank = 3 if ("-q3" in u or "-9m" in u) else 2 if "-hy" in u else 1
        kind_rank = 2 if "-pr-" in u else 1
        return (yr, span_rank, kind_rank)

    annual = sorted([u for u in seen if re.search(r"-(ab|pr|ar)-00/$", u, re.I)], key=annual_key, reverse=True)
    interim = sorted([u for u in seen if re.search(r"-(pr|ir)-(q3|9m|hy)/$", u, re.I)], key=interim_key, reverse=True)
    return annual, interim


def _f(num_str):
    return float(num_str.replace(",", ""))


def _sentences(blocks):
    for b in blocks:
        for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", b):
            s = s.strip()
            if s:
                yield s


def extract_eps(blocks):
    """Deterministically extract (eps, prior_eps, yoy_pct, quote) from document blocks."""
    for sent in _sentences(blocks):
        if not re.search(r"(?:earnings|loss)\s+per\s+share|\bEPS\b", sent, re.I):
            continue
        low = sent.lower()
        # Skip forward-looking / target sentences
        if re.search(r"\b(forecast|projected|expected\s+to|target|estimate)\b", low):
            continue

        # Pattern 1: "from KShs.12.54 to KShs.12.81" (prior first, current second)
        m = re.search(
            rf"(earnings|loss)\s+per\s+share.{{0,65}}?\bfrom\s+(?:a\s+loss\s+of\s+)?{_CUR}?\s*(\(?-?{_NUM}\)?)"
            rf"\s+to\s+(?:a\s+loss\s+of\s+)?{_CUR}?\s*(\(?-?{_NUM}\)?)",
            sent, re.I,
        )
        if m:
            lead = m.group(1).lower()
            p_raw, c_raw = m.group(2), m.group(3)
            prior = _f(p_raw.strip("()"))
            curr = _f(c_raw.strip("()"))
            head, tail = m.group(0).lower().split("to", 1)
            if p_raw.startswith("(") or "loss of" in head or (lead == "loss" and prior > 0):
                prior = -abs(prior)
            if c_raw.startswith("(") or "loss of" in tail or (lead == "loss" and curr > 0 and "profit" not in tail):
                curr = -abs(curr)
            if abs(curr) <= 500 and abs(prior) <= 500:
                return curr, prior, None, sent

        # Pattern 2: "increased/rose/fell/improved to Shs 3.27, up from Shs 1.73" or "from the loss per share of Shs (6.72)"
        m = re.search(
            rf"(earnings|loss)\s+per\s+share(?:\s*\(EPS\))?.{{0,75}}?(?:to|was|of|at)\s+(?:a\s+loss\s+of\s+)?{_CUR}\s*(\(?-?{_NUM}\)?)"
            rf".{{0,70}}?(?:from(?:\s+the)?|compared\s+to|against|versus|vs\.?|\(202\d:)\s*(?:a\s+|restated\s+)?(?:loss(?:\s+per\s+share)?\s+of\s+)?{_CUR}?\s*(\(?-?{_NUM}\)?)",
            sent, re.I,
        )
        if m:
            lead = m.group(1).lower()
            c_raw, p_raw = m.group(2), m.group(3)
            curr = _f(c_raw.strip("()"))
            prior = _f(p_raw.strip("()"))
            seg = m.group(0).lower()
            idx_c = seg.find(c_raw.lower())
            before_c = seg[:idx_c]
            after_c = seg[idx_c + len(c_raw):]
            if c_raw.startswith("(") or lead == "loss" or "loss of" in before_c:
                curr = -abs(curr)
            if p_raw.startswith("(") or "loss" in after_c:
                prior = -abs(prior)
            elif lead == "loss" and "profit" not in seg and prior > 0:
                prior = -abs(prior)
            if abs(curr) <= 500 and abs(prior) <= 500:
                return curr, prior, None, sent

        # Pattern 3: single EPS statement (sign strictly bound before the matched number)
        m = re.search(
            rf"(earnings|loss)\s+per\s+share(?:\s*\(EPS\))?[^.\n]{{0,55}}?(?:was|of|at|to|stood\s+at|reached|improved\s+to)\s+(?:a\s+loss\s+of\s+)?{_CUR}\s*(\(?-?{_NUM}\)?)",
            sent, re.I,
        )
        if m:
            lead, c_raw = m.group(1).lower(), m.group(2)
            curr = _f(c_raw.strip("()"))
            if c_raw.startswith("(") or lead == "loss" or "loss of" in m.group(0).lower():
                curr = -abs(curr)
            if abs(curr) <= 500:
                # Look for YoY % in the same sentence
                pm = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(?:%|per\s*cent|percent|pc\b)", sent, re.I)
                yoy = None
                if pm:
                    val_p = _f(pm.group(1))
                    if results_mod.PCT_UP.search(sent):
                        yoy = results_mod.verify_yoy_pct(sent, val_p, curr)
                    elif results_mod.PCT_DOWN.search(sent):
                        yoy = results_mod.verify_yoy_pct(sent, -val_p, curr)
                return curr, None, yoy, sent

    # Fallback: check multi-sentence paragraph where sentence 1 has EPS and sentence 2 has "from Ksh X"
    for b in blocks:
        if not re.search(r"(?:earnings|loss)\s+per\s+share|\bEPS\b", b, re.I):
            continue
        m = re.search(
            rf"(?:earnings|loss)\s+per\s+share[^.!]{{0,60}}?(?:was|of|at|to)\s+{_CUR}\s*(-?{_NUM})"
            rf".{{0,120}}?(?:increase|decrease|up|down|compared|from)\s+(?:from\s+)?{_CUR}\s*(-?{_NUM})",
            b, re.I,
        )
        if m:
            curr, prior = _f(m.group(1)), _f(m.group(2))
            if abs(curr) <= 500 and abs(prior) <= 500:
                return curr, prior, None, b[:400]
    return None, None, None, None


def extract_dps(blocks):
    """Deterministically extract (dps, quote) for an annual document.

    Returns (0.0, quote) ONLY when the document explicitly states no dividend was declared/recommended
    for the full year (and no interim dividend was paid). Returns (None, None) when unclear.
    """
    full_text = " ".join(blocks)
    has_interim_paid = re.search(
        rf"interim\s+dividend\s+(?:of\s+)?{_CUR}\s*({_NUM})", full_text, re.I
    )

    # 1. Explicit total dividend for the year
    for sent in _sentences(blocks):
        if "dividend" not in sent.lower():
            continue
        m = re.search(
            rf"total\s+(?:annual\s+)?dividend(?:\s+for\s+the\s+year)?(?:\s+payout)?\s*(?:of|to|at|reaching|stands\s+at|amounts\s+to|:)\s*{_CUR}\s*({_NUM})",
            sent, re.I,
        )
        if m:
            d = _f(m.group(1))
            if 0 < d <= 250:
                return d, sent

    # 2. Explicit final + interim in same block/document
    final_m = re.search(
        rf"(?:final|first\s+and\s+final)\s+dividend\s+(?:of\s+)?{_CUR}\s*({_NUM})\s*(?:per\s+(?:ordinary\s+)?share)?",
        full_text, re.I,
    )
    if final_m:
        final_d = _f(final_m.group(1))
        if 0 < final_d <= 250:
            if has_interim_paid and "first and final" not in final_m.group(0).lower():
                inter_d = _f(has_interim_paid.group(1))
                if 0 < inter_d <= 250 and abs(inter_d - final_d) >= 0:
                    total = round(final_d + inter_d, 4)
                    if total <= 250:
                        return total, f"{has_interim_paid.group(0)}; {final_m.group(0)}"
            return final_d, final_m.group(0)

    # 3. Verified zero dividend for the full year (only if no interim dividend was paid!)
    if not has_interim_paid:
        for sent in _sentences(blocks):
            low = sent.lower()
            if "dividend" not in low:
                continue
            if re.search(
                r"(?:does\s+not|did\s+not|has\s+not|have\s+not|do\s+not)\s+recommend(?:ed)?\s+(?:the\s+)?payment\s+of\s+(?:a|any|a\s+final)\s+dividend"
                r"|no\s+(?:final\s+)?dividend\s+(?:was|has\s+been|is)\s+(?:declared|recommended|proposed|paid)"
                r"|dividend\s*:\s*(?:nil|none|zero|0(?:\.0+)?)\b",
                low,
            ):
                return 0.0, sent

    # 4. Generic single dividend per share statement
    for sent in _sentences(blocks):
        if "dividend" not in sent.lower():
            continue
        if re.search(r"\b(prior|previous|202[0-4]|compared)\b", sent.lower()):
            # Prefer sentences without ambiguity; still match explicit "dividend of KSh X per share"
            pass
        m = re.search(
            rf"(?:recommended|proposed|declared|approved)\s+(?:a\s+)?(?:total\s+)?dividend\s+of\s+{_CUR}\s*({_NUM})\s+per\s+(?:ordinary\s+)?share",
            sent, re.I,
        )
        if m:
            d = _f(m.group(1))
            if 0 < d <= 250:
                return d, sent

    return None, None


def extract_pat_growth(blocks):
    """Deterministically extract (pat_kes_m, prior_kes_m, yoy_pct, quote) from Profit After Tax statements.

    Normalizes both billions and millions to KES millions so cross-unit sentences like
    'Ksh 1.42 billion, up from Ksh 524.7 million' compute exact YoY growth cleanly.
    """
    for sent in _sentences(blocks):
        low = sent.lower()
        if not re.search(r"(?:profit|net\s+profit|net\s+earnings|net\s+income|loss)\s*(?:after\s+tax)?", low):
            continue
        if not re.search(r"(?:profit\s+after\s+tax|after[- ]tax\s+profit|net\s+profit|net\s+earnings|loss\s+after\s+tax|net\s+loss)", low):
            continue
        if re.search(r"\b(forecast|projected|expected\s+to|target|pre[- ]tax|before\s+tax)\b", low) and "after tax" not in low and "net profit" not in low:
            continue
        is_loss = bool(re.search(r"\b(?:net\s+loss|loss\s+after\s+tax)\b", low))

        # Pattern 1: "to Ksh 1.42 billion ... from Ksh 524.7 million" or "(2024: KShs 1,055 million)"
        m = re.search(
            rf"(?:profit\s+after\s+tax|after[- ]tax\s+profit|net\s+profit|net\s+earnings|loss\s+after\s+tax|net\s+loss)"
            rf".{{0,75}}?(?:to|at|of|stood\s+at|reached)\s+{_CUR}\s*({_NUM})\s*{_UNIT}"
            rf".{{0,55}}?(?:from|compared\s+to|against|versus|vs\.?|\(202\d:\s*)\s*{_CUR}?\s*({_NUM})\s*{_UNIT}",
            sent, re.I,
        )
        if m:
            v1 = _f(m.group(1)) * _SCALE[m.group(2).lower()] / 1e6
            v2 = _f(m.group(3)) * _SCALE[m.group(4).lower()] / 1e6
            if is_loss:
                v1 = -abs(v1)
            if v2 > 0:
                return round(v1, 3), round(v2, 3), None, sent

        # Pattern 2: "from Ksh 27.0 billion to Ksh 32.5 billion"
        m = re.search(
            rf"(?:profit\s+after\s+tax|after[- ]tax\s+profit|net\s+profit|net\s+earnings)"
            rf".{{0,65}}?\bfrom\s+{_CUR}\s*({_NUM})\s*{_UNIT}\s+to\s+{_CUR}\s*({_NUM})\s*{_UNIT}",
            sent, re.I,
        )
        if m:
            prior = _f(m.group(1)) * _SCALE[m.group(2).lower()] / 1e6
            curr = _f(m.group(3)) * _SCALE[m.group(4).lower()] / 1e6
            if prior > 0:
                return round(curr, 3), round(prior, 3), None, sent

        # Pattern 3: percentage-only YoY on PAT ("Profit after tax increased by 2.13%")
        m_pct = re.search(
            rf"(?:profit\s+after\s+tax|after[- ]tax\s+profit|net\s+profit|net\s+earnings).{{0,60}}?"
            rf"(\d[\d,]*(?:\.\d+)?)\s*(?:%|per\s*cent|percent|pc\b)",
            sent, re.I,
        )
        if m_pct and not is_loss:
            pct = _f(m_pct.group(1))
            if results_mod.PCT_UP.search(sent):
                v = results_mod.verify_yoy_pct(sent, pct, 1.0)
                if v is not None:
                    return 1.0, None, v, sent
            elif results_mod.PCT_DOWN.search(sent):
                v = results_mod.verify_yoy_pct(sent, -pct, 1.0)
                if v is not None:
                    return 1.0, None, v, sent

    return None, None, None, None


def fetch_stock(ticker, foreign=False):
    """Fetch official annual & interim highlights for one ticker from AfricanFinancials.

    Returns dict with keys: annual_eps, annual_dps, period, url, published, growth_rows.
    """
    slug = slug_for(ticker)
    comp_url = f"{BASE}/company/{slug}/"
    body = web.get(comp_url, delay=REQUEST_DELAY)
    if not body:
        return None
    annual_docs, interim_docs = discover_docs(body.decode("utf-8", errors="replace"), slug)
    today_iso = date.today().isoformat()
    out = {"annual_eps": None, "annual_dps": None, "period": None, "url": None,
           "published": today_iso, "growth_rows": []}

    # Inspect up to 3 annual docs (abridged, press release, annual report), rejecting mis-slugged old docs
    for doc_url in annual_docs[:3]:
        dbody = web.get(doc_url, delay=REQUEST_DELAY)
        if not dbody:
            continue
        html_txt = dbody.decode("utf-8", errors="replace")
        blocks = _blocks(html_txt)
        if not _slug_matches_body(doc_url, blocks):
            continue
        period, period_end, _ = _doc_period(doc_url)
        pub = _doc_published(html_txt, today_iso)
        eps, prior_eps, eps_yoy, eps_q = extract_eps(blocks)
        dps, _ = extract_dps(blocks)
        if not foreign:
            if out["annual_eps"] is None and eps is not None:
                out["annual_eps"] = eps
                out["period"] = period
                out["url"] = doc_url
                out["published"] = pub
                # Prefer DPS from the same audited filing as EPS whenever both are present
                if dps is not None:
                    out["annual_dps"] = dps
            elif out["annual_dps"] is None and dps is not None:
                out["annual_dps"] = dps
                if out["url"] is None:
                    out["url"] = doc_url
        if period and eps is not None and (prior_eps is not None or eps_yoy is not None):
            out["growth_rows"].append({
                "ticker": ticker, "period": period, "metric": "eps", "period_end": period_end,
                "value": eps, "prior_val": prior_eps, "unit": "KES" if not foreign else "",
                "quote": eps_q[:400], "url": doc_url, "published": pub,
                "yoy_pct": eps_yoy, "growth_method": "raw_pair" if prior_eps is not None else "yoy_pct",
            })
        pat, prior_pat, pat_yoy, pat_q = extract_pat_growth(blocks)
        if period and pat is not None and (prior_pat is not None or pat_yoy is not None):
            out["growth_rows"].append({
                "ticker": ticker, "period": period, "metric": "pat", "period_end": period_end,
                "value": pat, "prior_val": prior_pat, "unit": "KES_M",
                "quote": pat_q[:400], "url": doc_url, "published": pub,
                "yoy_pct": pat_yoy, "growth_method": "raw_pair" if prior_pat is not None else "yoy_pct",
            })
        if (foreign or (out["annual_eps"] is not None and out["annual_dps"] is not None)) and out["growth_rows"]:
            break

    # Inspect newest 2026 interim doc (Q3/9M or H1) strictly for fresher YoY Quality growth
    for doc_url in interim_docs[:2]:
        dbody = web.get(doc_url, delay=REQUEST_DELAY)
        if not dbody:
            continue
        html_txt = dbody.decode("utf-8", errors="replace")
        blocks = _blocks(html_txt)
        if not _slug_matches_body(doc_url, blocks):
            continue
        period, period_end, _ = _doc_period(doc_url)
        pub = _doc_published(html_txt, today_iso)
        eps, prior_eps, eps_yoy, eps_q = extract_eps(blocks)
        if period and eps is not None and (prior_eps is not None or eps_yoy is not None):
            out["growth_rows"].append({
                "ticker": ticker, "period": period, "metric": "eps", "period_end": period_end,
                "value": eps, "prior_val": prior_eps, "unit": "KES" if not foreign else "",
                "quote": eps_q[:400], "url": doc_url, "published": pub,
                "yoy_pct": eps_yoy, "growth_method": "raw_pair" if prior_eps is not None else "yoy_pct",
            })
        pat, prior_pat, pat_yoy, pat_q = extract_pat_growth(blocks)
        if period and pat is not None and (prior_pat is not None or pat_yoy is not None):
            out["growth_rows"].append({
                "ticker": ticker, "period": period, "metric": "pat", "period_end": period_end,
                "value": pat, "prior_val": prior_pat, "unit": "KES_M",
                "quote": pat_q[:400], "url": doc_url, "published": pub,
                "yoy_pct": pat_yoy, "growth_method": "raw_pair" if prior_pat is not None else "yoy_pct",
            })

    return out


def fetch_all(db, stocks, today=None, progress=print):
    """Fetch verified FY EPS/DPS and YoY growth from AfricanFinancials for each stock."""
    results_mod._setup(db)
    today_iso = (today or date.today()).isoformat()
    updated_fund = stored_growth = 0
    for i, stock in enumerate(stocks, 1):
        ticker = stock["ticker"]
        foreign = stock.get("reports_in", "KES") != "KES"
        try:
            res = fetch_stock(ticker, foreign=foreign)
        except OSError as err:
            progress(f"  [{i}/{len(stocks)}] {ticker}: skipped ({err})")
            continue
        if not res:
            progress(f"  [{i}/{len(stocks)}] {ticker}: no AfricanFinancials page")
            continue
        facts = {}
        if not foreign:
            if res["annual_eps"] is not None:
                facts["eps"] = res["annual_eps"]
            if res["annual_dps"] is not None:
                facts["dps"] = res["annual_dps"]
            if facts:
                store.merge_fundamentals(
                    db, ticker, today_iso, facts, "africanfinancials",
                    period=res["period"], verified=(res["annual_eps"] is not None), url=res["url"],
                )
                updated_fund += 1
        for row in res["growth_rows"]:
            db.execute(
                "INSERT OR REPLACE INTO reported_financials "
                "(ticker, period, metric, period_end, value, prior_val, unit, quote, url, published, yoy_pct, growth_method) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["ticker"], row["period"], row["metric"], row["period_end"],
                 row["value"], row["prior_val"], row["unit"], row["quote"],
                 row["url"], row["published"], row["yoy_pct"], row["growth_method"]),
            )
            if row["metric"] == "eps" and row["prior_val"] is not None:
                db.execute(
                    "INSERT OR REPLACE INTO reported_eps VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (row["ticker"], row["period"], row["period_end"], row["value"],
                     row["prior_val"], row["quote"], row["url"], row["published"]),
                )
            stored_growth += 1
        if res["growth_rows"]:
            db.commit()
        progress(
            f"  [{i}/{len(stocks)}] {ticker}: eps={facts.get('eps')} dps={facts.get('dps')} "
            f"growth_rows={len(res['growth_rows'])}"
        )
    return updated_fund, stored_growth
