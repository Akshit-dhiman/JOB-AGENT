"""
llm/client.py — Refactored LLM wrapper supporting multiple providers (Ollama, Anthropic, OpenAI).

Design goals:
  - Single call site for all LLM interactions across the pipeline.
  - Hard stop when cumulative run cost exceeds config limit.
  - Every call is logged to SQLite (model, tokens, cost, cache hit).
  - Transparent caching: callers do not need to manage cache keys.
  - Retry once on transient API errors (5-second delay).
  - Supported providers: Ollama (default), Anthropic, OpenAI.
"""

import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Optional

from llm.cache import LLMCache


# ─────────────────────────────────────────────────────────────────────────────
# Pricing table (USD per million tokens, approximate)
# Update when Anthropic/OpenAI adjust pricing.
# ─────────────────────────────────────────────────────────────────────────────
PRICING: dict[str, dict[str, float]] = {
    "claude-sonnet-4-5":          {"input": 3.00,  "output": 15.00},
    "claude-haiku-3-5":           {"input": 0.80,  "output": 4.00},
    "claude-3-5-sonnet-20241022": {"input": 3.00,  "output": 15.00},
    "claude-3-5-haiku-20241022":  {"input": 0.80,  "output": 4.00},
    "claude-3-opus-20240229":     {"input": 15.00, "output": 75.00},
    
    # OpenAI model pricing fallbacks
    "gpt-4o":                     {"input": 2.50,  "output": 10.00},
    "gpt-4o-mini":                {"input": 0.150, "output": 0.600},
}

DEFAULT_PRICING = {"input": 3.00, "output": 15.00}  # safe fallback


class CostLimitError(Exception):
    """Raised when the configured per-run LLM cost cap is reached."""


class LLMClient:
    """
    Wrapper around the LLM providers interface.

    Usage::

        client = LLMClient(config=config, conn=db_conn, run_id="run_001")
        response = client.call(
            system="You are ...",
            user="Extract ...",
            model=config.llm.cheap_model,
            purpose="jd_extraction",
        )
    """

    def __init__(
        self,
        config,                    # agent.config.Config pydantic model
        conn: sqlite3.Connection,
        run_id: str,
    ) -> None:
        self._config = config
        self._conn = conn
        self._run_id = run_id
        self._cache = LLMCache(conn, ttl_days=config.llm.cache_ttl_days)
        self.run_cost: float = 0.0     # cumulative cost for this run
        self.call_count: int = 0

        # Initialize the selected provider
        provider_name = config.llm.provider.lower()
        if provider_name == "ollama":
            from providers.ollama import OllamaProvider
            base_url = getattr(config.llm, "ollama_base_url", "http://localhost:11434")
            self._provider = OllamaProvider(base_url=base_url)
        elif provider_name == "anthropic":
            from providers.anthropic import AnthropicProvider
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            # If not in env, check if it's set in config or credentials
            if not api_key:
                raise EnvironmentError(
                    "ANTHROPIC_API_KEY is not set. Add it to your .env file or export it in your shell."
                )
            self._provider = AnthropicProvider(api_key=api_key)
        elif provider_name == "openai":
            from providers.openai import OpenAIProvider
            api_key = os.environ.get("OPENAI_API_KEY")
            if not api_key:
                raise EnvironmentError(
                    "OPENAI_API_KEY is not set. Add it to your .env file or export it in your shell."
                )
            self._provider = OpenAIProvider(api_key=api_key)
        else:
            raise ValueError(f"Unknown LLM provider: {provider_name}")

    # ── Public API ────────────────────────────────────────────────────────────

    def call(
        self,
        system: str,
        user: str,
        model: Optional[str] = None,
        purpose: str = "unknown",
        use_cache: bool = True,
        max_tokens: int = 2048,
    ) -> str:
        """
        Make an LLM call with caching and cost tracking.

        Args:
            system:     System prompt string.
            user:       User message string.
            model:      Model name. Defaults to config.llm.model (Sonnet / Qwen).
            purpose:    Short label for logging (e.g. 'cover_letter').
            use_cache:  Whether to check/populate the SQLite response cache.
            max_tokens: Maximum tokens in the response.

        Returns:
            The text content of the model's response.

        Raises:
            CostLimitError: If run_cost >= max_cost_per_run_usd.
        """
        if model is None:
            model = self._config.llm.model

        # Cost-limit guard before making any API call
        self._check_cost_limit()

        # Cache lookup
        if use_cache:
            cached = self._cache.get(model, system, user)
            if cached is not None:
                self._log_call(model, 0, 0, 0.0, purpose, cache_hit=True)
                return cached

        # API call with one retry on transient error
        response = self._call_with_retry(model, system, user, max_tokens)

        content = response.text
        input_tokens = response.input_tokens
        output_tokens = response.output_tokens

        # Local Ollama calls have $0 cost
        if self._config.llm.provider.lower() == "ollama":
            cost = 0.0
        else:
            cost = self._compute_cost(model, input_tokens, output_tokens)

        self.run_cost += cost
        self.call_count += 1

        # Persist log and cache
        self._log_call(model, input_tokens, output_tokens, cost, purpose)
        if use_cache:
            self._cache.set(model, system, user, content)

        return content

    def call_cheap(
        self,
        system: str,
        user: str,
        purpose: str = "unknown",
        use_cache: bool = True,
        max_tokens: int = 1024,
    ) -> str:
        """Convenience wrapper that always uses the cheap model."""
        return self.call(
            system=system,
            user=user,
            model=self._config.llm.cheap_model,
            purpose=purpose,
            use_cache=use_cache,
            max_tokens=max_tokens,
        )

    def cost_summary(self) -> str:
        """Return a human-readable cost summary for terminal output."""
        limit = self._config.llm.max_cost_per_run_usd
        if limit <= 0.0:
            return f"$0.0000 / $0.00 (Local Inference) — {self.call_count} calls"
        pct = (self.run_cost / limit * 100) if limit > 0 else 0
        return (
            f"${self.run_cost:.4f} / ${limit:.2f} "
            f"({pct:.0f}%) — {self.call_count} calls"
        )

    # ── Private helpers ───────────────────────────────────────────────────────

    def _check_cost_limit(self) -> None:
        limit = self._config.llm.max_cost_per_run_usd
        # Bypass limit check for local inference
        if self._config.llm.provider.lower() == "ollama":
            return
        if limit > 0 and self.run_cost >= limit:
            raise CostLimitError(
                f"LLM cost limit reached: ${self.run_cost:.4f} >= ${limit:.2f}. "
                f"Increase max_cost_per_run_usd in config.yaml or use --limit to "
                f"process fewer companies."
            )

    def _call_with_retry(
        self,
        model: str,
        system: str,
        user: str,
        max_tokens: int,
    ):
        for attempt in range(2):
            try:
                return self._provider.complete(
                    system=system,
                    user=user,
                    model=model,
                    max_tokens=max_tokens,
                )
            except Exception as exc:
                if attempt == 0:
                    # Transient error — wait and retry once
                    time.sleep(5)
                    continue
                raise
        # Unreachable but satisfies type checker
        raise RuntimeError("LLM call failed after retry")

    @staticmethod
    def _compute_cost(model: str, input_tokens: int, output_tokens: int) -> float:
        pricing = PRICING.get(model, DEFAULT_PRICING)
        return (
            input_tokens  * pricing["input"]  +
            output_tokens * pricing["output"]
        ) / 1_000_000

    def _log_call(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        purpose: str,
        cache_hit: bool = False,
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO llm_calls
                (run_id, model, input_tokens, output_tokens,
                 cost_usd, cache_hit, purpose, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self._run_id, model, input_tokens, output_tokens,
                cost, int(cache_hit), purpose, now,
            ),
        )
        self._conn.commit()
