"""
tests/test_company_researcher.py -- Unit tests for company research logic.

Covers:
  - Quality score computation
  - Homepage signal extraction
  - Careers link detection from HTML
  - Company size score mapping
  - ATS detection from URL and HTML
"""

import unittest

from scrapers.job_parser import ATSDetector
from agent.company_researcher import (
    _compute_quality_score,
    _extract_homepage_signals,
    _find_careers_link,
    HEADCOUNT_SCORES,
)


class TestQualityScore(unittest.TestCase):

    def test_tech_product_scores_high(self):
        signals = {
            "has_content": True,
            "has_tech_signals": True,
            "has_funding": True,
            "is_staffing": False,
            "is_inactive": False,
        }
        score, _ = _compute_quality_score(signals)
        self.assertGreaterEqual(score, 60.0)

    def test_staffing_agency_deduction(self):
        signals = {
            "has_content": True,
            "has_tech_signals": False,
            "has_funding": False,
            "is_staffing": True,
            "is_inactive": False,
        }
        score, _ = _compute_quality_score(signals)
        self.assertLess(score, 10.0)

    def test_inactive_domain_scores_zero(self):
        signals = {
            "has_content": True,
            "has_tech_signals": True,
            "has_funding": True,
            "is_staffing": False,
            "is_inactive": True,
        }
        score, _ = _compute_quality_score(signals)
        self.assertEqual(score, 0.0)

    def test_empty_page_scores_low(self):
        signals = {
            "has_content": False,
            "has_tech_signals": False,
            "has_funding": False,
            "is_staffing": False,
            "is_inactive": False,
        }
        score, _ = _compute_quality_score(signals)
        self.assertEqual(score, 0.0)

    def test_score_capped_at_100(self):
        signals = {
            "has_content": True,
            "has_tech_signals": True,
            "has_funding": True,
            "is_staffing": False,
            "is_inactive": False,
        }
        score, _ = _compute_quality_score(signals)
        self.assertLessEqual(score, 100.0)


class TestSignalExtraction(unittest.TestCase):

    def test_detects_tech_signals(self):
        text = "We build a cloud API platform with machine learning capabilities."
        signals = _extract_homepage_signals(text)
        self.assertTrue(signals["has_tech_signals"])

    def test_detects_funding_signals(self):
        text = "We recently raised $20 million in a Series B funding round."
        signals = _extract_homepage_signals(text)
        self.assertTrue(signals["has_funding"])

    def test_detects_staffing_agency(self):
        text = "We are a staffing agency providing recruitment solutions."
        signals = _extract_homepage_signals(text)
        self.assertTrue(signals["is_staffing"])

    def test_detects_inactive_domain(self):
        text = "This domain is for sale. Buy this domain today."
        signals = _extract_homepage_signals(text)
        self.assertTrue(signals["is_inactive"])

    def test_short_page_lacks_content(self):
        text = "Welcome."
        signals = _extract_homepage_signals(text)
        self.assertFalse(signals["has_content"])


class TestCareersLinkDiscovery(unittest.TestCase):

    def test_finds_careers_link(self):
        html = """
        <html><body>
          <nav>
            <a href="/about">About</a>
            <a href="/careers">Careers</a>
            <a href="/contact">Contact</a>
          </nav>
        </body></html>
        """
        result = _find_careers_link(html, "https://example.com")
        self.assertIsNotNone(result)
        self.assertIn("careers", result)

    def test_finds_jobs_link(self):
        html = '<html><body><a href="/jobs">Open Jobs</a></body></html>'
        result = _find_careers_link(html, "https://example.com")
        self.assertIsNotNone(result)

    def test_returns_none_if_no_careers_link(self):
        html = '<html><body><a href="/about">About</a></body></html>'
        result = _find_careers_link(html, "https://example.com")
        self.assertIsNone(result)

    def test_careers_link_is_absolute(self):
        html = '<html><body><a href="/careers">Careers</a></body></html>'
        result = _find_careers_link(html, "https://example.com")
        self.assertTrue(result.startswith("https://"))


class TestHeadcountScores(unittest.TestCase):

    def test_sweet_spot_11_50(self):
        self.assertEqual(HEADCOUNT_SCORES["11-50"], 90.0)

    def test_large_company_lower_score(self):
        self.assertLess(HEADCOUNT_SCORES["1000+"], HEADCOUNT_SCORES["11-50"])

    def test_all_bands_present(self):
        expected = {"1-10", "11-50", "51-200", "201-500", "501-1000", "1000+", "unknown"}
        self.assertEqual(set(HEADCOUNT_SCORES.keys()), expected)

    def test_all_scores_in_range(self):
        for band, score in HEADCOUNT_SCORES.items():
            self.assertGreater(score, 0, f"{band} score must be > 0")
            self.assertLessEqual(score, 100, f"{band} score must be <= 100")


class TestATSDetection(unittest.TestCase):

    def test_detects_lever_from_url(self):
        ats_type, slug = ATSDetector.detect(
            "https://jobs.lever.co/mycompany", ""
        )
        self.assertEqual(ats_type, "lever")
        self.assertEqual(slug, "mycompany")

    def test_detects_greenhouse_from_url_query(self):
        url = "https://boards.greenhouse.io/embed/job_board?for=mytoken"
        ats_type, token = ATSDetector.detect(url, "")
        self.assertEqual(ats_type, "greenhouse")
        self.assertEqual(token, "mytoken")

    def test_detects_greenhouse_from_direct_url(self):
        url = "https://boards.greenhouse.io/mycompany"
        ats_type, token = ATSDetector.detect(url, "")
        self.assertEqual(ats_type, "greenhouse")
        self.assertEqual(token, "mycompany")

    def test_detects_greenhouse_from_iframe(self):
        html = """
        <html><body>
          <iframe src="https://boards.greenhouse.io/embed/job_board?for=secrettoken">
          </iframe>
        </body></html>
        """
        ats_type, token = ATSDetector.detect("https://careers.example.com", html)
        self.assertEqual(ats_type, "greenhouse")
        self.assertEqual(token, "secrettoken")

    def test_detects_lever_from_html_link(self):
        html = """
        <html><body>
          <a href="https://jobs.lever.co/myco/abc123">Apply here</a>
        </body></html>
        """
        ats_type, slug = ATSDetector.detect("https://careers.example.com", html)
        self.assertEqual(ats_type, "lever")
        self.assertEqual(slug, "myco")

    def test_falls_back_to_generic(self):
        ats_type, token = ATSDetector.detect(
            "https://example.com/careers",
            "<html><body><p>No jobs found</p></body></html>",
        )
        self.assertEqual(ats_type, "generic")
        self.assertIsNone(token)


if __name__ == "__main__":
    unittest.main()
