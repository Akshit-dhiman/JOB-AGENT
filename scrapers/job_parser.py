"""
scrapers/job_parser.py -- Three-source job discovery: careers page HTML,
Greenhouse public API, and Lever public API.

ATS Detection (precedence order):
  1. careers page URL contains jobs.lever.co/{slug}
  2. careers page URL contains greenhouse.io  -> extract ?for= token
  3. HTML contains iframe src=boards.greenhouse.io -> extract token
  4. HTML contains any link to lever.co/apply/
  5. Fallback: generic BeautifulSoup link scraping

Greenhouse API (no auth required):
  GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs

Lever API (no auth required):
  GET https://api.lever.co/v0/postings/{slug}?mode=json
"""

import asyncio
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

# Role keywords for filtering (case-insensitive substring match)
ROLE_KEYWORDS_NEGATIVE = [
    "sales", "marketing", "finance", "hr ", "human resource",
    "legal", "recruiter", "recruitement", "operations manager",
    "office manager", "executive assistant", "accountant",
    "content writer", "copywriter", "social media",
    "customer success", "account executive", "account manager",
    "business development",
]

# Careers page path candidates to try in order
CAREERS_PATHS = [
    "/careers", "/jobs", "/work-with-us", "/join-us",
    "/join", "/team", "/about/careers", "/company/careers",
    "/openings", "/positions", "/we-are-hiring",
]

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
LEVER_API = "https://api.lever.co/v0/postings/{slug}?mode=json"
GITHUB_API = "https://api.github.com/orgs/{org}/members?per_page=30"


@dataclass
class JobListing:
    """A single job listing as discovered from any source."""
    title: str
    url: str
    company_name: str = ""
    location: str = ""
    remote_flag: bool = False
    source: str = "careers_page"   # 'careers_page' | 'greenhouse' | 'lever'
    date_posted: Optional[str] = None  # ISO date string
    raw_description: str = ""


class ATSDetector:
    """Identifies which ATS a company uses from its careers page URL and HTML."""

    @staticmethod
    def detect(careers_url: str, html: str) -> Tuple[str, Optional[str]]:
        """
        Returns (ats_type, token_or_slug).

        ats_type: 'greenhouse' | 'lever' | 'generic'
        token_or_slug: the API identifier, or None for generic.
        """
        # 1. Lever via URL
        lever_match = re.search(r"jobs\.lever\.co/([^/?#]+)", careers_url, re.I)
        if lever_match:
            return "lever", lever_match.group(1)

        # 2. Greenhouse via URL query param
        gh_url_match = re.search(
            r"boards\.greenhouse\.io/embed/job_board\?for=([^&\"'#]+)", careers_url, re.I
        )
        if gh_url_match:
            return "greenhouse", gh_url_match.group(1)

        # 3. Greenhouse via direct boards URL
        gh_direct = re.search(r"boards\.greenhouse\.io/([^/?#\"']+)", careers_url, re.I)
        if gh_direct:
            return "greenhouse", gh_direct.group(1)

        if not html:
            return "generic", None

        soup = BeautifulSoup(html, "lxml")

        # 4. Greenhouse via iframe src
        for iframe in soup.find_all("iframe", src=True):
            src = iframe["src"]
            m = re.search(r"boards\.greenhouse\.io/embed/job_board\?for=([^&\"'#]+)", src, re.I)
            if m:
                return "greenhouse", m.group(1)

        # 5. Greenhouse via script tags
        for script in soup.find_all("script", src=True):
            if "greenhouse" in script.get("src", "").lower():
                # Try to find token elsewhere on the page
                page_text = html
                m = re.search(r"Grnhse\.Setup\.PageType.*?token[\"']?\s*[:=]\s*[\"']([^\"']+)", page_text, re.I)
                if m:
                    return "greenhouse", m.group(1)

        # 6. Lever via any link on the page
        for a in soup.find_all("a", href=True):
            href = a["href"]
            lm = re.search(r"jobs\.lever\.co/([^/?#\"']+)", href, re.I)
            if lm:
                return "lever", lm.group(1)

        # 7. Lever via apply links
        for a in soup.find_all("a", href=True):
            if "lever.co/apply/" in a["href"].lower():
                lm = re.search(r"lever\.co/apply/([^/?#\"']+)", a["href"], re.I)
                if lm:
                    return "lever", lm.group(1)

        return "generic", None


class JobParser:
    """
    Discovers job listings from Greenhouse API, Lever API, or HTML scraping.
    All methods are async to allow concurrent JD fetching later.
    """

    def __init__(self, target_roles: List[str], timeout: float = 15.0) -> None:
        self.target_roles = [r.lower() for r in target_roles]
        self._timeout = timeout

    # -- Source-specific discovery --------------------------------------------

    async def from_greenhouse(self, token: str) -> List[JobListing]:
        """Fetch jobs from Greenhouse public API. Returns all jobs (unfiltered)."""
        url = GREENHOUSE_API.format(token=token)
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(url)
            if not resp.is_success:
                return []
            data = resp.json()
        except Exception:
            return []

        jobs = []
        for item in data.get("jobs", []):
            location = item.get("location", {}).get("name", "")
            updated = item.get("updated_at", "")
            # Greenhouse updated_at: "2024-01-15T10:30:00.000Z" -> truncate to date
            date_str = updated[:10] if updated else None
            jobs.append(JobListing(
                title=item.get("title", ""),
                url=item.get("absolute_url", ""),
                location=location,
                remote_flag=_is_remote(location),
                source="greenhouse",
                date_posted=date_str,
            ))
        return jobs

    async def from_lever(self, slug: str) -> List[JobListing]:
        """Fetch jobs from Lever public API. Returns all jobs (unfiltered)."""
        url = LEVER_API.format(slug=slug)
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(url)
            if not resp.is_success:
                return []
            data = resp.json()
        except Exception:
            return []

        jobs = []
        for item in data:
            cats = item.get("categories", {})
            location = cats.get("location", "")
            # Lever timestamps are Unix ms
            created_ms = item.get("createdAt", 0)
            date_str = None
            if created_ms:
                from datetime import datetime, timezone
                date_str = datetime.fromtimestamp(
                    created_ms / 1000, tz=timezone.utc
                ).strftime("%Y-%m-%d")

            jobs.append(JobListing(
                title=item.get("text", ""),
                url=item.get("hostedUrl", ""),
                location=location,
                remote_flag=_is_remote(location),
                source="lever",
                date_posted=date_str,
            ))
        return jobs

    @staticmethod
    def from_html(html: str, base_url: str, company_name: str = "") -> List[JobListing]:
        """
        Extract job listings from a careers page HTML by finding links
        that look like individual job postings.
        """
        if not html:
            return []

        soup = BeautifulSoup(html, "lxml")
        jobs = []
        seen_urls = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue

            from urllib.parse import urljoin
            absolute = urljoin(base_url, href)
            if absolute in seen_urls:
                continue

            text = a.get_text(strip=True)
            if not text or len(text) < 5 or len(text) > 120:
                continue

            # Heuristic: the link URL should suggest a job posting
            if not _looks_like_job_url(absolute):
                continue

            seen_urls.add(absolute)
            jobs.append(JobListing(
                title=text,
                url=absolute,
                company_name=company_name,
                source="careers_page",
            ))

        return jobs

    # -- Filtering ------------------------------------------------------------

    def filter_by_roles(self, jobs: List[JobListing]) -> List[JobListing]:
        """
        Keep jobs whose title matches at least one target role keyword,
        and does not match any negative keyword.
        """
        result = []
        for job in jobs:
            title_lower = job.title.lower()

            # Negative filter first
            if any(neg in title_lower for neg in ROLE_KEYWORDS_NEGATIVE):
                continue

            # Normalize title for better matching (e.g. full-stack -> full stack)
            title_norm = title_lower.replace("-", " ")

            # Positive filter: must match at least one target role
            if any(role_kw in title_lower or role_kw in title_norm for role_kw in self.target_roles):
                result.append(job)

        return result


# -- Module-level helpers ------------------------------------------------------

def _is_remote(location: str) -> bool:
    return bool(re.search(r"\bremote\b", location, re.I))


def _looks_like_job_url(url: str) -> bool:
    """
    Heuristic: URL path suggests a job posting page, not a category page.
    Greenhouse, Lever, and many custom career sites follow recognisable patterns.
    """
    path = urlparse(url).path.lower()
    positive_patterns = [
        r"/jobs/\w",
        r"/careers/\w",
        r"/openings/\w",
        r"/positions/\w",
        r"/roles/\w",
        r"/apply/",
        r"/posting/",
        r"greenhouse\.io/",
        r"lever\.co/",
        r"/job/\w",
        r"/job-detail",
        r"/vacancy",
    ]
    for pattern in positive_patterns:
        if re.search(pattern, url, re.I):
            return True
    return False
