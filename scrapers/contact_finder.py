"""
scrapers/contact_finder.py -- Contact discovery from public sources.

Sources (in priority order, no LinkedIn):
  1. Company /team and /about pages  -- name + role extraction
  2. Company blog author bylines     -- name + role
  3. GitHub public org members       -- name + GitHub profile
  4. Job posting bylines             -- "Hiring Manager: X" patterns

Contact priority ranks:
  1 = Hiring Manager
  2 = Engineering Manager / Head of Engineering
  3 = VP Engineering / VP of Engineering
  4 = CTO / Chief Technology Officer
  5 = Founder / Co-Founder / CEO (small companies only)
  6 = Recruiter / Talent / People

Results are stored in the `contacts` SQLite table via the caller.
"""

import asyncio
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from scrapers.website_scraper import AsyncScraper

TEAM_PATHS = ["/team", "/about", "/about-us", "/company/team",
              "/company/about", "/people", "/leadership", "/who-we-are"]

BLOG_PATHS = ["/blog", "/engineering", "/tech", "/engineering-blog",
              "/news", "/updates"]

GITHUB_MEMBERS_API = "https://api.github.com/orgs/{org}/members?per_page=30"

# Role priority mapping (lower int = higher priority)
ROLE_PRIORITY = {
    r"hiring manager":         1,
    r"engineering manager":    2,
    r"head of engineering":    2,
    r"head of eng":            2,
    r"vp.{0,5}engineering":    3,
    r"vp.{0,5}eng":            3,
    r"vice president.{0,10}eng": 3,
    r"cto":                    4,
    r"chief technology":       4,
    r"founder":                5,
    r"co.founder":             5,
    r"co-founder":             5,
    r"chief executive":        5,
    r"recruiter":              6,
    r"talent":                 6,
    r"people ops":             6,
}


@dataclass
class Contact:
    name: str
    role: str
    source: str
    priority: int
    email: Optional[str] = None
    profile_url: Optional[str] = None


class ContactFinder:
    """
    Discovers public contact information for a company without using LinkedIn.
    """

    def __init__(self, scraper: AsyncScraper) -> None:
        self._scraper = scraper

    async def find_contacts(
        self,
        company_name: str,
        base_url: str,
        github_org: Optional[str] = None,
    ) -> List[Contact]:
        """
        Discover contacts across all available public sources.
        Returns a deduplicated list sorted by priority (1 = highest).
        """
        contacts: List[Contact] = []

        # 1. Team / about pages
        team_contacts = await self._scrape_team_pages(base_url)
        contacts.extend(team_contacts)

        # 2. Blog author bylines
        blog_contacts = await self._scrape_blog_authors(base_url)
        contacts.extend(blog_contacts)

        # 3. GitHub org members (no auth, rate-limited to 60 req/hr)
        if github_org:
            gh_contacts = await self._fetch_github_members(github_org)
            contacts.extend(gh_contacts)

        # Deduplicate by name (case-insensitive), keeping highest-priority entry
        seen: dict = {}
        for c in contacts:
            key = c.name.lower().strip()
            if key not in seen or c.priority < seen[key].priority:
                seen[key] = c

        return sorted(seen.values(), key=lambda c: c.priority)

    def save_contacts(
        self,
        contacts: List[Contact],
        company_id: int,
        conn: sqlite3.Connection,
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for c in contacts:
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO contacts
                      (company_id, name, role, source, email, profile_url, priority, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (company_id, c.name, c.role, c.source,
                     c.email, c.profile_url, c.priority, now),
                )
            except Exception:
                pass
        conn.commit()

    # -- Private ---------------------------------------------------------------

    async def _scrape_team_pages(self, base_url: str) -> List[Contact]:
        contacts = []
        urls = [urljoin(base_url, p) for p in TEAM_PATHS]
        pages = await self._scraper.fetch_many(urls)
        for page in pages:
            if not page.ok:
                continue
            contacts.extend(_extract_contacts_from_html(page.html, page.url, "team_page"))
        return contacts

    async def _scrape_blog_authors(self, base_url: str) -> List[Contact]:
        contacts = []
        urls = [urljoin(base_url, p) for p in BLOG_PATHS]
        pages = await self._scraper.fetch_many(urls)
        for page in pages:
            if not page.ok:
                continue
            contacts.extend(_extract_contacts_from_html(page.html, page.url, "blog"))
        return contacts

    @staticmethod
    async def _fetch_github_members(org: str) -> List[Contact]:
        url = GITHUB_MEMBERS_API.format(org=org)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    url,
                    headers={"Accept": "application/vnd.github.v3+json"},
                )
            if not resp.is_success:
                return []
            members = resp.json()
        except Exception:
            return []

        contacts = []
        for m in members[:15]:  # cap to avoid excessive API calls
            name = m.get("name") or m.get("login", "")
            if not name:
                continue
            contacts.append(Contact(
                name=name,
                role="",
                source="github",
                priority=6,
                profile_url=m.get("html_url"),
            ))
        return contacts


# -- Module-level helpers ------------------------------------------------------

def _extract_contacts_from_html(html: str, page_url: str, source: str) -> List[Contact]:
    """
    Attempt to extract person names and roles from a team/about/blog page.

    Strategy:
    - Look for JSON-LD structured data (schema.org/Person)
    - Look for common HTML patterns: h2/h3 followed by p.role, or cards
    - Extract mailto: email addresses
    """
    contacts: List[Contact] = []
    if not html:
        return contacts

    soup = BeautifulSoup(html, "lxml")

    # 1. JSON-LD structured data (most reliable)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            import json
            data = json.loads(script.string or "")
            persons = []
            if isinstance(data, list):
                persons = [d for d in data if d.get("@type") == "Person"]
            elif data.get("@type") == "Person":
                persons = [data]
            elif data.get("@type") in ("Organization", "WebPage"):
                members = data.get("employee", data.get("member", []))
                persons = [m for m in members if m.get("@type") == "Person"]

            for p in persons:
                name = p.get("name", "").strip()
                role = p.get("jobTitle", "").strip()
                email = p.get("email", "").replace("mailto:", "").strip() or None
                if name:
                    contacts.append(Contact(
                        name=name,
                        role=role,
                        source=source,
                        priority=_role_priority(role),
                        email=email,
                        profile_url=page_url,
                    ))
        except Exception:
            pass

    # 2. mailto links (direct email extraction)
    emails_by_context: dict = {}
    for a in soup.find_all("a", href=re.compile(r"^mailto:", re.I)):
        email = a["href"].replace("mailto:", "").split("?")[0].strip()
        context_text = a.get_text(strip=True)
        if email and "@" in email:
            emails_by_context[email] = context_text

    # 3. Card pattern: look for elements that contain a name-like heading
    #    followed by a role-like sub-heading
    for card in soup.find_all(["article", "div", "li"], class_=re.compile(
        r"(team|person|member|employee|staff|bio|card)", re.I
    )):
        name_tag = card.find(["h2", "h3", "h4", "strong", "b"])
        if not name_tag:
            continue
        name = name_tag.get_text(strip=True)
        if not _looks_like_person_name(name):
            continue

        # Role is often in the next sibling or a <p> / <span> within the card
        role_tag = name_tag.find_next_sibling(["p", "span", "div"])
        role = role_tag.get_text(strip=True) if role_tag else ""
        if len(role) > 80:
            role = ""  # Too long to be a job title

        # Avoid duplicating names already found via JSON-LD
        existing_names = {c.name.lower() for c in contacts}
        if name.lower() not in existing_names:
            contacts.append(Contact(
                name=name,
                role=role,
                source=source,
                priority=_role_priority(role),
                profile_url=page_url,
            ))

    return contacts


def _role_priority(role: str) -> int:
    """Return the priority integer for a role string (1=highest)."""
    role_lower = role.lower()
    for pattern, priority in ROLE_PRIORITY.items():
        if re.search(pattern, role_lower):
            return priority
    return 6  # default to recruiter-level priority


def _looks_like_person_name(text: str) -> bool:
    """Rough heuristic: 2-4 words, mostly alphabetic, no digits."""
    words = text.split()
    if not (2 <= len(words) <= 4):
        return False
    if any(char.isdigit() for char in text):
        return False
    if len(text) > 50:
        return False
    return True
