"""
agent/outreach_writer.py — Recruiter and Founder outreach writer (Haiku/Ollama, email + LinkedIn).
"""

import json
import re
from pathlib import Path
from typing import Any, Dict

from agent.job_discoverer import JobRecord
from llm.client import LLMClient

PROMPT_DIR = Path("llm/prompts")


class OutreachWriter:
    """Generates tailored outreach messages for recruiters and founders/leads."""

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm

    def generate_recruiter_outreach(
        self, job: JobRecord, profile: Dict[str, Any]
    ) -> Dict[str, str]:
        """
        Generate recruiter outreach drafts (both LinkedIn note and Email).
        Returns a dict with keys: 'linkedin_message', 'email_subject', 'email_body'.
        """
        prompt_path = PROMPT_DIR / "recruiter_outreach.txt"
        if not prompt_path.exists():
            raise FileNotFoundError(f"Recruiter outreach prompt template not found at {prompt_path}")

        template = prompt_path.read_text(encoding="utf-8")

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
            "You are a precise JSON-only outreach assistant. "
            "Output valid JSON and nothing else."
        )

        raw_output = self._llm.call_cheap(
            system=system,
            user=user_prompt,
            purpose="recruiter_outreach",
            use_cache=True,
            max_tokens=1024,
        )

        data = _parse_json_safe(raw_output)

        return {
            "linkedin_message": data.get("linkedin_message", "").strip(),
            "email_subject": data.get("email_subject", "").strip(),
            "email_body": data.get("email_body", "").strip(),
        }

    def generate_founder_outreach(
        self, job: JobRecord, profile: Dict[str, Any]
    ) -> Dict[str, str]:
        """
        Generate founder/CTO outreach email drafts.
        Returns a dict with keys: 'subject', 'body'.
        """
        prompt_path = PROMPT_DIR / "founder_outreach.txt"
        if not prompt_path.exists():
            raise FileNotFoundError(f"Founder outreach prompt template not found at {prompt_path}")

        template = prompt_path.read_text(encoding="utf-8")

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
            "You are a precise JSON-only outreach assistant. "
            "Output valid JSON and nothing else."
        )

        raw_output = self._llm.call_cheap(
            system=system,
            user=user_prompt,
            purpose="founder_outreach",
            use_cache=True,
            max_tokens=1024,
        )

        data = _parse_json_safe(raw_output)

        return {
            "subject": data.get("subject", "").strip(),
            "body": data.get("body", "").strip(),
        }

    @staticmethod
    def recruiter_to_markdown(data: Dict[str, str], company_name: str) -> str:
        """Format recruiter outreach as Markdown."""
        return f"""# Recruiter Outreach Draft — {company_name}

## 1. LinkedIn Connection Note (Max 300 chars)
*Character count: {len(data.get('linkedin_message', ''))}*

```text
{data.get('linkedin_message', '')}
```

---

## 2. Cold Email Version
**Subject**: {data.get('email_subject', '')}

{data.get('email_body', '')}
"""

    @staticmethod
    def founder_to_markdown(data: Dict[str, str], company_name: str) -> str:
        """Format founder outreach as Markdown."""
        return f"""# Founder / Engineering Lead Outreach — {company_name}

**Subject**: {data.get('subject', '')}

{data.get('body', '')}
"""


def _parse_json_safe(text: str) -> Dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        return {}
