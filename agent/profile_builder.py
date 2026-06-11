"""
agent/profile_builder.py — Resume PDF → confirmed candidate_profile.json.

Pipeline:
  1. Extract raw text from resume.pdf using pdfplumber (column-aware).
  2. Call LLM (Haiku) with profile_extraction prompt to get structured JSON.
  3. Validate the JSON has minimum required fields.
  4. Print a human-readable summary to terminal.
  5. Ask the user to confirm, edit, or abort.
  6. Save confirmed profile to data/candidate_profile.json.

The profile is the single source of truth for all downstream generation.
Never re-parse unless --force-refresh is passed or the resume file changes.
"""

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pdfplumber
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich import box

from agent.config import Config
from llm.client import LLMClient

PROFILE_PATH = Path("data/candidate_profile.json")
PROMPT_PATH = Path("llm/prompts/profile_extraction.txt")

console = Console()

# Minimum fields that must be non-null/non-empty for the profile to be valid.
REQUIRED_FIELDS = ["name", "email"]


class ProfileBuilder:
    def __init__(self, config: Config, llm: LLMClient) -> None:
        self.config = config
        self.llm = llm

    # ── Public API ────────────────────────────────────────────────────────────

    def build(self, force_rebuild: bool = False) -> dict:
        """
        Build (or load) the candidate profile.

        If an existing confirmed profile exists and force_rebuild is False,
        loads and returns it without hitting the LLM.

        Returns the profile dict.
        """
        if PROFILE_PATH.exists() and not force_rebuild:
            console.print(
                f"[dim]Loading existing profile from {PROFILE_PATH}[/dim]"
            )
            return self._load()

        console.print("\n[bold cyan]── Building candidate profile ──[/bold cyan]")

        resume_path = self.config.candidate.resume_path
        console.print(f"  Extracting text from [bold]{resume_path}[/bold]...")

        raw_text = self._extract_pdf_text(resume_path)
        if not raw_text.strip():
            raise ValueError(
                f"Could not extract any text from '{resume_path}'. "
                f"The PDF may be image-based or password-protected. "
                f"Please provide a text-selectable PDF."
            )

        console.print(
            f"  Extracted {len(raw_text):,} characters. "
            f"Sending to LLM for parsing..."
        )

        profile = self._parse_with_llm(raw_text)
        self._validate(profile)

        # Merge any values already known from config (e.g. urls that the
        # candidate set explicitly there) — config takes precedence.
        profile = self._merge_config_overrides(profile)

        return profile

    def confirm_with_user(self, profile: dict) -> dict:
        """
        Display the profile summary and ask the user to confirm.
        Returns the (possibly re-loaded) confirmed profile.
        """
        self._print_profile_summary(profile)

        console.print(
            "\n[bold]Is this profile correct?[/bold] "
            "([green]y[/green]=yes / [yellow]e[/yellow]=edit manually / "
            "[red]n[/red]=abort)"
        )
        choice = input("  → ").strip().lower()

        if choice == "y":
            self._save(profile)
            console.print(
                f"[green]✓[/green] Profile saved to [bold]{PROFILE_PATH}[/bold]"
            )
            return profile

        elif choice == "e":
            self._save(profile)
            console.print(
                f"\n[yellow]Profile saved to [bold]{PROFILE_PATH}[/bold].[/yellow]\n"
                f"Open that file, make your corrections, then re-run:\n"
                f"  [bold]python run_agent.py --setup[/bold]\n"
                f"The agent will reload the edited file on next run."
            )
            raise SystemExit(0)

        else:
            console.print(
                "[red]Aborted.[/red] Fix your resume.pdf or config.yaml "
                "and run --setup again."
            )
            raise SystemExit(1)

    # ── Private: extraction ───────────────────────────────────────────────────

    @staticmethod
    def _extract_pdf_text(resume_path: str) -> str:
        """
        Extract text from the PDF. pdfplumber handles multi-column layouts
        by extracting words with their x/y positions and sorting them into
        reading order.
        """
        text_parts: list[str] = []
        with pdfplumber.open(resume_path) as pdf:
            for page in pdf.pages:
                # Use extract_text with layout=True for better column handling.
                page_text = page.extract_text(layout=True)
                if page_text:
                    text_parts.append(page_text)
        return "\n".join(text_parts)

    def _parse_with_llm(self, resume_text: str) -> dict:
        """Call the LLM with the extraction prompt and parse the JSON response."""
        prompt_template = PROMPT_PATH.read_text(encoding="utf-8")
        user_prompt = prompt_template.replace("{{RESUME_TEXT}}", resume_text)

        system = (
            "You are a precise JSON-only resume parser. "
            "Follow the schema and rules exactly. "
            "Output valid JSON and nothing else."
        )

        # Profile extraction is never cached (resume may change between runs).
        raw_response = self.llm.call_cheap(
            system=system,
            user=user_prompt,
            purpose="profile_extraction",
            use_cache=False,
            max_tokens=3000,
        )

        return self._extract_json(raw_response)

    @staticmethod
    def _extract_json(text: str) -> dict:
        """
        Parse JSON from the LLM response, stripping any accidental markdown
        code fences the model may have added despite instructions.
        """
        # Strip ```json ... ``` fences if present
        cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"LLM returned invalid JSON during profile extraction.\n"
                f"Raw response:\n{text[:500]}\n\n"
                f"JSON error: {exc}"
            ) from exc

    # ── Private: validation ───────────────────────────────────────────────────

    @staticmethod
    def _validate(profile: dict) -> None:
        missing = [f for f in REQUIRED_FIELDS if not profile.get(f)]
        if missing:
            raise ValueError(
                f"Profile extraction is missing required fields: {missing}. "
                f"Check that your resume.pdf contains your name and email address."
            )

    # ── Private: config merge ─────────────────────────────────────────────────

    def _merge_config_overrides(self, profile: dict) -> dict:
        """
        Fields set in config.yaml take precedence over what was extracted
        from the PDF (user's explicit intent > LLM inference).
        """
        c = self.config.candidate
        if c.name:
            profile["name"] = c.name
        if c.email:
            profile["email"] = c.email
        if c.phone:
            profile["phone"] = c.phone
        if c.location:
            profile["location"] = c.location
        if c.linkedin_url:
            profile["linkedin_url"] = c.linkedin_url
        if c.github_url:
            profile["github_url"] = c.github_url
        if c.portfolio_url:
            profile["portfolio_url"] = c.portfolio_url
        return profile

    # ── Private: persistence ──────────────────────────────────────────────────

    @staticmethod
    def _save(profile: dict) -> None:
        PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with PROFILE_PATH.open("w", encoding="utf-8") as f:
            json.dump(profile, f, indent=2, ensure_ascii=False)

    @staticmethod
    def _load() -> dict:
        with PROFILE_PATH.open(encoding="utf-8") as f:
            return json.load(f)

    # ── Private: display ──────────────────────────────────────────────────────

    @staticmethod
    def _print_profile_summary(profile: dict) -> None:
        """Render a rich terminal summary of the extracted profile."""
        console.print()

        # Header panel
        name = profile.get("name") or "Unknown"
        email = profile.get("email") or "—"
        phone = profile.get("phone") or "—"
        location = profile.get("location") or "—"
        console.print(Panel(
            f"[bold]{name}[/bold]\n"
            f"{email}  ·  {phone}  ·  {location}",
            title="[cyan]Extracted Candidate Profile[/cyan]",
            border_style="cyan",
        ))

        # Links
        links = [
            ("LinkedIn",  profile.get("linkedin_url")),
            ("GitHub",    profile.get("github_url")),
            ("Portfolio", profile.get("portfolio_url")),
        ]
        for label, url in links:
            if url:
                console.print(f"  [dim]{label}:[/dim] {url}")

        # Education
        education = profile.get("education") or []
        if education:
            console.print("\n[bold]Education[/bold]")
            for edu in education:
                deg = edu.get("degree", "")
                field = edu.get("field", "")
                inst = edu.get("institution", "")
                year = edu.get("graduation_year", "")
                console.print(f"  • {deg} {field} — {inst} ({year})")

        # Experience
        experience = profile.get("experience") or []
        if experience:
            console.print("\n[bold]Experience[/bold]")
            for exp in experience:
                title = exp.get("title", "")
                company = exp.get("company", "")
                start = exp.get("start_date", "")
                end = exp.get("end_date", "")
                console.print(f"  • [bold]{title}[/bold] @ {company}  ({start} – {end})")
                for bullet in (exp.get("bullets") or [])[:2]:
                    console.print(f"      [dim]{bullet[:90]}[/dim]")

        # Skills summary
        skills = profile.get("skills") or []
        technologies = profile.get("technologies") or []
        all_skills = list(dict.fromkeys(skills + technologies))  # dedup, preserve order
        if all_skills:
            console.print(f"\n[bold]Skills & Technologies[/bold]")
            console.print(f"  {', '.join(all_skills[:20])}")
            if len(all_skills) > 20:
                console.print(f"  [dim]… and {len(all_skills) - 20} more[/dim]")

        # Counts
        console.print(
            f"\n[dim]Projects: {len(profile.get('projects') or [])}  ·  "
            f"Achievements: {len(profile.get('achievements') or [])}  ·  "
            f"Certifications: {len(profile.get('certifications') or [])}[/dim]"
        )
        console.print()
