"""Governance database — the acquisition pipeline's OWN isolated Postgres DB (REQ-103).

Deliberately self-contained: this module does NOT import `infrastructure.database` (the production
LCT side). Two databases, two connection modules, zero coupling — which is exactly what the
import-linter contract enforces (acquisition must not import the LCT layer) and what the
"isolated governance DB" decision calls for. See PIPELINE_GOVERNANCE_AND_STATE.md §1a/§10.

Holds: the PRECIOUS tables (label, cluster_split, and the future state_event) as SQLAlchemy models
on `Base`, plus the REGENERABLE signal/cross-stage cache tables that the Stage-5 ingest creates via
its own DDL (dropped + rebuilt each run). The drop+rebuild ingest runs against THIS database, so it
can never reach `districts` / `bell_schedules` / `lct_calculations` in the production DB.

Config (priority order):
  1. GOVERNANCE_DATABASE_URL  (full URL — cloud/prod, e.g. Supabase)
  2. GOVERNANCE_DB_{HOST,PORT,NAME,USER,PASSWORD}  (defaults target the local lct_postgres container)
"""
import os
import re
from contextlib import contextmanager
from typing import Generator, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from infrastructure.utilities.db_url import engine_connect_args, sqlalchemy_url

_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker] = None


class Base(DeclarativeBase):
    """Declarative base for the governance DB's PRECIOUS tables (models live near their stage)."""


def governance_url() -> str:
    """Resolve the governance database URL (its own config namespace, never the LCT DB's)."""
    if os.getenv("GOVERNANCE_DATABASE_URL"):
        return os.environ["GOVERNANCE_DATABASE_URL"]
    return _local_url()


# The ONE name that owns the git-tracked precious JSON twins. A process pointed anywhere else — a
# `TEMPLATE governance` clone for scratch verification, an empty probe DB — must never regenerate
# them: `district_status.export_status` and its siblings rebuild each file WHOLESALE from the
# connected DB's event log, so exporting from a 0-district scratch DB overwrites 175 districts of
# tracked state with `{}`. That is data loss, not a stale event. (#822; the #178 guard covered only
# the pytest cause of the same churn.)
CANONICAL_DB_NAME = "governance"


def is_canonical_target() -> bool:
    """True when this process is connected to the canonical governance DB — the only connection
    allowed to regenerate a git-tracked precious backup. Reads the resolved URL rather than the env
    vars directly, so the canonical identity is defined exactly once (here) and a new override path
    can't quietly bypass it."""
    return _db_name(governance_url()) == CANONICAL_DB_NAME


def _db_name(url: str) -> str:
    """The database name in a Postgres URL, PARSED — not string-split. #844: `rsplit('/')` kept a
    query string in the compared token, so the documented Supabase/cloud form
    `postgresql://…/governance?sslmode=require` read as NON-canonical and every precious export
    silently quarantined — the git-backed twins would have frozen with no error."""
    from urllib.parse import urlsplit
    return urlsplit(url).path.strip("/").rsplit("/", 1)[-1]


def _local_url() -> str:
    host = os.getenv("GOVERNANCE_DB_HOST", "localhost")
    port = os.getenv("GOVERNANCE_DB_PORT", "5432")
    name = os.getenv("GOVERNANCE_DB_NAME", CANONICAL_DB_NAME)
    user = os.getenv("GOVERNANCE_DB_USER", "governance_user")
    password = os.getenv("GOVERNANCE_DB_PASSWORD", "governance_pw")
    auth = f"{user}:{password}" if password else user
    return f"postgresql://{auth}@{host}:{port}/{name}"


def get_engine(database_url: Optional[str] = None, echo: bool = False) -> Engine:
    """Get or create the cached governance engine. Pass database_url to point elsewhere (tests)."""
    global _engine, _SessionLocal
    if _engine is None or database_url is not None:
        url = database_url or governance_url()
        _engine = create_engine(sqlalchemy_url(url), echo=echo, connect_args=engine_connect_args(url),
                                pool_size=5, max_overflow=10, pool_timeout=30, pool_recycle=1800)
        _SessionLocal = None  # rebind the factory to the new engine
    return _engine


def get_session_factory() -> sessionmaker:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)
    return _SessionLocal


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """Transactional scope: commit on success, rollback on error, always close."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# Additive, idempotent column migrations (+ their one-time idempotent backfills) for the never-dropped
# PRECIOUS tables: create_all() creates a missing table but does NOT add a new column to a table that
# already exists, so a column added to a model after the table was first created must be ALTERed in. Raw
# SQL by table name (no stage-module import — the layering contract is about imports, not table names).
# Keep additive-only; never drop/rename here. Backfills must be guarded so re-running is a no-op.
_PRECIOUS_ALTERS = [
    "ALTER TABLE label ADD COLUMN IF NOT EXISTS facets_json text",   # REQ-114 (V2 facet questionnaire)
    "ALTER TABLE label ADD COLUMN IF NOT EXISTS has_primary boolean DEFAULT NULL",
    "ALTER TABLE label ADD COLUMN IF NOT EXISTS out_of_window boolean NOT NULL DEFAULT false",
    "ALTER TABLE extraction_request ADD COLUMN IF NOT EXISTS executed_ref text",   # REQ-118 (execution lineage)
    "ALTER TABLE extraction_request ADD COLUMN IF NOT EXISTS executed_at text",    # REQ-118 (execution lineage)
    "ALTER TABLE batch_district ADD COLUMN IF NOT EXISTS followup_json json",      # #161 (7->3 seed URLs)
    "ALTER TABLE batch ADD COLUMN IF NOT EXISTS abandoned_at text",                # #168 (terminal abandon audit)
    "ALTER TABLE batch ADD COLUMN IF NOT EXISTS abandoned_by text",                # #168
    "ALTER TABLE batch ADD COLUMN IF NOT EXISTS abandon_reason text",              # #168
    "ALTER TABLE batch ADD COLUMN IF NOT EXISTS first_approved_at text",           # #168 review (durable ever-approved)
    "ALTER TABLE batch ADD COLUMN IF NOT EXISTS discovery_scope text DEFAULT 'domain'",  # #164 (scope-pure batches: domain | geo)
    # #164 review: per-district admission-source audit trail + geo render tokens. Without these the
    # DB round-trip (create_batch -> to_working_doc) silently dropped both, and a geo batch ran
    # UNSCOPED queries (#227 class). Nullable, additive, going-forward only.
    "ALTER TABLE batch_district ADD COLUMN IF NOT EXISTS domain_source text",
    "ALTER TABLE batch_district ADD COLUMN IF NOT EXISTS geo_json json",
    # Backfill: any currently-approved batch was approved at least once. Guarded (only fills NULLs) →
    # idempotent no-op on re-run. Covers pre-existing rows so the abandon guard + attempted-set logic
    # see their ever-approved history. (A row reopened-and-left-draft before this column existed can't
    # be recovered from approved_at, but none exist in practice; going forward first_approved_at is durable.)
    "UPDATE batch SET first_approved_at = approved_at WHERE first_approved_at IS NULL AND approved_at IS NOT NULL",
    # #148: first-class run-kind for extractions, replacing the `handoff_hash NOT LIKE '%-image'` hack.
    "ALTER TABLE extraction ADD COLUMN IF NOT EXISTS run_kind text NOT NULL DEFAULT 'production'",
    # #618 (epic #617): the benchmark DISPATCH type. Defaults production so every existing frozen
    # handoff and open draft reads as production — batch_00000's historical handoffs are retagged
    # explicitly by the #617 backfill, never by this default.
    "ALTER TABLE dispatch_draft ADD COLUMN IF NOT EXISTS dispatch_type text NOT NULL DEFAULT 'production'",
    "ALTER TABLE handoff ADD COLUMN IF NOT EXISTS dispatch_type text NOT NULL DEFAULT 'production'",
    "ALTER TABLE handoff ADD COLUMN IF NOT EXISTS frozen_json varchar",
    "ALTER TABLE extraction ADD COLUMN IF NOT EXISTS receipt_json text",
    # #617 Phase 2c: the DECLARED redo lever. Deliberately NULLABLE with NO default and NO backfill —
    # NULL means "not declared" and common/batch_types.redoes_attempted falls back to the historical
    # `batch_type == 'follow-up'` rule, so every existing batch (batch_00000's frozen gt:// artifacts
    # above all) keeps byte-identical reconcile behavior. Only new composers declare a value.
    "ALTER TABLE batch ADD COLUMN IF NOT EXISTS redo_attempted boolean",
    # #120: reps left unsent by the mode-stability early-exit (detail lives in the disk receipt).
    "ALTER TABLE extraction ADD COLUMN IF NOT EXISTS n_reps_skipped integer NOT NULL DEFAULT 0",
    # #822: the degradation rollup ({"n":…, "kinds":{…}, "unassessable":…}); '{}' on an
    # undegraded run. Pairs with Extraction.degraded_json's server_default — the DDL must be
    # declared twice, identically, or a fresh create_all() DB diverges from a migrated one (#641).
    "ALTER TABLE extraction ADD COLUMN IF NOT EXISTS degraded_json text NOT NULL DEFAULT '{}'",
    # STAGE8 §2a.6: per-fact council evidence (verbatim quote / locus / stated minutes) from the v2
    # extraction prompt. Additive, NULL for pre-v2 rows (going-forward only, no backfill).
    "ALTER TABLE school_fact ADD COLUMN IF NOT EXISTS evidence_json text",
    # #254: per-fact school-year + applies-to READINGS from the v3 extraction prompt. Additive, NULL
    # for pre-v3 rows (going-forward only, no backfill — the evidence_json precedent above).
    "ALTER TABLE school_fact ADD COLUMN IF NOT EXISTS school_year text",
    "ALTER TABLE school_fact ADD COLUMN IF NOT EXISTS campus_names_json text",
    "ALTER TABLE school_fact ADD COLUMN IF NOT EXISTS applies_to text",
    # #693/#721: v5 roster-identity marking (resolution rules / band adjudication / ambiguity /
    # roster_unmatched). Additive, NULL for pre-v5 rows (going-forward; the #716 replay re-derives).
    "ALTER TABLE school_fact ADD COLUMN IF NOT EXISTS identity_json text",
    # #213 / PR #220 review: DB-enforce the config_pointer singleton (id = 1). create_all applies the
    # model's CheckConstraint on a FRESH table; this covers a table created before the constraint existed.
    # Guarded by a pg_constraint lookup → idempotent no-op on every re-run (additive, never drops).
    """DO $$ BEGIN
        IF to_regclass('config_pointer') IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'config_pointer_singleton') THEN
            ALTER TABLE config_pointer ADD CONSTRAINT config_pointer_singleton CHECK (id = 1);
        END IF;
    END $$""",
    # Backfill: the ONLY probe ever produced was the `-image` vision variant (image_handoff_variant's
    # default council). Flip those legacy rows so the console filter matches pre-migration behavior.
    # Guarded (only flips still-default rows) → a no-op on every re-run. Real handoff hashes are 12 hex
    # chars and never contain '-', so this can't misclassify a production run.
    "UPDATE extraction SET run_kind = 'probe' WHERE handoff_hash LIKE '%-image' AND run_kind = 'production'",
    # #240 review (#234's widened dedup + #233's withdraw scan): serve the natural-ask lookup with a
    # composite index — the OR-on-status clause otherwise degrades to a district-wide scan per detected
    # request. create_all builds it on FRESH tables (declared on the model); this covers existing DBs.
    "CREATE INDEX IF NOT EXISTS ix_extraction_request_ask "
    "ON extraction_request (district_id, target, altitude, route)",
    # PR #248 review: gate_mode.configured_mode is NULLABLE (NULL = inherit the global default) so the
    # #211 license writer never materializes a configured toggle the human didn't set. A table created
    # under the earlier NOT-NULL + server-default model must shed both. Skipped for a missing table and
    # for an already-migrated column, because a no-op ALTER COLUMN still takes ACCESS EXCLUSIVE (#1241);
    # a MISSING column still reaches the ALTER and fails loudly.
    """DO $$ BEGIN
        IF to_regclass('gate_mode') IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('gate_mode')
                           AND attname = 'configured_mode' AND NOT attnotnull AND NOT atthasdef) THEN
            ALTER TABLE gate_mode ALTER COLUMN configured_mode DROP NOT NULL;
            ALTER TABLE gate_mode ALTER COLUMN configured_mode DROP DEFAULT;
        END IF;
    END $$""",
]


# Advisory history is not a precious model or part of a rebuildable ingest cache.
_PRICE_DDL = text("""CREATE TABLE IF NOT EXISTS catalog_price_observation (
    id bigserial PRIMARY KEY, model_id text NOT NULL, prompt_price numeric NOT NULL,
    completion_price numeric NOT NULL, observed_at timestamptz NOT NULL, source text NOT NULL)""")

# Advisory-lock key for init_precious_schema (the issue number; nothing else in the repo uses one).
_PRECIOUS_BOOTSTRAP_LOCK = 1241


def init_precious_schema() -> None:
    """Create the PRECIOUS tables registered on Base.metadata, if absent, + apply additive column
    migrations. Idempotent; never drops. The regenerable cache tables are NOT here — the ingest manages
    those via its own DDL. NOTE: the CALLER must import the STAGE-level precious model modules first (so
    they register on Base.metadata) — common/ deliberately does not import stage modules (layering
    contract). COMMON-level precious models are imported HERE (a common→common import is inside the base
    layer, so the contract permits it): otherwise their registration depends on every init caller
    remembering an import, and a forgotten one surfaces as 'relation does not exist' at first write
    (#217 review — calibration_event was registered nowhere in the live app)."""
    from infrastructure.acquisition.common import calibration  # noqa: F401  (registers calibration_event; local: calibration imports this module)
    from infrastructure.acquisition.common import gate_mode  # noqa: F401  (registers gate_mode, #104; local: gate_mode imports this module)
    from infrastructure.acquisition.common import discovery_policy  # noqa: F401  (registers discovery_policy_event, #164)
    from infrastructure.acquisition.common import discovered_domain  # noqa: F401  (registers discovered_domain, #164)
    eng = get_engine()
    with eng.begin() as con:
        # Two bootstraps racing on an OUTDATED DB must take turns: their backfills and later ALTERs hit
        # the same tables and deadlock. An advisory lock serializes them without touching any table.
        con.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PRECIOUS_BOOTSTRAP_LOCK})
        Base.metadata.create_all(con)
        execute_ddl_if_needed(con, _PRECIOUS_ALTERS)
        con.execute(_PRICE_DDL)


# Single-action, unqualified forms only. Anything else (a second comma-separated action, a
# schema-qualified name) does not match and is executed as written.
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)\s[^,]+$",
    re.IGNORECASE,
)
# SQL comments can separate keywords; they must not route index DDL around verification.
_SQL_GAP = r"(?:\s|--[^\n]*|/\*(?:[^*]|\*(?!/))*\*/)+"
_CREATE_INDEX_RE = re.compile(
    rf"^(?:{_SQL_GAP})?CREATE{_SQL_GAP}(?:UNIQUE{_SQL_GAP})?INDEX\b", re.IGNORECASE | re.DOTALL,
)
_INDEX_TARGET_RE = re.compile(
    r"\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+ON\s+(?:ONLY\s+)?(\w+)(?:\s+USING\s+\w+)?\s*\(",
    re.IGNORECASE,
)
_HAS_COLUMN_SQL = text(
    "SELECT 1 FROM pg_attribute "
    "WHERE attrelid = to_regclass(:t) AND attname = :c AND attnum > 0 AND NOT attisdropped"
)
_HAS_INDEX_SQL = text(
    "SELECT 1 FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE i.indrelid = to_regclass(:t) AND c.relname = :idx AND i.indisvalid"
)


class IndexBootstrapError(RuntimeError):
    """An unverifiable index is a schema error, not an unavailable database."""


def _create_index_if_needed(con, ddl, idx, tbl) -> None:
    params = {"t": tbl, "idx": idx}
    if con.execute(_HAS_INDEX_SQL, params).first() is not None:
        return

    # Concurrent creators can race past IF NOT EXISTS into a catalog uniqueness violation.
    # Use a connection savepoint so we can check the winner without flushing pending ORM work.
    conn = con.connection() if isinstance(con, Session) else con
    try:
        with conn.begin_nested():
            conn.execute(text(ddl))
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if not (diag and diag.schema_name == "pg_catalog" and diag.table_name == "pg_class"
                and diag.constraint_name == "pg_class_relname_nsp_index"):
            raise

    # Index names are schema-wide. A NOTICE can mean another table owns the name (#1302).
    if conn.execute(_HAS_INDEX_SQL, params).first() is None:
        owner = conn.scalar(text(
            "SELECT COALESCE(i.indrelid, c.oid)::regclass::text FROM pg_class c "
            "LEFT JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = :idx "
            "AND c.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = to_regclass(:t))"
        ), params)
        raise IndexBootstrapError(
            f"Index {idx} missing or invalid on {tbl} after CREATE INDEX IF NOT EXISTS (owner: {owner})")


def execute_ddl_if_needed(con, statements) -> None:
    """Execute idempotent schema-bootstrap DDL without taking table locks on no-ops (#1241).

    PostgreSQL acquires an ACCESS EXCLUSIVE lock for `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`
    and a SHARE lock for `CREATE INDEX IF NOT EXISTS` even when the column or index already
    exists. Checking `pg_attribute` / `pg_index` first avoids acquiring any lock on the target
    table in the steady state, while preserving fresh-DB and additive-migration self-bootstrap.
    (`CREATE TABLE IF NOT EXISTS` already takes no lock on an existing table.)

    Use a READ COMMITTED transaction: the savepoint needs a transaction (not AUTOCOMMIT)
    and the post-check needs a fresh snapshot to see a concurrent winner (not REPEATABLE READ).
    Unsupported CREATE INDEX forms fail rather than bypass verification. Other statements
    run as written, so a DO block or backfill must carry its own guard.
    """
    for ddl in statements:
        m = _ALTER_ADD_COL_RE.match(ddl)
        if m:
            tbl, col = m.group(1).lower(), m.group(2).lower()
            if con.execute(_HAS_COLUMN_SQL, {"t": tbl, "c": col}).first() is not None:
                continue
        else:
            m = _CREATE_INDEX_RE.match(ddl)
            if m:
                target = _INDEX_TARGET_RE.match(ddl, m.end())
                if not target:
                    raise IndexBootstrapError(f"Unsupported CREATE INDEX statement: {ddl}")
                _create_index_if_needed(con, ddl, target.group(1).lower(), target.group(2).lower())
                continue
        con.execute(text(ddl))
