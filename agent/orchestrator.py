"""
agent/orchestrator.py -- Pipeline controller (Sprint 1 + Sprint 2).

Sprint 1: --setup mode (profile build + confirm)
Sprint 2: full async pipeline
  1. Load companies from companies.xlsx
  2. Research phase: async batch (CompanyResearcher)
  3. Job discovery: sequential per company (JobDiscoverer)
  4. Match scoring: sequential per job (JobMatcher)
  5. [Sprint 3] Generation (stubs)
  6. Dry-run: print ranked table instead of generating artifacts

Structured logging:
  - structlog to terminal (human-readable)
  - JSON log file at logs/run_{run_id}.jsonl
"""

import asyncio
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import openpyxl
import structlog
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn
from rich.table import Table
from rich import box

from agent.company_researcher import CompanyResearcher
from agent.config import Config
from agent.db import get_connection
from agent.job_discoverer import JobDiscoverer, JobRecord
from agent.job_matcher import JobMatcher, MatchResult
from agent.profile_builder import ProfileBuilder, PROFILE_PATH
from agent.cover_letter_writer import CoverLetterWriter
from agent.answer_generator import AnswerGenerator
from agent.outreach_writer import OutreachWriter
from agent.output_assembler import OutputAssembler
from agent.sheet_updater import SheetUpdater
from llm.client import LLMClient, CostLimitError
from scrapers.website_scraper import AsyncScraper

console = Console()


def _configure_logging(run_id: str) -> None:
    """Configure structlog: JSON to file, human-readable to stderr."""
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"run_{run_id}.jsonl"

    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.PrintLoggerFactory(
            file=log_path.open("a", encoding="utf-8")
        ),
    )


class Orchestrator:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.conn: sqlite3.Connection = get_connection()
        self.run_id: str = self._new_run_id()
        self.llm = LLMClient(
            config=config,
            conn=self.conn,
            run_id=self.run_id,
        )
        _configure_logging(self.run_id)
        self._log = structlog.get_logger().bind(run_id=self.run_id)

    # -- Public entry points ---------------------------------------------------

    def setup(self, force_rebuild: bool = False) -> None:
        """Build and confirm the candidate profile. Called by --setup."""
        console.print(
            f"\n[bold cyan]JOB AGENT -- Setup[/bold cyan]  "
            f"[dim]run_id: {self.run_id}[/dim]"
        )
        console.rule()

        builder = ProfileBuilder(config=self.config, llm=self.llm)
        profile = builder.build(force_rebuild=force_rebuild)
        builder.confirm_with_user(profile)

        console.print(
            f"\n[bold green]Setup complete.[/bold green] "
            f"LLM cost: [bold]{self.llm.cost_summary()}[/bold]\n"
            f"Run [bold]python run_agent.py[/bold] to start processing companies."
        )

    def run(
        self,
        dry_run: bool = False,
        limit: Optional[int] = None,
        company: Optional[str] = None,
        force_refresh: bool = False,
    ) -> None:
        """Entry point for the full pipeline. Delegates to async implementation."""
        try:
            asyncio.run(
                self._run_async(
                    dry_run=dry_run,
                    limit=limit,
                    company_filter=company,
                    force_refresh=force_refresh,
                )
            )
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted. Progress saved to SQLite.[/yellow]")
        except CostLimitError as exc:
            console.print(f"\n[bold red]Cost limit reached:[/bold red] {exc}")
            console.print("[dim]Increase max_cost_per_run_usd in config.yaml to continue.[/dim]")

    def review(self, company: str) -> None:
        """Print generated artifacts for a company."""
        # Find company match (case-insensitive substring match)
        row = self.conn.execute(
            "SELECT * FROM companies WHERE name LIKE ?", (f"%{company}%",)
        ).fetchone()

        if not row:
            console.print(f"[bold red]Error: No company matching '{company}' found in database.[/bold red]")
            return

        company_name = row["name"]
        company_id = row["id"]

        console.print(f"\n[bold cyan]Reviewing Artifacts for {company_name}[/bold cyan]")
        console.rule()

        # Find jobs
        jobs = self.conn.execute(
            "SELECT * FROM jobs WHERE company_id = ?", (company_id,)
        ).fetchall()

        if not jobs:
            console.print("[yellow]No jobs discovered for this company.[/yellow]")
            return

        has_artifacts = False
        for job in jobs:
            # Find artifacts
            artifacts = self.conn.execute(
                "SELECT * FROM artifacts WHERE job_id = ? ORDER BY id", (job["id"],)
            ).fetchall()

            if not artifacts:
                continue

            has_artifacts = True
            console.print(f"\n[bold green]Role: {job['title']}[/bold green] [dim]({job['url']})[/dim]")
            console.print("=" * 60)

            for art in artifacts:
                art_type = art["artifact_type"].replace("_", " ").title()
                path = Path(art["file_path"])

                console.print(f"\n[bold yellow]{art_type}[/bold yellow] [dim]({path})[/dim]")
                console.print("-" * 60)

                if path.exists():
                    content = path.read_text(encoding="utf-8")
                    console.print(content)
                else:
                    console.print(f"[red]Error: Artifact file not found at {path}[/red]")
                console.print("-" * 60)

        if not has_artifacts:
            console.print("[yellow]No artifacts generated for this company yet.[/yellow]")

    # -- Async pipeline --------------------------------------------------------

    async def _run_async(
        self,
        dry_run: bool,
        limit: Optional[int],
        company_filter: Optional[str],
        force_refresh: bool,
    ) -> None:
        """Full async pipeline: research -> discovery -> scoring -> [generation]."""
        mode_label = "[yellow]DRY RUN[/yellow]" if dry_run else "[green]FULL RUN[/green]"
        console.print(
            f"\n[bold cyan]JOB AGENT -- Run[/bold cyan]  "
            f"{mode_label}  [dim]{self.run_id}[/dim]"
        )
        console.rule()

        # Load candidate profile
        if not PROFILE_PATH.exists():
            console.print(
                "[bold red]No candidate profile found.[/bold red] "
                "Run [bold]python run_agent.py --setup[/bold] first."
            )
            return

        with PROFILE_PATH.open() as f:
            profile = json.load(f)
        console.print(f"  Profile: [bold]{profile.get('name')}[/bold]")

        # Load companies from xlsx
        companies = self._load_companies(company_filter=company_filter, limit=limit)
        if not companies:
            console.print("[yellow]No companies to process.[/yellow]")
            return

        console.print(f"  Companies to process: [bold]{len(companies)}[/bold]")
        self._log.info("run.start", companies=len(companies), dry_run=dry_run)

        self._upsert_run_log(len(companies))

        all_jobs: List[JobRecord] = []
        all_scores: List[MatchResult] = []

        async with AsyncScraper(self.config.scraping) as scraper:
            researcher = CompanyResearcher(
                config=self.config,
                llm=self.llm,
                conn=self.conn,
                scraper=scraper,
            )
            discoverer = JobDiscoverer(
                config=self.config,
                llm=self.llm,
                conn=self.conn,
                scraper=scraper,
            )
            matcher = JobMatcher(
                config=self.config,
                llm=self.llm,
                conn=self.conn,
            )

            # Phase 1: Research (async concurrent batches)
            console.print("\n[bold]Phase 1 -- Company Research[/bold]")
            research_results = await self._research_phase(
                researcher, companies, force_refresh
            )

            skipped = [r for r in research_results if r.status in ("skipped", "failed")]
            active = [r for r in research_results if r.status == "researched"]
            console.print(
                f"  Researched: [green]{len(active)}[/green]  "
                f"Skipped: [dim]{len(skipped)}[/dim]"
            )

            # Phase 2: Job Discovery (sequential per company)
            console.print("\n[bold]Phase 2 -- Job Discovery[/bold]")
            for company_rec in active:
                try:
                    jobs = await discoverer.discover_for_company(company_rec)
                    all_jobs.extend(jobs)
                    if jobs:
                        console.print(
                            f"  [green]{company_rec.name}[/green]: "
                            f"[bold]{len(jobs)}[/bold] matching roles"
                        )
                    else:
                        console.print(f"  [dim]{company_rec.name}: no matching roles[/dim]")
                    self._log.info(
                        "discovery.done",
                        company=company_rec.name,
                        jobs_found=len(jobs),
                    )
                except CostLimitError:
                    raise
                except Exception as exc:
                    self._log.error("discovery.error", company=company_rec.name, error=str(exc))

            console.print(f"\n  Total matching roles found: [bold]{len(all_jobs)}[/bold]")

            # Phase 3: Match Scoring
            console.print("\n[bold]Phase 3 -- Match Scoring[/bold]")
            for job in all_jobs:
                try:
                    result = matcher.score(job, profile)
                    all_scores.append(result)
                    self._log.info(
                        "scoring.done",
                        company=job.company_name,
                        role=job.title,
                        match=result.match_score,
                        opportunity=result.opportunity_score,
                        recommendation=result.recommendation,
                    )
                except CostLimitError:
                    raise
                except Exception as exc:
                    self._log.error("scoring.error", job_id=job.job_id, error=str(exc))

        # Phase 4: [Sprint 3] Generation (skipped in dry-run)
        passing_scores = [
            s for s in all_scores
            if s.match_score >= self.config.preferences.min_match_score
            and s.opportunity_score >= self.config.preferences.min_opportunity_score
        ]

        cl_writer = CoverLetterWriter(self.llm)
        ans_generator = AnswerGenerator(self.llm)
        outreach_writer = OutreachWriter(self.llm)
        assembler = OutputAssembler(self.config, self.run_id, self.conn)

        # Group passing scores by company_id
        job_map = {j.job_id: j for j in all_jobs}
        passing_by_company = {}
        for s in passing_scores:
            job = job_map.get(s.job_id)
            if not job:
                continue
            passing_by_company.setdefault(job.company_id, []).append((s, job))

        selected_pairs = []
        for company_id, pairs in passing_by_company.items():
            if self.config.preferences.generate_all_passing_roles:
                selected_pairs.extend(pairs)
            else:
                # Sort by opportunity score desc, then match score desc
                sorted_pairs = sorted(
                    pairs,
                    key=lambda x: (x[0].opportunity_score, x[0].match_score),
                    reverse=True
                )
                selected_pairs.append(sorted_pairs[0])

        generated_count = 0
        if dry_run:
            console.print("\n[bold yellow]Dry run -- no artifacts generated.[/bold yellow]")
        else:
            console.print("\n[bold]Phase 4 -- Generating Application Artifacts[/bold]")
            for score, job in selected_pairs:
                try:
                    console.print(f"  Generating package for [green]{job.company_name}[/green] ({job.title})...")
                    
                    cover_letter = cl_writer.generate(job, profile)
                    answers = ans_generator.generate(job, profile)
                    recruiter_outreach = outreach_writer.generate_recruiter_outreach(job, profile)
                    founder_outreach = outreach_writer.generate_founder_outreach(job, profile)
                    
                    assembler.write_application_package(
                        company_name=job.company_name,
                        company_summary=job.company_summary,
                        company_id=job.company_id,
                        job=job,
                        cover_letter=cover_letter,
                        answers=answers,
                        recruiter_outreach=recruiter_outreach,
                        founder_outreach=founder_outreach
                    )
                    generated_count += 1
                except Exception as exc:
                    self._log.error("generation.error", job_id=job.job_id, error=str(exc))
                    console.print(f"    [red]Failed to generate package for {job.company_name}: {exc}[/red]")

        # Write summary reports
        assembler.write_summary(
            active_count=len(active),
            roles_found=len(all_jobs),
            passing_scores=[p[0] for p in selected_pairs],
            skipped_companies=skipped,
            llm_cost=self.llm.run_cost
        )
        assembler.write_top_targets_report(all_scores, all_jobs)


        # Always print the ranked table
        self._print_results_table(all_jobs, all_scores)

        # Synchronise spreadsheet
        console.print("\n[bold]Phase 5 -- Syncing Spreadsheet Tracker[/bold]")
        try:
            updater = SheetUpdater(self.config, self.run_id, self.conn)
            updater.sync()
            console.print("  Spreadsheet synced successfully. ✓")
        except Exception as exc:
            self._log.error("sync.error", error=str(exc))
            console.print(f"  [red]Failed to sync spreadsheet tracker: {exc}[/red]")

        # Final cost summary
        self._complete_run_log(
            companies_processed=len(active),
            roles_found=len(all_jobs),
            artifacts_generated=generated_count,
            companies_skipped=len(skipped),
            total_cost=self.llm.run_cost,
        )
        console.print(
            f"\n[bold green]Run complete.[/bold green]  "
            f"LLM cost: [bold]{self.llm.cost_summary()}[/bold]"
        )
        self._log.info("run.complete", cost_usd=self.llm.run_cost)

    async def _research_phase(
        self,
        researcher: CompanyResearcher,
        companies: List[Dict[str, Any]],
        force_refresh: bool,
    ):
        """Research companies in batches using asyncio.gather."""
        batch_size = self.config.scraping.max_concurrent
        results = []
        for i in range(0, len(companies), batch_size):
            batch = companies[i : i + batch_size]
            console.print(
                f"  Batch {i // batch_size + 1}: "
                f"researching {len(batch)} companies..."
            )
            batch_results = await researcher.research_batch(batch, force_refresh)
            results.extend(batch_results)
            for r in batch_results:
                emoji = "[green]OK[/green]" if r.status == "researched" else "[dim]SKIP[/dim]"
                console.print(
                    f"    {emoji} {r.name} "
                    f"[dim](quality={r.quality_score:.0f}, {r.ats_type})[/dim]"
                )
        return results

    # -- Excel reader ----------------------------------------------------------

    def _load_companies(
        self,
        company_filter: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Read company list from companies.xlsx.

        Expected columns (case-insensitive): Company Name, Website, Status
        Other columns are ignored.
        """
        xlsx_path = Path("companies.xlsx")
        if not xlsx_path.exists():
            console.print("[bold red]companies.xlsx not found.[/bold red]")
            return []

        try:
            wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
            ws = wb.active
        except Exception as exc:
            console.print(f"[red]Could not open companies.xlsx: {exc}[/red]")
            return []

        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []

        # Find headers (first non-empty row)
        header_row = rows[0]
        headers = [
            str(h).strip().lower() if h else "" for h in header_row
        ]

        def col(name: str) -> Optional[int]:
            for i, h in enumerate(headers):
                if name in h:
                    return i
            return None

        name_col    = col("company") or col("name") or 0
        website_col = col("website") or col("url")
        status_col  = col("status")

        companies = []
        for row in rows[1:]:
            if not row or not row[name_col]:
                continue

            name = str(row[name_col]).strip()
            if not name:
                continue

            website = ""
            if website_col is not None and row[website_col]:
                website = str(row[website_col]).strip()

            status = ""
            if status_col is not None and row[status_col]:
                status = str(row[status_col]).strip().lower()

            # Deduplication: skip already-applied companies
            if (self.config.deduplication.skip_if_applied
                    and status in ("applied", "rejected", "offer")):
                continue

            # Single company filter
            if company_filter and company_filter.lower() not in name.lower():
                continue

            companies.append({"name": name, "website": website, "status": status})

        if limit:
            companies = companies[:limit]

        return companies

    # -- Terminal output -------------------------------------------------------

    def _print_results_table(
        self,
        jobs: List[JobRecord],
        scores: List[MatchResult],
    ) -> None:
        """Print a ranked table of all scored opportunities."""
        if not scores:
            console.print("\n[dim]No scored opportunities to display.[/dim]")
            return

        score_map = {s.job_id: s for s in scores}
        job_map = {j.job_id: j for j in jobs}

        ranked = sorted(
            scores,
            key=lambda s: s.opportunity_score,
            reverse=True,
        )

        table = Table(
            title="\nTop Opportunities",
            box=box.ROUNDED,
            show_lines=True,
            header_style="bold cyan",
        )
        table.add_column("#", style="dim", width=3)
        table.add_column("Company", min_width=18)
        table.add_column("Role", min_width=22)
        table.add_column("Match", justify="right", width=7)
        table.add_column("Opp.", justify="right", width=7)
        table.add_column("Action", width=9)

        for i, s in enumerate(ranked, 1):
            job = job_map.get(s.job_id)
            company = job.company_name if job else "—"
            role = job.title if job else "—"
            match_color = (
                "green" if s.match_score >= 75
                else "yellow" if s.match_score >= 60
                else "red"
            )
            opp_color = (
                "green" if s.opportunity_score >= 70
                else "yellow" if s.opportunity_score >= 50
                else "red"
            )
            rec_color = {
                "Apply": "bold green",
                "Monitor": "yellow",
                "Skip": "dim red",
            }.get(s.recommendation, "white")

            table.add_row(
                str(i),
                company[:20],
                role[:25],
                f"[{match_color}]{s.match_score:.0f}[/{match_color}]",
                f"[{opp_color}]{s.opportunity_score:.0f}[/{opp_color}]",
                f"[{rec_color}]{s.recommendation}[/{rec_color}]",
            )

        console.print(table)

    # -- Run log ---------------------------------------------------------------

    def _upsert_run_log(self, companies: int) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """
            INSERT OR IGNORE INTO run_log
              (run_id, started_at, companies_processed, status)
            VALUES (?, ?, ?, 'running')
            """,
            (self.run_id, now, companies),
        )
        self.conn.commit()

    def _complete_run_log(
        self,
        companies_processed: int,
        roles_found: int,
        artifacts_generated: int,
        companies_skipped: int,
        total_cost: float,
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """
            UPDATE run_log SET
              completed_at        = ?,
              companies_processed = ?,
              roles_found         = ?,
              artifacts_generated = ?,
              companies_skipped   = ?,
              total_cost_usd      = ?,
              status              = 'complete'
            WHERE run_id = ?
            """,
            (now, companies_processed, roles_found, artifacts_generated,
             companies_skipped, total_cost, self.run_id),
        )
        self.conn.commit()

    # -- Helpers ---------------------------------------------------------------

    @staticmethod
    def _new_run_id() -> str:
        date = datetime.now(timezone.utc).strftime("%Y%m%d")
        short = str(uuid.uuid4())[:8]
        return f"run_{date}_{short}"
