"""Tests for deterministic AfricanFinancials financial highlight extraction."""
import unittest

from nse_ranker.sources import financials


class TestFinancialsParser(unittest.TestCase):
    def test_extracts_kplc_eps_pair(self):
        blocks = [
            "Basic and diluted earnings per share increased from KShs.12.54 to KShs.12.81, underscoring value creation.",
        ]
        eps, prior, yoy, quote = financials.extract_eps(blocks)
        self.assertEqual((eps, prior, yoy), (12.81, 12.54, None))
        self.assertIn("12.81", quote)

    def test_extracts_unga_and_britam_eps_and_verified_zero_dividend(self):
        blocks = [
            "Basic and diluted earnings per share for profit attributable to the owners of the parent increased to Shs 2.18, compared to Shs 1.98 in 2024.",
            "The Board of Directors does not recommend the payment of a dividend for the year ended 31 December 2025.",
        ]
        eps, prior, _, _ = financials.extract_eps(blocks)
        dps, dquote = financials.extract_dps(blocks)
        self.assertEqual((eps, prior), (2.18, 1.98))
        self.assertEqual(dps, 0.0)
        self.assertIn("does not recommend", dquote)

    def test_extracts_wtk_turnaround_from_restated_loss(self):
        blocks = [
            "Earnings Per Share (EPS): Improved to Shs 3.31 (2025: Restated loss of Shs 4.38).",
            "Dividend: The Directors recommended an increased final dividend of KShs 15 per share (2025: KShs 10 per share).",
        ]
        eps, prior, _, _ = financials.extract_eps(blocks)
        dps, _ = financials.extract_dps(blocks)
        self.assertEqual((eps, prior), (3.31, -4.38))
        self.assertEqual(dps, 15.0)

    def test_extracts_scom_interim_plus_final_dividend(self):
        blocks = [
            "The Board has proposed a final dividend of KShs 1.15 per share. This, combined with the interim dividend of KShs 0.85 per share, brings the total dividend for the year to KShs 2.00 per share.",
        ]
        dps, _ = financials.extract_dps(blocks)
        self.assertAlmostEqual(dps, 2.0)

    def test_extracts_pat_cross_unit_billions_vs_millions(self):
        blocks = [
            "HF Group's profit after tax surged to Ksh 1.42 billion, a remarkable increase from Ksh 524.7 million in the previous year.",
        ]
        pat, prior, _, _ = financials.extract_pat_growth(blocks)
        self.assertAlmostEqual(pat, 1420.0)
        self.assertAlmostEqual(prior, 524.7)

    def test_rejects_misslugged_stale_document_and_profit_margin_pct(self):
        stale = ["For the financial year ended 31 December 2020, EPS stood at KShs 7.00, down from KShs 9.00 in 2019."]
        self.assertFalse(financials._slug_matches_body("https://africanfinancials.com/document/ke-kcb-2025-ab-00/", stale))
        fresh = ["For the year ended 30 June 2026, EPS increased from KShs.12.54 to KShs.12.81."]
        self.assertTrue(financials._slug_matches_body("https://africanfinancials.com/document/ke-kplc-2026-ab-00/", fresh))
        margin = ["The EBITDAR margin contracted to 15%, while the net profit margin stood at -10.6%."]
        self.assertEqual(financials.extract_pat_growth(margin), (None, None, None, None))
        kukz = ["Shareholders saw a positive return with Earnings Per Share (EPS) of Shs 19.77, a significant improvement from the loss per share of Shs (6.72) in 2024."]
        self.assertEqual(financials.extract_eps(kukz)[:2], (19.77, -6.72))


if __name__ == "__main__":
    unittest.main()
