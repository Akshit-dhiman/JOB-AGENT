"""
llm/cache.py — SQLite-backed LLM response cache.

Responses are keyed on SHA-256(model + system_prompt + user_prompt).
Each cached entry has an expiry timestamp. Expired entries are ignored
(and lazily deleted on next write).

This cache is intentionally simple. It trades storage space for
API cost savings — company research results typically reuse the same
prompt for the same company across multiple runs.
"""

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional


class LLMCache:
    def __init__(self, conn: sqlite3.Connection, ttl_days: int = 7) -> None:
        self.conn = conn
        self.ttl_days = ttl_days

    # ── Public API ────────────────────────────────────────────────────────────

    def get(self, model: str, system: str, user: str) -> Optional[str]:
        """
        Return a cached response string, or None if not found / expired.
        """
        key = self._make_key(model, system, user)
        now = self._now()

        row = self.conn.execute(
            """
            SELECT response FROM llm_cache
            WHERE cache_key = ? AND expires_at > ?
            """,
            (key, now),
        ).fetchone()

        return row["response"] if row else None

    def set(self, model: str, system: str, user: str, response: str) -> None:
        """
        Store a response in the cache, replacing any existing entry for the
        same key. Expired entries with different keys are lazily pruned here.
        """
        key = self._make_key(model, system, user)
        now = self._now()
        expires = self._expiry()

        self.conn.execute(
            """
            INSERT INTO llm_cache (cache_key, model, response, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                response   = excluded.response,
                model      = excluded.model,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (key, model, response, now, expires),
        )
        self.conn.commit()

        # Prune a small batch of expired entries to keep the table tidy.
        self._prune(now)

    def invalidate(self, model: str, system: str, user: str) -> None:
        """Force-expire a specific cache entry."""
        key = self._make_key(model, system, user)
        self.conn.execute(
            "DELETE FROM llm_cache WHERE cache_key = ?", (key,)
        )
        self.conn.commit()

    # ── Private helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _make_key(model: str, system: str, user: str) -> str:
        raw = json.dumps({"model": model, "system": system, "user": user},
                         sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _expiry(self) -> str:
        return (datetime.now(timezone.utc) + timedelta(days=self.ttl_days)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _prune(self, now: str, limit: int = 50) -> None:
        """Delete up to `limit` expired cache entries."""
        self.conn.execute(
            """
            DELETE FROM llm_cache WHERE id IN (
                SELECT id FROM llm_cache WHERE expires_at <= ? LIMIT ?
            )
            """,
            (now, limit),
        )
        self.conn.commit()
