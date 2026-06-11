"""
agent/job_matcher.py -- Match Score and Opportunity Score computation.

Match Score (0-100):
  LLM (Claude Sonnet) evaluates candidate profile against the full JD.
  Returns reasoning, strengths, gaps, and a recommendation.

Opportunity Score (0-100, configurable weighted composite):
  opportunity_score = (
    match_score      * weights.match_score    +   # default 40%
    hiring_signal    * weights.hiring_signal  +   # default 25%
    company_quality  * weights.company_quality+   # default 15%
    company_size     * weights.company_size   +   # default 10%
    competition      * weights.competition        # default 10%
  )

Competition Score (0-100, rule-based, inverted):
  Higher score = less competition = better opportunity.
  Signals: small company size, niche role title, non-FAANG, recent posting.

All scores persisted to the match_scores SQLite table.
"""

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.config import Config, OpportunityScoreWeightsConfig
from agent.job_discoverer import JobRecord
from llm.client import LLMClient

PROMPT_DIR = Path("llm/prompts")

# Companies classified as tier-1 / very high competition for estimation
TIER1_COMPANIES = {
    "google", "meta", "facebook", "apple", "amazon", "microsoft",
    "netflix", "openai", "anthropic", "stripe", "airbnb", "uber",
    "lyft", "palantir", "databricks", "snowflake", "coinbase",
    "twitter", "x.com", "linkedin", "salesforce", "adobe",
}

NICHE_ROLE_TERMS = [
    "founding", "staff", "principal", "distinguished", "systems",
    "compilers", "kernel", "embedded", "fpga", "distributed",
    "infrastructure", "observability", "site reliability",
    "platform", "developer experience",
]


@dataclass
class MatchResult:
    """All scores and reasoning for a single job."""
    job_id: int
    match_score: float
    opportunity_score: float
    company_quality_score: float
    hiring_signal_score: float
    company_size_score: float
    competition_score: float
    strengths: List[str]
    gaps: List[str]
    reasoning: str
    recommendation: str          # "Apply" | "Monitor" | "Skip"
    recommendation_reason: str


class JobMatcher:
    """
    Computes Match Score (Sonnet) and Opportunity Score (composite) for
    each JobRecord.

    Call score() once per job. LLM calls are sequential (no parallel
    Sonnet calls to respect rate limits and cost budget).
    """

    def __init__(
        self,
        config: Config,
        llm: LLMClient,
        conn: sqlite3.Connection,
    ) -> None:
        self._cfg = config
        self._llm = llm
        self._conn = conn
        self._weights = config.opportunity_score_weights

    # -- Public API ------------------------------------------------------------

    def score(self, job: JobRecord, profile: Dict[str, Any]) -> MatchResult:
        """
        Score a single job against the candidate profile.
        Persists the result to SQLite and returns a MatchResult.
        """
        # 1. Match Score via Sonnet
        llm_result = self._call_match_score(job, profile)

        match_score = float(llm_result.get("match_score", 50))
        strengths = llm_result.get("strengths", [])
        gaps = llm_result.get("gaps", [])
        reasoning = llm_result.get("reasoning", "")
        recommendation = llm_result.get("recommendation", "Monitor")
        recommendation_reason = llm_result.get("recommendation_reason", "")

        # 2. Rule-based sub-scores
        competition_score = _compute_competition_score(
            company_name=job.company_name,
            headcount_estimate=_headcount_from_size_score(job.company_size_score),
            role_title=job.title,
            date_posted=job.date_posted,
        )

        # 3. Composite Opportunity Score
        opportunity_score = _compute_opportunity_score(
            match_score=match_score,
            hiring_signal_score=job.hiring_signal_score,
            company_quality_score=job.quality_score,
            company_size_score=job.company_size_score,
            competition_score=competition_score,
            weights=self._weights,
        )

        result = MatchResult(
            job_id=job.job_id,
            match_score=round(match_score, 1),
            opportunity_score=round(opportunity_score, 1),
            company_quality_score=round(job.quality_score, 1),
            hiring_signal_score=round(job.hiring_signal_score, 1),
            company_size_score=round(job.company_size_score, 1),
            competition_score=round(competition_score, 1),
            strengths=strengths,
            gaps=gaps,
            reasoning=reasoning,
            recommendation=recommendation,
            recommendation_reason=recommendation_reason,
        )

        self._persist(result)
        self._update_company_scored(job.company_id)
        return result

    def score_all(
        self,
        jobs: List[JobRecord],
        profile: Dict[str, Any],
    ) -> List[MatchResult]:
        """Score a list of jobs and return all results."""
        results = []
        for job in jobs:
            try:
                result = self.score(job, profile)
                results.append(result)
            except Exception as exc:
                # Log but don't abort the run for a single failing job
                pass
        return results

    # -- Private: LLM call -----------------------------------------------------

    def _call_match_score(
        self, job: JobRecord, profile: Dict[str, Any]
    ) -> Dict[str, Any]:
        prompt_path = PROMPT_DIR / "match_score.txt"
        template = prompt_path.read_text(encoding="utf-8")

        # Trim profile and JD to manage token count
        profile_json = json.dumps(
            {k: v for k, v in profile.items()
             if k not in ("raw_resume_text",)},
            ensure_ascii=False, indent=None
        )[:6000]

        user_prompt = (
            template
            .replace("{{CANDIDATE_PROFILE_JSON}}", profile_json)
            .replace("{{JOB_TITLE}}", job.title)
            .replace("{{COMPANY_NAME}}", job.company_name)
            .replace("{{COMPANY_SUMMARY}}", job.company_summary or "")
            .replace("{{JD_TEXT}}", (job.raw_description or "")[:5000])
        )
        system = (
            "You are an expert technical recruiter. "
            "Evaluate candidate fit objectively and honestly. "
            "Never fabricate experience. "
            "Output valid JSON and nothing else."
        )
        try:
            raw = self._llm.call(
                system=system,
                user=user_prompt,
                purpose="match_score",
                use_cache=True,
                max_tokens=1024,
            )
            return _parse_json_safe(raw)
        except Exception:
            # Return a neutral result on LLM failure
            return {
                "match_score": 50,
                "reasoning": "LLM call failed; score estimated.",
                "strengths": [],
                "gaps": [],
                "recommendation": "Monitor",
                "recommendation_reason": "Manual review required.",
            }

    # -- Private: SQLite -------------------------------------------------------

    def _persist(self, result: MatchResult) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO match_scores
              (job_id, match_score, opportunity_score, company_quality_score,
               hiring_signal_score, company_size_score, competition_score,
               strengths, gaps, reasoning, recommendation, created_at)
            VALUES
              (:job_id, :match, :opp, :quality, :hiring, :size, :comp,
               :strengths, :gaps, :reasoning, :rec, :now)
            ON CONFLICT(job_id) DO UPDATE SET
              match_score           = excluded.match_score,
              opportunity_score     = excluded.opportunity_score,
              company_quality_score = excluded.company_quality_score,
              hiring_signal_score   = excluded.hiring_signal_score,
              company_size_score    = excluded.company_size_score,
              competition_score     = excluded.competition_score,
              strengths             = excluded.strengths,
              gaps                  = excluded.gaps,
              reasoning             = excluded.reasoning,
              recommendation        = excluded.recommendation
            """,
            {
                "job_id":    result.job_id,
                "match":     result.match_score,
                "opp":       result.opportunity_score,
                "quality":   result.company_quality_score,
                "hiring":    result.hiring_signal_score,
                "size":      result.company_size_score,
                "comp":      result.competition_score,
                "strengths": json.dumps(result.strengths),
                "gaps":      json.dumps(result.gaps),
                "reasoning": result.reasoning,
                "rec":       result.recommendation,
                "now":       now,
            },
        )
        self._conn.commit()

    def _update_company_scored(self, company_id: int) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            "UPDATE companies SET status = 'scored', updated_at = ? WHERE id = ?",
            (now, company_id),
        )
        self._conn.commit()


# -- Score calculations (pure functions, easy to test) -------------------------

def _compute_opportunity_score(
    match_score: float,
    hiring_signal_score: float,
    company_quality_score: float,
    company_size_score: float,
    competition_score: float,
    weights: OpportunityScoreWeightsConfig,
) -> float:
    """Compute weighted composite Opportunity Score (0-100)."""
    raw = (
        match_score          * weights.match_score +
        hiring_signal_score  * weights.hiring_signal +
        company_quality_score * weights.company_quality +
        company_size_score   * weights.company_size +
        competition_score    * weights.competition
    )
    return round(max(0.0, min(100.0, raw)), 2)


def _compute_competition_score(
    company_name: str,
    headcount_estimate: str,
    role_title: str,
    date_posted: Optional[str],
) -> float:
    """
    Estimate competition level (inverted: high score = low competition).

    Signals (additive, capped at 100):
      Non-tier-1 company:    +25
      Small company (<50):   +35
      Niche role title:      +30
      Posted < 7 days ago:   +10
    """
    score = 0.0

    if company_name.lower().strip() not in TIER1_COMPANIES:
        score += 25.0

    small_bands = {"1-10", "11-50"}
    if headcount_estimate in small_bands:
        score += 35.0
    elif headcount_estimate == "51-200":
        score += 15.0

    title_lower = role_title.lower()
    if any(term in title_lower for term in NICHE_ROLE_TERMS):
        score += 30.0

    if date_posted:
        from datetime import date
        try:
            posted = date.fromisoformat(date_posted)
            if (date.today() - posted).days <= 7:
                score += 10.0
        except ValueError:
            pass

    return min(100.0, score)


def _headcount_from_size_score(size_score: float) -> str:
    """Back-map a size_score to the closest headcount band."""
    from agent.company_researcher import HEADCOUNT_SCORES
    best = min(HEADCOUNT_SCORES.items(), key=lambda kv: abs(kv[1] - size_score))
    return best[0]


def _parse_json_safe(text: str) -> Dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        return {}
