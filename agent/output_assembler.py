"""
agent/output_assembler.py — Output package builder and SQLite register.
"""

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from agent.config import Config
from agent.job_discoverer import JobRecord

# Import generators/writers to format templates
from agent.answer_generator import AnswerGenerator
from agent.outreach_writer import OutreachWriter


class OutputAssembler:
    """Manages the generation folder structure, writing files, and registering database artifacts."""

    def __init__(self, config: Config, run_id: str, conn: sqlite3.Connection) -> None:
        self._cfg = config
        self._run_id = run_id
        self._conn = conn
        self._base_dir = Path(config.output.base_dir) / run_id

    # -- Public API ------------------------------------------------------------

    def write_application_package(
        self,
        company_name: str,
        company_summary: str,
        company_id: int,
        job: JobRecord,
        cover_letter: str,
        answers: Dict[str, str],
        recruiter_outreach: Dict[str, str],
        founder_outreach: Dict[str, str],
    ) -> Dict[str, str]:
        """
        Create structured folders under the run directory, write all Markdown files,
        and record the artifacts in the database.
        """
        self._base_dir.mkdir(parents=True, exist_ok=True)

        company_slug = _slugify(company_name)
        role_slug = _slugify(job.title)

        role_dir = self._base_dir / company_slug / role_slug
        role_dir.mkdir(parents=True, exist_ok=True)

        company_dir = self._base_dir / company_slug

        # 1. Write Company Brief
        brief_path = company_dir / "_company_brief.md"
        brief_content = f"""# Company Brief — {company_name}

* **Website**: {job.url if 'http' in job.url else ''}
* **Industry**: {job.parsed_tech_stack[0] if job.parsed_tech_stack else 'Software'}
* **Headcount Estimate**: {job.company_size_score:.0f} (derived score)
* **Quality Score**: {job.quality_score:.1f}

## Overview
{company_summary or 'No summary available.'}
"""
        brief_path.write_text(brief_content, encoding="utf-8")

        # 2. Write Cover Letter
        cl_path = role_dir / "cover_letter.md"
        cl_path.write_text(cover_letter, encoding="utf-8")
        self._register_artifact(job.job_id, "cover_letter", cl_path, len(cover_letter.split()))

        # 3. Write Application Answers
        ans_path = role_dir / "application_answers.md"
        ans_md = AnswerGenerator.to_markdown(answers, company_name)
        ans_path.write_text(ans_md, encoding="utf-8")
        self._register_artifact(job.job_id, "application_answers", ans_path, len(ans_md.split()))

        # 4. Write Recruiter Outreach
        ro_path = role_dir / "recruiter_outreach.md"
        ro_md = OutreachWriter.recruiter_to_markdown(recruiter_outreach, company_name)
        ro_path.write_text(ro_md, encoding="utf-8")
        self._register_artifact(job.job_id, "recruiter_outreach", ro_path, len(ro_md.split()))

        # 5. Write Founder Outreach
        fo_path = role_dir / "founder_outreach.md"
        fo_md = OutreachWriter.founder_to_markdown(founder_outreach, company_name)
        fo_path.write_text(fo_md, encoding="utf-8")
        self._register_artifact(job.job_id, "founder_outreach", fo_path, len(fo_md.split()))

        # Update company status to 'generated'
        self._update_company_status(company_id, "generated")

        return {
            "cover_letter": str(cl_path),
            "application_answers": str(ans_path),
            "recruiter_outreach": str(ro_path),
            "founder_outreach": str(fo_path),
        }

    def write_summary(
        self,
        active_count: int,
        roles_found: int,
        passing_scores: List[Any],
        skipped_companies: List[Any],
        llm_cost: float,
    ) -> None:
        """
        Generate run-level _summary.md and skipped.md.
        """
        self._base_dir.mkdir(parents=True, exist_ok=True)

        # 1. _summary.md
        summary_path = self._base_dir / "_summary.md"
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        lines = [
            f"# Job Agent Run Summary — {self._run_id}",
            "",
            f"* **Run Date**: {now_str}",
            f"* **Companies Researched**: {active_count}",
            f"* **Roles Found**: {roles_found}",
            f"* **Roles Above Threshold**: {len(passing_scores)}",
            f"* **Artifacts Generated**: {len(passing_scores) * 4}",
            f"* **Skipped Companies**: {len(skipped_companies)}",
            f"* **Estimated LLM Cost**: ${llm_cost:.4f}",
            "",
            "## Top Opportunities",
            "",
        ]

        if passing_scores:
            lines.append("| Rank | Company | Role | Match Score | Opp. Score | Action |")
            lines.append("|:---:|---|---|:---:|:---:|:---:|")
            # Sort by opportunity score descending
            ranked = sorted(passing_scores, key=lambda s: s.opportunity_score, reverse=True)
            for idx, score in enumerate(ranked, 1):
                # Retrieve company and job names
                job_row = self._conn.execute(
                    "SELECT title, company_id FROM jobs WHERE id = ?", (score.job_id,)
                ).fetchone()
                job_title = job_row["title"] if job_row else "Unknown Role"
                
                comp_row = self._conn.execute(
                    "SELECT name FROM companies WHERE id = ?", (job_row["company_id"],)
                ).fetchone()
                comp_name = comp_row["name"] if comp_row else "Unknown Company"

                lines.append(
                    f"| {idx} | **{comp_name}** | {job_title} | **{score.match_score:.0f}** | **{score.opportunity_score:.0f}** | {score.recommendation} |"
                )
        else:
            lines.append("No active opportunities passed the configured match and opportunity thresholds.")

        summary_path.write_text("\n".join(lines), encoding="utf-8")

        # 2. skipped.md
        skipped_path = self._base_dir / "skipped.md"
        skip_lines = [
            f"# Skipped Companies — {self._run_id}",
            "",
            "The following companies were skipped during research or did not meet scoring thresholds:",
            "",
            "| Company | Status | Reason |",
            "|---|---|---|",
        ]

        # Add explicitly skipped companies from research phase
        for company in skipped_companies:
            skip_lines.append(
                f"| {company.name} | {company.status} | {company.skip_reason or 'No reason provided'} |"
            )

        # Find jobs scored below thresholds
        low_scores = self._conn.execute(
            """
            SELECT j.title, c.name, m.match_score, m.opportunity_score
            FROM match_scores m
            JOIN jobs j ON m.job_id = j.id
            JOIN companies c ON j.company_id = c.id
            WHERE m.match_score < ? OR m.opportunity_score < ?
            """,
            (self._cfg.preferences.min_match_score, self._cfg.preferences.min_opportunity_score),
        ).fetchall()

        for row in low_scores:
            reason = f"Low scores (Match: {row['match_score']:.0f}, Opp: {row['opportunity_score']:.0f})"
            skip_lines.append(
                f"| {row['name']} ({row['title']}) | skipped | {reason} |"
            )

        if len(skipped_companies) == 0 and len(low_scores) == 0:
            skip_lines.append("| None | N/A | No companies skipped |")

        skipped_path.write_text("\n".join(skip_lines), encoding="utf-8")

    def write_top_targets_report(
        self,
        all_scores: List[Any],
        all_jobs: List[JobRecord],
    ) -> None:
        """
        Generate top_targets_report.md listing the top opportunities sorted by Opportunity Score.
        """
        self._base_dir.mkdir(parents=True, exist_ok=True)
        report_path = self._base_dir / "top_targets_report.md"
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        # Sort scores by opportunity score descending, then match score descending
        sorted_scores = sorted(
            all_scores,
            key=lambda s: (s.opportunity_score, s.match_score),
            reverse=True
        )

        job_map = {j.job_id: j for j in all_jobs}

        lines = [
            f"# Top Targets Report — {self._run_id}",
            "",
            f"* **Run Date**: {now_str}",
            f"* **Total Scored**: {len(all_scores)}",
            f"* **Thresholds**: Match Score >= {self._cfg.preferences.min_match_score}, Opportunity Score >= {self._cfg.preferences.min_opportunity_score}",
            "",
            "## Opportunity Leaderboard",
            "",
            "| Rank | Company | Role | Match Score | Opp. Score | Recommendation |",
            "|:---:|---|---|:---:|:---:|:---:|",
        ]

        for idx, score in enumerate(sorted_scores, 1):
            job = job_map.get(score.job_id)
            comp_name = job.company_name if job else "Unknown Company"
            job_title = job.title if job else "Unknown Role"
            lines.append(
                f"| {idx} | **{comp_name}** | {job_title} | {score.match_score:.0f} | **{score.opportunity_score:.0f}** | {score.recommendation} |"
            )

        lines.append("")
        lines.append("## Target Details")
        lines.append("")

        for idx, score in enumerate(sorted_scores, 1):
            job = job_map.get(score.job_id)
            if not job:
                continue

            comp_name = job.company_name
            job_title = job.title

            # Look up contacts in the database for this company
            contacts_rows = self._conn.execute(
                "SELECT name, role, email, profile_url, priority FROM contacts WHERE company_id = ? ORDER BY priority",
                (job.company_id,)
            ).fetchall()

            # Handle strengths and gaps parsing if they are strings
            strengths = score.strengths
            if isinstance(strengths, str):
                try:
                    strengths = json.loads(strengths)
                except Exception:
                    strengths = []

            gaps = score.gaps
            if isinstance(gaps, str):
                try:
                    gaps = json.loads(gaps)
                except Exception:
                    gaps = []

            lines.extend([
                f"### {idx}. {comp_name} — {job_title}",
                "",
                f"* **URL**: {job.url}",
                f"* **Recommendation**: {score.recommendation}",
                f"* **Match Score**: {score.match_score:.0f}",
                f"* **Opportunity Score**: {score.opportunity_score:.0f}",
                "",
                "#### Score Breakdown",
                f"* **Match Score (40%)**: {score.match_score:.0f}",
                f"* **Hiring Signal (25%)**: {score.hiring_signal_score:.0f}",
                f"* **Company Quality (15%)**: {score.company_quality_score:.0f}",
                f"* **Company Size (10%)**: {score.company_size_score:.0f}",
                f"* **Competition Estimate (10%)**: {score.competition_score:.0f}",
                "",
                "#### Evaluation Summary",
                f"> {score.reasoning}",
                "",
            ])

            if strengths:
                lines.append("**Key Strengths**:")
                for strength in strengths:
                    lines.append(f"- {strength}")
                lines.append("")

            if gaps:
                lines.append("**Key Gaps / Risks**:")
                for gap in gaps:
                    lines.append(f"- {gap}")
                lines.append("")

            lines.append("#### Discovered Contacts")
            if contacts_rows:
                lines.append("")
                lines.append("| Name | Role | Email | Profile | Priority |")
                lines.append("|---|---|---|---|:---:|")
                for c in contacts_rows:
                    profile_link = f"[LinkedIn]({c['profile_url']})" if c["profile_url"] else "—"
                    lines.append(
                        f"| {c['name'] or '—'} | {c['role'] or '—'} | {c['email'] or '—'} | {profile_link} | {c['priority'] or '—'} |"
                    )
            else:
                lines.append("No contacts discovered for this company.")
            lines.append("")
            lines.append("---")
            lines.append("")

        report_path.write_text("\n".join(lines), encoding="utf-8")


    # -- Private SQLite helpers ------------------------------------------------

    def _register_artifact(
        self, job_id: int, artifact_type: str, file_path: Path, word_count: int
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO artifacts (run_id, job_id, artifact_type, file_path, word_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (self._run_id, job_id, artifact_type, str(file_path), word_count, now),
        )
        self._conn.commit()

        # Update run log artifacts generated count
        self._conn.execute(
            "UPDATE run_log SET artifacts_generated = artifacts_generated + 1 WHERE run_id = ?",
            (self._run_id,),
        )
        self._conn.commit()

    def _update_company_status(self, company_id: int, status: str) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            "UPDATE companies SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, company_id),
        )
        self._conn.commit()


# -- Module Helper -------------------------------------------------------------

def _slugify(text: str) -> str:
    """Normalize a string to be safe for filenames and directories."""
    # Replace non-alphanumeric with underscores
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip())
    # Remove leading/trailing underscores and lowercase
    return slug.strip("_").lower()
