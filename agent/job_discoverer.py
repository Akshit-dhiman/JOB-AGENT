"""
agent/job_discoverer.py -- Orchestrates job discovery and JD extraction.

For each researched company:
  1. Select discovery method based on ATS type (Greenhouse / Lever / generic)
  2. Fetch job listings
  3. Filter by target_roles (positive) and ROLE_KEYWORDS_NEGATIVE (negative)
  4. For each passing job: fetch full JD text
  5. LLM call (Haiku) to extract structured fields from JD text
  6. Persist all jobs to SQLite

Also computes hiring_signal_score, which feeds into the Opportunity Score.
"""

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.company_researcher import CompanyResearchResult
from agent.config import Config
from llm.client import LLMClient
from scrapers.job_parser import ATSDetector, JobListing, JobParser
from scrapers.website_scraper import AsyncScraper

PROMPT_DIR = Path("llm/prompts")

# Maximum number of JDs to fully extract per company (cost control)
MAX_JDS_PER_COMPANY = 8


@dataclass
class JobRecord:
    """A fully processed job record ready for match scoring."""
    job_id: int
    company_id: int
    company_name: str
    company_summary: str
    quality_score: float
    company_size_score: float
    title: str
    url: str
    location: str
    remote_flag: bool
    source: str
    date_posted: Optional[str]
    raw_description: str
    # Parsed fields (from Haiku extraction)
    parsed_skills: List[str] = field(default_factory=list)
    parsed_years_exp: Optional[int] = None
    parsed_tech_stack: List[str] = field(default_factory=list)
    parsed_salary: Optional[str] = None
    role_type: str = "unknown"
    seniority: str = "unknown"
    # Computed signal
    hiring_signal_score: float = 50.0


class JobDiscoverer:
    """
    Discovers jobs for a list of researched companies.
    Call discover_for_company() per company within the async orchestrator.
    """

    def __init__(
        self,
        config: Config,
        llm: LLMClient,
        conn: sqlite3.Connection,
        scraper: AsyncScraper,
    ) -> None:
        self._cfg = config
        self._llm = llm
        self._conn = conn
        self._scraper = scraper
        self._parser = JobParser(
            target_roles=config.preferences.target_roles,
            timeout=config.scraping.timeout_seconds,
        )

    async def discover_for_company(
        self, company: CompanyResearchResult
    ) -> List[JobRecord]:
        """
        Full job discovery pipeline for one company.
        Returns JobRecord list for all passing jobs with extracted JD fields.
        """
        if company.status == "skipped" or company.company_id < 0:
            return []

        # 1. Discover raw listings from the appropriate source
        raw_listings = await self._get_listings(company)

        # 2. Filter by role
        filtered = self._parser.filter_by_roles(raw_listings)
        if not filtered:
            self._update_company_status(company.company_id, "jobs_found")
            return []

        # 3. Compute hiring_signal_score before truncating
        hiring_signal = _compute_hiring_signal_score(
            total_filtered_jobs=len(filtered),
            listings=filtered,
        )

        # 4. Cap to MAX_JDS_PER_COMPANY for cost control
        to_process = filtered[:MAX_JDS_PER_COMPANY]

        # 5. Fetch full JD text for each job concurrently
        jd_pages = await self._scraper.fetch_many([j.url for j in to_process])

        # 6. For each job: extract structured fields via Haiku
        records: List[JobRecord] = []
        for listing, page in zip(to_process, jd_pages):
            raw_desc = page.text if page.ok else ""
            parsed = self._extract_jd_fields(listing.title, company.name, raw_desc)

            job_id = self._upsert_job(
                company_id=company.company_id,
                listing=listing,
                raw_desc=raw_desc,
                parsed=parsed,
            )

            records.append(JobRecord(
                job_id=job_id,
                company_id=company.company_id,
                company_name=company.name,
                company_summary=company.company_summary,
                quality_score=company.quality_score,
                company_size_score=company.company_size_score,
                title=listing.title,
                url=listing.url,
                location=listing.location,
                remote_flag=listing.remote_flag,
                source=listing.source,
                date_posted=listing.date_posted,
                raw_description=raw_desc,
                parsed_skills=parsed.get("required_skills", []),
                parsed_years_exp=parsed.get("required_years_exp"),
                parsed_tech_stack=parsed.get("tech_stack", []),
                parsed_salary=parsed.get("salary_range"),
                role_type=parsed.get("role_type", "unknown"),
                seniority=parsed.get("seniority", "unknown"),
                hiring_signal_score=hiring_signal,
            ))

        self._update_company_status(company.company_id, "jobs_found")
        return records

    # -- Private: listing acquisition ------------------------------------------

    async def _get_listings(self, company: CompanyResearchResult) -> List[JobListing]:
        """Route to the right discovery method based on ATS type."""
        if company.ats_type == "greenhouse" and company.greenhouse_token:
            listings = await self._parser.from_greenhouse(company.greenhouse_token)
            # Update token in DB if not saved yet
            if listings:
                return listings
            # Fall through to generic if API returns nothing

        if company.ats_type == "lever" and company.lever_slug:
            listings = await self._parser.from_lever(company.lever_slug)
            if listings:
                return listings
            # Fall through to generic

        # Generic: scrape careers page HTML
        if company.careers_page:
            page = await self._scraper.fetch(company.careers_page)
            if page.ok:
                return JobParser.from_html(page.html, page.url, company.name)

        return []

    # -- Private: JD extraction -----------------------------------------------

    def _extract_jd_fields(
        self, title: str, company_name: str, jd_text: str
    ) -> Dict[str, Any]:
        """Call Haiku to extract structured fields from JD raw text."""
        if not jd_text.strip():
            return {}

        prompt_path = PROMPT_DIR / "jd_extraction.txt"
        template = prompt_path.read_text(encoding="utf-8")
        user_prompt = (
            template
            .replace("{{JOB_TITLE}}", title)
            .replace("{{COMPANY_NAME}}", company_name)
            .replace("{{JD_TEXT}}", jd_text[:5000])
        )
        system = (
            "You are a precise JSON-only job description parser. "
            "Output valid JSON and nothing else."
        )
        try:
            raw = self._llm.call_cheap(
                system=system,
                user=user_prompt,
                purpose="jd_extraction",
                use_cache=True,
            )
            return _parse_json_safe(raw)
        except Exception:
            return {}

    # -- Private: SQLite -------------------------------------------------------

    def _upsert_job(
        self,
        company_id: int,
        listing: JobListing,
        raw_desc: str,
        parsed: Dict[str, Any],
    ) -> int:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO jobs
              (company_id, title, url, location, remote_flag, source,
               date_posted, raw_description, parsed_skills, parsed_years_exp,
               parsed_tech_stack, parsed_salary, created_at)
            VALUES
              (:company_id, :title, :url, :location, :remote_flag, :source,
               :date_posted, :raw_desc, :skills, :years_exp,
               :tech_stack, :salary, :now)
            ON CONFLICT(url) DO UPDATE SET
              raw_description  = excluded.raw_description,
              parsed_skills    = excluded.parsed_skills,
              parsed_years_exp = excluded.parsed_years_exp,
              parsed_tech_stack = excluded.parsed_tech_stack,
              parsed_salary    = excluded.parsed_salary
            """,
            {
                "company_id":  company_id,
                "title":       listing.title,
                "url":         listing.url,
                "location":    listing.location,
                "remote_flag": int(listing.remote_flag),
                "source":      listing.source,
                "date_posted": listing.date_posted,
                "raw_desc":    raw_desc[:50_000],
                "skills":      json.dumps(parsed.get("required_skills", [])),
                "years_exp":   parsed.get("required_years_exp"),
                "tech_stack":  json.dumps(parsed.get("tech_stack", [])),
                "salary":      parsed.get("salary_range"),
                "now":         now,
            },
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id FROM jobs WHERE url = ?", (listing.url,)
        ).fetchone()
        return row["id"] if row else -1

    def _update_company_status(self, company_id: int, status: str) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            "UPDATE companies SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, company_id),
        )
        self._conn.commit()


# -- Hiring signal score -------------------------------------------------------

def _compute_hiring_signal_score(
    total_filtered_jobs: int,
    listings: List[JobListing],
) -> float:
    """
    Compute the hiring_signal_score (0-100) from observable signals.

    Signals:
      3+ relevant roles open:     +40
      Any role posted < 14 days:  +30 (requires date_posted)
      5+ total eng roles:         +20
      Any role posted < 7 days:   +10 extra bonus
    """
    score = 0.0

    if total_filtered_jobs >= 3:
        score += 40.0
    elif total_filtered_jobs >= 1:
        score += 20.0

    if total_filtered_jobs >= 5:
        score += 20.0

    # Check posting recency
    from datetime import date
    today = date.today()
    for listing in listings:
        if listing.date_posted:
            try:
                posted = date.fromisoformat(listing.date_posted)
                days_ago = (today - posted).days
                if days_ago <= 7:
                    score += 10.0
                    break  # only count once
            except ValueError:
                pass

    for listing in listings:
        if listing.date_posted:
            try:
                posted = date.fromisoformat(listing.date_posted)
                days_ago = (today - posted).days
                if days_ago <= 14:
                    score += 30.0
                    break  # only count once
            except ValueError:
                pass

    return min(100.0, score)


def _parse_json_safe(text: str) -> Dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        return {}
