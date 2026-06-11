"""
agent/db.py — SQLite database initialisation and connection helper.

All tables are created on first run. Every agent module receives a
connection from get_connection() and writes its own records.

Design rules:
  - Always write to SQLite BEFORE returning from any pipeline step.
  - Never lose progress — SQLite is the source of truth for checkpointing.
  - All timestamps stored as ISO-8601 UTC strings.
"""

import sqlite3
from pathlib import Path

DB_PATH = Path("data/agent.db")

# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

SCHEMA = """
-- ── Companies ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS companies (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    name                 TEXT NOT NULL UNIQUE,
    website              TEXT,
    careers_page         TEXT,
    industry             TEXT,
    company_summary      TEXT,       -- 2-sentence LLM synthesis
    headcount_estimate   TEXT,       -- "11-50", "200-500", etc.
    quality_score        REAL,       -- 0-100 rule-based
    hiring_signal_score  REAL,       -- 0-100 computed after job discovery
    company_size_score   REAL,       -- 0-100 derived from headcount
    greenhouse_token     TEXT,       -- detected from careers page URL
    lever_slug           TEXT,       -- detected from careers page URL
    last_researched      TEXT,       -- ISO-8601 datetime
    status               TEXT DEFAULT 'pending',
    skip_reason          TEXT,
    created_at           TEXT DEFAULT (datetime('now', 'utc')),
    updated_at           TEXT DEFAULT (datetime('now', 'utc'))
);

-- ── Jobs ────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id       INTEGER NOT NULL,
    title            TEXT,
    url              TEXT UNIQUE,
    location         TEXT,
    remote_flag      INTEGER DEFAULT 0,  -- 1 = remote
    source           TEXT,               -- 'careers_page' | 'greenhouse' | 'lever'
    date_posted      TEXT,               -- ISO-8601 date or NULL
    raw_description  TEXT,
    parsed_skills    TEXT,               -- JSON list
    parsed_years_exp INTEGER,
    parsed_tech_stack TEXT,              -- JSON list
    parsed_salary    TEXT,
    created_at       TEXT DEFAULT (datetime('now', 'utc')),
    FOREIGN KEY (company_id) REFERENCES companies(id)
);

-- ── Match & Opportunity Scores ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS match_scores (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id               INTEGER NOT NULL UNIQUE,
    match_score          REAL,     -- 0-100: LLM skill/tech/experience fit
    opportunity_score    REAL,     -- 0-100: composite attractiveness score
    company_quality_score REAL,
    hiring_signal_score  REAL,
    company_size_score   REAL,
    competition_score    REAL,
    strengths            TEXT,     -- JSON list of strings
    gaps                 TEXT,     -- JSON list of strings
    reasoning            TEXT,     -- one-line summary
    recommendation       TEXT,     -- "Apply" | "Skip" | "Monitor"
    created_at           TEXT DEFAULT (datetime('now', 'utc')),
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);

-- ── Generated Artifacts ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS artifacts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    job_id        INTEGER NOT NULL,
    artifact_type TEXT NOT NULL,  -- 'cover_letter' | 'application_answers'
                                  --   | 'recruiter_outreach' | 'founder_outreach'
    file_path     TEXT,
    word_count    INTEGER,
    created_at    TEXT DEFAULT (datetime('now', 'utc')),
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);

-- ── Contacts (discovered from team page / blog / GitHub) ────────────────────
CREATE TABLE IF NOT EXISTS contacts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id  INTEGER NOT NULL,
    name        TEXT,
    role        TEXT,
    source      TEXT,       -- 'team_page' | 'blog' | 'github' | 'job_posting'
    email       TEXT,
    profile_url TEXT,
    priority    INTEGER,    -- 1=highest (Hiring Mgr) … 6=lowest (Recruiter)
    created_at  TEXT DEFAULT (datetime('now', 'utc')),
    FOREIGN KEY (company_id) REFERENCES companies(id)
);

-- ── LLM Call Log ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS llm_calls (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT,
    model        TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd     REAL,
    cache_hit    INTEGER DEFAULT 0,
    purpose      TEXT,    -- e.g. 'profile_extraction', 'cover_letter', etc.
    created_at   TEXT DEFAULT (datetime('now', 'utc'))
);

-- ── Run Log ─────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS run_log (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id               TEXT UNIQUE,
    started_at           TEXT,
    completed_at         TEXT,
    companies_processed  INTEGER DEFAULT 0,
    roles_found          INTEGER DEFAULT 0,
    artifacts_generated  INTEGER DEFAULT 0,
    companies_skipped    INTEGER DEFAULT 0,
    total_cost_usd       REAL DEFAULT 0.0,
    status               TEXT DEFAULT 'running'   -- 'running' | 'complete' | 'failed'
);

-- ── LLM Response Cache ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS llm_cache (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key  TEXT UNIQUE,
    model      TEXT,
    response   TEXT,
    created_at TEXT DEFAULT (datetime('now', 'utc')),
    expires_at TEXT NOT NULL
);
"""


# ─────────────────────────────────────────────────────────────────────────────
# Public helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_connection() -> sqlite3.Connection:
    """
    Return a sqlite3 connection to the agent database.

    Creates the database file and applies the full schema on first call.
    Row factory is set so rows behave like dicts.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # safer for concurrent access
    conn.execute("PRAGMA foreign_keys=ON")
    _apply_schema(conn)
    return conn


def _apply_schema(conn: sqlite3.Connection) -> None:
    """Create all tables if they do not already exist."""
    conn.executescript(SCHEMA)
    conn.commit()
