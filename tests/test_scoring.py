"""Run with: python -m unittest"""
import unittest

from nse_ranker import scoring


def rows(closes, volume=100_000):
    """Make [(date, close, volume), ...] from a list of closes."""
    return [(f"day{i:03d}", close, volume) for i, close in enumerate(closes)]


def steady(start, end, days=200, volume=100_000):
    """A price that moves in a straight line from start to end."""
    return rows([start + (end - start) * i / (days - 1) for i in range(days)], volume)


class TestLiquidity(unittest.TestCase):
    def test_busy_stock_passes(self):
        self.assertIsNone(scoring.liquidity_problem(steady(10, 10)))   # 10 x 100,000 = KES 1M a day

    def test_incomplete_liquidity_history_is_flagged(self):
        # Single high-volume session must NOT pass the liquidity gate
        self.assertIn("short history", scoring.liquidity_problem(rows([50.0], volume=100_000)))

    def test_thin_stock_is_excluded(self):
        self.assertIn("thin trading", scoring.liquidity_problem(steady(10, 10, volume=500)))

    def test_rarely_traded_stock_is_excluded(self):
        mostly_idle = rows([10.0] * 60, volume=0)[:-20] + rows([10.0] * 20, volume=1_000_000)
        self.assertIn("only 33%", scoring.liquidity_problem(mostly_idle))

    def test_days_to_exit_capacity(self):
        self.assertAlmostEqual(scoring.days_to_exit(100_000, position_kes=50_000, participation=0.05), 10.0)


class TestFactors(unittest.TestCase):
    def test_momentum_skips_the_last_month(self):
        closes = [10.0] * 110 + [20.0] * 96 + [5.0] * 21   # doubled, then crashed last month
        self.assertAlmostEqual(scoring.momentum(rows(closes)), 1.0)

    def test_momentum_smooths_single_day_endpoint_spike(self):
        # A one-day outlier print on the anchor day is damped by the 5-day geometric mean
        closes = [10.0] * 200
        closes[-127] = 20.0   # single bogus print
        m = scoring.momentum(rows(closes))
        self.assertLess(abs(m), 0.16)   # single-day raw would be -50%

    def test_momentum_needs_six_months(self):
        self.assertIsNone(scoring.momentum(steady(10, 20, days=100)))

    def test_volatility_is_zero_for_a_flat_price(self):
        self.assertEqual(scoring.volatility(steady(10, 10)), 0)

    def test_loss_makers_get_negative_earnings_yield(self):
        self.assertEqual(scoring.earnings_yield(-2, 20), -0.1)

    def test_dividend_sustainability_penalises_high_payout_and_traps(self):
        # Payout <= 80% gets full credit: dps=1, eps=4 (25% payout) -> 5.0%
        self.assertAlmostEqual(scoring.covered_yield(eps=4, dps=1, price=20), 0.05)
        # Payout = 100% gets 0.80 sustainability factor: dps=2, eps=2 -> 10% * 0.8 = 8.0%
        self.assertAlmostEqual(scoring.covered_yield(eps=2, dps=2, price=20), 0.08)
        # Payout = 250% trap: dps=5, eps=2 -> heavily discounted below 5%
        self.assertLess(scoring.covered_yield(eps=2, dps=5, price=20), 0.04)
        # Loss maker gets 0.0
        self.assertEqual(scoring.covered_yield(eps=-1, dps=1, price=20), 0.0)

    def test_impossible_yields_are_treated_as_bad_data(self):
        self.assertIsNone(scoring.earnings_yield(120, 59))                  # BKG: EPS in RWF, price in KES
        self.assertIsNone(scoring.covered_yield(eps=120, dps=53, price=59))
        # Official corroborated FY2026 KPLC (KES 12.81 / 20.50 = 62.5%) passes when verified=True
        self.assertIsNone(scoring.earnings_yield(12.81, 20.50, verified=False))
        self.assertAlmostEqual(scoring.earnings_yield(12.81, 20.50, verified=True), 12.81 / 20.50)

    def test_verified_zero_dividend_scores_zero_even_without_eps(self):
        self.assertEqual(scoring.covered_yield(eps=None, dps=0.0, price=20.0), 0.0)
        self.assertIsNone(scoring.covered_yield(eps=None, dps=None, price=20.0))

    def test_eps_growth_needs_two_different_results(self):
        self.assertIsNone(scoring.eps_growth([("2026-10-28", 2.0, 1.0)]))
        self.assertAlmostEqual(scoring.eps_growth([("a", 2.0, 1.0), ("b", 2.5, 1.0)]), 0.25)
        self.assertAlmostEqual(scoring.eps_growth([("a", -2.0, 0), ("b", -1.0, 0)]), 0.5)


class TestScores(unittest.TestCase):
    def test_percentiles_run_from_0_to_100_and_share_ties(self):
        scores = scoring.percentile_scores({"A": 1, "B": 2, "C": 2, "D": 3, "E": None})
        self.assertEqual(scores, {"A": 0, "B": 50, "C": 50, "D": 100})

    def test_lower_is_better_flips_the_order(self):
        scores = scoring.percentile_scores({"A": 1, "B": 3}, higher_is_better=False)
        self.assertEqual(scores, {"A": 100, "B": 0})

    def test_empirical_bayes_sector_relative_value(self):
        raw = {"B1": 0.10, "B2": 0.20, "B3": 0.30, "T1": 0.05}
        sectors = {"B1": "Banking", "B2": "Banking", "B3": "Banking", "T1": "Telecom"}
        relative = scoring.relative_to_sector(raw, sectors)
        # B3 is the cheapest bank, B1 the most expensive bank, T1 (lone telco) compares vs market median 0.15
        self.assertGreater(relative["B3"], relative["B2"])
        self.assertGreater(relative["B2"], relative["B1"])
        self.assertAlmostEqual(relative["T1"], 0.05 - 0.15)


class TestScoreAll(unittest.TestCase):
    def stock(self, ticker, start, end, eps=1.0, dps=0.5, sector="Banking", volume=100_000, **extra):
        return dict(ticker=ticker, sector=sector, rows=steady(start, end, volume=volume),
                    eps=eps, dps=dps, eps_changes=[], **extra)

    def test_better_stock_ranks_first_and_thin_stock_is_excluded(self):
        results = scoring.score_all([
            self.stock("WEAK", 20, 10, eps=0.5, dps=0.1),
            self.stock("GOOD", 10, 20, eps=3.0, dps=1.5),
            self.stock("THIN", 10, 20, volume=10),
        ])
        self.assertEqual([r["ticker"] for r in results], ["GOOD", "WEAK", "THIN"])
        self.assertGreater(results[0]["score"], results[1]["score"])
        self.assertIsNone(results[2]["score"])
        self.assertIn("thin trading", results[2]["excluded"])

    def test_missing_factors_shrink_to_neutral_not_inflate_score(self):
        # Stock SPARSE has no EPS/dividend/quality/news/opinion; FULL has strong fundamentals too
        sparse = self.stock("SPARSE", 10, 20, eps=None, dps=None)
        full = self.stock("FULL", 10, 19, eps=3.0, dps=1.2, eps_growth=0.25, news=75, opinion=65)
        weak = self.stock("WEAK", 20, 10, eps=0.5, dps=0.1, eps_growth=-0.10, news=35, opinion=40)
        res = {r["ticker"]: r for r in scoring.score_all([sparse, full, weak])}
        self.assertEqual(res["SPARSE"]["weight_used"], 35)
        self.assertAlmostEqual(res["SPARSE"]["coverage"], 0.35)
        # Neutral shrinkage keeps sparse stock well below a fully-verified strong stock
        self.assertLess(res["SPARSE"]["score"], res["FULL"]["score"])
        # Exact trace contributions sum to the displayed score
        trace_sum = sum(f["contribution"] for f in res["FULL"]["trace"].values())
        self.assertAlmostEqual(trace_sum, res["FULL"]["score"], places=2)

    def test_opinion_can_only_nudge_the_score(self):
        base = dict(start=10, end=12)
        quiet = scoring.score_all([self.stock("A", **base, opinion=50), self.stock("B", 10, 14, opinion=50)])
        hyped = scoring.score_all([self.stock("A", **base, opinion=100), self.stock("B", 10, 14, opinion=50)])
        score = {r["ticker"]: r["score"] for r in quiet}
        hyped_score = {r["ticker"]: r["score"] for r in hyped}
        self.assertAlmostEqual(hyped_score["A"] - score["A"], 1.5, places=3)   # 3% * (100 - 50) = 1.5 pts


if __name__ == "__main__":
    unittest.main()
