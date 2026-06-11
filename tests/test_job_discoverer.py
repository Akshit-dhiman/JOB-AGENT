"""
tests/test_job_discoverer.py -- Unit tests for job discovery logic.

Covers:
  - Greenhouse JSON response parsing
  - Lever JSON response parsing
  - HTML careers page job link extraction
  - Role filtering (positive + negative keywords)
  - Hiring signal score computation
  - Remote flag detection
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from typing import List

from scrapers.job_parser import JobListing, JobParser, ATSDetector, _is_remote, _looks_like_job_url
from agent.job_discoverer import _compute_hiring_signal_score


class TestRoleFiltering(unittest.TestCase):
    """Tests for JobParser.filter_by_roles()."""

    def _make_parser(self, target_roles=None):
        return JobParser(
            target_roles=target_roles or [
                "Software Engineer",
                "Backend Engineer",
                "Full Stack Engineer",
                "Platform Engineer",
            ]
        )

    def test_keeps_matching_roles(self):
        parser = self._make_parser()
        jobs = [
            JobListing(title="Senior Software Engineer", url="https://a.com/jobs/1"),
            JobListing(title="Backend Engineer", url="https://a.com/jobs/2"),
        ]
        result = parser.filter_by_roles(jobs)
        self.assertEqual(len(result), 2)

    def test_filters_sales_roles(self):
        parser = self._make_parser()
        jobs = [
            JobListing(title="Software Engineer", url="https://a.com/jobs/1"),
            JobListing(title="Sales Engineer", url="https://a.com/jobs/2"),
        ]
        result = parser.filter_by_roles(jobs)
        # "sales" in title -> filtered out
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].title, "Software Engineer")

    def test_filters_non_matching_roles(self):
        parser = self._make_parser()
        jobs = [
            JobListing(title="Marketing Manager", url="https://a.com/jobs/1"),
            JobListing(title="Financial Analyst", url="https://a.com/jobs/2"),
        ]
        result = parser.filter_by_roles(jobs)
        self.assertEqual(len(result), 0)

    def test_case_insensitive_matching(self):
        parser = self._make_parser()
        jobs = [
            JobListing(title="SENIOR SOFTWARE ENGINEER", url="https://a.com/jobs/1"),
        ]
        result = parser.filter_by_roles(jobs)
        self.assertEqual(len(result), 1)

    def test_empty_list(self):
        parser = self._make_parser()
        self.assertEqual(parser.filter_by_roles([]), [])


class TestHTMLJobExtraction(unittest.TestCase):
    """Tests for JobParser.from_html()."""

    SAMPLE_HTML = """
    <html><body>
      <h2>Open Positions</h2>
      <ul>
        <li><a href="/jobs/software-engineer-remote">Software Engineer (Remote)</a></li>
        <li><a href="/jobs/backend-engineer">Backend Engineer</a></li>
        <li><a href="/careers/123">Platform Engineer</a></li>
        <li><a href="/about">About Us</a></li>
        <li><a href="#">Job Board</a></li>
      </ul>
    </body></html>
    """

    def test_extracts_job_links(self):
        jobs = JobParser.from_html(
            self.SAMPLE_HTML, "https://example.com", "Test Co"
        )
        # Should extract links matching job URL patterns
        titles = [j.title for j in jobs]
        self.assertTrue(
            any("Software Engineer" in t or "Backend Engineer" in t for t in titles),
            f"Expected job titles in: {titles}",
        )

    def test_excludes_anchor_only_links(self):
        jobs = JobParser.from_html(self.SAMPLE_HTML, "https://example.com")
        urls = [j.url for j in jobs]
        self.assertNotIn("#", urls)

    def test_deduplicates_links(self):
        html = """
        <html><body>
          <a href="/jobs/eng-1">Engineer</a>
          <a href="/jobs/eng-1">Engineer</a>
        </body></html>
        """
        jobs = JobParser.from_html(html, "https://example.com")
        urls = [j.url for j in jobs]
        self.assertEqual(len(urls), len(set(urls)))


class TestGreenhouseResponseParsing(unittest.TestCase):
    """Tests for JobParser.from_greenhouse() using mocked HTTP."""

    GREENHOUSE_RESPONSE = {
        "jobs": [
            {
                "id": 1001,
                "title": "Senior Software Engineer",
                "location": {"name": "Remote"},
                "absolute_url": "https://boards.greenhouse.io/co/jobs/1001",
                "updated_at": "2024-01-15T10:30:00.000Z",
            },
            {
                "id": 1002,
                "title": "Marketing Manager",
                "location": {"name": "New York"},
                "absolute_url": "https://boards.greenhouse.io/co/jobs/1002",
                "updated_at": "2024-01-10T08:00:00.000Z",
            },
        ]
    }

    def test_parses_greenhouse_response(self):
        import asyncio

        async def run():
            with patch("httpx.AsyncClient") as MockClient:
                mock_resp = MagicMock()
                mock_resp.is_success = True
                mock_resp.json.return_value = self.GREENHOUSE_RESPONSE

                mock_client_instance = AsyncMock()
                mock_client_instance.get = AsyncMock(return_value=mock_resp)
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client_instance)
                MockClient.return_value.__aexit__ = AsyncMock(return_value=None)

                parser = JobParser(target_roles=["Software Engineer"])
                jobs = await parser.from_greenhouse("mytoken")
            return jobs

        jobs = asyncio.run(run())
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].title, "Senior Software Engineer")
        self.assertEqual(jobs[0].source, "greenhouse")
        self.assertTrue(jobs[0].remote_flag)
        self.assertEqual(jobs[0].date_posted, "2024-01-15")

    def test_greenhouse_api_failure_returns_empty(self):
        import asyncio

        async def run():
            with patch("httpx.AsyncClient") as MockClient:
                mock_resp = MagicMock()
                mock_resp.is_success = False

                mock_client_instance = AsyncMock()
                mock_client_instance.get = AsyncMock(return_value=mock_resp)
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client_instance)
                MockClient.return_value.__aexit__ = AsyncMock(return_value=None)

                parser = JobParser(target_roles=["Software Engineer"])
                return await parser.from_greenhouse("badtoken")

        jobs = asyncio.run(run())
        self.assertEqual(jobs, [])


class TestLeverResponseParsing(unittest.TestCase):
    """Tests for JobParser.from_lever() using mocked HTTP."""

    LEVER_RESPONSE = [
        {
            "id": "uuid-1",
            "text": "Backend Engineer",
            "categories": {"location": "Remote", "team": "Engineering"},
            "hostedUrl": "https://jobs.lever.co/myco/uuid-1",
            "createdAt": 1705312200000,  # Unix ms
        },
        {
            "id": "uuid-2",
            "text": "Sales Manager",
            "categories": {"location": "San Francisco"},
            "hostedUrl": "https://jobs.lever.co/myco/uuid-2",
            "createdAt": 1705312200000,
        },
    ]

    def test_parses_lever_response(self):
        import asyncio

        async def run():
            with patch("httpx.AsyncClient") as MockClient:
                mock_resp = MagicMock()
                mock_resp.is_success = True
                mock_resp.json.return_value = self.LEVER_RESPONSE

                mock_client_instance = AsyncMock()
                mock_client_instance.get = AsyncMock(return_value=mock_resp)
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client_instance)
                MockClient.return_value.__aexit__ = AsyncMock(return_value=None)

                parser = JobParser(target_roles=["Backend Engineer"])
                return await parser.from_lever("myco")

        jobs = asyncio.run(run())
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].title, "Backend Engineer")
        self.assertEqual(jobs[0].source, "lever")
        self.assertTrue(jobs[0].remote_flag)
        self.assertIsNotNone(jobs[0].date_posted)


class TestRemoteDetection(unittest.TestCase):

    def test_remote_in_location(self):
        self.assertTrue(_is_remote("Remote"))
        self.assertTrue(_is_remote("Fully Remote"))
        self.assertTrue(_is_remote("New York / Remote"))

    def test_non_remote_location(self):
        self.assertFalse(_is_remote("San Francisco, CA"))
        self.assertFalse(_is_remote("New York"))
        self.assertFalse(_is_remote(""))


class TestHiringSignalScore(unittest.TestCase):

    def test_many_jobs_scores_high(self):
        listings = [
            JobListing(title=f"Engineer {i}", url=f"http://a.com/{i}")
            for i in range(5)
        ]
        score = _compute_hiring_signal_score(5, listings)
        self.assertGreater(score, 50)

    def test_one_job_scores_lower(self):
        listings = [JobListing(title="Engineer", url="http://a.com/1")]
        score_many = _compute_hiring_signal_score(5, listings)
        score_one = _compute_hiring_signal_score(1, listings)
        self.assertLess(score_one, score_many)

    def test_recent_posting_boosts_score(self):
        from datetime import date, timedelta
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        old = "2020-01-01"
        listings_new = [JobListing(title="E", url="http://a.com/1", date_posted=yesterday)]
        listings_old = [JobListing(title="E", url="http://a.com/1", date_posted=old)]
        score_new = _compute_hiring_signal_score(1, listings_new)
        score_old = _compute_hiring_signal_score(1, listings_old)
        self.assertGreater(score_new, score_old)

    def test_score_capped_at_100(self):
        from datetime import date, timedelta
        today = date.today().isoformat()
        listings = [
            JobListing(title=f"E {i}", url=f"http://a.com/{i}", date_posted=today)
            for i in range(10)
        ]
        score = _compute_hiring_signal_score(10, listings)
        self.assertLessEqual(score, 100.0)


if __name__ == "__main__":
    unittest.main()
