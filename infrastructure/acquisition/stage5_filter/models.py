"""PRECIOUS Stage-5 tables as SQLAlchemy models on the governance Base (REQ-103).

These hold HUMAN decisions that must survive re-ingest and never be casually dropped:
  - label         — the ground-truth labels (primary_label + flags + note) keyed on rec_key
  - cluster_split — records the reviewer pulled out of an auto-cluster (a durable override)
  - followup_flag — a "needs manual follow-up, do X" directive on a district or a record (the top
                    attention tier; the whole point of gate@5). PRECIOUS — backed to JSON like labels.
  - saved_view    — a named left-pane preset (group/filter/sort). Persistent UI convenience, NOT
                    pipeline state, so it survives re-ingest but is not git-backed.
  - screen_verdict — the Stage-5 screening council's per-record verdict (P2b #1134). MACHINE output, kept
                    apart from `label` (which stays human-only); paid for, so never dropped on re-ingest.
  - screen_call   — every paid screen voter call (P2b #1134): a completed one is reused so an answer is
                    never bought twice (#1271); a failed one is kept for audit only (#1268).

They get models + create_all (vs the regenerable cache tables' drop/rebuild DDL) precisely
because they're precious/persistent and stable. label/cluster_split/followup_flag are also backed
to version-controlled JSON and re-imported on ingest — that JSON remains the engine-independent,
git-diffable source of truth; these tables are the queryable live copy.
"""
from sqlalchemy import Boolean, CheckConstraint, Float, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.acquisition.common.db import Base

# Attachment and human work are independent: a missing record must not hide a backed-up judgment.
LABEL_MATCH = "l.rec_key=r.rec_key"
HAS_HUMAN_WORK = "(l.status IS NOT NULL AND l.status != 'unlabeled')"
# "Mark reviewed — unsure": a person looked and could not decide, so a person still has to (#1124).
UNSURE_STATUS = "unsure"


class Label(Base):
    __tablename__ = "label"

    rec_key: Mapped[str] = mapped_column(String, primary_key=True)
    primary_label: Mapped[str | None] = mapped_column(String)
    # LEGACY (v2.0) — inert archive. Values were folded into facets_json by migrate_label_v21
    # (the human `duplicate` flag retired outright: programmatic dedup — record.duplicate_of +
    # near-dup clustering — owns that). No live code reads or writes this column; kept only so
    # historical values and the migration path survive. Do not resurrect.
    flags_json: Mapped[str | None] = mapped_column(String)
    # facets_json (REQ-114): the V2 facet questionnaire — detector-mirroring tri-state answers + a structured
    # 'where' + harvest_pages_labeled. Additive to primary_label; precious + JSON-backed like the rest.
    facets_json: Mapped[str | None] = mapped_column(String)
    # NULL distinguishes pre-#1144 rows awaiting Python backfill from an empty primary.
    has_primary: Mapped[bool | None] = mapped_column(Boolean, server_default=text("NULL"))
    out_of_window: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    note: Mapped[str | None] = mapped_column(String)
    # server_default mirrors the original sqlite `DEFAULT 'unlabeled'` so the ingest's raw
    # `INSERT INTO label (rec_key)` gets the default at the DB (not just the ORM) — REQ-103.
    status: Mapped[str] = mapped_column(String, default="unlabeled", server_default="unlabeled")
    updated_at: Mapped[str | None] = mapped_column(String)


class ClusterSplit(Base):
    __tablename__ = "cluster_split"

    rec_key: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[str | None] = mapped_column(String)


class FollowupFlag(Base):
    """A human "needs manual follow-up" directive — the top attention tier (gate@5's reason to exist).
    `scope` is 'district' or 'record'; `target_id` is the district_id or rec_key. `directive` is the
    free-text "what to do." An unresolved flag (resolved_at IS NULL) floors the target's attention."""
    __tablename__ = "followup_flag"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String)            # 'district' | 'record'
    target_id: Mapped[str] = mapped_column(String)        # district_id or rec_key
    district_id: Mapped[str] = mapped_column(String)      # denormalized for the district rollup join
    directive: Mapped[str | None] = mapped_column(String)
    actor: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[str | None] = mapped_column(String)
    resolved_at: Mapped[str | None] = mapped_column(String)


class SavedView(Base):
    """A named left-pane preset (group/filter/sort config_json), per actor. Persistent UI convenience."""
    __tablename__ = "saved_view"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str | None] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    config_json: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[str | None] = mapped_column(String)


class ConfigPointer(Base):
    """The @champion/@challenger/@fallback pointer state for Stage-5 config promotion (#213). A SINGLETON
    row (id=1) holding the whole pointer state as JSON, so a promotion/rollback is an atomic single-row
    swap (DB-is-working-store; the immutable artifacts themselves live in git under CONFIG_DIR/promotion,
    per the 2026-07-10 'artifacts in git, pointers in DB' decision). PRECIOUS — it is the live config's
    lineage; never dropped on re-ingest. DORMANT until config-promotion goes live: nothing reads the
    champion pointer to drive the pipeline yet (the pipeline still reads CONFIG_DIR directly)."""
    __tablename__ = "config_pointer"
    # The singleton is DB-ENFORCED (PR #220 review), not just an application convention: a raw-SQL
    # writer inserting a second row with a different id would otherwise leave silently divergent state
    # that load_state/save_state (pinned to id=1) never see.
    __table_args__ = (CheckConstraint("id = 1", name="config_pointer_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)   # singleton (always 1)
    state_json: Mapped[str | None] = mapped_column(String)
    updated_at: Mapped[str | None] = mapped_column(String)


class ScreenVerdict(Base):
    """One screening-council verdict for one record's exact sent text (P2b #1134, SHADOW: nothing reads it
    for dispatch yet). Keyed so a verdict is reused only for the same composition, the same prompt and
    the same text: `send_hash` is the sha256 of the payload the voters read (`stage5_screen.send_hash`).
    `final` follows `hold_on_disagreement` over two COMPLETED voter calls: both yes -> keep, both no ->
    reject, anything else -> hold, with `hold_cause` naming why (disagreement | unparseable). A failed call
    never makes a verdict (#1268; it is kept in `screen_call`). Never written into `label`."""
    __tablename__ = "screen_verdict"
    __table_args__ = (
        CheckConstraint("final IN ('keep', 'reject', 'hold')", name="screen_verdict_final"),
        CheckConstraint("(final = 'hold') = (hold_cause IS NOT NULL)", name="screen_verdict_hold_cause"),
        Index("ix_screen_verdict_district", "district_id"),
    )

    rec_key: Mapped[str] = mapped_column(String, primary_key=True)
    screen_config_id: Mapped[str] = mapped_column(String, primary_key=True)
    prompt_version: Mapped[str] = mapped_column(String, primary_key=True)
    send_hash: Mapped[str] = mapped_column(String, primary_key=True)
    district_id: Mapped[str] = mapped_column(String)
    run_id: Mapped[str] = mapped_column(String)
    final: Mapped[str] = mapped_column(String)
    hold_cause: Mapped[str | None] = mapped_column(String)
    voter_a: Mapped[str] = mapped_column(String)
    voter_a_answer: Mapped[bool | None] = mapped_column(Boolean)
    voter_a_provider: Mapped[str | None] = mapped_column(String)
    voter_a_generation_id: Mapped[str | None] = mapped_column(String)
    voter_b: Mapped[str] = mapped_column(String)
    voter_b_answer: Mapped[bool | None] = mapped_column(Boolean)
    voter_b_provider: Mapped[str | None] = mapped_column(String)
    voter_b_generation_id: Mapped[str | None] = mapped_column(String)
    send_file: Mapped[str | None] = mapped_column(String)
    payload_chars: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    calls_json: Mapped[str] = mapped_column(String)
    created_at: Mapped[str] = mapped_column(String)


class ScreenCall(Base):
    """One paid screening-council voter call (P2b #1134, SHADOW), written the moment the call returns.
    `completed` = a reply came back (an answer, or a reply without a parseable yes/no): reused by later
    runs for the same (rec_key, screen_config_id, prompt_version, send_hash, voter), so a run that halts
    between the two voters never re-buys the first answer (#1271). A failed call (`completed` false: an
    error after the client's retries) is kept for audit and spend only; it is never reused (#1268)."""
    __tablename__ = "screen_call"
    __table_args__ = (
        Index("ix_screen_call_key", "rec_key", "screen_config_id", "prompt_version", "send_hash", "voter"),
    )

    call_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rec_key: Mapped[str] = mapped_column(String)
    screen_config_id: Mapped[str] = mapped_column(String)
    prompt_version: Mapped[str] = mapped_column(String)
    send_hash: Mapped[str] = mapped_column(String)
    voter: Mapped[str] = mapped_column(String)
    district_id: Mapped[str] = mapped_column(String)
    run_id: Mapped[str] = mapped_column(String)
    completed: Mapped[bool] = mapped_column(Boolean)
    answer: Mapped[bool | None] = mapped_column(Boolean)
    error_kind: Mapped[str | None] = mapped_column(String)
    provider: Mapped[str | None] = mapped_column(String)
    generation_id: Mapped[str | None] = mapped_column(String)
    booked_cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    detail_json: Mapped[str] = mapped_column(String)
    created_at: Mapped[str] = mapped_column(String)
