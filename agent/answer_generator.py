"""
agent/answer_generator.py — Application Q&A generator (Sonnet/Ollama, 9 standard questions).
"""

import json
import re
from pathlib import Path
from typing import Any, Dict

from agent.job_discoverer import JobRecord
from llm.client import LLMClient

PROMPT_DIR = Path("llm/prompts")

QUESTIONS = {
    "q1": "Why do you want to work at {company}?",
    "q2": "Why are you a good fit for this role?",
    "q3": "Tell me about yourself. (2-3 sentence elevator pitch)",
    "q4": "What is your biggest professional achievement?",
    "q5": "Describe a technical challenge you solved.",
    "q6": "What is your expected compensation?",
    "q7": "What is your work authorization status?",
    "q8": "Are you willing to relocate?",
    "q9": "Where did you hear about this role?",
}


class AnswerGenerator:
    """Generates pre-packaged answers to common application questions tailored to a specific job."""

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm

    def generate(self, job: JobRecord, profile: Dict[str, Any]) -> Dict[str, str]:
        """
        Generate answers to the 9 standard questions.
        Returns a dictionary mapping 'q1', 'q2', ... to the generated answers.
        """
        prompt_path = PROMPT_DIR / "application_answers.txt"
        if not prompt_path.exists():
            raise FileNotFoundError(f"Application answers prompt template not found at {prompt_path}")

        template = prompt_path.read_text(encoding="utf-8")

        # Trim profile to manage token count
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
            "You are a precise JSON-only application question assistant. "
            "Output valid JSON and nothing else."
        )

        raw_output = self._llm.call(
            system=system,
            user=user_prompt,
            purpose="application_answers",
            use_cache=True,
            max_tokens=2048,
        )

        answers = _parse_json_safe(raw_output)

        # Ensure all keys exist
        final_answers = {}
        for key in QUESTIONS.keys():
            val = answers.get(key, "").strip()
            if not val:
                if key in ("q6", "q7", "q9"):
                    val = "[CANDIDATE TO FILL]"
                elif key == "q8":
                    val = "I am looking for Remote opportunities as specified in my application."
                else:
                    val = "[Manual Answer Required]"
            final_answers[key] = val

        return final_answers

    @staticmethod
    def to_markdown(answers: Dict[str, str], company_name: str) -> str:
        """Helper to format generated answers as a clean Markdown string."""
        lines = [f"# Application Q&A Answers — {company_name}", ""]
        for key, question_tmpl in QUESTIONS.items():
            question = question_tmpl.replace("{company}", company_name)
            lines.append(f"### {question}")
            lines.append(answers.get(key, ""))
            lines.append("")
        return "\n".join(lines)


def _parse_json_safe(text: str) -> Dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        return {}
