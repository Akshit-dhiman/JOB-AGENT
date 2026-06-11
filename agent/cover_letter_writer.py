"""
agent/cover_letter_writer.py — Cover letter generator (Sonnet/Ollama, .md, 200–300 words).
"""

import json
from pathlib import Path
from typing import Any, Dict

from agent.job_discoverer import JobRecord
from llm.client import LLMClient

PROMPT_DIR = Path("llm/prompts")


class CoverLetterWriter:
    """Generates tailored cover letters grounded in candidate profile and job requirements."""

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm

    def generate(self, job: JobRecord, profile: Dict[str, Any]) -> str:
        """
        Generate a Markdown cover letter for a given JobRecord and candidate profile.
        """
        prompt_path = PROMPT_DIR / "cover_letter.txt"
        if not prompt_path.exists():
            raise FileNotFoundError(f"Cover letter prompt template not found at {prompt_path}")

        template = prompt_path.read_text(encoding="utf-8")

        # Trim profile to manage token count and exclude heavy raw text
        profile_json = json.dumps(
            {k: v for k, v in profile.items() if k != "raw_resume_text"},
            ensure_ascii=False,
            indent=2,
        )

        user_prompt = (
            template
            .replace("{{CANDIDATE_PROFILE_JSON}}", profile_json)
            .replace("{{JOB_TITLE}}", job.title)
            .replace("{{COMPANY_NAME}}", job.company_name)
            .replace("{{COMPANY_SUMMARY}}", job.company_summary or "")
            .replace("{{JD_TEXT}}", (job.raw_description or "")[:5000])
        )

        system = (
            "You are an expert technical resume writer. "
            "Ground all details in the Candidate Profile. "
            "Output only the cover letter content."
        )

        raw_output = self._llm.call(
            system=system,
            user=user_prompt,
            purpose="cover_letter",
            use_cache=True,
            max_tokens=2048,
        )

        return raw_output.strip()
