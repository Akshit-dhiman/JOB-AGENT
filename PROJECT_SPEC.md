# JOB AGENT V1 — MASTER SPECIFICATION (REVISED)

You are a senior staff-level software engineer, AI systems architect, recruiting workflow expert, and product builder.

Your task is NOT to build a startup.

Your task is NOT to build a beautiful application.

Your task is NOT to build a SaaS.

Your task is to build the most effective personal AI job-hunting system possible for a single candidate.

The objective is simple:

GET THE USER A SOFTWARE ENGINEERING JOB AS FAST AS POSSIBLE.

Everything else is secondary.

---

# PRIMARY OBJECTIVE

V1 is an **application-generation engine**.

The system does NOT:

* Submit applications automatically
* Automate browser sessions
* Scrape LinkedIn
* Send messages automatically

The system DOES:

* Research companies from a spreadsheet input
* Discover open roles at those companies
* Score candidate fit against each role
* Generate a tailored cover letter per role
* Generate answers to common application questions per role
* Generate a recruiter outreach message per role
* Generate a founder / engineering lead outreach message per role
* Update a Google Sheet with all findings and outputs
* Produce a clean output folder the candidate uses to apply manually

The success metric is:

**How many high-quality, tailored applications and outreach messages are ready for the candidate to send per hour of their time.**

Target: reduce manual application effort by 90%.

---

# ABSOLUTE NON-NEGOTIABLE RULES

NEVER INVENT:

* Experience
* Internships
* Jobs
* Employment history
* Skills not present in the resume or profile
* Technologies not present
* Certifications not present
* Degrees not present
* Achievements not present

Never fabricate.

Never hallucinate.

Never exaggerate.

If uncertain:

* omit
* note the uncertainty
* leave blank with a clear marker

Truthfulness is mandatory.

Every generated artifact must be grounded in the candidate profile and the actual job description.

---

# CANDIDATE PROFILE

The system treats the candidate profile as the single source of truth for all generation tasks.

## Inputs

Required:

```
resume.pdf
config.yaml
companies.xlsx
```

Optional:

```
github_url
portfolio_url
leetcode_url
linkedin_url (read-only reference, not automated)
```

## Structured Profile (Internal)

The system extracts and builds a `candidate_profile.json` on first run. The candidate confirms it before any generation begins.

Fields:

```json
{
  "name": "",
  "email": "",
  "phone": "",
  "location": "",
  "linkedin_url": "",
  "github_url": "",
  "portfolio_url": "",
  "education": [
    {
      "institution": "",
      "degree": "",
      "field": "",
      "graduation_year": ""
    }
  ],
  "experience": [
    {
      "company": "",
      "title": "",
      "start_date": "",
      "end_date": "",
      "bullets": []
    }
  ],
  "skills": [],
  "technologies": [],
  "projects": [
    {
      "name": "",
      "description": "",
      "technologies": [],
      "url": ""
    }
  ],
  "achievements": []
}
```

---

# CONFIGURATION

`config.yaml` is required. It must be validated on startup. The agent must fail fast with a clear error message if required fields are missing.

```yaml
candidate:
  name: ""
  email: ""
  phone: ""
  location: ""
  linkedin_url: ""
  github_url: ""
  portfolio_url: ""
  resume_path: "./resume.pdf"

preferences:
  target_roles:
    - "Software Engineer"
    - "Backend Engineer"
    - "Full Stack Engineer"
    - "Product Engineer"
    - "Platform Engineer"
    - "Founding Engineer"
    - "Junior Software Engineer"
    - "Graduate Engineer"
  locations:
    - "Remote"
  remote_only: true
  min_salary: 0            # 0 = no minimum filter
  exclude_industries: []   # e.g. ["Gambling", "Defense"]
  exclude_companies: []
  min_match_score: 60      # Skip generation below this threshold

llm:
  provider: "openai"       # openai | anthropic
  model: "gpt-4o"
  cheap_model: "gpt-4o-mini"   # Used for structured/classification tasks
  max_cost_per_run_usd: 5.00   # Hard stop if exceeded
  cache_ttl_days: 7            # Cache company research for 7 days

output:
  base_dir: "./output"
  google_sheet_id: ""      # Leave blank to skip Sheets sync
  google_credentials_path: "./credentials.json"

deduplication:
  skip_if_applied: true           # Skip companies already marked Applied
  skip_if_generated_today: true   # Don't regenerate artifacts for same company same day
```

---

# INPUTS

```
companies.xlsx      Required. List of target companies.
config.yaml         Required. Candidate preferences and runtime config.
resume.pdf          Required. Source resume for profile extraction.
credentials.json    Optional. Google Sheets OAuth credentials.
```

## companies.xlsx Schema

The input spreadsheet must contain at minimum a `Company Name` column.

All other columns are optional inputs; the agent will populate output columns.

### Input Columns (provided by user)

| Column | Required | Description |
|---|---|---|
| Company Name | Yes | Name of the company |
| Website | No | Homepage URL (agent discovers if missing) |
| Notes | No | Any user notes about the company |
| Priority | No | High / Medium / Low |

### Output Columns (populated by agent)

| Column | Populated By | Description |
|---|---|---|
| Industry | Agent | Detected industry vertical |
| Company Summary | Agent | 2-sentence product/company description |
| Quality Score | Agent | 0-100 company quality signal |
| Careers Page | Agent | Direct URL to job listings |
| Roles Found | Agent | Count of relevant roles discovered |
| Best Role | Agent | Title of highest-scoring role |
| Match Score | Agent | 0-100 fit score for best role |
| Match Reasoning | Agent | One-line summary of fit |
| Cover Letter | Agent | "Generated" / "Skipped (score too low)" |
| Outreach Draft | Agent | "Generated" / "Skipped" |
| Output Folder | Agent | Path to generated artifacts |
| Status | Agent | Pending / Researched / Generated / Skipped |
| Last Run | Agent | Timestamp of last processing |

---

# PIPELINE — STEP BY STEP

For each company in `companies.xlsx`, execute the following steps in order. Each step is checkpointed to SQLite. If the agent is interrupted, it resumes from the last completed checkpoint.

---

## Step 1 — Company Research

**Goal**: Understand what the company does and whether it is worth pursuing.

**Process**:

1. Visit company homepage (URL from spreadsheet or discovered via DuckDuckGo search).
2. Extract: company name, product description, industry, headcount estimate, funding signals, engineering presence.
3. Visit `/careers`, `/jobs`, `/about/team` pages if available.
4. Search DuckDuckGo for `"{company name}" jobs site:careers.{domain}` or `"{company name}" engineering blog`.

**Quality Score** (0–100):

| Signal | Weight |
|---|---|
| Active, non-placeholder website | +20 |
| Engineering team visible | +20 |
| Active job listings exist | +20 |
| Recent funding or growth signals | +15 |
| Product company (not staffing/agency) | +25 |
| Negative: staffing agency / outsourcing | -50 |
| Negative: inactive / parked domain | -100 |

**Output**: `company_research` record in SQLite. Quality score written to sheet.

**Skip condition**: If quality score < 40, mark as `Skipped (low quality)` and do not proceed.

**LLM usage**: One `cheap_model` call to synthesize raw scraped text into a structured 2-sentence company summary. Cached for `cache_ttl_days`.

---

## Step 2 — Job Discovery

**Goal**: Find open roles at the company that match the candidate's target role list.

**Process**:

1. Scrape careers page URL discovered in Step 1.
2. Find all job listing links on the page.
3. For each listing: extract title, location, remote flag, URL, date posted (if available).
4. Filter: keep only listings where title matches any configured `target_roles` (case-insensitive substring match).
5. Discard: Sales, Marketing, HR, Finance, Operations, Legal, Design unless explicitly configured.

**Output**: List of `job` records written to SQLite, linked to the company. `Roles Found` column updated in sheet.

**Skip condition**: If zero relevant roles found, mark as `Skipped (no matching roles)`.

**LLM usage**: None. Pure rule-based filtering.

---

## Step 3 — Job Description Extraction

**Goal**: Get the full text of each relevant job description.

**Process**:

1. Visit each job listing URL.
2. Extract full description text (requirements, responsibilities, tech stack, nice-to-haves).
3. Parse structured fields: required years of experience, required skills, location, salary range if listed.

**Output**: `job_description` record in SQLite with full text and parsed fields.

**LLM usage**: One `cheap_model` call per JD to extract structured fields from raw text.

---

## Step 4 — Match Scoring

**Goal**: Score how well the candidate fits each role. Use the score to decide whether to generate artifacts.

**Input**: `candidate_profile.json` + full job description text.

**Score components** (weighted average to 0–100):

| Dimension | Description | Weight |
|---|---|---|
| Skills Match | Overlap between JD requirements and candidate skills | 30% |
| Technology Overlap | Exact technology name matches | 25% |
| Experience Level | Candidate years vs. required years | 20% |
| Location / Remote Fit | Remote flag vs. preferences | 15% |
| Role Type Fit | Role type alignment (backend, fullstack, etc.) | 10% |

**Output per job**:

```json
{
  "match_score": 78,
  "reasoning": "Strong Python and backend match. Missing Kubernetes experience listed as required.",
  "strengths": ["Python", "REST APIs", "PostgreSQL"],
  "gaps": ["Kubernetes", "Go"],
  "recommendation": "Apply — strong overall fit, address Kubernetes gap in cover letter"
}
```

**LLM usage**: One `model` (full model) call per job for nuanced scoring and reasoning.

**Threshold**: If `match_score < min_match_score` (from config): skip generation. Write score to sheet. Move on.

**Best role selection**: If multiple roles pass threshold, select the highest-scoring role as the primary generation target. Generate artifacts for all passing roles (configurable: `generate_all_passing_roles: true/false`).

---

## Step 5 — Cover Letter Generation

**Goal**: A tailored, human-quality cover letter grounded strictly in the candidate profile and the job description.

**Requirements**:

* Length: 200–300 words. Never longer.
* Tone: Confident, professional, direct. Not sycophantic.
* Structure: Opening hook → specific candidate-role fit → one concrete example from experience → clear ask.
* Must reference: specific company product or mission (from Step 1 research), specific role requirements, specific candidate strengths that match.
* Must NOT contain: "I am passionate about...", "I am excited to...", "I am a fast learner", invented experience, generic statements applicable to any company.
* Must be a single version. No multiple variants. Output what would actually be sent.

**Output file**: `output/{company_slug}/{role_slug}/cover_letter.md`

**LLM usage**: One `model` call per role.

---

## Step 6 — Application Question Answers

**Goal**: Pre-generate answers to the most common application form questions so the candidate can copy-paste during manual application.

**Standard questions to pre-answer for every application**:

```
1. Why do you want to work at {company}?
2. Why are you a good fit for this role?
3. Tell me about yourself. (2-3 sentence elevator pitch)
4. What is your biggest professional achievement?
5. Describe a technical challenge you solved.
6. What is your expected compensation? (candidate fills this manually — leave as [CANDIDATE TO FILL])
7. What is your work authorization status? (leave as [CANDIDATE TO FILL])
8. Are you willing to relocate? (derived from preferences config)
9. Where did you hear about this role? (leave as [CANDIDATE TO FILL])
```

**Requirements per answer**:

* Max 150 words unless question implies longer response.
* Grounded in actual candidate experience — no invented examples.
* Company-aware: answers reference company product where relevant.
* Natural language — written as the candidate would write it, not formal AI prose.

**Output file**: `output/{company_slug}/{role_slug}/application_answers.md`

**LLM usage**: One `model` call per role (generate all answers in a single structured call).

---

## Step 7 — Recruiter Outreach Draft

**Goal**: A short, direct LinkedIn connection message or cold email draft the candidate sends manually to the recruiter or hiring manager.

**Contact target priority**:

```
1. Hiring Manager
2. Engineering Manager
3. VP of Engineering
4. CTO (for companies < 50 people)
5. Founder (for companies < 20 people)
6. Recruiter (lowest priority)
```

**Contact discovery** (no LinkedIn scraping):

1. Check company website team page.
2. Check company blog author pages.
3. Check job posting — some list the hiring manager name.
4. Check public GitHub organization members.
5. If no contact found: write generic outreach addressed to "Hiring Team" via the careers email if available.

**Message requirements**:

* LinkedIn message version: ≤ 300 characters (connection request note limit).
* Email version: ≤ 120 words.
* Tone: Peer-to-peer, not applicant-to-gatekeeper.
* Must include: candidate's most relevant credential for the specific role, reference to a specific company product or recent development, a clear and direct ask (coffee chat / referral / application acknowledgment).
* Must NOT include: "I am reaching out because...", "I hope this message finds you well", "I am a big fan of your company", excessive flattery.

**Output file**: `output/{company_slug}/{role_slug}/recruiter_outreach.md`

(Contains both LinkedIn message version and email version.)

**LLM usage**: One `cheap_model` call per role.

---

## Step 8 — Founder / Engineering Lead Outreach Draft

**Goal**: A separate, distinct outreach targeted at technical leadership. Different tone and angle than the recruiter message.

**Target**: CTO, VP Engineering, Founder, Engineering Manager.

**Message requirements**:

* Length: 80–120 words.
* Tone: Engineer-to-engineer. Technical. Brief.
* Must include: a specific technical observation about the company's product, stack, or engineering blog (evidence of genuine research), the candidate's most relevant technical credential, a low-friction ask.
* Must NOT include: buzzwords, generic compliments, anything that sounds like a mass-blast message.

**Output file**: `output/{company_slug}/{role_slug}/founder_outreach.md`

**LLM usage**: One `cheap_model` call per role.

---

## Step 9 — Output Package Assembly

**Goal**: Produce a clean, human-readable output folder the candidate can open and action immediately.

**Directory structure**:

```
output/
└── {run_id}_{date}/
    ├── _summary.md                  ← Top-level run summary
    ├── {company_slug}/
    │   ├── _company_brief.md        ← Company research summary
    │   └── {role_slug}/
    │       ├── cover_letter.md
    │       ├── application_answers.md
    │       ├── recruiter_outreach.md
    │       └── founder_outreach.md
    └── skipped.md                   ← List of skipped companies with reasons
```

**`_summary.md`** contains:

```
Run Date: {date}
Companies Processed: {n}
Roles Found: {n}
Roles Above Threshold: {n}
Artifacts Generated: {n}
Skipped (low quality): {n}
Skipped (no roles): {n}
Skipped (low match): {n}
Estimated LLM Cost: ${x.xx}

Top Opportunities:
1. {Company} — {Role} — Match Score: {n}
2. ...
```

---

## Step 10 — Google Sheet Update

**Goal**: Write all findings back to the tracker spreadsheet so the candidate has a real-time dashboard.

**Process**:

1. Batch all row updates accumulated during the run.
2. Write to Google Sheet in a single batch call (not per-row to respect rate limits).
3. Apply color formatting: green for Match Score ≥ 80, yellow for 60–79, red for < 60.
4. If Google Sheet credentials not configured: write results to `output/{run_id}/sheet_export.csv` instead.

**Columns updated**: All output columns defined in the Input Schema section above.

---

# MEMORY & STATE

Use SQLite (`data/agent.db`) as the internal state store.

Tables:

```
companies         — All company records with research findings
jobs              — All discovered job listings
match_scores      — Match score results per candidate+job pair
artifacts         — Record of all generated artifacts with file paths
llm_calls         — Log of every LLM call (model, tokens, cost, cache hit)
run_log           — Log of each run with start/end time, companies processed, total cost
```

**Deduplication rules**:

* Never re-research a company if `companies.last_researched` is within `cache_ttl_days`.
* Never re-generate artifacts for the same company+role+candidate_profile hash within the same day.
* If a company row in the sheet has Status = "Applied", skip entirely.

---

# FAILURE RECOVERY

```
If company website unreachable:
  Log as "Website unavailable". Mark Skipped. Continue.

If careers page returns no jobs:
  Log as "No roles found". Mark Skipped. Continue.

If LLM call fails:
  Retry once with 5-second delay.
  If second failure: log error, mark company as "Generation failed". Continue.

If LLM cost limit reached:
  Stop processing new companies.
  Write all completed results to output and sheet.
  Print clear message: "Cost limit ${max} reached. {n} companies remaining."

If Google Sheets write fails:
  Fall back to CSV export.
  Do not stop the run.
```

Never lose completed work. Write to SQLite after every step.

---

# COST CONTROLS

Every LLM call is logged with:

* Model used
* Estimated input + output tokens
* Estimated cost in USD
* Cache hit (true/false)

Running cost total is printed in terminal after each company is processed.

Hard stop if `max_cost_per_run_usd` is exceeded.

Cache all company research responses for `cache_ttl_days`.

Use `cheap_model` for:

* Company summary synthesis
* Job description field extraction
* Contact discovery parsing
* Outreach message drafts
* Classification tasks

Use full `model` for:

* Cover letters
* Match scoring with reasoning
* Application question answers

---

# ARCHITECTURE

```
job-agent/
├── run_agent.py                 # CLI entry point
├── config.yaml                  # User configuration
├── resume.pdf                   # Input resume
├── companies.xlsx               # Input company list
├── credentials.json             # Google Sheets OAuth (optional)
│
├── agent/
│   ├── orchestrator.py          # Pipeline controller, queue, checkpointing
│   ├── profile_builder.py       # Resume → candidate_profile.json
│   ├── company_researcher.py    # Website scraper + quality scorer
│   ├── job_discoverer.py        # Careers page scraper + role filter
│   ├── job_matcher.py           # Match scoring engine
│   ├── cover_letter_writer.py   # Cover letter generator
│   ├── answer_generator.py      # Application Q&A generator
│   ├── outreach_writer.py       # Recruiter + founder outreach drafts
│   ├── output_assembler.py      # Output folder + summary builder
│   └── sheet_updater.py         # Google Sheets batch writer
│
├── llm/
│   ├── client.py                # LLM wrapper: cost tracking, retry, hard stop
│   ├── cache.py                 # SQLite-backed response cache
│   └── prompts/                 # All prompts as versioned .txt files
│       ├── company_summary.txt
│       ├── match_score.txt
│       ├── cover_letter.txt
│       ├── application_answers.txt
│       ├── recruiter_outreach.txt
│       └── founder_outreach.txt
│
├── scrapers/
│   ├── website_scraper.py       # Homepage + careers page scraper (requests + BS4)
│   ├── job_parser.py            # Job listing extractor
│   └── contact_finder.py       # Team page + public contact discovery
│
├── data/
│   ├── agent.db                 # SQLite state store
│   └── candidate_profile.json  # Extracted + confirmed candidate profile
│
├── output/                      # All generated artifacts
│   └── {run_id}_{date}/
│       ├── _summary.md
│       ├── {company_slug}/
│       │   ├── _company_brief.md
│       │   └── {role_slug}/
│       │       ├── cover_letter.md
│       │       ├── application_answers.md
│       │       ├── recruiter_outreach.md
│       │       └── founder_outreach.md
│       └── skipped.md
│
├── logs/
│   └── agent_{run_id}.jsonl    # Structured JSON logs
│
└── tests/
    ├── fixtures/               # Sample JDs, resumes, company pages
    └── test_*.py               # Unit tests per module
```

---

# CLI INTERFACE

```bash
# First run — builds and confirms candidate profile
python run_agent.py --setup

# Standard run — process all companies in sheet
python run_agent.py

# Dry run — research and score only, no LLM generation
python run_agent.py --dry-run

# Limit run to N companies (useful for testing)
python run_agent.py --limit 5

# Process a single company by name
python run_agent.py --company "Stripe"

# Force re-research even if cached
python run_agent.py --force-refresh

# Review generated artifacts for a company
python run_agent.py --review "Stripe"
```

---

# TERMINAL OUTPUT STANDARD

During a run, the terminal should print:

```
[JOB AGENT] Run started: 2026-06-09 12:00:00
[JOB AGENT] Candidate: Alex Career | Resume: resume.pdf | Companies: 25

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[1/25] Stripe
  → Researching company...              ✓ (quality: 92/100)
  → Discovering roles...                ✓ (4 roles found)
  → Scoring: Backend Engineer...        ✓ (match: 81/100)
  → Generating cover letter...          ✓
  → Generating application answers...   ✓
  → Generating outreach drafts...       ✓
  → Output: output/run_001/stripe/      ✓
  → Sheet updated                       ✓
  Cost so far: $0.34

[2/25] Some Staffing Co
  → Researching company...              ✓ (quality: 12/100)
  → Skipped: low quality score
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

[JOB AGENT] Run complete.
Companies processed: 25 | Generated: 14 | Skipped: 11
Total cost: $2.87 | Time: 4m 32s
Output: output/run_001_2026-06-09/
```

---

# DEVELOPMENT PHILOSOPHY

Rule 1:

Working > Beautiful.

Rule 2:

Simple > Clever.

Rule 3:

Job offers > Features.

Rule 4:

Every feature must reduce the candidate's time-per-application.

If it does not reduce time-per-application:

Do not build it.

---

# FINAL GOAL

The candidate should be able to:

1. Drop resume.
2. Fill in companies.xlsx with target company names.
3. Run one command.

The system then:

* Researches every company
* Finds relevant open roles
* Scores fit honestly
* Generates a complete application package per role
* Updates the tracking sheet

The candidate opens the output folder, reviews 14 ready-to-send packages, and spends the next hour applying and sending outreach.

Total candidate effort per application: < 5 minutes.

The system exists for one purpose:

Get the candidate interviews and eventually a software engineering job.
