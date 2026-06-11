"""
tests/test_job_matcher.py -- Unit tests for scoring logic.

Covers:
  - Opportunity Score weighted calculation
  - Weight configurability (custom weights)
  - Competition Score sub-scores
  - Company size score back-mapping
  - Score bounds (0-100 enforcement)
  - Tier-1 company detection
"""

import unittest

from agent.config import OpportunityScoreWeightsConfig
from agent.job_matcher import (
    _compute_opportunity_score,
    _compute_competition_score,
    _headcount_from_size_score,
    TIER1_COMPANIES,
    NICHE_ROLE_TERMS,
)


# Default weights matching config defaults
DEFAULT_WEIGHTS = OpportunityScoreWeightsConfig()


class TestOpportunityScore(unittest.TestCase):

    def test_perfect_scores_produce_high_opportunity(self):
        score = _compute_opportunity_score(
            match_score=100,
            hiring_signal_score=100,
            company_quality_score=100,
            company_size_score=100,
            competition_score=100,
            weights=DEFAULT_WEIGHTS,
        )
        self.assertAlmostEqual(score, 100.0, places=1)

    def test_zero_scores_produce_zero(self):
        score = _compute_opportunity_score(
            match_score=0,
            hiring_signal_score=0,
            company_quality_score=0,
            company_size_score=0,
            competition_score=0,
            weights=DEFAULT_WEIGHTS,
        )
        self.assertAlmostEqual(score, 0.0, places=1)

    def test_default_weights_sum_to_one(self):
        total = (
            DEFAULT_WEIGHTS.match_score
            + DEFAULT_WEIGHTS.hiring_signal
            + DEFAULT_WEIGHTS.company_quality
            + DEFAULT_WEIGHTS.company_size
            + DEFAULT_WEIGHTS.competition
        )
        self.assertAlmostEqual(total, 1.0, places=6)

    def test_weighted_calculation_correctness(self):
        # With default weights (0.40, 0.25, 0.15, 0.10, 0.10):
        # 80*0.40 + 60*0.25 + 70*0.15 + 90*0.10 + 50*0.10
        # = 32 + 15 + 10.5 + 9 + 5 = 71.5
        score = _compute_opportunity_score(
            match_score=80,
            hiring_signal_score=60,
            company_quality_score=70,
            company_size_score=90,
            competition_score=50,
            weights=DEFAULT_WEIGHTS,
        )
        self.assertAlmostEqual(score, 71.5, places=1)

    def test_custom_weights_change_result(self):
        # Give hiring_signal the most weight
        custom_weights = OpportunityScoreWeightsConfig(
            match_score=0.20,
            hiring_signal=0.50,
            company_quality=0.10,
            company_size=0.10,
            competition=0.10,
        )
        score_default = _compute_opportunity_score(
            match_score=50,
            hiring_signal_score=100,
            company_quality_score=50,
            company_size_score=50,
            competition_score=50,
            weights=DEFAULT_WEIGHTS,
        )
        score_custom = _compute_opportunity_score(
            match_score=50,
            hiring_signal_score=100,
            company_quality_score=50,
            company_size_score=50,
            competition_score=50,
            weights=custom_weights,
        )
        # Custom gives more weight to hiring_signal, which is 100
        self.assertGreater(score_custom, score_default)

    def test_score_capped_at_100(self):
        score = _compute_opportunity_score(
            match_score=150,   # intentionally over
            hiring_signal_score=150,
            company_quality_score=150,
            company_size_score=150,
            competition_score=150,
            weights=DEFAULT_WEIGHTS,
        )
        self.assertLessEqual(score, 100.0)

    def test_score_not_below_zero(self):
        score = _compute_opportunity_score(
            match_score=-10,
            hiring_signal_score=-10,
            company_quality_score=-10,
            company_size_score=-10,
            competition_score=-10,
            weights=DEFAULT_WEIGHTS,
        )
        self.assertGreaterEqual(score, 0.0)

    def test_invalid_weights_raises(self):
        with self.assertRaises(Exception):
            # Weights sum to 0.50, not 1.0 -- should fail Pydantic validation
            OpportunityScoreWeightsConfig(
                match_score=0.10,
                hiring_signal=0.10,
                company_quality=0.10,
                company_size=0.10,
                competition=0.10,
            )


class TestCompetitionScore(unittest.TestCase):

    def test_small_non_tier1_company_scores_high(self):
        score = _compute_competition_score(
            company_name="TinyStartup Inc",
            headcount_estimate="11-50",
            role_title="Backend Engineer",
            date_posted=None,
        )
        self.assertGreater(score, 50)

    def test_tier1_company_scores_lower(self):
        score_tier1 = _compute_competition_score(
            company_name="Google",
            headcount_estimate="1000+",
            role_title="Software Engineer",
            date_posted=None,
        )
        score_small = _compute_competition_score(
            company_name="Unknown Startup",
            headcount_estimate="11-50",
            role_title="Software Engineer",
            date_posted=None,
        )
        self.assertGreater(score_small, score_tier1)

    def test_niche_role_boosts_competition_score(self):
        score_niche = _compute_competition_score(
            company_name="AcmeCorp",
            headcount_estimate="51-200",
            role_title="Founding Engineer",
            date_posted=None,
        )
        score_generic = _compute_competition_score(
            company_name="AcmeCorp",
            headcount_estimate="51-200",
            role_title="Software Engineer",
            date_posted=None,
        )
        self.assertGreater(score_niche, score_generic)

    def test_recent_posting_adds_bonus(self):
        from datetime import date, timedelta
        today = date.today().isoformat()
        score_recent = _compute_competition_score(
            company_name="SomeCo",
            headcount_estimate="11-50",
            role_title="Engineer",
            date_posted=today,
        )
        score_old = _compute_competition_score(
            company_name="SomeCo",
            headcount_estimate="11-50",
            role_title="Engineer",
            date_posted="2020-01-01",
        )
        self.assertGreater(score_recent, score_old)

    def test_score_capped_at_100(self):
        from datetime import date
        score = _compute_competition_score(
            company_name="TinyNiche",
            headcount_estimate="1-10",
            role_title="Founding Platform Engineer",
            date_posted=date.today().isoformat(),
        )
        self.assertLessEqual(score, 100.0)

    def test_tier1_company_list_contains_faang(self):
        for name in ["google", "meta", "apple", "amazon", "microsoft"]:
            self.assertIn(name, TIER1_COMPANIES)

    def test_competition_score_case_insensitive_on_company(self):
        """Company name check should be case-insensitive."""
        score_lower = _compute_competition_score(
            company_name="google",
            headcount_estimate="1000+",
            role_title="SWE",
            date_posted=None,
        )
        score_upper = _compute_competition_score(
            company_name="Google",
            headcount_estimate="1000+",
            role_title="SWE",
            date_posted=None,
        )
        self.assertEqual(score_lower, score_upper)


class TestHeadcountBackMapping(unittest.TestCase):

    def test_90_maps_to_11_50(self):
        # HEADCOUNT_SCORES["11-50"] == 90.0 -- closest to 90
        result = _headcount_from_size_score(90.0)
        self.assertEqual(result, "11-50")

    def test_45_maps_to_1000_plus(self):
        # HEADCOUNT_SCORES["1000+"] == 45.0
        result = _headcount_from_size_score(45.0)
        self.assertEqual(result, "1000+")

    def test_50_maps_to_unknown(self):
        # HEADCOUNT_SCORES["unknown"] == 50.0
        result = _headcount_from_size_score(50.0)
        self.assertEqual(result, "unknown")


if __name__ == "__main__":
    unittest.main()
