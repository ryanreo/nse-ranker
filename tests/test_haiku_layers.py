"""Tests for the Gemini AI layers (insights, opinion, review, routing), with fake Gemini calls.

Run with: python -m unittest
"""
import json
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace

from nse_ranker import insights, llm, opinion, review, store

ITEMS = [{
    "article": 0, "title": "KCB profit jumps 20%", "summary": "Net profit rose to Sh60bn.",
    "text": "KCB Group said net profit rose 20 percent to Sh60 billion on higher lending.",
    "stocks": [{"ticker": "KCB", "name": "KCB Group"}], "sectors": ["Banking"],
}]


def tag(**changes):
    base = {"article": 0, "ticker": "KCB", "sector": None, "event": "profit up", "direction": 1,
            "strength": 3, "quote": "net profit rose 20 percent"}
    return dict(base, **changes)


class TestNewsTags(unittest.TestCase):
    def test_good_tag_is_kept(self):
        self.assertEqual(len(insights.check_tags([tag()], ITEMS)), 1)

    def test_made_up_quote_is_dropped(self):
        self.assertEqual(insights.check_tags([tag(quote="record dividend announced")], ITEMS), [])

    def test_stock_not_matched_to_the_article_is_dropped(self):
        self.assertEqual(insights.check_tags([tag(ticker="EQTY")], ITEMS), [])

    def test_sector_tag_must_be_an_allowed_sector(self):
        self.assertEqual(len(insights.check_tags([tag(ticker=None, sector="Banking")], ITEMS)), 1)
        self.assertEqual(insights.check_tags([tag(ticker=None, sector="Insurance")], ITEMS), [])

    def test_bad_article_number_is_dropped(self):
        self.assertEqual(insights.check_tags([tag(article=5)], ITEMS), [])

    def test_news_score(self):
        stocks = [{"ticker": "KCB", "sector": "Banking"}, {"ticker": "EQTY", "sector": "Banking"},
                  {"ticker": "SCOM", "sector": "Telecommunication"}]
        tags = [
            {"ticker": "KCB", "sector": None, "event": "profit up", "direction": 1, "strength": 3, "published": "2026-10-28"},
            {"ticker": None, "sector": "Banking", "event": "rate hike", "direction": -1, "strength": 2, "published": "2026-10-28"},
        ]
        scores = insights.news_scores(tags, stocks, today=date(2026, 10, 28))
        self.assertGreater(scores["KCB"], 50)
        self.assertLess(scores["EQTY"], 50)
        self.assertNotIn("SCOM", scores)

    def test_syndicated_duplicate_events_do_not_saturate(self):
        stock = [{"ticker": "KCB", "sector": "Banking"}]
        one = insights.news_scores([
            {"ticker": "KCB", "sector": None, "event": "H1 profit rises 20%", "direction": 1, "strength": 3, "published": "2026-10-28"},
        ], stock, date(2026, 10, 28))["KCB"]
        three = insights.news_scores([
            {"ticker": "KCB", "sector": None, "event": "H1 profit rises 20%", "direction": 1, "strength": 3, "published": "2026-10-28"},
            {"ticker": "KCB", "sector": None, "event": "KCB net profit jumps", "direction": 1, "strength": 3, "published": "2026-10-27"},
            {"ticker": "KCB", "sector": None, "event": "KCB earnings rose", "direction": 1, "strength": 3, "published": "2026-10-26"},
        ], stock, date(2026, 10, 28))["KCB"]
        # Confirmation bumps score slightly above 1 article, but far below un-deduplicated saturation (~99.8)
        self.assertGreater(three, one)
        self.assertLess(three, 95.0)

    def test_old_news_fades(self):
        stock = [{"ticker": "KCB", "sector": "Banking"}]
        fresh = insights.news_scores([{"ticker": "KCB", "sector": None, "event": "dividend up", "direction": 1, "strength": 2,
                                       "published": "2026-10-28"}], stock, date(2026, 10, 28))
        old = insights.news_scores([{"ticker": "KCB", "sector": None, "event": "dividend up", "direction": 1, "strength": 2,
                                     "published": "2026-10-01"}], stock, date(2026, 10, 28))
        self.assertGreater(fresh["KCB"], old["KCB"])


class TestOpinion(unittest.TestCase):
    STOCK = {"ticker": "SCOM", "name": "Safaricom", "aliases": ["Safaricom"]}
    POSTS = [{"platform": "Reddit", "author": "a", "text": "Safaricom dividend looks safe this year", "url": "u1"},
             {"platform": "X", "author": "b", "text": "Bought more Safaricom shares today", "url": "u2"}]

    def test_quotes_are_checked_against_the_posts(self):
        fake = lambda *_: {"investment_posts": 2, "sentiment": 0.6, "hype": False, "summary": "Positive.",
                           "quotes": [{"post": 0, "quote": "dividend looks safe"}, {"post": 1, "quote": "to the moon"}]}
        reading = opinion.summarise(self.STOCK, self.POSTS, ask=fake)
        self.assertEqual(reading["quotes"], [{"quote": "dividend looks safe", "url": "u1"}])

    def test_no_real_quotes_means_no_reading(self):
        fake = lambda *_: {"investment_posts": 2, "sentiment": 1, "hype": False, "summary": "x", "quotes": [{"post": 0, "quote": "made up"}]}
        self.assertIsNone(opinion.summarise(self.STOCK, self.POSTS, ask=fake))

    def test_service_complaints_are_not_investment_opinion(self):
        fake = lambda *_: {"investment_posts": 0, "sentiment": -0.5, "hype": False, "summary": "Complaints.",
                           "quotes": [{"post": 0, "quote": "dividend looks safe"}]}
        self.assertIsNone(opinion.summarise(self.STOCK, self.POSTS, ask=fake))

    def test_hype_counts_half_and_small_samples_shrink(self):
        self.assertEqual(opinion.opinion_score({"sentiment": 0.8, "hype": False}), 90)
        self.assertEqual(opinion.opinion_score({"sentiment": 0.8, "hype": True}), 70)
        # With only 2 posts, shrinkage (2 / (2+6) = 0.25) pulls +1.0 down to 62.5
        self.assertAlmostEqual(opinion.opinion_score({"sentiment": 1.0, "hype": False, "posts": 2}), 62.5)

    def test_a_source_that_isnt_set_up_is_skipped_once(self):
        calls = []
        def broken(stock):
            calls.append(stock["ticker"])
            return [], "X not set up"
        db = store.connect(":memory:")
        stocks = [self.STOCK, dict(self.STOCK, ticker="KCB")]
        problems = opinion.collect(db, stocks, sources={"X": broken}, bulk_sources={}, progress=lambda m: None)
        self.assertEqual(problems, ["X not set up"])
        self.assertEqual(calls, ["SCOM"])

    def test_a_timeout_skips_one_stock_but_not_the_source(self):
        answers = iter([([], "X not available: code: TIMEOUT"), ([], None), ([], None)])
        calls = []
        def flaky(stock):
            calls.append(stock["ticker"])
            return next(answers)
        db = store.connect(":memory:")
        stocks = [dict(self.STOCK, ticker=t) for t in ("A", "B", "C")]
        problems = opinion.collect(db, stocks, sources={"X": flaky}, bulk_sources={}, progress=lambda m: None)
        self.assertEqual((calls, problems), (["A", "B", "C"], []))

    def test_odd_replies_skip_one_stock_but_setup_problems_stop_the_source(self):
        self.assertTrue(opinion.is_passing("X search failed (exit 1): - id: '2115'"))
        self.assertFalse(opinion.is_passing("X not available: connect the OpenCLI extension in Chrome"))
        self.assertFalse(opinion.is_passing("X not set up: the `opencli` command isn't on PATH"))

    def test_results_are_kept_even_with_an_error_exit_code(self):
        listing = json.dumps([{"id": "1", "author": "a", "text": "Equity shares up", "url": "u",
                               "created_at": "Wed Oct 28 08:00:10 +0000 2026"}])
        run = lambda *a, **k: SimpleNamespace(returncode=1, stdout=listing, stderr="Update available")
        posts, problem = opinion.from_x(self.STOCK, run=run, now=datetime(2026, 10, 28, tzinfo=timezone.utc),
                                        which=lambda _: "opencli")
        self.assertEqual((len(posts), problem), (1, None))

    def test_opencli_trailing_update_banner_is_parsed_cleanly(self):
        listing = json.dumps([{"id": "1", "author": "a", "text": "$KCB shares strong", "url": "u1",
                               "created_at": "Tue Dec 22 09:00:00 +0000 2026"}]) + \
                  "\n\n  Update available: v1.8.8 \u2192 v2.2.0\n  Run: npm install -g @jackwener/opencli\n"
        items = opinion._items(listing)
        self.assertEqual(len(items), 1)
        with self.assertRaises(ValueError):
            opinion._items("<body class='blocked'>html</body>")

    def test_refresh_does_not_skip_stocks_with_existing_fetched_posts(self):
        db = store.connect(":memory:")
        db.executescript(opinion.SCHEMA)
        today = date.today().isoformat()
        db.execute("INSERT INTO opinion_posts VALUES (?, ?, ?, ?, ?, ?)",
                   ("SCOM", "X", "2026-10-15", "Old post", "u0", today))
        db.commit()
        calls = []
        def fetch(stock):
            calls.append(stock["ticker"])
            return [], None
        opinion.collect(db, [self.STOCK], sources={"X": fetch}, bulk_sources={}, refresh=True, progress=lambda m: None)
        self.assertEqual(calls, ["SCOM"])

    def test_repeated_timeouts_drop_the_source(self):
        calls = []
        def down(stock):
            calls.append(stock["ticker"])
            return [], "X search timed out"
        db = store.connect(":memory:")
        stocks = [dict(self.STOCK, ticker=t) for t in "ABCDE"]
        problems = opinion.collect(db, stocks, sources={"X": down}, bulk_sources={}, progress=lambda m: None)
        self.assertEqual((len(calls), problems), (opinion.MAX_FAILURES_IN_A_ROW, ["X search timed out"]))

    def test_reddit_posts_are_read_once_and_matched_by_name(self):
        stocks = [self.STOCK, {"ticker": "KCB", "name": "KCB Group", "aliases": ["KCB"]}]
        bulk = {"Reddit": lambda: (self.POSTS + [{"platform": "Reddit", "author": "c", "text": "KCB app down", "url": "u3"}], None)}
        seen = []
        def fake(_, data, __):
            seen.append((data["stock"]["ticker"], len(data["posts"])))
            return {"investment_posts": 2, "sentiment": 0.2, "hype": False, "summary": "s",
                    "quotes": [{"post": 0, "quote": data["posts"][0]["text"][:10]}]}
        db = store.connect(":memory:")
        opinion.collect(db, stocks, sources={}, bulk_sources=bulk, ask=fake, progress=lambda m: None)
        self.assertEqual(seen, [("SCOM", 2)])
        self.assertEqual(list(opinion.latest(db)), ["SCOM"])

    def test_posts_are_saved_without_usernames(self):
        posts = [dict(p, author="secret_handle", posted="2026-10-27") for p in self.POSTS]
        db = store.connect(":memory:")
        fake = lambda *_: {"investment_posts": 2, "sentiment": 0.1, "hype": False, "summary": "s",
                           "quotes": [{"post": 0, "quote": "dividend looks safe"}]}
        opinion.collect(db, [self.STOCK], sources={}, bulk_sources={"Reddit": lambda: (posts, None)},
                        ask=fake, progress=lambda m: None)
        saved = db.execute("SELECT * FROM opinion_posts").fetchall()
        self.assertEqual(len(saved), 2)
        self.assertNotIn("secret_handle", repr(saved))
        columns = [c[1] for c in db.execute("PRAGMA table_info(opinion_posts)")]
        self.assertNotIn("author", columns)

    def test_reddit_reader_keeps_recent_posts_only(self):
        listing = json.dumps([
            {"title": "Safaricom dividend", "selftext": "Paid today", "author": "a", "url": "u1", "created_utc": "1793100000"},
            {"title": "Old post", "selftext": "", "author": "b", "url": "u2", "created_utc": "1700000000"},
        ])
        run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=listing, stderr="")
        posts, problem = opinion.reddit_posts(run=run, now=1793200000, which=lambda _: "opencli")
        self.assertIsNone(problem)
        self.assertEqual({p["text"] for p in posts}, {"Safaricom dividend Paid today"})

    def test_x_reader_keeps_recent_posts(self):
        listing = json.dumps([
            {"id": "1", "author": "MwangoCapital", "text": "M-PESA customers rose 16.5%",
             "created_at": "Wed Oct 28 08:00:10 +0000 2026", "url": "https://x.com/i/status/1"},
            {"id": "2", "author": "old", "text": "Old take", "created_at": "Mon Jan 05 08:00:10 +0000 2026",
             "url": "https://x.com/i/status/2"},
        ])
        run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=listing, stderr="")
        posts, problem = opinion.from_x(self.STOCK, run=run, now=datetime(2026, 10, 28, tzinfo=timezone.utc),
                                        which=lambda _: "opencli")
        self.assertIsNone(problem)
        self.assertEqual([(p["author"], p["url"]) for p in posts], [("MwangoCapital", "https://x.com/i/status/1")])

    def test_reddit_connection_problem_is_explained(self):
        run = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="code: BROWSER_CONNECT")
        self.assertEqual(opinion.reddit_posts(run=run, which=lambda _: "opencli")[1],
                         "Reddit not available: connect the OpenCLI extension in Chrome")


def brief(news_ids=(), opinion_id=None):
    return {"ticker": "KCB", "news": [{"id": i} for i in news_ids],
            "opinion": {"id": opinion_id} if opinion_id else None}


class TestReview(unittest.TestCase):
    def verdict(self, move, evidence, case="strong"):
        return {"ticker": "KCB", "case": case, "explanation": "Cheap with good news.",
                "move": move, "evidence": evidence}

    def test_news_backed_move_is_kept(self):
        self.assertEqual(review.check_verdict(self.verdict(3, ["N7"]), brief(["N7"]))["move"], 3)

    def test_moves_are_capped_at_five(self):
        self.assertEqual(review.check_verdict(self.verdict(9, ["N7"]), brief(["N7"]))["move"], 5)

    def test_factors_alone_cannot_move_a_stock(self):
        self.assertEqual(review.check_verdict(self.verdict(4, ["value", "momentum"]), brief())["move"], 0)

    def test_opinion_alone_moves_at_most_one_place(self):
        checked = review.check_verdict(self.verdict(5, ["O:KCB"]), brief(opinion_id="O:KCB"))
        self.assertEqual(checked["move"], 1)

    def test_made_up_evidence_is_ignored(self):
        checked = review.check_verdict(self.verdict(4, ["N99"]), brief(["N7"]))
        self.assertEqual((checked["move"], checked["evidence"]), (0, []))

    def test_explanation_never_claims_a_move(self):
        text = "The score is mostly momentum. No news. Move down three places."
        self.assertEqual(review.drop_move_talk(text), "The score is mostly momentum. No news.")
        self.assertEqual(review.drop_move_talk("Prices moved sharply."), "Prices moved sharply.")

    def test_unknown_case_becomes_mixed(self):
        self.assertEqual(review.check_verdict(self.verdict(0, [], case="buy now"), brief())["case"], "mixed")

    def test_final_order_applies_moves(self):
        ranked = [{"ticker": t} for t in ("A", "B", "C", "D")]
        order = review.final_order(ranked, {"D": {"move": 2}, "A": {"move": -1}})
        self.assertEqual([r["ticker"] for r in order], ["D", "B", "A", "C"])
        self.assertEqual([r["ticker"] for r in review.final_order(ranked, {})], ["A", "B", "C", "D"])

    def test_actual_review_displacement_respects_limit(self):
        # Astra regression: 10 stocks request -5 while #11 requests +5 -> #11 must NOT jump 10 places to #1!
        ranked = [{"ticker": f"S{i}"} for i in range(1, 12)]
        verdicts = {f"S{i}": {"move": -5} for i in range(1, 11)}
        verdicts["S11"] = {"move": 5}
        order = review.final_order(ranked, verdicts, max_displacement=5)
        final_pos = {r["ticker"]: i for i, r in enumerate(order, 1)}
        for i in range(1, 12):
            self.assertLessEqual(abs(final_pos[f"S{i}"] - i), 5, f"S{i} displaced too far")


class TestGeminiRouting(unittest.TestCase):
    def test_default_routes_use_hydrogen_and_neon_high(self):
        self.assertEqual(llm.resolve_route("news_tagging")["agy_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(llm.resolve_route("results_extraction")["agy_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(llm.resolve_route("opinion_summary")["agy_model"], "gemini-4-hydrogen-low")
        self.assertEqual(llm.resolve_route("stock_review")["agy_model"], "gemini-4-neon-high")

    def test_sanitize_schema_converts_nullable_unions(self):
        clean = llm._sanitize_schema_for_api({"type": "object", "properties": {"a": {"type": ["string", "null"]}}})
        self.assertEqual(clean["properties"]["a"], {"type": "string", "nullable": True})

    def test_agy_cli_parses_structured_output(self):
        captured = {}
        fake_stdout = json.dumps({"status": "SUCCESS", "structured_output": {"ok": True}})
        def run(cmd, **kwargs):
            captured["cmd"] = cmd
            return SimpleNamespace(returncode=0, stdout=fake_stdout, stderr="")
        route = llm.resolve_route("news_tagging")
        res = llm._ask_agy("hi", {"x": 1}, {"type": "object"}, route, run=run)
        self.assertEqual(res, {"ok": True})
        # Payload must be embedded in the -p prompt (agy ignores stdin in -p mode)
        prompt_arg = captured["cmd"][captured["cmd"].index("-p") + 1]
        self.assertIn('{"x": 1}', prompt_arg)


if __name__ == "__main__":
    unittest.main()
