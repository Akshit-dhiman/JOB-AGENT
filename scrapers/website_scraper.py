"""
scrapers/website_scraper.py -- Async HTTP client with per-domain rate limiting,
exponential-backoff retry, and BeautifulSoup text extraction.

Design rules:
  - Single AsyncScraper instance shared across all pipeline phases.
  - Global asyncio.Semaphore caps simultaneous connections.
  - Per-domain asyncio.Lock + sleep enforces minimum delay between
    requests to the same host.
  - Never raises on a failed fetch; returns ScrapedPage with ok=False
    so callers can handle gracefully.
"""

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from agent.config import ScrapingConfig

# Rotate through a short set of realistic UA strings.
USER_AGENTS = [
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
]

_UA_INDEX = 0


def _next_ua() -> str:
    global _UA_INDEX
    ua = USER_AGENTS[_UA_INDEX % len(USER_AGENTS)]
    _UA_INDEX += 1
    return ua


@dataclass
class ScrapedPage:
    """Result of a single HTTP fetch."""
    url: str
    ok: bool
    status_code: int = 0
    html: str = ""
    # Plain text with tags stripped
    text: str = ""
    # <title> tag content
    title: str = ""
    # <meta name="description"> content
    description: str = ""
    error: str = ""

    @property
    def domain(self) -> str:
        return urlparse(self.url).netloc


class AsyncScraper:
    """
    Async HTTP scraper shared across the pipeline.

    Usage::

        async with AsyncScraper(config.scraping) as scraper:
            page = await scraper.fetch("https://example.com")
            pages = await scraper.fetch_many(["https://a.com", "https://b.com"])
    """

    def __init__(self, cfg: ScrapingConfig) -> None:
        self._cfg = cfg
        self._semaphore = asyncio.Semaphore(cfg.max_concurrent)
        # Per-domain lock so only one request runs per domain at a time (rate limit)
        self._domain_locks: Dict[str, asyncio.Lock] = {}
        # Timestamp of last completed request per domain
        self._domain_last_req: Dict[str, float] = {}
        self._client: Optional[httpx.AsyncClient] = None

    # -- Context manager -------------------------------------------------------

    async def __aenter__(self) -> "AsyncScraper":
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._cfg.timeout_seconds),
            follow_redirects=self._cfg.follow_redirects,
            limits=httpx.Limits(
                max_connections=self._cfg.max_concurrent + 5,
                max_keepalive_connections=self._cfg.max_concurrent,
            ),
        )
        return self

    async def __aexit__(self, *_) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    # -- Public API ------------------------------------------------------------

    async def fetch(self, url: str) -> ScrapedPage:
        """
        Fetch a single URL, respecting global semaphore and per-domain delay.
        Never raises -- returns ScrapedPage with ok=False on any failure.
        """
        if not self._client:
            raise RuntimeError("AsyncScraper must be used as async context manager.")

        domain = urlparse(url).netloc or url
        lock = self._get_domain_lock(domain)

        async with self._semaphore:
            async with lock:
                await self._enforce_domain_delay(domain)
                page = await self._fetch_with_retry(url)
                self._domain_last_req[domain] = time.monotonic()
                return page

    async def fetch_many(self, urls: List[str]) -> List[ScrapedPage]:
        """
        Fetch multiple URLs concurrently, respecting the global semaphore.
        Returns results in the same order as the input list.
        """
        tasks = [self.fetch(url) for url in urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        pages = []
        for url, result in zip(urls, results):
            if isinstance(result, Exception):
                pages.append(ScrapedPage(url=url, ok=False, error=str(result)))
            else:
                pages.append(result)
        return pages

    # -- Static helpers --------------------------------------------------------

    @staticmethod
    def extract_text(html: str) -> str:
        """Strip HTML tags and return clean plain text."""
        soup = BeautifulSoup(html, "lxml")
        # Remove noise elements
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
            tag.decompose()
        return " ".join(soup.get_text(separator=" ").split())

    @staticmethod
    def extract_title(html: str) -> str:
        soup = BeautifulSoup(html, "lxml")
        tag = soup.find("title")
        return tag.get_text(strip=True) if tag else ""

    @staticmethod
    def extract_description(html: str) -> str:
        soup = BeautifulSoup(html, "lxml")
        meta = soup.find("meta", attrs={"name": re.compile(r"description", re.I)})
        if meta and meta.get("content"):
            return meta["content"].strip()
        og = soup.find("meta", property="og:description")
        if og and og.get("content"):
            return og["content"].strip()
        return ""

    @staticmethod
    def find_links(
        html: str,
        base_url: str,
        pattern: Optional[str] = None,
        text_pattern: Optional[str] = None,
    ) -> List[str]:
        """
        Extract href links from HTML, optionally filtered by URL pattern
        or visible link text pattern (both as regex strings).
        """
        soup = BeautifulSoup(html, "lxml")
        links = []
        compiled_url = re.compile(pattern, re.I) if pattern else None
        compiled_text = re.compile(text_pattern, re.I) if text_pattern else None

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            absolute = urljoin(base_url, href)
            text = a.get_text(strip=True)

            if compiled_url and not compiled_url.search(absolute):
                continue
            if compiled_text and not compiled_text.search(text):
                continue
            links.append(absolute)

        # Deduplicate while preserving order
        seen = set()
        result = []
        for link in links:
            if link not in seen:
                seen.add(link)
                result.append(link)
        return result

    # -- Private ---------------------------------------------------------------

    def _get_domain_lock(self, domain: str) -> asyncio.Lock:
        if domain not in self._domain_locks:
            self._domain_locks[domain] = asyncio.Lock()
        return self._domain_locks[domain]

    async def _enforce_domain_delay(self, domain: str) -> None:
        """Sleep if needed to respect min_delay_seconds for this domain."""
        if self._cfg.min_delay_seconds <= 0:
            return
        last = self._domain_last_req.get(domain)
        if last is not None:
            elapsed = time.monotonic() - last
            if elapsed < self._cfg.min_delay_seconds:
                await asyncio.sleep(self._cfg.min_delay_seconds - elapsed)

    async def _fetch_with_retry(self, url: str) -> ScrapedPage:
        """Attempt the request up to max_retries times with exponential backoff."""
        last_error = ""
        for attempt in range(max(1, self._cfg.max_retries)):
            try:
                headers = {"User-Agent": _next_ua(), "Accept-Language": "en-US,en;q=0.9"}
                resp = await self._client.get(url, headers=headers)

                # Retry on rate-limit or server errors
                if resp.status_code in (429, 503, 504, 502) and attempt < self._cfg.max_retries - 1:
                    wait = 2 ** attempt
                    await asyncio.sleep(wait)
                    last_error = f"HTTP {resp.status_code}"
                    continue

                html = resp.text
                return ScrapedPage(
                    url=str(resp.url),
                    ok=resp.is_success,
                    status_code=resp.status_code,
                    html=html,
                    text=self.extract_text(html),
                    title=self.extract_title(html),
                    description=self.extract_description(html),
                )

            except httpx.TimeoutException:
                last_error = "timeout"
                if attempt < self._cfg.max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
            except httpx.RequestError as exc:
                last_error = str(exc)
                if attempt < self._cfg.max_retries - 1:
                    await asyncio.sleep(2 ** attempt)

        return ScrapedPage(url=url, ok=False, error=f"Failed after {self._cfg.max_retries} attempts: {last_error}")
