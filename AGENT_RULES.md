# Job Agent Agent Rules

This document outlines the strict behavioral guidelines, technical constraints, and design patterns that any AI coding agent (including you) must adhere to when working on this codebase.

---

## 1. Grounding & Anti-Hallucination Guidelines

> [!DANGER]
> **Zero Tolerance for Hallucinations**
> Never invent or fabricate any candidate experience, certifications, skills, jobs, internships, graduation years, or achievements. If a skill or qualification is not present in the candidate profile, it does not exist.

- **Grounding Source**: `data/candidate_profile.json` is the single source of truth for the candidate's background.
- **Artifact Generation**: All cover letters, emails, outreach messages, and application answers must pull exclusively from this profile.
- **Uncertainty Policy**: If a prompt or job description asks for qualifications the candidate does not have:
  - Do not try to fudge or approximate it.
  - Leave the field empty or mark it clearly with a placeholder like `[CANDIDATE TO FILL]`.

---

## 2. LLM Provider & Cost Rules

- **Budget Constraint**: The default budget per run is strictly **$0.00**.
- **Default Provider**: Local inference via **Ollama** running `qwen3:4b` at `http://localhost:11434`.
- **Offline Fallbacks**: When Ollama is offline or unavailable during local development/testing, the providers layer (`providers/ollama.py`) must fallback to structured, deterministic, rule-based responses matching the requested prompt format, ensuring the pipeline never crashes.
- **Client Integrity**: Never bypass the cache check in `llm/client.py`. All LLM calls must be logged in SQLite and cache-checked with the TTL from `config.yaml`.

---

## 3. Database Rules

- **Source of Truth**: The SQLite database (`data/agent.db`) is the pipeline's checkpointing system. Always write status updates and results to the database *before* completing a phase.
- **Orphan Prevention**: Be mindful of primary key auto-increments. When performing replacements or deletions, clean up related tables (e.g. `match_scores`, `artifacts`) to prevent orphaned rows.
- **Timestamps**: All timestamps stored in SQLite must use ISO-8601 UTC string format (e.g., `YYYY-MM-DDTHH:MM:SSZ`).

---

## 4. Coding & Architecture Standards

- **Python Standard**: Use asynchronous Python (`asyncio` and `httpx`) for networking and scraping to handle up to 100 concurrent companies.
- **Configuration**: Any new features, weights, or URLs must be configurable via `config.yaml` and validated by Pydantic in `agent/config.py`.
- **Spreadsheet Syncing**: The Google Sheets integration must bypass and fall back gracefully to local Excel (`companies.xlsx`) and CSV (`sheet_export.csv`) files if `credentials.json` is missing or the spreadsheet API call fails.
- **Structured Logging**: Use `structlog` for structured logging. Maintain human-readable outputs on standard error and append raw JSON logs to `logs/run_{run_id}.jsonl`.

---

## 5. Testing & Verification

- **Automatic Tests**: Always run `.venv/bin/pytest` after making code changes.
- **Mocking**: Never make real network requests in unit tests. Use `respx` or unittest mocks for external HTTP requests and provider calls.
- **Dry-run**: Ensure any pipeline modifications support the `--dry-run` flag, which executes the entire research, discovery, and scoring steps without writing output artifacts.
