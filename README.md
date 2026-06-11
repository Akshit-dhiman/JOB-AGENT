# Job Agent V1 — Personal Application-Generation Engine

Job Agent is a terminal-first, local-inference-first personal AI agent designed to reduce the manual effort of job hunting by **90%**. It automates the research, discovery, scoring, and drafting phases of the job application process, generating tailored application materials while keeping candidate data private and costs at **$0.00**.

> [!IMPORTANT]
> **What this tool does NOT do**: Job Agent does not submit applications automatically, run browser automation (Playwright/Selenium), scrape LinkedIn, or send automatic messages. It is designed to empower the candidate to apply manually using high-quality, pre-compiled application packages.

---

## Key Features

1. **Local-First Inference ($0 Budget)**: Defaults to local LLMs (via **Ollama** running `qwen3:4b` or similar) to perform all research, scoring, and text generation tasks, requiring zero cloud API keys or costs.
2. **Deep Company Research**: Scraping of target websites to extract products, industry verticals, size estimates, growth signals, and engineering stack.
3. **Multi-Source Job Discovery**: Discovers open engineering roles matching candidate preferences using:
   - Greenhouse API integration
   - Lever API integration
   - Direct careers page scraping
4. **Smart Scoring & Attraction Ranking**:
   - **Match Score (0-100)**: Evaluated by LLM based on core skills, technologies, and years of experience.
   - **Opportunity Score (0-100)**: Configurable composite score factoring in match score, company size, hiring signals (volume of roles), company quality, and estimated competition (e.g. niche roles at smaller companies rank higher).
5. **Tailored Artifact Generation**:
   - Tailored Cover Letters (Grounding-guaranteed, strictly no hallucinations).
   - Structured answers to 9 common application/screener questions.
   - Recruiter outreach emails & LinkedIn connection notes.
   - Founder / CTO outreach cold emails.
6. **Multi-Channel Tracking Sync**: Updates SQLite cache, exports a run-level `sheet_export.csv`, updates the local `companies.xlsx` file, and syncs directly with Google Sheets.
7. **Interactive CLI & Review**: Support for dry-runs, limit controls, and terminal artifact review via `--review <company>`.

---

## File Structure

```
job-agent/
├── run_agent.py                 # CLI entry point
├── config.yaml                  # Candidate profile path, preferences, weights, LLM config
├── AkshitCV.pdf                 # Candidate resume (source of truth)
├── companies.xlsx               # Target company list (input & tracking sheet)
├── requirements.txt             # Python dependencies
├── .env.example                 # Environment variables template
├── .gitignore                   # Ignored files (data/, output/, logs/, .venv/)
│
├── agent/                       # Core system logic
│   ├── orchestrator.py          # Main pipeline controller & batch queue
│   ├── profile_builder.py       # Extracts resume.pdf -> candidate_profile.json
│   ├── company_researcher.py    # Company scraper + quality scorer
│   ├── job_discoverer.py        # Careers page + Greenhouse + Lever discovery
│   ├── job_matcher.py           # Match and Opportunity Score computation
│   ├── cover_letter_writer.py   # Cover letter generator
│   ├── answer_generator.py      # Common questions answer generator
│   ├── outreach_writer.py       # Recruiter & founder outreach drafts
│   ├── output_assembler.py      # Folder structures, summaries, and reports
│   └── sheet_updater.py         # Updates Excel, CSV, and Google Sheets
│
├── providers/                   # LLM provider drivers
│   ├── base.py                  # Base class for providers
│   ├── ollama.py                # Ollama HTTP driver (Default)
│   ├── anthropic.py             # Anthropic messages SDK driver (Optional)
│   └── openai.py                # OpenAI HTTP completion driver (Optional)
│
├── llm/                         # LLM orchestrator & cache
│   ├── client.py                # LLM Client wrapper with caching & cost-checking
│   ├── cache.py                 # SQLite-backed cache with TTL
│   └── prompts/                 # Plain-text prompt templates
│
├── data/                        # Local SQLite databases and JSON cache
│   ├── agent.db                 # Cache of all runs, scores, and research
│   └── candidate_profile.json   # Validated candidate profile
│
├── output/                      # Generated application packages (by run_id)
└── logs/                        # Structured JSON run logs
```

---

## Setup & Installation

### 1. Install Ollama
Download and run Ollama on your local machine:
- macOS/Linux/Windows: [https://ollama.com](https://ollama.com)
- Pull the default model:
  ```bash
  ollama pull qwen3:4b
  ```
  *(Note: If `qwen3:4b` is not available, you can pull any other model such as `qwen2.5:3b` or `qwen2:7b` and modify `config.yaml` to match).*

### 2. Set Up the Project
Clone the repository, create a virtual environment, and install dependencies:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure preferences
Modify `config.yaml` to match your personal details and target preferences:
- Set candidate details (`name`, `email`, `phone`, etc.)
- Set `resume_path` pointing to your PDF resume (e.g. `./AkshitCV.pdf`)
- Adjust `target_roles` and opportunity weights under `opportunity_score_weights`.

### 4. Populate target companies
Open `companies.xlsx` and add the names of target companies under the `Company Name` (or `Company`) column. You can also specify the `Website` if known.

---

## Usage Guide

### Step 1: Initialize Candidate Profile
Extract and validate your candidate profile from your resume:
```bash
python run_agent.py --setup
```
This runs the local parser, extracts structured JSON fields to `data/candidate_profile.json`, and prompts you in the terminal to verify accuracy.

### Step 2: Run a Dry Run
Test the pipeline and see scored jobs without generating text artifacts or spending any tokens:
```bash
python run_agent.py --dry-run --limit 10
```
This will print a beautiful leaderboard table of the top opportunities in the terminal.

### Step 3: Run Full Generation
Process companies, discover jobs, score them, and generate full outreach/cover letter packages:
```bash
python run_agent.py --limit 10
```
All outputs are saved to `output/run_{datetime}_{short_id}/<company_name>/<role_name>/`.

### Step 4: Review Artifacts from the Terminal
Review all generated files for a target company directly in the terminal:
```bash
python run_agent.py --review "Sprinto"
```

---

## Output Packages

Each processed company meeting threshold requirements generates the following package structure:
```
output/run_20260610_xxxx/
├── _summary.md                   # Complete summary of the run
├── skipped.md                    # Report of skipped companies and reasons
├── top_targets_report.md         # Detailed ranked leaderboard & contacts
│
└── <company_slug>/
    ├── _company_brief.md         # Summary of company quality, size, and product
    └── <role_slug>/
        ├── cover_letter.md       # Grounded cover letter (.md only)
        ├── application_answers.md# Answers to application/screener questions
        ├── recruiter_outreach.md # LinkedIn message note + recruiter cold email
        └── founder_outreach.md   # Cold email pitch for engineering leader
```
