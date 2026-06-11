"""
agent/config.py — Configuration loading and validation via Pydantic v2.

All config fields have sensible defaults. The only required section is
`candidate` — the agent will fail fast with a clear error if name/email
are missing.

Usage::

    from agent.config import load_config
    config = load_config("config.yaml")
    print(config.candidate.name)
"""

from pathlib import Path
from typing import List, Optional

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


# Sub-models

class CandidateConfig(BaseModel):
    name: str
    email: str
    phone: str = ""
    location: str = ""
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""
    resume_path: str = "./resume.pdf"

    @field_validator("name", "email")
    @classmethod
    def must_not_be_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty - update config.yaml")
        return v.strip()


class PreferencesConfig(BaseModel):
    target_roles: List[str] = Field(default_factory=lambda: [
        "Software Engineer",
        "Backend Engineer",
        "Full Stack Engineer",
        "Product Engineer",
        "Platform Engineer",
        "Founding Engineer",
        "Junior Software Engineer",
        "Graduate Engineer",
    ])
    locations: List[str] = Field(default_factory=lambda: ["Remote"])
    remote_only: bool = True
    min_salary: int = 0
    exclude_industries: List[str] = Field(default_factory=list)
    exclude_companies: List[str] = Field(default_factory=list)
    min_match_score: int = Field(default=60, ge=0, le=100)
    min_opportunity_score: int = Field(default=50, ge=0, le=100)
    generate_all_passing_roles: bool = False


class LLMConfig(BaseModel):
    provider: str = "ollama"
    model: str = "qwen3:4b"
    cheap_model: str = "qwen3:4b"
    max_cost_per_run_usd: float = Field(default=0.00, ge=0)
    cache_ttl_days: int = Field(default=7, ge=0)
    ollama_base_url: str = "http://localhost:11434"


class ScrapingConfig(BaseModel):
    """Controls async HTTP behaviour across the pipeline."""
    # Max simultaneous HTTP connections (global semaphore)
    max_concurrent: int = Field(default=10, ge=1, le=50)
    # Minimum seconds between requests to the same domain
    min_delay_seconds: float = Field(default=1.0, ge=0.0)
    # HTTP request timeout in seconds
    timeout_seconds: float = Field(default=15.0, gt=0)
    # Max retries per request (exponential backoff: 1s, 2s, 4s)
    max_retries: int = Field(default=3, ge=0, le=10)
    # Follow redirects
    follow_redirects: bool = True
    # Skip companies whose quality score is below this threshold
    min_quality_score: float = Field(default=40.0, ge=0, le=100)


class OpportunityScoreWeightsConfig(BaseModel):
    """
    Weights for the Opportunity Score composite formula.
    All values must be > 0 and must sum to 1.0 (validated).

    opportunity_score = (
        match_score    * weights.match_score    +
        hiring_signal  * weights.hiring_signal  +
        quality        * weights.company_quality +
        size           * weights.company_size   +
        competition    * weights.competition
    )
    """
    match_score:     float = Field(default=0.40, gt=0, le=1)
    hiring_signal:   float = Field(default=0.25, gt=0, le=1)
    company_quality: float = Field(default=0.15, gt=0, le=1)
    company_size:    float = Field(default=0.10, gt=0, le=1)
    competition:     float = Field(default=0.10, gt=0, le=1)

    @model_validator(mode="after")
    def weights_must_sum_to_one(self) -> "OpportunityScoreWeightsConfig":
        total = round(
            self.match_score + self.hiring_signal + self.company_quality
            + self.company_size + self.competition,
            6,
        )
        if abs(total - 1.0) > 0.001:
            raise ValueError(
                f"opportunity_score_weights must sum to 1.0 (got {total:.4f}). "
                f"Adjust the values in config.yaml."
            )
        return self


class OutputConfig(BaseModel):
    base_dir: str = "./output"
    google_sheet_id: str = ""
    google_credentials_path: str = "./credentials.json"


class DeduplicationConfig(BaseModel):
    skip_if_applied: bool = True
    skip_if_generated_today: bool = True


# Root config model

class Config(BaseModel):
    candidate: CandidateConfig
    preferences: PreferencesConfig = Field(default_factory=PreferencesConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    scraping: ScrapingConfig = Field(default_factory=ScrapingConfig)
    opportunity_score_weights: OpportunityScoreWeightsConfig = Field(
        default_factory=OpportunityScoreWeightsConfig
    )
    output: OutputConfig = Field(default_factory=OutputConfig)
    deduplication: DeduplicationConfig = Field(default_factory=DeduplicationConfig)

    @model_validator(mode="after")
    def resume_must_exist(self) -> "Config":
        path = Path(self.candidate.resume_path)
        if not path.exists():
            raise ValueError(
                f"resume_path '{self.candidate.resume_path}' not found. "
                f"Place your resume.pdf in the project root or update config.yaml."
            )
        return self


# Loader

def load_config(path: str = "config.yaml") -> Config:
    """
    Load and validate config.yaml.
    Raises a descriptive ValueError if required fields are missing or invalid.
    """
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(
            f"config.yaml not found at '{path}'. "
            f"Copy config.yaml from the template and fill in your details."
        )
    with config_path.open() as f:
        data = yaml.safe_load(f)

    if not isinstance(data, dict):
        raise ValueError("config.yaml is empty or not valid YAML.")

    try:
        return Config(**data)
    except Exception as exc:
        raise ValueError(
            f"config.yaml validation failed:\n{exc}\n\n"
            f"Review config.yaml and fix the reported field."
        ) from exc
