# Getting Started with Learning Connection Time

> **Authority:** dev setup, repo orientation, common tasks, conventions — how to get a fresh checkout
> running and find your way around, for a human or an AI agent.
> **Audience:** anyone completely new to this repo.
> **Companions:** `docs/PROJECT_CONTEXT.md` (the mission/story — read that for *why*, this doc for *how*),
> root `CLAUDE.md` (current build status + durable operating rules for AI sessions), `docs/TERMINOLOGY.md`
> (vocabulary — read first), `docs/ACQUISITION_PIPELINE.md` (the 9-stage pipeline map).
> **Update this when:** setup steps, repo layout, or conventions change — NOT for build progress, which
> lives in `CLAUDE.md` and GitHub Issues/Projects.

## What This Project Does

Learning Connection Time (LCT) transforms abstract student-to-teacher ratios into tangible equity metrics:

```
LCT = (Daily Instructional Minutes × Instructional Staff) / Student Enrollment
```

**Example:** 5,000 students, 250 teachers, 360 min/day → **18 minutes per student per day**

This reframes "20:1 ratio" into a metric that makes resource disparities visceral and understandable.

---

## Quick Setup (5 minutes)

### 1. Clone and Install

```bash
git clone <repository-url>
cd learning-connection-time

# Python environment — a PROJECT venv at .venv (gitignored). Any Python 3.11+ works
# (`requires-python` in pyproject.toml); 3.13 is what CI runs and is the recommended choice. Never the
# global interpreter: it drifted from CI's fresh install (#929: SQLAlchemy 2.0 vs 2.1; #933: openai 2 vs 3).
python3.13 -m venv .venv         # or python3.11 / python3.12 — 3.13 matches CI
source .venv/bin/activate        # every session — console, CLIs, pytest (or let direnv do it)
pip install -r requirements.txt  # re-run after any requirements*.txt change

# Install the repo as an editable package so `infrastructure.acquisition.*` (the
# acquisition pipeline) imports work from anywhere — required since REQ-098 removed
# the sys.path shims. One-time; re-run only if packages are added/moved.
pip install -e .
```

> **Architecture checks (optional, recommended in CI):** `lint-imports` enforces the
> acquisition layering contracts (pyproject.toml), `vulture infrastructure/acquisition .vulture_whitelist.py`
> finds dead code, and `cd infrastructure/scraper && npm run lint:deps` checks the Node
> capture layer. See `docs/technical-notes/PIPELINE_GOVERNANCE_AND_STATE.md` §10.

### 1a. System dependencies (NOT pip-installable)

Stage 4 (Process) shells out to several **system binaries** that `requirements.txt` cannot
install — pip only covers the Python wrappers (`pdfplumber`, `camelot-py`). Without these, Stage 4
fails per-district with `FileNotFoundError` (the run isolates the district as `failed`, retriable,
rather than crashing — but no text is harvested). Stage 3 (Capture) additionally needs Node.

| Binary | Stage 4 use | macOS (brew) | Debian/Ubuntu (apt) |
|--------|-------------|--------------|---------------------|
| `pdftotext`, `pdftoppm` | Tier-1 text extract + rasterize-for-OCR | `poppler` | `poppler-utils` |
| `tesseract` | OCR (invoked directly, no `pytesseract`) | `tesseract` | `tesseract-ocr` |
| `gs` (ghostscript) | camelot's PDF backend | `ghostscript` | `ghostscript` |
| `node` | Stage 3 Playwright capture (`.mjs`) — **Node >=22** (`package.json` `engines`) | `node` | nvm or NodeSource (NOT apt's `nodejs`, see below) |

```bash
# macOS
brew install poppler tesseract ghostscript node

# Debian / Ubuntu — do NOT take `nodejs` from apt: Debian 12 and Ubuntu 24.04 ship Node 18, below the
# capture layer's `engines: node >=22` (and below Playwright 1.64's Node 20 floor). Install Node 22+ via
# nvm (per-user) or NodeSource (system-wide):
sudo apt-get install -y poppler-utils tesseract-ocr ghostscript
nvm install 22 && nvm use 22                                   # nvm: https://github.com/nvm-sh/nvm
# — or —
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt-get install -y nodejs

# Verify all are on PATH (node must report v22 or newer)
for b in pdftotext pdftoppm tesseract gs node; do command -v "$b" || echo "MISSING: $b"; done
node --version
```

The Playwright **browser binary** is a separate, one-time install after `npm install` — see
"The Node capture layer" below (`npx playwright install chromium`).

### 1b. Git hooks (one-time)

The repo ships a **tracked** pre-commit hook in `.githooks/`. Git can't auto-enable a hook on clone
(by design — security), so point git at it once:

```bash
git config core.hooksPath .githooks
```

What **pre-commit** does: (1) sweeps the **precious-state JSON backups** into every commit so they never
drift behind the governance DB — currently **twelve** twins: `labels.json` (the `label` table),
`district_status.json` (the `state_event` log), `cluster_splits.json`, `followup_flags.json`, the gate@8
human-judgment set (`gate_modes.json`, `stage8_approvals.json`, `band_exclusions.json`,
`human_added_facts.json`, `slot_assignments.json`), and the discovered-domain set
(`discovered_domains.json`, `discovered_domain_decisions.json`, `discovery_policy.json`). All are written
automatically on save/ingest; the hook guarantees they reach version control, managed **symmetrically**.
(`.githooks/pre-commit` is the source of truth for the live list — it grows as precious tables are added.)
(2) verifies any enrichment counts in staged docs against the DB (Rule #6 — no hallucinated counts).
Editing `.githooks/pre-commit` is the single source of truth; a stale local `.git/hooks/pre-commit` is
ignored once `core.hooksPath` is set.

The same `core.hooksPath` also activates a tracked **pre-push** hook (#202): before every push it runs the
CI-equivalent DB-free gates locally — `lint-imports` (the CI `lint` job) + `pytest -m "not integration"`
(the CI `test` job, ~5s, which already includes the #124 arch-manifest fitness tests) — so a preventable
red CI is caught at the desk instead of a round-trip. It does **not** run the govdb suite (that needs
Postgres; CI's `governance-db` job covers it). Bypass for a WIP/docs-only push with `SKIP_PREPUSH=1 git push`. **Both hooks prepend `.venv/bin` to PATH
when `.venv` exists**, so a push or commit from an IDE or an unactivated terminal still tests against the
project's pinned dependencies rather than the global interpreter.

**Stacked PRs (#251):** a PR based on another PR's branch is fine *while the parent is open*, but its base
MUST be retargeted to `main` before merge — merging into the stale parent branch shows "merged" in every UI
while `main` receives nothing (the #250 incident). Two guardrails enforce this: the `pr-base-guard` CI check
stays red on any PR whose base isn't `main`, and the repo's *auto-delete head branches* setting makes GitHub
retarget child PRs to `main` automatically when the parent's branch is deleted at merge.

### 2. Database Connection

The project uses PostgreSQL running in Docker. Start the database container **before any database operation**:

```bash
# Start the PostgreSQL container (required first)
docker-compose up -d

# Test connection
python3 -c "
from infrastructure.database.connection import session_scope
with session_scope() as session:
    print('Database connected successfully')
"
```

> **Critical:** Never use `brew services start postgresql` — the `.env` is configured for Docker's PostgreSQL container.

The same container also hosts a **separate, isolated `governance` database** for the acquisition
pipeline's Stage-5 review/console state (REQ-103). It's distinct from the production LCT tables
(own DB + user) so the pipeline's drop+rebuild ingest can never touch them. One-time setup +
details: [DATABASE_SETUP.md → "Two databases"](DATABASE_SETUP.md#two-databases-production-lct-vs-governance-req-103).

### 3. Run Tests

**First, the environment:** `python3 infrastructure/scripts/dev/doctor.py`. It runs in about 5 s and
uses only the standard library, so the system `python3` can run it even when the venv is broken. It
checks what the suites cannot see: the venv and editable install, the hooks path, the container's health,
mounts and volume, migrations, that both DBs are non-empty, the required untracked files, snapshot age,
the Stage-4 tools, the Playwright browser, and the Claude memory key. It exits 1 on any FAIL; `--quiet`
prints only WARN/FAIL lines (#1117).

**This section is the baseline authority** — the counts below are the ones to check a working tree
against. They grow with every merged PR, so treat them as "expect at least"; a DROP is the signal.
Last verified 2026-10-29 (post-merge of the #931→#942 stack): CI run `40931091521` (Tests workflow,
`main` @ `9cfa49f`) and a local `.venv` run of the same tree (pandas 3.1.0 / SQLAlchemy 2.1.4 / openai 3.27).
**CI and local counts are listed SEPARATELY** — their SKIPS
differ for environmental reasons, so the figure that must agree is the TOTAL (passed + skipped).

```bash
pytest -q -m "not integration"    # local 2026-12-29 (#1264 branch): 3431 passed, 1 skipped (total 3432). CI last verified at 9cfa49f: 2555 + 6 skipped (total 2561) — re-verify CI
pytest -q -m govdb                # CI job `governance-db`: 381 passed, 29 skipped · local 2026-12-29 (#677 branch; Docker, both DBs): 438 passed, 0 skipped (total 438)
pytest tests/test_*_integration.py  # expect 256 pass, 149 skipped, 1 FAIL until #938 refreshes MODEL_WINDOWS (network test, catalog drift)
cd infrastructure/scraper && npm test   # Node capture layer — expect 131 (local 2026-12-28, main b12957a)
lint-imports                      # layering contracts — expect "5 kept, 0 broken" (5th: Stage 4 holds no path to the network, #950)
flake8 . --count --select=E9,F63,F7,F82  # CI's BLOCKING lint — expect 0
```

The govdb suite uses `lct_governance_test` (override with `GOVERNANCE_TEST_DB_NAME`) on the configured
governance server, even with `GOVERNANCE_DATABASE_URL`. It creates the database if missing. If the
local role lacks `CREATEDB`, run `docker exec lct_postgres createdb -U lct_user -O governance_user lct_governance_test`
once. Setup fails rather than falling back to the live database.

Why the skips differ (add `-rs` to see the reasons yourself):
- **DB-free job** — 1 skip is common to both: the legacy-psycopg2 guard (psycopg2 absent everywhere now).
  CI skips **5 more**: the NCES CCD files not on disk (`test_school_sampling_253.py` golden count), the
  gitignored acquired files (`data/raw/`), and `test_stage4_tools.py::TestPdftotextPageSeparators` plus
  two real-PDF tests in `test_stage5_scoring.py` (the hosted runner has no ghostscript/poppler, §1a); a
  dev machine with the tooling and data runs those 5 (hence local passed = CI passed + 5).
- **govdb job** — CI's service container is the *governance* DB only, so the 28
  `test_stage9_incorporate_integration.py` tests skip (`LCT production Postgres unavailable`) along with
  `test_stage8_rereview.py` (no `school_fact` rows); locally both DBs live in Docker and nothing skips.
  When local and CI disagree, CI is the authority.
- **CI runner is pinned `ubuntu-24.04`** (both workflows): `ubuntu-latest` rolled to 26.04 on 2026-10-29
  and Playwright 1.57 has no browser build for it (`node-tests` went red on an unchanged tree).

Notes:
- **`pytest -m integration` carries a NETWORK test** (`test_model_windows_integration.py`, #809) that
  re-fetches OpenRouter; it skips cleanly offline and is excluded from the default suite.
- **Postgres driver is psycopg 3** (`psycopg[binary]`, SQLAlchemy 2.1 — #930). Every engine pins it via
  `infrastructure/utilities/db_url.py::sqlalchemy_url`, so a bare `postgresql://` override can't float. An env
  upgraded in place keeps psycopg2 harmlessly (the DB-free guard blocks both); `pip uninstall psycopg2-binary`
  to match CI exactly.
- **pytest is 9.1.1.** `pytest.ini` declares `pythonpath = .` — without it, pytest 9's bare `pytest`
  script fails COLLECTION on `tests/test_benchmark_*`. `requirements.txt` floor is `pytest>=9.0`.
- The vulture whitelist is `per-file-ignores`'d for F821 (why the flake8 select-list is narrow).
- Scheduled CI runs nightly (#722).

### 3a. Stage-5 signal re-ingest (only when you changed scoring, or captured new pages)

**Step 1 — back up the precious tables first.** This is not optional: the re-ingest drops and
rebuilds every derived signal table corpus-wide.

```bash
docker exec lct_postgres pg_dump -U lct_user -d governance \
  -t label -t cluster_split -t followup_flag -t handoff \
  -t stage8_approval -t band_exclusion -t human_added_fact \
  -t slot_assignment -t gate_mode -t saved_view -t screen_verdict \
  > data/backups/precious-$(date -u +%Y%m%dT%H%M%SZ).sql
```

> **Two traps, both hit in practice (2026-08-25).** `pg_dump` is **not installed on the host** —
> it lives in the Docker container, so the command *must* start with `docker exec lct_postgres`
> (Critical Rule #1: the DB is Docker's, never brew's). And you must redirect with `> file`, **not**
> `-f file`: with `-f` the dump is written *inside* the container, where the command still exits
> **0** and prints nothing, leaving you believing you have a backup that isn't on your disk. Only
> stdout crosses the container boundary. Note also that this is the **`governance`** DB as
> **`lct_user`** — `DATABASE_SETUP.md`'s `pg_dump` example targets the *LCT* DB
> (`learning_connection_time`) with a different table set, and is not a substitute here.
>
> Verify before proceeding — the dump's row counts must match live:
> `python3 -c "from infrastructure.acquisition.common import db as gdb; from sqlalchemy import text;
> s=gdb.session_scope().__enter__(); print({t: s.execute(text(f'SELECT COUNT(*) FROM {t}')).scalar()
> for t in ['label','handoff','stage8_approval','band_exclusion','human_added_fact']})"`

> **Restore trap for the LCT DB (#1093).** An LCT backup taken before 2026-11-01 carries MA staff
> rows stamped `2025-26` that are the 2024-25 DESE export (the #23 mislabel; relabelled 2026-11-01,
> then the real 2025-26 file imported). `SEA_STATES['MA']` now says `2025-26`, so the #984
> label-mismatch guard CANNOT fire on such a restore — the labels agree while the data is a year off.
> After restoring one, re-run `import_massachusetts_data.py --relabel-staff 2025-26 2024-25
> --skip-enrollment` and then the 2025-26 import before any SEA merge.

**Step 2 — the re-ingest.**

```bash
python3 -m infrastructure.acquisition.stage5_filter.build_signals --assert-floor
```

**~8.5 min** (whole documents are scanned; the 60-page cap is gone). Idempotent — preserves
labels/facets (`rec_key` is stable, and `import_labels` restores from the JSON backup).
**Always pass `--assert-floor`** so a recall regression rolls back inside the transaction — a
non-zero exit therefore means *nothing changed*, not *partially applied*. Not needed merely to
reboot the app.

**What it does NOT do:** it bypasses `_ingest_stage5_if_complete`'s bookkeeping, so no `stage=5`
progression event is written for the affected batches. Verify by record coverage, never by looking
for that event (#921).

**Scope note (#921):** this is the corpus-wide hammer. Stage-5 state is **district**-scoped — the
`record` table has no batch column, and `ingest_batch(district_ids)` already loops per district —
so there is no such thing as re-ingesting "a batch" except as shorthand for its districts, 42% of
which sit in more than one batch anyway.

---

## Key Documentation

| Document | Purpose |
|----------|---------|
| [CLAUDE.md](../CLAUDE.md) | Project briefing + current build status for Claude Code sessions |
| [README.md](../README.md) | Project overview and commands |
| [PROJECT_CONTEXT.md](PROJECT_CONTEXT.md) | The mission, the reframe, the 6-phase evolution roadmap — the *story* |
| [METHODOLOGY.md](METHODOLOGY.md) | LCT calculation formulas, SPED segmentation, QA dashboard, data safeguards |
| [TERMINOLOGY.md](TERMINOLOGY.md) | Standardized vocabulary (read first!) |
| [DATABASE_SETUP.md](DATABASE_SETUP.md) | PostgreSQL schema and setup |
| [ACQUISITION_PIPELINE.md](ACQUISITION_PIPELINE.md) | The 9-stage bell-schedule acquisition pipeline map |
| [SEA_INTEGRATION_GUIDE.md](state-integrations/SEA_INTEGRATION_GUIDE.md) | State education agency data integration |
| [PROJECT_HISTORY.md](PROJECT_HISTORY.md) | Decision log — how the project got to where it is |

---

## Project Architecture

```
learning-connection-time/
├── CLAUDE.md                    # Claude Code project briefing
├── requirements.txt              # Python dependencies (pip install -r)
├── data/
│   ├── raw/                     # Source data (never modify)
│   ├── processed/               # Cleaned and normalized
│   └── enriched/                # With calculated metrics
├── docs/
│   ├── REQUIREMENTS.yaml        # Tracked project requirements with tests
│   ├── technical-notes/         # Per-stage design notes, governance/state model, research
│   └── archive/                 # Superseded documentation
├── infrastructure/
│   ├── acquisition/             # The bell-schedule acquisition pipeline (Stages 1-9; installable package)
│   ├── database/                # SQLAlchemy models, queries, migrations
│   ├── scripts/                 # LCT-core: analyze (LCT calc) / enrich / transform / download
│   └── scraper/                 # Stage-3 Playwright capture (Node .mjs)
└── tests/                       # pytest test suite
```

---

## Common Tasks

### Calculate LCT Metrics

```bash
python3 infrastructure/scripts/analyze/calculate_lct_variants.py                       # FULL recompute
python3 infrastructure/scripts/analyze/calculate_lct_variants.py --districts 0600153 3600049   # scoped
python3 infrastructure/scripts/analyze/calculate_lct_variants.py --dry-run             # report only, no DB writes
```

The full recompute rewrites all ~164k `lct_calculations` rows and takes a few minutes (~2:50 measured) — **run it
backgrounded**: a foreground command window SIGTERMs at 2 minutes (exit 143, no traceback; that is a timeout, not a
hang). After incorporating a handful of districts use `--districts <ids…>` instead (seconds; deletes and reinserts only
those districts' rows, recorded as `run_type='scoped'`, its report covers the scope only). `--dry-run` computes and
writes the report files but nothing to the database; scoped and dry-run output defaults to
`data/enriched/lct-calculations/partial/` so it never sits beside the corpus-wide report (#628).

### Query Database

```python
from infrastructure.database.connection import session_scope
from infrastructure.database.queries import get_districts_by_state

with session_scope() as session:
    districts = get_districts_by_state(session, 'CA')
    print(f"Found {len(districts)} California districts")
```

### The Node capture layer (`infrastructure/scraper`)

**Not a service** — there is no build step, no `npm start`, and nothing listening on a port. The retired
Crawlee+Ollama scraper *service* was archived 2026-06-25 (`data/archive/crawlee-ollama-era-superseded-20260625/`).
What lives here now is a flat set of Playwright `.mjs` modules (`capture_discovery.mjs` et al.) that the
**Python Stage-3 capture code invokes directly** — see `STAGE3_CAPTURE_DESIGN.md`.

```bash
cd infrastructure/scraper
npm install                       # playwright (runtime dep) + dependency-cruiser (dev dep, for lint:deps); Node >=22 (`engines`)
npx playwright install chromium   # the browser binary — one-time per machine (CI: `--with-deps chromium`)
npm test                          # node --test *.test.mjs (see §3 for the live count)
npm run lint:deps                 # depcruise over the flat *.mjs (the Node side of the layering check)
```

These are the only two scripts `package.json` defines.

### Running the governance console, and verifying UI work

```bash
python3 -m infrastructure.acquisition.process_governance.server     # → :8005, Stage 5 by default
```

- **Reload the browser for `static/*.js` changes; restart the server for Python changes.**
- **Scratch/experimental servers run on `:8015` — never on `:8005`, which is Ian's working console.**
- **Playwright-verify UI changes before shipping visuals.** The Python playwright isn't installed —
  drive the Node one from `infrastructure/scraper`. The house pattern is a committed, rerunnable
  `verify_<issue>_console.mjs` (five exist: 673, 682, 684, 717, 822); extend it rather than doing a
  one-off manual check, and verify against REAL records, not fixtures — a synthetic page won't
  reproduce the conditions these surfaces exist for. Useful specimens: Huntington
  `4824000:af06722adb` (333k-char handbook) · `0602095:6e8db3e114` (258 rasters, floor-slice PDF at
  311 pages) · Bentonville `0503060:a5f32ff869` (staff-day tier B; also gate@8's write badge) ·
  Broward `1200180` (gate@8 send-back routing) · `0904830:71acfa3404` (1,017-page handbook, the
  dead-slice case).
- **Cloning the governance DB does NOT isolate the git-tracked JSON twins (REQ-176)** — they are files
  on disk and every exporter rebuilds them WHOLESALE from the connected DB, so a scratch console on a
  clone writes its throwaway drafts into `district_status.json`, and a scratch server on an EMPTY
  governance DB would blank all twelve (measured: 175 districts → 0). `guard_tracked_backup`
  quarantines under either cause; **seeing that quarantine line while running against a clone is the
  guard working**, not a failure.

### Check Enrichment Status

```python
from infrastructure.database.connection import session_scope
from infrastructure.database.queries import print_enrichment_report

with session_scope() as session:
    print_enrichment_report(session)
```

### Rebuild the LCT-core database from raw NCES sources

```bash
# Full-rebuild orchestrator (NCES import -> staff/enrollment -> SPED baseline -> LCT calc).
python3 infrastructure/scripts/rebuild_database.py --dry-run   # preview; drop --dry-run to run
python3 infrastructure/scripts/reset_database.py --force       # reset (preserves schema)
# Targeted imports live in infrastructure/database/migrations/ — see DATABASE_SETUP.md.
```

### Moving the project to another drive or machine

The repo folder, `data/` (or wherever `LCT_DATA_ROOT` points) and the code are all relocatable. **The
Postgres data is not.** It lives in the Docker named volume `learning-connection-time_postgres_data`
inside Docker Desktop's VM on the machine's internal disk. Docker will not carry it: `docker compose up`
on a new machine creates an empty volume and initialises an empty schema from `schema.sql`. The compose
project name is pinned (#1114), so moving or renaming the folder on the SAME machine keeps the volume.

```bash
# old machine: dump both DBs + manifest (per-table row counts, sha256), then restore-verify it
python3 -m infrastructure.database.snapshot export --verify   # -> data/backups/snapshot-<ts>/
# carry the folder, plus the gitignored machine-local files (.env, config/secrets.local.json, data/)
# new machine: venv + `pip install -r requirements.txt && pip install -e .`, `docker compose up -d`, then
python3 -m infrastructure.database.snapshot import data/backups/snapshot-<ts>   # MATCH per DB, or it fails
```

`import` refuses a database that already holds rows unless you pass `--replace`, which exports a safety
snapshot first. Measured 2026-11-30: both DBs (90 tables, ~773k rows) export and restore-verify in about
18 s, and a fresh `schema.sql`-initialised container imports to a MATCH (#1115).

---

## Development Workflow

### Test-Driven Development

1. Check [REQUIREMENTS.yaml](REQUIREMENTS.yaml) for existing requirements
2. Write tests first in `tests/`
3. Implement the feature
4. Verify tests pass: `pytest tests/ -v`

### Before Committing

```bash
# Run tests
pytest tests/ -v

# Commit with conventional format
git commit -m "feat: Add new bell schedule parser"
```

### Conventions

- **Python:** 3.11+ (3.13 locally and in CI), PEP 8, type hints where they help, `logging` over `print` in library code.
- **File naming:** Python modules/scripts `snake_case.py` (0 of the 28 files under `infrastructure/scripts/`
  are hyphenated — this line said `kebab-case.py` until 2026-07-16, contradicting the whole codebase);
  Node capture modules `snake_case.mjs`; data `name_YYYY_YY.csv`; generated artifacts
  `name_YYYY_YY_<UTC-timestamp>.csv`; docs `CAPS_WITH_UNDERSCORES.md`.
- **Git:** conventional-commit messages, one logical change per commit.

---

## Current Build Status

Not tracked here — it changes too fast for a static doc to keep up. Root `CLAUDE.md` is the live-status
authority (what's built, what's running, what's next); day-to-day task tracking is in GitHub Issues/Projects.
For the pipeline architecture itself (stable, not status): `docs/ACQUISITION_PIPELINE.md` (the map),
`docs/technical-notes/PIPELINE_GOVERNANCE_AND_STATE.md` (governance/DB/gate model), and each
`docs/technical-notes/acquisition-pipeline-stage-design-notes/STAGE*_DESIGN.md` (per-stage present state).

---

## Getting Help

1. **Read TERMINOLOGY.md first** - Establishes shared vocabulary
2. **Check existing tests** - Examples of how modules work
3. **Review CLAUDE.md** - Current project context
4. **Look at docs/PROJECT_HISTORY.md** - Key decisions and rationale

---

## Critical Rules

1. **Never modify `data/raw/`** - Source data is immutable
2. **COVID data exclusion** - Never use 2019-20 through 2022-23 data
3. **Security blocks** - ONE-attempt rule for Cloudflare/WAF-protected sites
4. **Temporal validation** - Data from multiple sources must span ≤3 years
