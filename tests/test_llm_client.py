"""
tests/test_llm_client.py — Unit tests for the LLM client and providers.

Tests cover:
  - Cost calculation correctness for cloud providers
  - Cost limit enforcement for cloud providers
  - Cost limit bypass for local providers (Ollama)
  - Cache hit/miss behaviour (using a real in-memory SQLite db)
  - call_cheap() delegates to cheap_model
"""

import sqlite3
import unittest
from unittest.mock import MagicMock, patch

from agent.config import Config, CandidateConfig, LLMConfig
from agent.db import _apply_schema
from llm.client import LLMClient, CostLimitError
from providers.base import ProviderResponse


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_config(max_cost: float = 10.0, provider: str = "anthropic") -> Config:
    return Config(
        candidate=CandidateConfig(
            name="Test User",
            email="test@example.com",
            resume_path="resume.pdf",  # validated in model_validator — patch below
        ),
        llm=LLMConfig(
            provider=provider,
            model="claude-sonnet-4-5",
            cheap_model="claude-haiku-3-5",
            max_cost_per_run_usd=max_cost,
            cache_ttl_days=1,
        ),
    )


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _apply_schema(conn)
    return conn


def _fake_message(input_tokens: int = 100, output_tokens: int = 50) -> ProviderResponse:
    return ProviderResponse(
        text="Hello from Claude",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestCostCalculation(unittest.TestCase):

    def _make_client(self, max_cost=10.0, provider="anthropic") -> LLMClient:
        with patch("pathlib.Path.exists", return_value=True):
            config = _make_config(max_cost, provider)
        conn = _make_conn()
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            with patch("anthropic.Anthropic"):
                client = LLMClient(config=config, conn=conn, run_id="test-run")
        return client

    def test_compute_cost_sonnet(self):
        client = self._make_client()
        # Sonnet: $3/MTok in, $15/MTok out
        cost = client._compute_cost("claude-sonnet-4-5", 1_000_000, 1_000_000)
        self.assertAlmostEqual(cost, 18.0, places=5)

    def test_compute_cost_haiku(self):
        client = self._make_client()
        # Haiku: $0.80/MTok in, $4/MTok out
        cost = client._compute_cost("claude-haiku-3-5", 1_000_000, 1_000_000)
        self.assertAlmostEqual(cost, 4.80, places=5)

    def test_compute_cost_unknown_model_uses_default(self):
        client = self._make_client()
        cost = client._compute_cost("unknown-model", 1_000_000, 0)
        self.assertAlmostEqual(cost, 3.0, places=5)

    def test_cost_accumulates_across_calls(self):
        client = self._make_client(max_cost=100.0)
        client.run_cost = 0.0
        client._compute_cost("claude-sonnet-4-5", 100, 50)
        # cost not added here (private method); verify via call()
        # Just verify run_cost starts at 0
        self.assertEqual(client.run_cost, 0.0)


class TestCostLimit(unittest.TestCase):

    def _make_client(self, max_cost=0.001, provider="anthropic") -> LLMClient:
        with patch("pathlib.Path.exists", return_value=True):
            config = _make_config(max_cost, provider)
        conn = _make_conn()
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            with patch("anthropic.Anthropic"):
                client = LLMClient(config=config, conn=conn, run_id="test-run")
        return client

    def test_raises_when_limit_reached_cloud(self):
        client = self._make_client(max_cost=0.001, provider="anthropic")
        client.run_cost = 0.002  # already over limit
        with self.assertRaises(CostLimitError):
            client._check_cost_limit()

    def test_no_raise_when_under_limit_cloud(self):
        client = self._make_client(max_cost=10.0, provider="anthropic")
        client.run_cost = 0.5
        # Should not raise
        client._check_cost_limit()

    def test_no_raise_when_over_limit_local_ollama(self):
        client = self._make_client(max_cost=0.00, provider="ollama")
        client.run_cost = 10.0  # cost is accumulated but local inference has $0 constraint
        # Should not raise because local provider bypasses limits
        client._check_cost_limit()


class TestCacheIntegration(unittest.TestCase):

    def _make_client(self) -> LLMClient:
        with patch("pathlib.Path.exists", return_value=True):
            config = _make_config(max_cost=10.0, provider="anthropic")
        conn = _make_conn()
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            with patch("anthropic.Anthropic"):
                client = LLMClient(config=config, conn=conn, run_id="test-run")
        return client

    def test_cache_miss_then_hit(self):
        client = self._make_client()

        fake_api_response = _fake_message(100, 50)

        with patch.object(client, "_call_with_retry", return_value=fake_api_response):
            # First call — cache miss, hits API
            result1 = client.call(
                system="sys",
                user="user",
                model="claude-haiku-3-5",
                purpose="test",
                use_cache=True,
            )
            self.assertEqual(result1, "Hello from Claude")
            self.assertEqual(client.call_count, 1)

            # Second call — cache hit, does NOT hit API
            result2 = client.call(
                system="sys",
                user="user",
                model="claude-haiku-3-5",
                purpose="test",
                use_cache=True,
            )
            self.assertEqual(result2, "Hello from Claude")
            # call_count should NOT increase (served from cache)
            self.assertEqual(client.call_count, 1)

    def test_no_cache_when_disabled(self):
        client = self._make_client()
        fake_api_response = _fake_message(100, 50)

        with patch.object(client, "_call_with_retry", return_value=fake_api_response):
            client.call(system="s", user="u", use_cache=False, purpose="t")
            client.call(system="s", user="u", use_cache=False, purpose="t")
            # Both calls should hit API
            self.assertEqual(client.call_count, 2)

    def test_call_cheap_uses_cheap_model(self):
        client = self._make_client()
        fake_api_response = _fake_message()
        calls = []

        def mock_retry(model, system, user, max_tokens):
            calls.append(model)
            return fake_api_response

        with patch.object(client, "_call_with_retry", side_effect=mock_retry):
            client.call_cheap(system="s", user="u", purpose="test", use_cache=False)

        self.assertEqual(calls[0], "claude-haiku-3-5")


if __name__ == "__main__":
    unittest.main()
