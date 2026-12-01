# PostgreSQL Database Setup Guide

**Last Updated**: August 23, 2026

This guide covers the complete setup and usage of the PostgreSQL database for the Learning Connection Time project.

---

## Table of Contents

- [Overview](#overview)
- [Quick Start](#quick-start)
- [Database Schema](#database-schema)
- [Materialized Views](#materialized-views)
- [Query Utilities](#query-utilities)
- [Data Management](#data-management)
- [Performance Optimization](#performance-optimization)
- [Troubleshooting](#troubleshooting)

---

## Overview

### Why PostgreSQL?

The project migrated from JSON files to PostgreSQL (December 2025) for:

1. **Token Efficiency**: Query specific data instead of loading entire files
2. **Data Integrity**: Foreign keys, check constraints, JSONB validation
3. **Performance**: Indexed lookups, materialized views, query optimization
4. **Scalability**: Handles 17K+ districts with ease
5. **Production-Ready**: Same engine locally (Docker) and in production (Supabase)

### Technology Stack

- **Database**: PostgreSQL 16
- **Containerization**: Docker Compose
- **ORM**: SQLAlchemy 2.1 with declarative models
- **Python Driver**: psycopg 3 (`psycopg[binary]`), pinned explicitly by `infrastructure/utilities/db_url.py` (#930)
- **Schema Management**: DDL scripts in `infrastructure/database/migrations/`

---

## Two databases: production LCT vs. governance (REQ-103)

There are **two separate Postgres databases inside the same `lct_postgres` container**:

| | database | user | owned by | holds |
|---|---|---|---|---|
| **Production LCT** | `learning_connection_time` | `lct_user` | `infrastructure.database` (`connection.py`) | `districts`, `bell_schedules`, `lct_calculations`, … (the analysis tables) |
| **Governance** | `governance` | `governance_user` | `infrastructure.acquisition.common.db` | the acquisition pipeline's Stage-5 review/console state |

**Why isolated:** the Stage-5 ingest does `DROP TABLE … CREATE TABLE` on its regenerable cache **every run**. In a dedicated database with its own user, that drop **cannot reach** the production tables. The two connection modules never import each other — the import-linter contract enforces it.

### One-time setup of the `governance` database

`lct_user` is a superuser, so create the DB + role idempotently:

```bash
docker exec lct_postgres psql -U lct_user -d learning_connection_time -c \
  "CREATE ROLE governance_user LOGIN PASSWORD 'governance_pw'"     # skip if role exists
docker exec lct_postgres psql -U lct_user -d learning_connection_time -c \
  "CREATE DATABASE governance OWNER governance_user"               # skip if db exists
docker exec lct_postgres psql -U lct_user -d learning_connection_time -c \
  "GRANT ALL PRIVILEGES ON DATABASE governance TO governance_user"
```

Connection config (in `infrastructure/acquisition/common/db.py`), priority order:
1. `GOVERNANCE_DATABASE_URL` — a full URL (cloud / Supabase), **or**
2. `GOVERNANCE_DB_{HOST,PORT,NAME,USER,PASSWORD}` — defaults target the local container
   (`localhost:5432`, db `governance`, user `governance_user`, pw `governance_pw`).

### Schema: precious vs. regenerable

The ingest (`infrastructure/acquisition/stage5_filter/build_signals.py`) rebuilds the whole governance schema in one transaction:

- **PRECIOUS** (human decisions; **never dropped**): `label`, `cluster_split` — SQLAlchemy models in `stage5_filter/models.py`, created via `gdb.init_precious_schema()`. Also backed to version-controlled `labels.json` / `cluster_splits.json` (the engine-independent source of truth, re-imported on ingest).
- **REGENERABLE** (drop + rebuild each run): the Stage-5 signal view (`district`, `record`, `representation`, `district_target`) **and** the cross-stage cache (`discovery_school`, `candidate`, `capture`, `processed_doc` — the queryable mirror of each stage's `*.json` artifact, REQ-103c).

### Build / inspect

```bash
# (Re)build the governance DB from the on-disk capture artifacts (idempotent; ~150 records on batch_00001)
python3 -m infrastructure.acquisition.stage5_filter.build_signals

# Score the current config + signals vs the human labels (read-only)
python3 -m infrastructure.acquisition.stage5_filter.harness --no-write

# Connect
psql -h localhost -p 5432 -U governance_user -d governance
```

> Tests that touch the governance DB use connection-scoped **TEMP tables** (the `gov_session`
> fixture in `tests/conftest.py`) and **skip** cleanly if the container is down.

---

## Quick Start

### 1. Start the Database

```bash
# Start PostgreSQL in Docker
docker-compose up -d

# Verify it's running
docker ps | grep postgres
```

### 2. Connect to Database

```bash
# Using psql
psql -h localhost -p 5432 -U lct_user -d learning_connection_time

# Using Python
python -c "
from infrastructure.database.connection import session_scope
with session_scope() as session:
    from infrastructure.database.models import District
    count = session.query(District).count()
    print(f'Districts: {count}')
"
```

### 3. Import Data (First Time)

```bash
# Import all data from JSON files
python infrastructure/database/migrations/import_all_data.py

# Verify import
psql -d learning_connection_time -c "
SELECT
  (SELECT COUNT(*) FROM districts) as districts,
  (SELECT COUNT(*) FROM bell_schedules) as bell_schedules,
  (SELECT COUNT(DISTINCT district_id) FROM bell_schedules) as enriched_districts;
"
```

---

## Database Schema

### Core Tables

#### **districts**
Primary table containing all U.S. school districts.

| Column | Type | Description |
|--------|------|-------------|
| nces_id | VARCHAR(10) | Primary key, NCES district ID (7-digit canonical, migration 015) |
| name | VARCHAR(255) | District name |
| state | CHAR(2) | Two-letter state code |
| enrollment | INTEGER | Total enrollment |
| instructional_staff | NUMERIC(10,2) | District-level instructional staff FTE |
| total_staff | NUMERIC(10,2) | Total staff FTE |
| schools_count | INTEGER | **UNPOPULATED — never written, never read. Do not use.** See the note below. |
| year | VARCHAR(10) | Data year |
| data_source | VARCHAR(50) | Source (default `nces_ccd`) |
| st_leaid | VARCHAR(20) | State-assigned LEA ID (e.g., "CA-6275796") |
| website_url | VARCHAR(500) | District website |
| is_career_technical_center | BOOLEAN | CTC classification flag |
| is_shared_service_entity | BOOLEAN | Shared-service classification flag |
| created_at | TIMESTAMP | Record creation time |
| updated_at | TIMESTAMP | Last update time |

> **`schools_count` is a vestigial pre-pipeline column — never trust a read of it** (verified
> 2026-08-25). It is **NULL for all 17,842 rows** and has never been written: the CCD ingest's
> `District(...)` constructor (`migrations/import_all_data.py:195`) simply does not include it. A
> grimp sweep of all 18 modules that import `database.models` finds exactly two references, both
> inside `models.py` — the column declaration and its own `to_dict()`. Nothing else reads it.
> `District.to_dict()` therefore emits a real-looking `"schools_count": None` key; ignore it.
>
> **The school count you actually want is `nces_school_counts`**, computed per district at Stage-1
> queue time and stored in the batch receipt (`data/acquisition/queue/batch_*.json`), from
> `common/school_sampling.py::school_index()`. That one IS the adjusted in-scope figure — its
> `_eligible()` predicate is *open, regular, non-virtual, not standalone-preschool* (PK–KG-only
> excluded; a K-5 with `GSLO=PK` still counts), grouped by the raw `ccd_sch` LEVEL field. As each
> batch receipt states: "the topology denominator — NOT ccd_lea's reported figure."
>
> Kept rather than dropped: removing it means a migration against the production LCT DB for no
> functional gain. It is harmless once it stops claiming to hold a value.

**Indexes**:
- Primary key on `nces_id`
- Index on `state`
- Index on `enrollment` (for ranking queries)

#### **state_requirements**
State-specific instructional time requirements.

| Column | Type | Description |
|--------|------|-------------|
| state_code | VARCHAR(2) | Primary key, state code |
| state_name | VARCHAR(100) | Full state name |
| elementary_minutes | INTEGER | Elementary instructional minutes/day |
| middle_minutes | INTEGER | Middle school minutes/day |
| high_minutes | INTEGER | High school minutes/day |
| notes | TEXT | Source citations, special rules |
| updated_at | TIMESTAMP | Last update time |

#### **bell_schedules**
Bell schedule / instructional-minute data. This is the **acquisition pipeline's Stage-9 landing zone**
(migration 019) — `stage9_incorporate` writes the approved per-band minutes here (BUILT 2026-07-21,
`STAGE9_INCORPORATE_DESIGN.md`), and legacy hand-enrichment writes here too.

| Column | Type | Description |
|--------|------|-------------|
| id | SERIAL | Primary key |
| district_id | VARCHAR(20) | Foreign key to districts |
| year | VARCHAR(10) | School year (e.g., "2025-26") |
| grade_level | VARCHAR(20) | elementary, middle, or high |
| instructional_minutes | INTEGER | Daily instructional minutes (gross bell-to-bell, or statutory for a fallback) |
| start_time | VARCHAR(20) | School start time |
| end_time | VARCHAR(20) | School end time |
| lunch_duration | INTEGER | Lunch period in minutes |
| passing_periods | INTEGER | Passing period time |
| recess_duration | INTEGER | Recess period in minutes |
| method | VARCHAR(30) | Collection method (Stage 9: `council_extraction` or `statutory_fallback`) |
| minutes_basis | VARCHAR(30) | What the minutes measure: `gross_bell_to_bell` \| `statutory` \| NULL (migration 019) |
| confidence | VARCHAR(10) | Data confidence level (high / medium / low) |
| human_vouched | BOOLEAN | TRUE when a human vouched for this band at gate@8 (#626/#636, migration 028) — exempts the band's vintage from the REQ-026 blend window; source of truth for `district_grade_minutes.human_vouched` |
| schools_sampled | JSONB | Array of sampled schools (Stage 9: per-school evidence) |
| source_urls | JSONB | Array of source URLs |
| raw_import | JSONB | Stage 9: the `#95` re-verify bundle (facts_fingerprint, approval_id, receipt_band, band_grade_span) |
| notes | TEXT | Additional context |
| created_at | TIMESTAMP | Record creation time |

**Constraints**:
- Foreign key to `districts(nces_id)`
- Check constraint: `instructional_minutes BETWEEN 100 AND 600` (the DB's outer sanity bound;
  the REQ-055 plausibility gate 240–510 lives in `infrastructure/utilities/school_year.py`,
  re-exported through `infrastructure/database/school_year.py` for the LCT layer)
- Check constraints: `grade_level IN ('elementary','middle','high')`, `method IN (BELL_SCHEDULE_METHODS)`,
  `minutes_basis IN ('gross_bell_to_bell','statutory') OR NULL`
- Unique constraint: `(district_id, year, grade_level)` — the Stage-9 UPSERT / idempotency key

#### **district_grade_minutes**
The Stage-9 **per-grade projection** (migration 025, #605/#606): each band's modal minutes projected DOWN
to the individual grade (`grade → owning band → minutes`, via the band's live `GSLO`/`GSHI` span), so the
LCT calc can weight per-grade minutes × per-grade enrollment to any staffing scope. One current row per
(district_id, grade); `grade ∈ 'KG','01'..'12'`. Columns: `instructional_minutes`, `source_band`
(elementary/middle/high), `method` (`council_extraction`/`statutory_fallback`), `minutes_basis`, `year`,
`human_vouched` (BOOLEAN, migration 027 — a projection of `bell_schedules.human_vouched`, the source of
truth since migration 028/#636), `overlap_flag` (NULL, or the tie-rule note when ≥2 bands serve a grade),
`provenance` (JSONB). Derived + regenerable from `bell_schedules` + the live roster — not a source of
truth. FK `districts(nces_id)` ON DELETE CASCADE.

#### **enrollment_by_grade**
Per-grade enrollment (wide format — one column per grade). One row per (district, source_year).

| Column | Type | Description |
|--------|------|-------------|
| id | SERIAL | Primary key |
| district_id | VARCHAR(10) | Foreign key to `districts(nces_id)` ON DELETE CASCADE |
| source_year | VARCHAR(10) | School year of the data |
| data_source | VARCHAR(50) | Source (default `nces_ccd`) |
| enrollment_prek … enrollment_grade_13 | INTEGER | One column per grade (PreK, KG, G1–G13, ungraded, adult_ed) |
| enrollment_total / enrollment_k12 / enrollment_elementary / enrollment_secondary | INTEGER | Pre-computed aggregates (elementary = K–5, secondary = 6–12) |

#### **staff_counts**
Raw per-source staff FTE counts (wide format), tiered classroom → support → admin. One row per
(district, source_year, data_source); unique constraint `uq_staff_counts`.

| Column | Type | Description |
|--------|------|-------------|
| id | SERIAL | Primary key |
| district_id | VARCHAR(10) | Foreign key to `districts(nces_id)` ON DELETE CASCADE |
| source_year | VARCHAR(10) | School year |
| data_source | VARCHAR(50) | Source (e.g., `nces_ccd`, `crdc`, a state SEA) |
| teachers_total / teachers_elementary / teachers_secondary / … | NUMERIC(10,2) | Classroom teacher FTE by level. The elementary/secondary split follows STATE practice (any span up to grade 8 can be "elementary"), not fixed grades — #1017 |
| instructional_coordinators / librarians / paraprofessionals / counselors_* / psychologists / … | NUMERIC(10,2) | Support & administrative staff FTE (~40 columns; see `models.py`) |

#### **staff_counts_effective**
Resolved current staff counts after precedence rules (migration 017) — the multi-year table LCT actually
reads for staff scope. One row per (district, effective_year) composite PK. Holds the raw staff FTE columns
(mirroring `staff_counts`) plus **pre-computed scope aggregates for the LCT variants**
(`teachers_k12`, `teachers_elementary_k5`, `all_other_support_staff` [migration 023], …). `primary_source`
+ `sources_used` (JSONB) record which source won per field. Callers select the effective_year explicitly
(`calculate_lct_variants.py`'s "most recent year with real data" rule). FK `districts(nces_id)` ON DELETE
CASCADE.

#### **lct_calculations**
Calculated LCT metrics for districts.

| Column | Type | Description |
|--------|------|-------------|
| id | SERIAL | Primary key |
| district_id | VARCHAR(10) | Foreign key to districts |
| year | VARCHAR(10) | School year |
| grade_level | VARCHAR | Grade band the row is for |
| staff_scope | VARCHAR | LCT variant (`teachers_only`, `teachers_core`, `instructional`, `all`, …) |
| instructional_minutes | INTEGER | Minutes used in calculation |
| instructional_staff | NUMERIC | Staff FTE used |
| enrollment | INTEGER | Student enrollment used |
| lct_value | NUMERIC | Calculated LCT in minutes |
| data_tier | INTEGER | Data-quality tier |
| bell_schedule_id | INTEGER | Source bell-schedule row, if any |
| instructional_minutes_source | VARCHAR | e.g., `per_grade_bell`, `per_grade_statutory` |
| staff_source / staff_source_year / enrollment_source / … | VARCHAR | Per-input provenance columns |
| component_years / year_span / within_3year_window / temporal_flags | JSONB / INT / BOOL / ARRAY | REQ-026 temporal-validation fields |
| notes | TEXT | Data quality notes (`WARN_*`/`ERR_*` flags, level checks). Level-scope rows lead with `QUARANTINED_1017` — a scope caveat, not a QA note (#1017; `infrastructure/utilities/lct_scopes.py`) |
| run_id | VARCHAR | Foreign key to calculation_runs |
| calculated_at | TIMESTAMP | Calculation timestamp |

#### **calculation_runs**
Tracks LCT calculation runs for incremental processing.

| Column | Type | Description |
|--------|------|-------------|
| run_id | VARCHAR(50) | Primary key, ISO timestamp |
| year | VARCHAR(10) | School year calculated |
| run_type | VARCHAR(30) | full or incremental |
| status | VARCHAR(20) | running, completed, failed |
| districts_processed | INTEGER | Number of districts |
| calculations_created | INTEGER | LCT records created |
| input_hash | VARCHAR(64) | SHA-256 of input data |
| output_files | JSONB | Array of output file paths |
| qa_summary | JSONB | QA validation results |
| started_at | TIMESTAMP | Run start time |
| completed_at | TIMESTAMP | Run completion time |
| duration_seconds | INTEGER | Total runtime |

**Tracks**:
- Which districts need recalculation (via `input_hash`)
- QA validation results (pass rate, outliers, etc.)
- Output file locations
- Runtime performance

#### **data_lineage**
Audit trail for all data operations.

| Column | Type | Description |
|--------|------|-------------|
| id | SERIAL | Primary key |
| table_name | VARCHAR(100) | Affected table |
| operation | VARCHAR(50) | insert, update, delete |
| record_id | VARCHAR(100) | Affected record |
| changes | JSONB | Before/after values |
| source | VARCHAR(100) | Script or user |
| timestamp | TIMESTAMP | Operation time |

---

## Materialized Views

Materialized views pre-compute common queries for fast lookups. **Created**: December 28, 2025

### **mv_districts_with_lct_data**

Pre-joins districts with enrollment and staffing data.

```sql
SELECT nces_id, name, state, enrollment,
       elem_enrollment, sec_enrollment,
       elem_teachers, sec_teachers, ungraded_teachers
FROM mv_districts_with_lct_data
WHERE state = 'WI';
```

**Rows**: ~14,463 districts with complete data
**Refresh**: After importing new enrollment/staffing data

### **mv_state_enrichment_progress**

Campaign progress by state (for Option A workflow).

```sql
SELECT state, total_districts, enriched, unenriched,
       pct_enriched, total_enrollment, complete
FROM mv_state_enrichment_progress
ORDER BY enriched DESC;
```

**Columns**:
- `enriched`: Districts with bell schedules
- `complete`: TRUE if ≥3 districts enriched
- `total_enrollment`: State's total K-12 students

**Rows**: 55 states/territories
**Refresh**: After adding bell schedules

### **mv_unenriched_districts**

Fast lookup of districts needing enrichment.

```sql
SELECT nces_id, name, state, enrollment, rank_in_state
FROM mv_unenriched_districts
WHERE state = 'WI' AND rank_in_state <= 9;
```

**Rows**: ~17,342 districts without bell schedules
**Refresh**: After adding bell schedules

### **mv_lct_summary_stats**

Pre-computed LCT statistics by scope.

```sql
SELECT scope, district_count, mean_lct, median_lct,
       std_lct, min_lct, max_lct
FROM mv_lct_summary_stats
ORDER BY scope;
```

**Rows**: 4 scopes (all, instructional, teachers_core, teachers_only)
**Refresh**: After running LCT calculations

### Refreshing Views

```bash
# Refresh all views (recommended after data changes)
psql -d learning_connection_time -c "SELECT refresh_all_materialized_views();"

# Refresh individual view
psql -d learning_connection_time -c "REFRESH MATERIALIZED VIEW mv_state_enrichment_progress;"

# Check last refresh time (PostgreSQL 16+)
psql -d learning_connection_time -c "
SELECT schemaname, matviewname,
       pg_size_pretty(pg_total_relation_size(schemaname||'.'||matviewname)) as size
FROM pg_matviews
WHERE schemaname = 'public';
"
```

---

## Query Utilities

High-level Python functions in `infrastructure/database/queries.py`.

### Enrichment Queries

```python
from infrastructure.database.connection import session_scope
from infrastructure.database.queries import (
    get_next_enrichment_candidates,
    get_state_campaign_progress,
    add_bell_schedule
)

with session_scope() as session:
    # Get top 9 unenriched districts in Wisconsin
    candidates = get_next_enrichment_candidates(session, "WI", "2025-26", limit=9)
    for district in candidates:
        print(f"{district.name}: {district.enrollment:,} students")

    # Check state campaign progress
    progress = get_state_campaign_progress(session, "2025-26")
    for state in progress:
        if not state["complete"]:
            print(f"{state['state']}: {state['enriched']}/3 enriched")

    # Add bell schedule
    add_bell_schedule(
        session,
        district_id="5560580",
        year="2025-26",
        grade_level="elementary",
        instructional_minutes=420,   # GROSS bell-to-bell (end - start), REQ-055
        start_time="8:00 AM",
        end_time="3:00 PM",
        method="web_scraping",
        minutes_basis="gross_bell_to_bell",  # default; pass "statutory" for fallbacks
        confidence="high",
        source_urls=["https://example.com/schedule"]
    )
```

### LCT Calculation Queries

```python
from infrastructure.database.queries import (
    get_lct_summary_by_scope,
    get_districts_needing_calculation
)

with session_scope() as session:
    # Get LCT summary for teachers_only scope
    summary = get_lct_summary_by_scope(session, "teachers_only", "2023-24")
    print(f"Mean LCT: {summary['mean_lct']:.1f} minutes")
    print(f"Districts: {summary['district_count']}")

    # Get districts needing recalculation
    districts = get_districts_needing_calculation(session, last_run_id="20251228T012555Z")
    print(f"Districts to recalculate: {len(districts)}")
```

### General Queries

```python
from infrastructure.database.queries import (
    get_district_by_id,
    get_enrichment_summary,
    print_enrichment_report
)

with session_scope() as session:
    # Get single district
    district = get_district_by_id(session, "5560580")
    print(f"{district.name} ({district.state}): {district.enrollment:,} students")

    # Get enrichment summary
    summary = get_enrichment_summary(session, "2025-26")
    print(f"Enriched: {summary['enriched_districts']}/{summary['total_districts']}")
    print(f"Enrichment rate: {summary['enrichment_rate']:.2f}%")

    # Print formatted report
    print_enrichment_report(session)
```

---

## Data Management

### Import Data

```bash
# Import all data from JSON files (initial setup). import_all_data.py is the
# only import entry point today — see infrastructure/database/migrations/.
python infrastructure/database/migrations/import_all_data.py
```

### Export Data

```bash
# Export to JSON (backward compatibility)
python infrastructure/database/export_json.py

# Custom export query
psql -d learning_connection_time -c "
COPY (
  SELECT d.nces_id, d.name, d.state, d.enrollment,
         bs.grade_level, bs.instructional_minutes
  FROM districts d
  JOIN bell_schedules bs ON d.nces_id = bs.district_id
  WHERE bs.year = '2025-26'
) TO '/tmp/enriched_districts.csv' CSV HEADER;
"
```

### Backup and Restore

```bash
# Backup entire database
docker exec lct_postgres pg_dump -U lct_user learning_connection_time > backup_$(date +%Y%m%d).sql

# Backup specific table
docker exec lct_postgres pg_dump -U lct_user -t bell_schedules learning_connection_time > bell_schedules_backup.sql

# Restore from backup
docker exec -i lct_postgres psql -U lct_user learning_connection_time < backup_20251228.sql
```

To move BOTH databases to another machine, use `python3 -m infrastructure.database.snapshot` (export /
verify / import, with row-count verification). See GETTING_STARTED → "Moving the project to another drive
or machine".

---

## Performance Optimization

### Indexes

All critical columns are indexed:

```sql
-- Check existing indexes
SELECT tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname = 'public'
ORDER BY tablename, indexname;

-- Example: Add custom index for frequent query
CREATE INDEX idx_bell_schedules_year_level
ON bell_schedules(year, grade_level);
```

### Query Performance

```sql
-- Analyze query performance
EXPLAIN ANALYZE
SELECT d.name, bs.instructional_minutes
FROM districts d
JOIN bell_schedules bs ON d.nces_id = bs.district_id
WHERE d.state = 'WI' AND bs.year = '2025-26';

-- Update table statistics
ANALYZE districts;
ANALYZE bell_schedules;
```

### Maintenance

```bash
# Vacuum and analyze (monthly recommended)
psql -d learning_connection_time -c "VACUUM ANALYZE;"

# Check database size
psql -d learning_connection_time -c "
SELECT pg_size_pretty(pg_database_size('learning_connection_time')) as size;
"

# Check table sizes
psql -d learning_connection_time -c "
SELECT schemaname, tablename,
       pg_size_pretty(pg_total_relation_size(schemaname||'.'||tablename)) as size
FROM pg_tables
WHERE schemaname = 'public'
ORDER BY pg_total_relation_size(schemaname||'.'||tablename) DESC;
"
```

---

## Troubleshooting

### Connection Issues

```bash
# Check if PostgreSQL is running
docker ps | grep postgres

# Check logs
docker logs postgres

# Restart container
docker-compose restart

# Connect directly to container
docker exec -it lct_postgres psql -U lct_user -d learning_connection_time
```

### Common Errors

**Error** (psycopg 3's actual text, verified 2026-10-29 against the Docker Postgres with a nonexistent DB name, substituted here — it reports every
address it tried):
```
psycopg.OperationalError: connection failed: connection to server at "127.0.0.1", port 5432 failed: FATAL:  database "learning_connection_time" does not exist
Multiple connection attempts failed. All failures were:
- host: 'localhost', port: '5432', hostaddr: '::1': connection failed: connection to server at "::1", port 5432 failed: FATAL:  database "learning_connection_time" does not exist
- host: 'localhost', port: '5432', hostaddr: '127.0.0.1': connection failed: connection to server at "127.0.0.1", port 5432 failed: FATAL:  database "learning_connection_time" does not exist
```
(If you see `fe_sendauth: no password supplied` instead, the URL reached the server without a password —
check `.env` first; the database check never ran.)

**Solution**: Create database first:
```bash
docker exec -it lct_postgres psql -U lct_user -c "CREATE DATABASE learning_connection_time;"
```

**Error**: `relation "districts" does not exist`

**Solution**: Run schema creation:
```bash
psql -d learning_connection_time -f infrastructure/database/schema.sql
```

**Error**: `duplicate key value violates unique constraint`

**Solution**: District already exists. Use update query or delete first:
```python
from infrastructure.database.models import District
with session_scope() as session:
    existing = session.query(District).filter_by(nces_id="5560580").first()
    if existing:
        existing.name = "New Name"
        session.commit()
```

### Performance Issues

**Slow queries on large tables**:

1. Check if indexes exist: `\d+ districts` in psql
2. Run `ANALYZE` on the table
3. Check query plan with `EXPLAIN ANALYZE`
4. Consider adding more specific indexes

**Materialized views out of date**:

```bash
# Refresh all views
psql -d learning_connection_time -c "SELECT refresh_all_materialized_views();"
```

---

## Advanced Usage

### Custom Queries

```python
from infrastructure.database.connection import session_scope
from sqlalchemy import text

with session_scope() as session:
    # Raw SQL query
    result = session.execute(text("""
        SELECT state, COUNT(*) as district_count,
               AVG(enrollment) as avg_enrollment
        FROM districts
        GROUP BY state
        ORDER BY avg_enrollment DESC
        LIMIT 10
    """))

    for row in result:
        print(f"{row.state}: {row.district_count} districts, avg {row.avg_enrollment:.0f} students")
```

### Bulk Operations

```python
from infrastructure.database.models import BellSchedule

with session_scope() as session:
    # Bulk insert
    schedules = [
        BellSchedule(
            district_id=f"555{i:04d}",
            year="2025-26",
            grade_level="elementary",
            instructional_minutes=360,
            method="automated"
        )
        for i in range(100)
    ]
    session.bulk_save_objects(schedules)
    session.commit()
```

---

## See Also

- [Database Models](../infrastructure/database/models.py) - SQLAlchemy ORM models — **the authoritative schema** (a stale 2025-12 auto-generated data dictionary was archived 2026-06-27; regenerate with `infrastructure/scripts/utilities/generate_data_dictionary.py` if a snapshot is wanted)
- [Query Functions](../infrastructure/database/queries.py) - High-level query utilities
- [Migration Scripts](../infrastructure/database/migrations/) - Data import/export scripts

---

**Last Updated**: August 23, 2026
**Database Version**: PostgreSQL 16
**Schema Version**: 2.0 (with materialized views and calculation tracking)
