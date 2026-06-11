"""
agent/company_researcher.py -- Company research orchestrator.

For each company:
  1. Fetch homepage (async)
  2. Extract signals -> quality_score (rule-based, no LLM)
  3. Discover careers page URL
  4. Fetch careers page (async)
  5. Detect ATS type (Greenhouse / Lever / generic)
  6. LLM synthesis -> company_summary, industry, headcount [Haiku, cached]
  7. Compute company_size_score from headcount estimate
  8. Persist all findings to SQLite

Designed to be called from the orchestrator in async batches.
"""

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from agent.config import Config
from llm.client import LLMClient
from scrapers.job_parser import ATSDetector, CAREERS_PATHS
from scrapers.website_scraper import AsyncScraper, ScrapedPage

PROMPT_DIR = Path("llm/prompts")

# Keywords that indicate a staffing / outsourcing / recruiting firm
STAFFING_SIGNALS = [
    "staffing agency", "staffing solution", "staffing firm",
    "recruitment agency", "outsourcing", "body shop",
    "we place candidates", "we find talent for", "temp agency",
    "staff augmentation",
]

FUNDING_SIGNALS = [
    "series a", "series b", "series c", "series d", "seed round",
    "raised $", "million in funding", "venture backed", "vc-backed",
    "sequoia", "a16z", "andreessen horowitz", "y combinator",
    "recently raised", "new funding",
]

TECH_SIGNALS = [
    "api", "saas", "platform", "software", "developer", "engineer",
    "machine learning", "artificial intelligence", "cloud", "data",
    "infrastructure", "devtools", "open source",
]

INACTIVE_SIGNALS = [
    "under construction", "coming soon", "parked domain",
    "buy this domain", "domain for sale", "this website is for sale",
]

# Headcount band -> size score mapping
HEADCOUNT_SCORES: Dict[str, float] = {
    "1-10":     65.0,
    "11-50":    90.0,
    "51-200":   85.0,
    "201-500":  75.0,
    "501-1000": 60.0,
    "1000+":    45.0,
    "unknown":  50.0,
}


@dataclass
class CompanyResearchResult:
    company_id: int
    name: str
    website: str
    careers_page: Optional[str]
    industry: str
    company_summary: str
    headcount_estimate: str
    quality_score: float
    company_size_score: float
    greenhouse_token: Optional[str]
    lever_slug: Optional[str]
    ats_type: str
    status: str
    skip_reason: Optional[str] = None


class CompanyResearcher:
    """
    Orchestrates the research pipeline for one or many companies.
    Intended to be used within an AsyncScraper context.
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

    # -- Public API ------------------------------------------------------------

    async def research_batch(
        self,
        companies: List[Dict[str, Any]],
        force_refresh: bool = False,
    ) -> List[CompanyResearchResult]:
        """
        Research a list of companies concurrently (bounded by the scraper semaphore).
        Returns results for all companies (including skipped ones).
        """
        tasks = [
            self._research_one(company, force_refresh)
            for company in companies
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        output = []
        for company, result in zip(companies, results):
            if isinstance(result, Exception):
                # Log the error and mark as failed
                self._mark_failed(company.get("name", "unknown"), str(result))
                output.append(CompanyResearchResult(
                    company_id=-1,
                    name=company.get("name", ""),
                    website=company.get("website", ""),
                    careers_page=None,
                    industry="",
                    company_summary="",
                    headcount_estimate="unknown",
                    quality_score=0.0,
                    company_size_score=50.0,
                    greenhouse_token=None,
                    lever_slug=None,
                    ats_type="generic",
                    status="failed",
                    skip_reason=str(result),
                ))
            else:
                output.append(result)
        return output

    async def _research_one(
        self,
        company: Dict[str, Any],
        force_refresh: bool,
    ) -> CompanyResearchResult:
        name = company.get("name", "").strip()
        website = _normalise_url(company.get("website", "") or "")

        # Check if already researched and not forcing refresh
        if not force_refresh:
            existing = self._load_from_db(name)
            if existing:
                return existing

        self._upsert_status(name, website, "researching")

        # 1. Resolve homepage URL if not provided
        if not website:
            website = await self._discover_website(name)
        if not website:
            return self._skip(name, website, "Could not resolve website URL")

        # 2. Fetch homepage
        home = await self._scraper.fetch(website)
        
        home_text = ""
        home_html = ""
        quality_score = 0.0
        
        if home.ok:
            home_text = home.text
            home_html = home.html
            # 3. Extract signals and quality score
            signals = _extract_homepage_signals(home_text)
            quality_score, _ = _compute_quality_score(signals)
            
            if quality_score < self._cfg.scraping.min_quality_score:
                return self._skip(
                    name, website,
                    f"Low quality score ({quality_score:.0f} < {self._cfg.scraping.min_quality_score})",
                )
        
        # 4. Discover careers page
        careers_url = _find_careers_link(home_html, website) if home.ok else None
        if not careers_url:
            careers_url = await self._probe_careers_paths(website)
            
        if not careers_url:
            if not home.ok:
                return self._skip(
                    name, website,
                    f"Homepage unreachable (HTTP {home.status_code}) and no careers page resolved"
                )
            # Proceed if homepage resolved but no careers link found

        # 5. Fetch careers page
        careers_html = ""
        careers_text = ""
        if careers_url:
            careers_page = await self._scraper.fetch(careers_url)
            if careers_page.ok:
                careers_html = careers_page.html
                careers_text = careers_page.text
                if not home.ok:
                    quality_score = 65.0  # default when homepage blocked but careers resolves
                else:
                    quality_score = min(100.0, quality_score + 15)
            elif not home.ok:
                return self._skip(
                    name, website,
                    f"Homepage unreachable (HTTP {home.status_code}) and careers page unreachable"
                )

        # 6. Detect ATS
        ats_type, token_or_slug = ATSDetector.detect(
            careers_url or "", careers_html
        )
        greenhouse_token = token_or_slug if ats_type == "greenhouse" else None
        lever_slug = token_or_slug if ats_type == "lever" else None

        # 7. LLM company summary (Haiku, cached)
        # Use homepage text if available, fallback to careers page text
        research_source_text = home_text if home_text else careers_text
        llm_data = self._synthesise_with_llm(
            name, website, research_source_text[:4000]
        )

        company_summary = llm_data.get("company_summary", "")
        industry = llm_data.get("industry", "")
        headcount = llm_data.get("headcount_estimate", "unknown")
        is_staffing = llm_data.get("is_staffing_agency", False)
        is_parked = llm_data.get("is_parked_domain", False)

        # Override quality score for LLM-detected bad signals
        if is_staffing:
            quality_score = max(0.0, quality_score - 50)
        if is_parked:
            quality_score = 0.0

        if quality_score < self._cfg.scraping.min_quality_score:
            return self._skip(
                name, website,
                f"Quality too low after LLM check ({quality_score:.0f})",
            )

        company_size_score = HEADCOUNT_SCORES.get(headcount, 50.0)

        # 8. Persist to SQLite
        company_id = self._upsert_company(
            name=name,
            website=website,
            careers_page=careers_url,
            industry=industry,
            company_summary=company_summary,
            headcount_estimate=headcount,
            quality_score=quality_score,
            company_size_score=company_size_score,
            greenhouse_token=greenhouse_token,
            lever_slug=lever_slug,
            status="researched",
        )

        return CompanyResearchResult(
            company_id=company_id,
            name=name,
            website=website,
            careers_page=careers_url,
            industry=industry,
            company_summary=company_summary,
            headcount_estimate=headcount,
            quality_score=quality_score,
            company_size_score=company_size_score,
            greenhouse_token=greenhouse_token,
            lever_slug=lever_slug,
            ats_type=ats_type,
            status="researched",
        )

    # -- LLM synthesis ---------------------------------------------------------

    def _synthesise_with_llm(
        self, company_name: str, url: str, homepage_text: str
    ) -> Dict[str, Any]:
        """Call Haiku to extract structured company data from homepage text."""
        prompt_path = PROMPT_DIR / "company_summary.txt"
        template = prompt_path.read_text(encoding="utf-8")
        user_prompt = (
            template
            .replace("{{COMPANY_NAME}}", company_name)
            .replace("{{URL}}", url)
            .replace("{{HOMEPAGE_TEXT}}", homepage_text)
        )
        system = (
            "You are a precise JSON-only extractor. "
            "Output valid JSON and nothing else."
        )
        try:
            raw = self._llm.call_cheap(
                system=system,
                user=user_prompt,
                purpose="company_summary",
                use_cache=True,
            )
            return _parse_json_safe(raw)
        except Exception:
            return {
                "company_summary": "",
                "industry": "",
                "headcount_estimate": "unknown",
                "is_staffing_agency": False,
                "is_parked_domain": False,
            }

    # -- Helper: URL discovery -------------------------------------------------

    async def _discover_website(self, company_name: str) -> str:
        """
        Try to find the company homepage via DuckDuckGo search.
        Falls back to constructing a plausible URL.
        """
        # Simple slug: lowercase, spaces -> hyphens
        slug = re.sub(r"[^a-z0-9]+", "-", company_name.lower()).strip("-")
        guessed = f"https://www.{slug}.com"
        page = await self._scraper.fetch(guessed)
        if page.ok and page.status_code < 400:
            return guessed
        # Without a real search engine integration, return empty string
        return ""

    async def _probe_careers_paths(self, base_url: str) -> Optional[str]:
        """Try common careers path suffixes and return the first that responds."""
        urls = [urljoin(base_url, path) for path in CAREERS_PATHS]
        pages = await self._scraper.fetch_many(urls)
        for page in pages:
            if page.ok and page.status_code == 200:
                return page.url
        return None

    # -- SQLite helpers --------------------------------------------------------

    def _load_from_db(self, name: str) -> Optional[CompanyResearchResult]:
        """Load a previously researched company from SQLite."""
        row = self._conn.execute(
            "SELECT * FROM companies WHERE name = ? AND status = 'researched'",
            (name,),
        ).fetchone()
        if not row:
            return None
        return CompanyResearchResult(
            company_id=row["id"],
            name=row["name"],
            website=row["website"] or "",
            careers_page=row["careers_page"],
            industry=row["industry"] or "",
            company_summary=row["company_summary"] or "",
            headcount_estimate=row["headcount_estimate"] or "unknown",
            quality_score=row["quality_score"] or 0.0,
            company_size_score=row["company_size_score"] or 50.0,
            greenhouse_token=row["greenhouse_token"],
            lever_slug=row["lever_slug"],
            ats_type=("greenhouse" if row["greenhouse_token"] else
                      "lever" if row["lever_slug"] else "generic"),
            status="researched",
        )

    def _upsert_status(self, name: str, website: str, status: str) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO companies (name, website, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at
            """,
            (name, website, status, now, now),
        )
        self._conn.commit()

    def _upsert_company(self, **kwargs) -> int:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO companies
              (name, website, careers_page, industry, company_summary,
               headcount_estimate, quality_score, company_size_score,
               greenhouse_token, lever_slug, status, last_researched,
               created_at, updated_at)
            VALUES
              (:name, :website, :careers_page, :industry, :company_summary,
               :headcount_estimate, :quality_score, :company_size_score,
               :greenhouse_token, :lever_slug, :status, :now, :now, :now)
            ON CONFLICT(name) DO UPDATE SET
              website           = excluded.website,
              careers_page      = excluded.careers_page,
              industry          = excluded.industry,
              company_summary   = excluded.company_summary,
              headcount_estimate = excluded.headcount_estimate,
              quality_score     = excluded.quality_score,
              company_size_score = excluded.company_size_score,
              greenhouse_token  = excluded.greenhouse_token,
              lever_slug        = excluded.lever_slug,
              status            = excluded.status,
              last_researched   = excluded.last_researched,
              updated_at        = excluded.updated_at
            """,
            {**kwargs, "now": now},
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id FROM companies WHERE name = ?", (kwargs["name"],)
        ).fetchone()
        return row["id"] if row else -1

    def _skip(self, name: str, website: str, reason: str) -> CompanyResearchResult:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO companies (name, website, status, skip_reason, created_at, updated_at)
            VALUES (?, ?, 'skipped', ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
              status = 'skipped', skip_reason = excluded.skip_reason,
              updated_at = excluded.updated_at
            """,
            (name, website, reason, now, now),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT id FROM companies WHERE name = ?", (name,)
        ).fetchone()
        company_id = row["id"] if row else -1
        return CompanyResearchResult(
            company_id=company_id, name=name, website=website,
            careers_page=None, industry="", company_summary="",
            headcount_estimate="unknown", quality_score=0.0,
            company_size_score=50.0, greenhouse_token=None,
            lever_slug=None, ats_type="generic",
            status="skipped", skip_reason=reason,
        )

    def _mark_failed(self, name: str, error: str) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO companies (name, status, skip_reason, created_at, updated_at)
            VALUES (?, 'failed', ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
              status = 'failed', skip_reason = excluded.skip_reason,
              updated_at = excluded.updated_at
            """,
            (name, error[:500], now, now),
        )
        self._conn.commit()


# -- Module-level helpers ------------------------------------------------------

def _normalise_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _extract_homepage_signals(text: str) -> Dict[str, bool]:
    text_lower = text.lower()
    return {
        "has_content":       len(text) > 200,
        "has_tech_signals":  any(s in text_lower for s in TECH_SIGNALS),
        "has_funding":       any(s in text_lower for s in FUNDING_SIGNALS),
        "is_staffing":       any(s in text_lower for s in STAFFING_SIGNALS),
        "is_inactive":       any(s in text_lower for s in INACTIVE_SIGNALS),
    }


def _compute_quality_score(signals: Dict[str, bool]) -> Tuple[float, Dict]:
    score = 0.0
    breakdown: Dict[str, float] = {}

    if signals.get("has_content"):
        score += 20.0;   breakdown["has_content"] = +20

    if signals.get("has_tech_signals"):
        score += 30.0;   breakdown["has_tech_signals"] = +30

    if signals.get("has_funding"):
        score += 20.0;   breakdown["has_funding"] = +20

    if signals.get("is_staffing"):
        score -= 50.0;   breakdown["is_staffing"] = -50

    if signals.get("is_inactive"):
        score = 0.0;     breakdown["is_inactive"] = -100

    return max(0.0, min(100.0, score)), breakdown


def _find_careers_link(html: str, base_url: str) -> Optional[str]:
    """Find a careers/jobs link on the homepage."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    careers_pattern = re.compile(
        r"(careers|jobs|work.with.us|join.us|hiring|openings|positions)", re.I
    )
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True)
        href = a["href"]
        if careers_pattern.search(text) or careers_pattern.search(href):
            absolute = urljoin(base_url, href)
            if absolute != base_url:  # exclude self-links
                return absolute
    return None


def _parse_json_safe(text: str) -> Dict[str, Any]:
    """Parse JSON from LLM response, stripping markdown fences."""
    import re
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        import json
        return json.loads(cleaned)
    except Exception:
        return {}
