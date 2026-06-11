#!/usr/bin/env python3
"""
run_agent.py — Job Agent CLI entry point.

Usage:
  python run_agent.py --setup              Build and confirm candidate profile
  python run_agent.py                      Full pipeline run (all companies)
  python run_agent.py --dry-run            Research + score only, no generation
  python run_agent.py --limit 5            Process only the first 5 companies
  python run_agent.py --company "Stripe"   Process a single company by name
  python run_agent.py --force-refresh      Re-research even if cached
  python run_agent.py --review "Stripe"    Preview artifacts for a company
"""

import sys
from pathlib import Path
from typing import Optional

import click
from dotenv import load_dotenv
from rich.console import Console

# Load .env before anything else so ANTHROPIC_API_KEY is available
load_dotenv()

console = Console()


def _load_config():
    """Load config with a friendly error message on failure."""
    from agent.config import load_config
    try:
        return load_config("config.yaml")
    except FileNotFoundError as exc:
        console.print(f"\n[bold red]Error:[/bold red] {exc}")
        sys.exit(1)
    except ValueError as exc:
        console.print(f"\n[bold red]Config error:[/bold red] {exc}")
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--setup",
    is_flag=True,
    default=False,
    help="Build and confirm the candidate profile from resume.pdf.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Research and score companies only — no LLM generation or artifact output.",
)
@click.option(
    "--limit",
    default=None,
    type=int,
    metavar="N",
    help="Process only the first N companies from companies.xlsx.",
)
@click.option(
    "--company",
    default=None,
    metavar="NAME",
    help='Process a single company by name (e.g. --company "Stripe").',
)
@click.option(
    "--force-refresh",
    is_flag=True,
    default=False,
    help="Ignore cached research and re-scrape all companies from scratch.",
)
@click.option(
    "--review",
    default=None,
    metavar="NAME",
    help='Print generated artifacts for a company (e.g. --review "Stripe").',
)
def main(
    setup: bool,
    dry_run: bool,
    limit: Optional[int],
    company: Optional[str],
    force_refresh: bool,
    review: Optional[str],
) -> None:
    """
    Job Agent — Application generation engine.

    Researches companies, scores role fit, and generates tailored cover
    letters, application Q&As, and outreach drafts ready for manual review.

    First time? Run: python run_agent.py --setup
    """
    from agent.orchestrator import Orchestrator

    config = _load_config()
    agent = Orchestrator(config=config)

    if setup:
        agent.setup(force_rebuild=force_refresh)

    elif review:
        agent.review(company=review)

    else:
        agent.run(
            dry_run=dry_run,
            limit=limit,
            company=company,
            force_refresh=force_refresh,
        )


if __name__ == "__main__":
    main()
