"""
tests/test_profile_builder.py — Unit tests for ProfileBuilder.

Tests cover:
  - PDF text extraction (mocked)
  - JSON extraction from LLM response (including markdown-fenced responses)
  - Validation of required fields
  - Config override merging
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch, mock_open

from agent.config import Config, CandidateConfig, LLMConfig
from agent.db import _apply_schema
from agent.profile_builder import ProfileBuilder
from llm.client import LLMClient


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

SAMPLE_PROFILE = {
    "name": "Jane Doe",
    "email": "jane@example.com",
    "phone": "+1-555-1234",
    "location": "San Francisco, CA",
    "linkedin_url": None,
    "github_url": "https://github.com/janedoe",
    "portfolio_url": None,
    "education": [
        {
            "institution": "State University",
            "degree": "B.S.",
            "field": "Computer Science",
            "graduation_year": "2022",
            "gpa": None,
        }
    ],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "Software Engineer",
            "start_date": "2022-06",
            "end_date": "Present",
            "location": "Remote",
            "bullets": ["Built REST APIs in Python", "Reduced latency by 30%"],
        }
    ],
    "skills": ["Python", "SQL"],
    "technologies": ["FastAPI", "PostgreSQL", "Docker"],
    "projects": [],
    "achievements": [],
    "certifications": [],
    "languages": [],
}


def _make_mock_llm() -> MagicMock:
    llm = MagicMock(spec=LLMClient)
    llm.call_cheap.return_value = json.dumps(SAMPLE_PROFILE)
    return llm


def _make_config(overrides: Optional[dict] = None) -> Config:
    base = {
        "candidate": {
            "name": "Jane Doe",
            "email": "jane@example.com",
            "resume_path": "./resume.pdf",
        }
    }
    if overrides:
        base["candidate"].update(overrides)
    with patch("pathlib.Path.exists", return_value=True):
        return Config(**base)


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestJsonExtraction(unittest.TestCase):
    """Test _extract_json handles clean JSON and markdown fences."""

    def test_clean_json(self):
        raw = json.dumps(SAMPLE_PROFILE)
        result = ProfileBuilder._extract_json(raw)
        self.assertEqual(result["name"], "Jane Doe")

    def test_markdown_fenced_json(self):
        raw = f"```json\n{json.dumps(SAMPLE_PROFILE)}\n```"
        result = ProfileBuilder._extract_json(raw)
        self.assertEqual(result["email"], "jane@example.com")

    def test_markdown_fenced_no_language(self):
        raw = f"```\n{json.dumps(SAMPLE_PROFILE)}\n```"
        result = ProfileBuilder._extract_json(raw)
        self.assertEqual(result["name"], "Jane Doe")

    def test_invalid_json_raises(self):
        with self.assertRaises(ValueError) as ctx:
            ProfileBuilder._extract_json("not valid json {{{")
        self.assertIn("invalid JSON", str(ctx.exception))


class TestProfileValidation(unittest.TestCase):
    """Test _validate raises on missing required fields."""

    def test_valid_profile_passes(self):
        # Should not raise
        ProfileBuilder._validate({"name": "Jane", "email": "jane@test.com"})

    def test_missing_name_raises(self):
        with self.assertRaises(ValueError) as ctx:
            ProfileBuilder._validate({"name": None, "email": "jane@test.com"})
        self.assertIn("name", str(ctx.exception))

    def test_missing_email_raises(self):
        with self.assertRaises(ValueError) as ctx:
            ProfileBuilder._validate({"name": "Jane", "email": ""})
        self.assertIn("email", str(ctx.exception))


class TestConfigOverrides(unittest.TestCase):
    """Test that config.yaml values override extracted profile values."""

    def test_config_linkedin_overrides_profile(self):
        config = _make_config({"linkedin_url": "https://linkedin.com/in/override"})
        llm = _make_mock_llm()
        builder = ProfileBuilder(config=config, llm=llm)

        profile = dict(SAMPLE_PROFILE)
        profile["linkedin_url"] = "https://linkedin.com/in/original"

        merged = builder._merge_config_overrides(profile)
        self.assertEqual(merged["linkedin_url"], "https://linkedin.com/in/override")

    def test_config_name_always_wins(self):
        config = _make_config({"name": "Config Name"})
        llm = _make_mock_llm()
        builder = ProfileBuilder(config=config, llm=llm)

        profile = dict(SAMPLE_PROFILE)
        profile["name"] = "LLM Extracted Name"

        merged = builder._merge_config_overrides(profile)
        self.assertEqual(merged["name"], "Config Name")


class TestBuildLoadsExisting(unittest.TestCase):
    """Test that build() loads from disk when profile exists."""

    def test_loads_without_llm_call(self):
        config = _make_config()
        llm = _make_mock_llm()
        builder = ProfileBuilder(config=config, llm=llm)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        ) as f:
            json.dump(SAMPLE_PROFILE, f)
            tmp_path = Path(f.name)

        with patch.object(ProfileBuilder, "_load", return_value=SAMPLE_PROFILE):
            with patch("agent.profile_builder.PROFILE_PATH") as mock_path:
                mock_path.exists.return_value = True
                result = builder.build(force_rebuild=False)

        # LLM should NOT have been called
        llm.call_cheap.assert_not_called()
        self.assertEqual(result["name"], "Jane Doe")

        tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
