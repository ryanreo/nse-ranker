"""Online opinion from Reddit and X, summarised by Gemini Hydrogen. The lowest-weight factor (3 points).

- X: OpenCLI (`opencli twitter search`), one search per stock, through your logged-in Chrome.
- Reddit: OpenCLI, which reads through your logged-in Chrome (needs the OpenCLI extension connected).
  Reads newest posts from Kenyan subreddits once per run and matches them to stocks by name.
If a source isn't set up, it's skipped and the run says so.
"""
import json
import re
import shutil
import subprocess
import time
from datetime import date, datetime, timedelta, timezone

from . import llm
from .news import Matcher

DAYS = 30
MAX_POSTS = 15          # X posts per stock search
MIN_POSTS = 2           # fewer than this: no opinion score
HYPE_DISCOUNT = 0.5     # hype or promotion counts half
SHRINKAGE_K = 6.0       # sample-size shrinkage: 2 posts can't look like overwhelming conviction
MAX_FAILURES_IN_A_ROW = 3
SUBREDDITS = ["nsekenya", "Kenya", "nairobi"]
SUBREDDIT_POSTS = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS opinions (
    ticker    TEXT NOT NULL,
    date      TEXT NOT NULL,
    posts     INTEGER NOT NULL,
    sentiment REAL NOT NULL,      -- -1 negative .. +1 positive
    hype      INTEGER NOT NULL,   -- 1 if it reads like hype or paid promotion
    summary   TEXT NOT NULL,
    quotes    TEXT NOT NULL,      -- JSON list of {quote, url}
    PRIMARY KEY (ticker, date)
);
CREATE TABLE IF NOT EXISTS opinion_posts (
    ticker   TEXT NOT NULL,
    platform TEXT NOT NULL,       -- "Reddit" or "X"
    posted   TEXT,                -- YYYY-MM-DD when known
    text     TEXT NOT NULL,
    url      TEXT NOT NULL,
    fetched  TEXT NOT NULL,
    PRIMARY KEY (ticker, platform, text)
);
"""

INSTRUCTIONS = """You summarise what people on Reddit and X say about one stock on the Nairobi Securities Exchange.
The input has the stock and a list of posts. Judge only the posts' content.
investment_posts: how many posts discuss the company as an investment (its shares, price, dividends,
results, buying or selling). Complaints about its products or service don't count.
sentiment: -1 (clearly negative about owning the stock) to 1 (clearly positive), judged ONLY from the
investment posts; 0 if there are none or they're mixed.
hype: true if the positive posts read like hype, promotion, paid signals, WhatsApp/Telegram group adverts
or "guaranteed returns". summary: two sentences on what people are saying and why.
quotes: up to 3 short phrases copied verbatim from the posts, with the post number.
Ignore posts that aren't about this company. This is research, not investment advice."""

OPINION_SCHEMA = {
    "type": "object",
    "properties": {
        "investment_posts": {"type": "integer", "minimum": 0},
        "sentiment": {"type": "number", "minimum": -1, "maximum": 1},
        "hype": {"type": "boolean"},
        "summary": {"type": "string"},
        "quotes": {"type": "array", "items": {
            "type": "object",
            "properties": {"post": {"type": "integer"}, "quote": {"type": "string"}},
            "required": ["post", "quote"]}},
    },
    "required": ["investment_posts", "sentiment", "hype", "summary", "quotes"],
}


def _first(item, *keys):
    """The first non-empty value among several possible field names."""
    for key in keys:
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get("screen_name") or value.get("username") or value.get("name")
        if value:
            return str(value)
    return ""


_UPDATE_BANNER = re.compile(
    r"Update available:\s*v[\d.]+\s*(?:->|→)\s*v[\d.]+(?:\s+Run:\s+npm\s+install[^\n]*)?",
    re.I,
)


def _items(output):
    """CLI JSON can be a list, or {"data": [...]} / {"items": [...]}.

    Tolerates OpenCLI's trailing 'Update available' notice after the JSON payload while
    strictly rejecting HTML responses or unexpected trailing content.
    """
    s = (output or "").lstrip("\ufeff \t\r\n")
    if not s or s[0] not in "[{":
        raise ValueError("Expected JSON output from OpenCLI")
    data, end = json.JSONDecoder().raw_decode(s)
    tail = s[end:].strip()
    if tail and not _UPDATE_BANNER.fullmatch(tail):
        raise ValueError(f"Unexpected trailing OpenCLI output: {tail[:80]}")
    if isinstance(data, dict):
        if data.get("ok") is False:
            raise RuntimeError((data.get("error") or {}).get("message", "failed"))
        data = data.get("data") or data.get("items") or data.get("results") or []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def query(stock):
    """Search words: company alias + cashtag + NSE/investment keywords to keep posts relevant."""
    name = (stock.get("aliases") or [stock["name"]])[0]
    ticker = (stock.get("ticker") or "").strip().upper()
    terms = [f'"{name}"']
    if ticker and ticker.isalpha() and len(ticker) >= 2:
        terms.append(f"${ticker}")
    who = f"({' OR '.join(terms)})" if len(terms) > 1 else terms[0]
    return f"{who} (NSE OR #NSEKenya OR shares OR stock OR dividend OR earnings)"


SETUP_PROBLEMS = ("not set up", "connect the OpenCLI extension")


def is_passing(problem):
    """True for a one-off failure worth skipping past (a timeout, an odd reply), not a setup problem."""
    return not any(words in problem for words in SETUP_PROBLEMS)


def _x_date(text):
    """X's 'Wed Oct 28 08:00:10 +0000 2026' -> a datetime, or None."""
    try:
        return datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y")
    except (TypeError, ValueError):
        return None


def from_x(stock, run=subprocess.run, now=None, which=shutil.which):
    """Latest X posts naming the stock, through OpenCLI and your logged-in Chrome."""
    opencli = which("opencli")
    if not opencli:
        return [], "X not set up: the `opencli` command isn't on PATH"
    try:
        done = run([opencli, "twitter", "search", query(stock), "--product", "live", "--exclude", "replies",
                    "--limit", str(MAX_POSTS), "-f", "json"],
                   capture_output=True, text=True, encoding="utf-8", timeout=180)
    except subprocess.TimeoutExpired:
        return [], "X search timed out"
    if "BROWSER_CONNECT" in done.stdout + done.stderr:
        return [], "X not available: connect the OpenCLI extension in Chrome"
    try:
        items = _items(done.stdout)
    except (ValueError, RuntimeError):
        first_line = (done.stderr or done.stdout).strip().splitlines()[:1]
        return [], f"X search failed (exit {done.returncode}): {first_line[0][:100] if first_line else 'no output'}"
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=DAYS)
    posts = []
    for item in items:
        text, posted = _first(item, "text"), _x_date(item.get("created_at"))
        if text and (posted is None or posted >= cutoff):
            posts.append({"platform": "X", "author": _first(item, "author"), "text": text,
                          "url": _first(item, "url"), "posted": posted.date().isoformat() if posted else None})
    return posts, None


def reddit_posts(run=subprocess.run, now=None, which=shutil.which):
    """The last DAYS days of posts from SUBREDDITS, read once per run. Returns (posts, problem)."""
    opencli = which("opencli")
    if not opencli:
        return [], "Reddit not set up: the `opencli` command isn't on PATH"
    cutoff = (now or time.time()) - DAYS * 86400
    posts = []
    for subreddit in SUBREDDITS:
        done = run([opencli, "reddit", "subreddit", subreddit, "--sort", "new",
                    "--limit", str(SUBREDDIT_POSTS), "-f", "json"],
                   capture_output=True, text=True, encoding="utf-8", timeout=180)
        if done.returncode != 0:
            output = done.stdout + done.stderr
            detail = "connect the OpenCLI extension in Chrome" if "BROWSER_CONNECT" in output else output.strip()[:120]
            return [], f"Reddit not available: {detail}"
        try:
            items = _items(done.stdout)
        except (ValueError, RuntimeError) as error:
            return [], f"Reddit read failed: {str(error)[:120]}"
        for item in items:
            created = float(item.get("created_utc") or 0)
            text = " ".join(filter(None, [_first(item, "title"), _first(item, "selftext", "body", "text")]))
            if text and created >= cutoff:
                posts.append({"platform": "Reddit", "author": _first(item, "author"), "text": text,
                              "url": _first(item, "url", "permalink"),
                              "posted": datetime.fromtimestamp(created, timezone.utc).date().isoformat()})
    return posts, None


def match_posts(posts, stocks):
    """{ticker: [posts naming it]}, using the same name lists as the news."""
    matcher = Matcher(stocks, {})
    matched = {}
    for post in posts:
        tickers, _ = matcher.match({"title": post["text"], "summary": "", "text": None})
        for ticker in tickers:
            matched.setdefault(ticker, []).append(post)
    return matched


X_BULK_DELAY = 8.0      # seconds between bulk X searches to respect X search limits
X_BULK_LIMIT = 35       # tweets per bulk query
X_BULK_GROUPS = [
    '(KCB OR EQTY OR "Equity Bank" OR COOP OR "Co-op Bank" OR NCBA) (NSE OR shares OR stock OR dividend)',
    '(DTK OR DTB OR "I&M" OR IMH OR Stanbic OR SBIC OR StanChart OR SCBK OR ABSA OR HFCB OR "Family Bank") (NSE OR shares OR dividend)',
    '(Safaricom OR SCOM OR KenGen OR KEGN OR "Kenya Power" OR KPLC OR KPC OR "Kenya Pipeline" OR TotalEnergies) (NSE OR shares OR dividend)',
    '(EABL OR BAT OR Carbacid OR CARB OR BOC OR Unga OR Centum OR CTUM OR Kakuzi OR Kapchorua OR Williamson OR Sasini) (NSE OR shares OR dividend)',
    '(Jubilee OR Britam OR CIC OR "Kenya Re" OR KNRE OR Liberty OR Sanlam OR "Kenya Airways" OR KQ OR "Nation Media" OR NMG OR Portland) (NSE OR shares OR dividend)',
    '(#NSEKenya OR "NSE stocks" OR "Ziidi Trader" OR "Nairobi Securities Exchange") (shares OR dividend OR stock)',
]


def x_bulk_posts(run=subprocess.run, now=None, which=shutil.which, delay=X_BULK_DELAY):
    """Fetch recent Kenyan NSE tweets in a few bulk searches (avoids 52x per-ticker rate limits)."""
    opencli = which("opencli")
    if not opencli:
        return [], "X not set up: the `opencli` command isn't on PATH"
    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=DAYS)
    since_str = cutoff.date().isoformat()
    posts, seen_urls, failures = [], set(), 0
    last_err = None
    for idx, base_q in enumerate(X_BULK_GROUPS):
        if idx > 0 and delay > 0:
            time.sleep(delay)
        q = f"{base_q} since:{since_str}"
        try:
            done = run(
                [opencli, "twitter", "search", q, "--product", "top", "--exclude", "replies",
                 "--limit", str(X_BULK_LIMIT), "-f", "json"],
                capture_output=True, text=True, encoding="utf-8", timeout=90,
            )
        except subprocess.TimeoutExpired:
            failures += 1
            last_err = "X bulk search timed out"
            if failures >= MAX_FAILURES_IN_A_ROW:
                break
            continue
        if "BROWSER_CONNECT" in done.stdout + done.stderr:
            return posts, "X not available: connect the OpenCLI extension in Chrome"
        try:
            items = _items(done.stdout)
        except (ValueError, RuntimeError):
            failures += 1
            first_line = (done.stderr or done.stdout).strip().splitlines()[:1]
            last_err = f"X bulk search failed (exit {done.returncode}): {first_line[0][:100] if first_line else 'no output'}"
            if failures >= MAX_FAILURES_IN_A_ROW:
                break
            continue
        failures = 0
        for item in items:
            text, posted = _first(item, "text"), _x_date(item.get("created_at"))
            url = _first(item, "url")
            if url and url in seen_urls:
                continue
            if text and (posted is None or posted >= cutoff):
                if url:
                    seen_urls.add(url)
                posts.append({"platform": "X", "author": _first(item, "author"), "text": text,
                              "url": url, "posted": posted.date().isoformat() if posted else None})
    return posts, (last_err if not posts and last_err else None)


SOURCES = {}
BULK_SOURCES = {"Reddit": reddit_posts, "X": x_bulk_posts}


def summarise(stock, posts, ask=None):
    """Gemini Hydrogen's read of the posts, with verbatim quotes checked against the posts."""
    ask = ask or llm.for_task("opinion_summary")
    data = {"stock": {"ticker": stock["ticker"], "name": stock["name"]},
            "posts": [{"post": i, "platform": p["platform"], "text": p["text"][:1000]} for i, p in enumerate(posts)]}
    answer = ask(INSTRUCTIONS, data, OPINION_SCHEMA)
    inv_posts = min(len(posts), max(0, int(answer.get("investment_posts", 0))))
    if inv_posts < MIN_POSTS:
        return None
    quotes = [{"quote": q["quote"], "url": posts[q["post"]]["url"]} for q in answer.get("quotes", [])
              if 0 <= q.get("post", -1) < len(posts) and (q.get("quote") or "").strip()
              and q["quote"].strip().lower() in posts[q["post"]]["text"].lower()]
    if not quotes:
        return None
    return {
        "investment_posts": inv_posts,
        "sentiment": max(-1.0, min(1.0, float(answer["sentiment"]))),
        "hype": bool(answer["hype"]),
        "summary": answer["summary"],
        "quotes": quotes,
    }


def save_posts(db, ticker, posts, today):
    """Keep each post's platform, date and text (never the username) for the dashboard."""
    db.executemany(
        "INSERT OR IGNORE INTO opinion_posts (ticker, platform, posted, text, url, fetched) VALUES (?, ?, ?, ?, ?, ?)",
        [(ticker, p["platform"], p.get("posted"), p["text"], p.get("url") or "", today) for p in posts])
    db.commit()


def collect(db, stocks, sources=SOURCES, bulk_sources=BULK_SOURCES, ask=None, progress=print,
            refresh=False):
    """Fetch posts and store them and Gemini Hydrogen's summary for each stock."""
    ask = ask or llm.for_task("opinion_summary")
    db.executescript(SCHEMA)
    today = date.today().isoformat()
    problems, broken = [], set()
    bulk = {}
    for name, fetch in bulk_sources.items():
        posts, problem = fetch()
        if problem:
            problems.append(problem)
        else:
            progress(f"  {name}: {len(posts)} recent posts read")
        for ticker, matched in match_posts(posts, stocks).items():
            bulk.setdefault(ticker, []).extend(matched)
    failures = {}
    if refresh:
        done_today = set()
    else:
        done_today = {t for (t,) in db.execute("SELECT ticker FROM opinions WHERE date = ?", (today,))}
    for i, stock in enumerate(stocks, 1):
        if stock["ticker"] in done_today:
            continue
        posts = list(bulk.get(stock["ticker"], []))
        for name, fetch in sources.items():
            if name in broken:
                continue
            found, problem = fetch(stock)
            if problem and is_passing(problem) and failures.get(name, 0) + 1 < MAX_FAILURES_IN_A_ROW:
                failures[name] = failures.get(name, 0) + 1
                progress(f"  [{i}/{len(stocks)}] {stock['ticker']}: {name} {problem}, skipped")
            elif problem:
                broken.add(name)
                problems.append(problem)
            else:
                failures[name] = 0
            posts += found
        # Deduplicate posts by (platform, url or normalized text) before storage & summarization
        deduped, seen_keys = [], set()
        for p in posts:
            key = (p.get("platform"), (p.get("url") or "").strip() or re.sub(r"\s+", " ", (p.get("text") or "")).strip().lower()[:140])
            if key not in seen_keys:
                seen_keys.add(key)
                deduped.append(p)
        posts = deduped
        save_posts(db, stock["ticker"], posts, today)
        if len(posts) >= MIN_POSTS:
            reading = summarise(stock, posts, ask)
            if reading:
                db.execute("INSERT OR REPLACE INTO opinions VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (stock["ticker"], today, reading["investment_posts"], reading["sentiment"],
                            int(reading["hype"]), reading["summary"], json.dumps(reading["quotes"])))
                db.commit()
        if posts:
            progress(f"  [{i}/{len(stocks)}] {stock['ticker']}: {len(posts)} posts")
    return problems


def latest(db, today=None):
    """{ticker: opinion dict} from each stock's most recent reading within DAYS days (up to `today`)."""
    db.executescript(SCHEMA)
    today = today or date.today()
    since = (today - timedelta(days=DAYS)).isoformat()
    until = today.isoformat()
    rows = db.execute("SELECT ticker, date, posts, sentiment, hype, summary, quotes FROM opinions "
                      "WHERE date >= ? AND date <= ? ORDER BY date", (since, until)).fetchall()
    return {t: {"date": d, "posts": n, "sentiment": s, "hype": bool(h), "summary": sm, "quotes": json.loads(q)}
            for t, d, n, s, h, sm, q in rows}


def opinion_score(reading):
    """0-100, 50 neutral. Hype counts half, and small post counts shrink toward 50."""
    sentiment = reading["sentiment"] * (HYPE_DISCOUNT if reading["hype"] else 1.0)
    if "posts" in reading and reading["posts"] is not None:
        n = max(0, int(reading["posts"]))
        shrink = n / (n + SHRINKAGE_K)
        return 50 + 50 * sentiment * shrink
    return 50 + 50 * sentiment
