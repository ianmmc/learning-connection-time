"""Stage 7 run — the app-layer glue that executes a frozen handoff's paid council calls (REQ-117).

Mirrors `stage6_dispatch.py`: this is an APP-layer module, so it is the one place allowed to import
across stages — Stage 6's request assembly (`stage6_handoff.requests`/`prompts`) and Stage 8's
consensus (`stage8_aggregate.aggregate`) — plus the Stage-7 client (`stage7_extract`). The stage
packages themselves stay independent (import-linter). It reads the immutable handoff, resolves each
sent rep's content off disk (`RAW_CAPTURES/<district_dir>/captures/<hash>/<file>` — the same
resolver gate@6's `inspect` uses), drives the paid calls, and runs the council.

Entry points:
  - `run_plumbing()` (diagnostics): the first N planned VOTER calls, parsed facts + telemetry — a
    single-call proof the whole path works.
  - `run_council_streaming()` (THE production run): per rep, both voters → cross-family consensus
    (`aggregate.consensus_school_facts`) → judge-on-disagreement (the council's 3rd-family model
    re-reads the same page) → per-district modal bands (`aggregate.district_bands_from_facts`) —
    durable/resumable per-district persistence, REQ-051 budget-governed, image-council vision-checked.
    (The old unguarded batch entry points run_council/run_council_doc were deleted, issue #146 —
    they had no callers and bypassed the budget governor.)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from sqlalchemy import bindparam, text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import budget as BUD
from infrastructure.acquisition.common import config_loader as CFG
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import district_status as DS
from infrastructure.acquisition.common import extraction_requests as ERQ
from infrastructure.acquisition.common import model_families as MF
from infrastructure.acquisition.common import catalog_prices as CP
from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import receipts as RCPT
from infrastructure.acquisition.common import school_sampling as SS
from infrastructure.acquisition.common import timeutil as TU
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage6_handoff import cost as COST6
from infrastructure.acquisition.stage6_handoff import package as PKG6
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage6_handoff import prompts as P6
from infrastructure.acquisition.stage6_handoff import requests as R6
from infrastructure.acquisition.stage7_extract import content as CONTENT
from infrastructure.acquisition.stage7_extract import models as M7
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.acquisition.stage7_extract import parse as PARSE
from infrastructure.acquisition.stage7_extract import requests as RQ
from infrastructure.acquisition.stage7_extract import validate as VALID
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA8

# The exceptions that must propagate through BOTH isolation boundaries (per-rep in `_run_district`,
# per-district in `run_council_streaming`) and HALT the whole run rather than degrade to a skip (#189).
# Only BillingAuthError needs listing: SystemExit/KeyboardInterrupt are BaseException subclasses that a
# bare `except Exception` never catches anyway, so they already propagate unaided. One canonical tuple
# so a third halting type added later lands in a single place, not two divergent inline lists.
HALTING_EXCEPTIONS = (OR.BillingAuthError,)
JUDGE_SKIPPED_NO_RESOLVABLE_ROWS = "no_judge_resolvable_rows"


def load_handoff(path) -> dict:
    """Read a frozen handoff doc (`data/acquisition/handoffs/handoff_<hash>_<ts>.json`)."""
    return json.loads(Path(path).read_text())


def load_recorded_handoff(stored_path):
    """Never substitute a different dispatch with the same price-independent hash."""
    try:
        return load_handoff(paths.resolve_handoff_file(stored_path) or paths.DATA_ROOT / stored_path)
    except (FileNotFoundError, IsADirectoryError) as exc:
        raise FileNotFoundError(f"Missing committed handoff {stored_path}; check handoff.frozen_json for recovery") from exc


def resolve_content(district_dir: str, rec_key: str, file: str, kind: str = "text"):
    """The rep's on-disk content (RAW_CAPTURES/<district_dir>/captures/<hash>/<file>). `hash` is the
    hex tail of `rec_key` — the same path gate@6's `inspect` serves. Text reps → the file text;
    image reps → a base64 data: URL for the vision council (`.webp`→`.png` normalized).

    A page-SLICE rep (`harvest_slice.txt`, `timebearing_slice.txt`) is a DERIVED artifact that was
    relocated OUT of the capture dir (the #58 relocation), so joining the capture dir ourselves fails
    for every relocated slice. Resolve it through `build_signals.resolve_slice` (new-location-first,
    legacy fallback) — the same resolver gate@6's `inspect` uses — so the extraction read agrees with
    what the console serves. `resolve_slice` returns None for a non-slice filename, so this needs no
    membership test of its own: ONE function knows which files are slices and where they live."""
    h = rec_key.split(":", 1)[1]
    if not CONTENT.is_image_kind(kind):
        district_id = rec_key.split(":", 1)[0]
        slice_fp = BS.resolve_slice(district_id, district_dir, rec_key, file)
        if slice_fp is not None:
            return slice_fp.read_text(errors="replace")
        # not a slice, or neither location exists — fall through so the legacy path raises the
        # same clear error
    fp = paths.RAW_CAPTURES / district_dir / "captures" / h / file
    if CONTENT.is_image_kind(kind):
        return CONTENT.image_data_url(fp)
    return fp.read_text(errors="replace")


def district_dirs(district_ids) -> dict:
    """{district_id: district_dir} from the governance `district` table."""
    with gdb.session_scope() as s:
        rows = s.execute(
            text("SELECT district_id, district_dir FROM district WHERE district_id = ANY(:d)"),
            {"d": list(district_ids)}).all()
    return {r[0]: r[1] for r in rows}


def _require_key():
    if not OR.has_key():
        raise SystemExit("no OPENROUTER_API_KEY (env or config/secrets.local.json) — Stage 7 is paid; "
                         "set a key to run")


def _probe_capture_hash(rec_key: str) -> str | None:
    _, _, capture_hash = rec_key.partition(":")
    if not capture_hash:
        # Production records its own per-rep failure; a probe has no such failure row.
        print(f"Skipping probe record {rec_key!r}: missing capture hash", file=sys.stderr)
        return None
    return capture_hash


# ---------------------------------------------------------------------------
# Slice 1 — single-call plumbing
# ---------------------------------------------------------------------------
def run_plumbing(handoff_path, *, limit: int = 1) -> list[dict]:
    """SLICE 1: execute the first `limit` planned voter calls; return one record per call with the
    parsed schedules + telemetry. No persistence."""
    doc = load_handoff(handoff_path)
    plan = R6.plan_requests(doc)
    ddirs = district_dirs({p["district_id"] for p in plan})
    _require_key()
    out = []
    for planned in plan[:limit]:
        if _probe_capture_hash(planned["rec_key"]) is None:
            continue
        content = resolve_content(ddirs[planned["district_id"]], planned["rec_key"],
                                  planned["file"], planned["kind"])
        res = OR.call(R6.build_request(planned, content),      # #180: size like the production path
                      max_tokens=OR.size_max_tokens(_content_n_times(planned["kind"], content)))
        facts = PARSE.parse_schedules(res.content)
        out.append({
            "district_id": planned["district_id"], "rec_key": planned["rec_key"],
            "file": planned["file"], "council_id": planned["council_id"], "model": planned["model"],
            "ok": res.ok, "error": res.error, "n_facts": len(facts), "facts": facts,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "cost_usd": res.cost_usd, "latency_ms": res.latency_ms,
            "n_chars_in": len(content), "raw": res.content})
    return out


# ---------------------------------------------------------------------------
# Slice 2 — full council (2 voters → consensus → judge on disagreement) per rep
# ---------------------------------------------------------------------------
def _group_reps_by_district(plan: list) -> dict:
    """Collapse the flat voter plan to rep-groups (one per district/rec_key/file/kind/council with
    its voters + per-model prompt ids), then bucket BY DISTRICT — so a run can process one district
    fully and persist it before touching the next (durability, §incremental)."""
    groups = {}
    for p in plan:
        k = (p["district_id"], p["rec_key"], p["file"], p["kind"], p["council_id"])
        g = groups.setdefault(k, {"voters": [], "prompt_ids": {}})
        g["voters"].append(p["model"])
        g["prompt_ids"][p["model"]] = p["prompt_id"]
    by_did = {}
    for (did, rec_key, file, kind, cid), g in groups.items():
        by_did.setdefault(did, []).append(
            {"rec_key": rec_key, "file": file, "kind": kind, "council_id": cid,
             "voters": g["voters"], "prompt_ids": g["prompt_ids"]})
    return by_did


# ---------------------------------------------------------------------------
# #120 — the extraction-time mode-stability early-exit (district-grain, decision A: Ian 2026-07-15).
# The params are config-as-data (stage7_mode_stability.json — methodology, changed by PR); `enabled`
# is the one operational field the Settings toggle may flip (the kill-switch).
# ---------------------------------------------------------------------------
def load_mode_stability() -> dict:
    """The #120 knob's params. A missing/corrupt knob degrades to DISABLED — the full census is the
    always-safe posture; never guess parameters."""
    try:
        return dict(CFG.load("stage7_mode_stability")["params"])
    except Exception:  # noqa: BLE001 — degrade to the pre-#120 behavior, never crash a paid run
        return {"enabled": False}


def _bands_mode_stable(accepted: list, bands, p: dict) -> bool:
    """True when EVERY band in `bands` has a stable running mode over the accepted facts so far
    (arrival order — the order paid calls actually produced them). Empty/None `bands` is never
    stable: unknown targets must not vacuously exit after the first rep."""
    if not bands:
        return False
    for band in bands:
        vals = [f["gross"] for f in accepted if f.get("band") == band and f.get("gross") is not None]
        if not AGG.mode_stable(vals, window=p.get("window", 5), min_n=p.get("min_n", 3),
                               min_share=p.get("min_share", 0.6)):
            return False
    return True


def _early_exit_enabled(doc: dict, run_kind: str, gt_data, ms_params: dict) -> bool:
    """Is the #120 mode-stability early-exit live for THIS RUN? Every disabler here is a property of
    the run, read off the frozen handoff — a MEASUREMENT run wants the full census, because the
    shortcut would measure the shortcut (REQ-151).

    Three kinds of measurement, at one altitude: a probe (#148 — a council variant), a GT-scored run,
    and, since #619, a BENCHMARK dispatch (#618 — the Stages-6/7 A/B harness). The third replaced a
    per-district `batch_type='benchmark'` MEMBERSHIP check that could see none of them and answered
    permanently for a district instead; it is also the only form that can see a Council Lab A/B
    composed entirely of production reps, which carries no rep-level signal at all.

    RUN-WIDE only — this is arm 1. A handoff is stamped with ONE dispatch_type, so it cannot see the
    mixed case: a genuine production dispatch that pulled in a few `gt://` curated PDFs (the real
    `f33790e63820`, 3 reps across 3 of its 9 districts). Arm 2 is per-district and lives in
    `_drop_benchmark_provenance_districts`, applied to the targets this gate lets through (#653)."""
    return bool(ms_params.get("enabled")) and run_kind == "production" and gt_data is None \
        and not BM.is_benchmark_dispatch(doc)


def _drop_benchmark_provenance_districts(targets: dict, by_district: dict) -> dict:
    """ARM 2 of the early-exit disabler (#653): drop any district whose reps IN THIS RUN carry
    benchmark provenance, so it pays the full census REQ-151 asks of a measurement run.

    `_early_exit_enabled` reads the run's stamped `dispatch_type`, which is handoff-wide and so is
    blind to a production dispatch holding a few injected reps — precisely the case `common/benchmark`
    needed two arms for. Asked per district over the reps this run will actually send, which is the
    grain the shortcut is decided at.

    Degrades CONSERVATIVELY, unlike `_early_exit_targets`: a lookup failure here drops every district
    (full census, more paid calls) rather than leaving the shortcut on. The two degradations disagree
    on purpose — an absent target means "we don't know what to fill", an unknown provenance means
    "we might be measuring the shortcut", and only the second is a correctness risk."""
    if not targets:
        return targets
    keys_by_did = {did: [r["rec_key"] for r in by_district.get(did, []) if r.get("rec_key")]
                   for did in targets}
    all_keys = sorted({k for ks in keys_by_did.values() for k in ks})
    if not all_keys:
        return targets
    try:
        with gdb.session_scope() as s:
            flagged = BM.benchmark_provenance_rec_keys(s, all_keys)
    except Exception as e:  # noqa: BLE001 — unknown provenance ⇒ no shortcut (the safe direction)
        print(f"[mode-stability] provenance lookup failed ({type(e).__name__}: {str(e)[:80]}) — "
              f"early-exit disabled this run", flush=True)
        return {}
    if not flagged:
        return targets
    out = {did: bands for did, bands in targets.items()
           if not any(k in flagged for k in keys_by_did[did])}
    for did in sorted(set(targets) - set(out)):
        print(f"[mode-stability] {did} — benchmark-provenance rep(s) in this run; full census "
              f"(REQ-151, #653)", flush=True)
    return out


def _early_exit_targets(district_ids) -> dict:
    """{district_id: fillable target bands (claimed ∩ real)} for the #120 early-exit. A district is
    ABSENT (→ no early exit, the full census) when its district_target row is missing — unknown is
    never assumed satisfied. Failure degrades to {} — disabling the exit, never blocking the run.

    #619 REMOVED a district-membership benchmark exemption from here, and the removal INVERTS this
    function's answer for the 27 batch_00000 districts. Its intent — REQ-151's "a measurement run
    wants the full census, the shortcut would measure the shortcut" — is a property of THE RUN, so it
    now lives with the run-level disablers at the call site (`run_kind == production`, `gt_data is
    None`, and #618's `dispatch_type != benchmark`), where the frozen handoff can actually answer it.
    District membership was a third belt firing on runs that measure nothing, and — membership being
    permanent — it would have made all 27 re-run districts pay a full-census extraction on every
    future production run, forever (#620 makes those runs real).

    #621 is still the standing lesson for whatever keys here next: the removed exemption keyed on the
    `batch_00000` id LITERAL while every other benchmark guard keyed on `batch_type`, so a SECOND
    benchmark batch would silently have lost the exemption it was there to provide."""
    out: dict = {}
    ids = list(district_ids)
    if not ids:
        return out
    try:
        with gdb.session_scope() as s:
            rows = s.execute(
                text("SELECT district_id, lea_claimed_bands_json, schools_by_band_json, "
                     "nces_by_level_json FROM district_target WHERE district_id = ANY(:d)"),
                {"d": ids}).all()
            for did, cj, sj, lj in rows:
                claimed = json.loads(cj) if cj else []
                sbb = json.loads(sj) if sj else {}
                by_level = json.loads(lj) if lj else {}
                real = SS.real_bands_for_district(by_level, sbb,
                                                  band_rosters=SS.band_rosters_for_district(did))
                fillable = {b for b in claimed if b in real}
                if fillable:
                    out[did] = fillable
    except Exception as e:  # noqa: BLE001 — advisory: no targets ⇒ no early exit, the run proceeds
        print(f"[mode-stability] target lookup failed ({type(e).__name__}: {str(e)[:80]}) — "
              f"early-exit disabled this run", flush=True)
        return {}
    return out


def consensus_context_for_district(did: str, labels_by_rec: dict) -> dict:
    """#707: the deterministic per-district context that can RESOLVE a degenerate school name at
    the consensus boundary — {labels_by_rec: {rec_key: human label}, roster_by_band: {band:
    [school names]}} (the Stage-1 slot spine, live from ccd_sch; None-safe when the CCD files
    aren't on disk). Shared MECHANISM between the production run and the #716 re-aggregation
    replay (same slicing, same resolution rules). The LABEL INPUT deliberately differs (#738):
    production reads the handoff doc's label (current at dispatch time); the replay reads the
    LIVE label table — the working store — so a human's label correction corrects the replay,
    which is the point of replaying. A replay can therefore legitimately partition
    accepted/unresolved differently than the original run when the label has since changed."""
    roster_by_band, roster_recs = {}, {}
    try:
        br = SS.band_rosters_for_district(did)
        if br:
            roster_by_band = {b: list(m.get("schools") or []) for b, m in br.items()
                              if isinstance(m, dict) and not b.startswith("_")}
            # #693/#721: the slot spine WITH ids — the roster-anchored identity resolver's input
            # (resolve_school_identity). Same source, richer grain; names-only roster_by_band
            # stays for #707's N=1 resolution.
            roster_recs = SS.roster_recs_of(br)
    except Exception as e:  # noqa: BLE001 — advisory context: no roster ⇒ no N=1 resolution
        print(f"[consensus-context] roster lookup failed for {did} "
              f"({type(e).__name__}: {str(e)[:80]}) — N=1/identity resolution disabled", flush=True)
    return {"labels_by_rec": labels_by_rec or {}, "roster_by_band": roster_by_band,
            "roster_recs": roster_recs}


def _rep_consensus_context(ctx: dict, rec_key: str) -> dict:
    """The per-rep slice consensus_school_facts takes: band_grain iff THIS record's human label is
    district_hub_by_band (band referents are that label's expected grain, #707)."""
    if not ctx:
        return None
    return {"band_grain": (ctx.get("labels_by_rec") or {}).get(rec_key) == "district_hub_by_band",
            "roster_by_band": ctx.get("roster_by_band") or {},
            "roster_recs": ctx.get("roster_recs") or {}}


def transient_voter_failures(receipt: dict) -> list:
    """Council Lab inputs from a Stage 7 district receipt, run receipt or district result."""
    districts = receipt.get("districts")
    rows = districts.values() if districts is not None else [receipt.get("district", receipt)]
    return [case for pd in rows for case in pd.get("transient_voter_failures", [])]


class VoterBreaker:
    """Count distinct pages per voter across this run, not representations or consecutive errors."""
    def __init__(self):
        self.limit = CFG.load("budget")["caps"]["stage7_max_transient_pages_per_voter"]
        self.pages = {}

    def record(self, pd, rg, call, res):
        model = call["model"]
        degraded = council_degraded([call])
        if not degraded or degraded["kinds"].get(model) != MF.DEGRADED_TRANSIENT:
            return False
        did, key = pd["district_id"], rg["rec_key"]
        pd.setdefault("transient_voter_failures", []).append({
            "district_id": did, "rec_key": key, "file": rg["file"], "kind": rg["kind"],
            "model": model, "error_class": res.error_class, "error_code": res.error_code,
            "attempts": 1 + res.transient_retries})
        pages = self.pages.setdefault(model, set())
        pages.add((did, key))
        if len(pages) >= self.limit:
            pd["halted"] = f"Voter {model} failed transiently on {len(pages)} distinct pages"
        return True


def _run_district(did: str, name: str, rep_groups: list, councils: dict, ddir, use_judge: bool,
                  early_exit_bands=None, ms_params: dict = None, ctx: dict = None, breaker=None) -> dict:
    """Run the full council over ONE district's reps and return its result dict (reps + per-model
    call detail, pooled accepted/unresolved facts, modal bands, telemetry). All the paid calls for a
    district happen here so the caller can persist it as a unit."""
    pd = {"district_id": did, "name": name, "reps": [], "accepted": [], "unresolved": [],
          "n_reps": 0, "n_judged": 0}
    breaker = breaker or VoterBreaker()
    n_total = len(rep_groups)
    for i, rg in enumerate(rep_groups, 1):
        # Per-rep isolation (#173): a rep that can't be READ (unreadable/relocated file) or whose
        # processing throws must not kill the district — record it as a failed rep and move on, so the
        # district's OTHER reps still extract (the Marshall harvest_slice case: one bad rep of many).
        # `calls` is seeded BEFORE the try so any voter calls that already SUCCEEDED (and were billed)
        # before a later step raised are preserved in the failure record, not discarded (#184). The
        # rep-group unpack is INSIDE the try so a malformed rep-group is isolated here at the rep level,
        # not left to escape and strand the whole district (#185). BillingAuthError still propagates.
        calls: list = []
        try:
            rec_key, file, kind, cid = rg["rec_key"], rg["file"], rg["kind"], rg["council_id"]
            content = resolve_content(ddir, rec_key, file, kind)
            cfg = councils.get(cid) or {}
            model_rows = {}
            transient = False
            for model in rg["voters"]:
                res = _call(model, rg["prompt_ids"][model], kind, content)
                facts = PARSE.parse_schedules(res.content) if res.ok else []
                model_rows[model] = facts
                calls.append(_call_record(model, "voter", res, facts))
                if breaker.record(pd, rg, calls[-1], res):
                    transient = True
                    if pd.get("halted"):
                        # Use the failed-rep path to retain every billed call, then stop immediately.
                        raise RuntimeError(pd["halted"])

            rep_ctx = _rep_consensus_context(ctx, rec_key)   # #707: label + roster resolution
            accepted, unresolved = AGG.consensus_school_facts(model_rows, context=rep_ctx)
            judged = False
            escalate = transient and any(c["ok"] for c in calls)  # [] is an answer; two failures aren't
            judge_requested = use_judge and (escalate or unresolved) and cfg.get("judge")
            if judge_requested and (escalate or any(AGG.judge_can_resolve(u) for u in unresolved)):
                jmodel = cfg["judge"]
                jres = _call(jmodel, P6.select_prompt_id(cfg, jmodel), kind, content)
                jfacts = PARSE.parse_schedules(jres.content) if jres.ok else []
                calls.append(_call_record(jmodel, "judge", jres, jfacts))
                accepted, unresolved = AGG.consensus_school_facts(model_rows, {jmodel: jfacts},
                                                                  context=rep_ctx)
                judged = True
        except HALTING_EXCEPTIONS:
            raise                       # halt — every later paid call fails identically (#173/#189)
        except Exception as e:          # noqa: BLE001 — a bad rep must not lose the whole district
            # #804: `calls` is appended as the voters run, so at the throw it may already hold a
            # context-refused/truncated voter — the two facts are not mutually exclusive (a rep can
            # both have a lost voter AND have thrown later). Without the marker here, the receipt
            # records an ordinary processing miss and the degraded_reps rollup under-counts; the
            # replay would re-derive it, but live and replay must not disagree about what a rep was.
            failed = {"rec_key": rg.get("rec_key"), "file": rg.get("file"),
                      "kind": rg.get("kind"), "council_id": rg.get("council_id"),
                      "judged": False, "calls": calls, "accepted": [], "unresolved": [],
                      "error": f"{type(e).__name__}: {e}"}
            deg = council_degraded(calls)
            if deg:
                failed["council_degraded"] = deg
            # #847: a rep that threw BEFORE its overflow could be assessed is exactly what the
            # tri-state's third arm is for. Set it explicitly so it counts as un-assessable rather
            # than vanishing from all three arms. (An assessment that did happen before the throw
            # is not recoverable here — content may never have resolved.)
            failed["overflow"] = None
            _stamp_degraded_kind(failed)      # #822/#849: ONE fold, same as the success path
            pd["reps"].append(failed)
            pd["n_reps"] += 1
            if pd.get("halted"):
                break
            print(f"  [rep {i}/{n_total}] {did} {str(rg.get('file', ''))[:28]:28s} "
                  f"({rg.get('kind')}->{rg.get('council_id')})  "
                  f"⚠ SKIPPED — {type(e).__name__}: {str(e)[:80]}"
                  + (f"  ⚠ COUNCIL-DEGRADED ({', '.join(deg['models'])})" if deg else ""),
                  flush=True)
            continue

        for f in accepted:      # provenance: the rep each fact came from (consensus runs per rep)
            f["rec_key"], f["source_file"] = rec_key, file
        for u in unresolved:
            u["rec_key"], u["source_file"] = rec_key, file

        rep_out = {"rec_key": rec_key, "file": file, "kind": kind, "council_id": cid,
                   "judged": judged, "calls": calls,
                   "accepted": accepted, "unresolved": unresolved}
        if judge_requested and not judged:
            rep_out["judge_skipped"] = JUDGE_SKIPPED_NO_RESOLVABLE_ROWS
        degraded = council_degraded(calls)
        if degraded:
            rep_out["council_degraded"] = degraded       # #709: receipt-visible, ≠ barren
        # #822: overflow is a fact about the DISPATCH decision, not about any call that was made,
        # so it stands beside `council_degraded` rather than inside it. `degraded_kind` is the ONE
        # field a consumer reads to ask "how was this rep degraded, worst-first" — folded through
        # `strongest_kind`, never by re-expressing the precedence here (#810).
        # #710: facts read, none attributable. Recorded on the rep so `detect_requests` can stop the
        # alternate-rep ladder instead of buying another rung against a document-level defect.
        _all_facts = [fa for c in calls for fa in (c.get("facts") or [])]
        if PARSE.nameless_yield(_all_facts):
            rep_out["nameless_yield"] = True
        rep_out["overflow"] = _content_overflow(cfg, kind, content, explain=rep_out)
        _stamp_degraded_kind(rep_out)
        pd["reps"].append(rep_out)
        pd["accepted"].extend(accepted)
        pd["unresolved"].extend(unresolved)
        pd["n_reps"] += 1
        pd["n_judged"] += 1 if judged else 0

        # Per-rep progress line (Ian, 2026-07-03): inside a big district (Baldwin = 12 reps) the
        # [done] line can be many silent minutes away — if a run snags, the last [rep] line says
        # exactly where. Pure print; the durability/resume boundary stays the district.
        rep_cost = sum((c["cost_usd"] or 0.0) for c in calls)
        rep_errs = sum(1 for c in calls if not c["ok"])
        rep_loop = sum(1 for c in calls if c.get("degenerate_repetition"))
        rep_trunc = sum(1 for c in calls if c.get("ok") and c.get("finish_reason") == "length"
                        and not c.get("degenerate_repetition"))
        line = (f"  [rep {i}/{n_total}] {did} {file[:28]:28s} ({kind}->{cid}) "
                f"acc={len(accepted)} unres={len(unresolved)}"
                f"{' judged' if judged else ''} err={rep_errs} ${rep_cost:.4f}")
        if rep_loop:
            line += f"  ⚠ {rep_loop} REPETITION-LOOP"
        if rep_trunc:
            line += f"  ⚠ {rep_trunc} TRUNCATED"
        if degraded:
            kinds = degraded.get("kinds") or {}
            line += ("  ⚠ COUNCIL-DEGRADED (" + ", ".join(
                f"{m}:{kinds.get(m, MF.DEGRADED_REFUSED)}" for m in degraded["models"]) + ")")
        print(line, flush=True)

        # #120 mode-stability early-exit (district-grain): once EVERY fillable target band's running
        # mode is stable, the remaining reps are pure spend — stop, and record them as SKIPPED
        # receipts (a separate list, never in `reps`: a skipped rep must not read as barren to the
        # request loop, and it stays dispatchable via 7->6 if a human distrusts the value at gate@8).
        if (i < n_total and ms_params and ms_params.get("enabled")
                and _bands_mode_stable(pd["accepted"], early_exit_bands, ms_params)):
            skipped = [{"rec_key": rg2.get("rec_key"), "file": rg2.get("file"),
                        "kind": rg2.get("kind"), "council_id": rg2.get("council_id"),
                        "reason": "mode_stable"} for rg2 in rep_groups[i:]]
            pd["skipped_reps"] = skipped
            pd["early_exit"] = {"reason": "mode_stable", "after_rep": i,
                                "n_reps_skipped": len(skipped),
                                "stable_bands": sorted(early_exit_bands),
                                "params": {k: ms_params.get(k) for k in ("window", "min_n", "min_share")}}
            print(f"  [rep {i}/{n_total}] {did} — mode stable on "
                  f"{'/'.join(sorted(early_exit_bands))}; skipping {len(skipped)} remaining rep(s) "
                  f"(#120)", flush=True)
            break

    # Post-loop aggregation is guarded too (#183): a bug in band-modeling must not discard the reps
    # that already ran and were billed. On failure, keep the reps + telemetry (so the district still
    # persists and its spend is recorded) and mark the district errored with empty bands.
    try:
        pd["bands"] = AGG.district_bands_from_facts(pd["accepted"])
    except Exception as e:  # noqa: BLE001 — an aggregation bug must not lose already-billed reps (#183)
        pd["bands"], pd["error"] = {}, f"district_bands: {type(e).__name__}: {e}"
        print(f"  [district {did}] ⚠ band aggregation failed — {type(e).__name__}: {str(e)[:80]} "
              f"(reps preserved)", flush=True)
    pd["telemetry"] = _rollup_tel(pd["reps"])
    return pd


def _content_n_times(kind: str, content) -> "int | None":
    """The clock-time count of a TEXT rep's resolved content — the SAME signal Stage 5 stores as
    `representation.n_times` (`build_signals.time_positions`), recomputed here from exactly what we're
    about to send, so #180 sizing needs no handoff plumbing (n_times isn't carried through freeze).
    Image reps (content is a data/URL) can't be counted → None → the 16k floor + the #169 retry."""
    return len(BS.time_positions(content)) if kind == "text" and isinstance(content, str) else None


def _content_overflow(cfg: dict, kind: str, content, *, explain: dict = None) -> "bool | None":
    """#822 — will this rep be refused or need more output than we can request? `None` is
    un-assessable (an image rep has no countable times), never False.

    Recomputed from the RESOLVED CONTENT rather than read back off the frozen rep, so this is a real
    second observation of the same property and not a tautology: Stage 6 measured the DB's
    `representation` row at dispatch, Stage 7 measures the bytes actually in hand. The shared
    function they both call lives in `common.model_families` (P4), so the two can disagree only if
    the content genuinely differs from what was signalled — which is itself worth knowing."""
    n_times = _content_n_times(kind, content)
    n_chars = len(content) if isinstance(content, str) else None
    # #846: the system prompt is prompt-side context too. Same helper Stage 6 uses at dispatch, so
    # the two sites construct the estimator's INPUTS identically — not merely share its body.
    return MF.rep_overflow(cfg, n_chars, n_times, kind=kind or "text",
                           system_chars=PKG6.system_prompt_chars(cfg), explain=explain)


def _call(model: str, prompt_id: str, kind: str, content, *, extra_body: dict = None) -> "OR.CallResult":
    body = R6.build_request({"model": model, "prompt_id": prompt_id, "kind": kind}, content)
    # #180: pre-size max_tokens from the roster (via the rep's time count) so a big table is sized
    # right on the FIRST call — no truncate-then-retry double prompt-charge. Retry stays the backstop.
    # `extra_body` (provider pin / seed) is the Council Lab's (#1132); Stage 7 never passes it, and the
    # kwarg is only forwarded when given, so the production call is unchanged.
    return OR.call(body, max_tokens=OR.size_max_tokens(_content_n_times(kind, content)),
                   **({"extra_body": extra_body} if extra_body else {}))


def _call_record(model: str, role: str, res, facts: list) -> dict:
    """One model call's audit row for the receipt/gate@7 — telemetry + what it read (no raw content).
    `finish_reason == "length"` marks a TRUNCATED reply: the salvage parser keeps whatever parsed,
    and what was lost is NOT knowable from here (a dropped tail and a repetition loop both present
    this way — #812/#814), so downstream states the fact, never the shape. Surfaced through the
    telemetry rollup + progress line. `error_kind` rides along (#709): 'context' is the structural
    voter-dropout the degraded marker reads."""
    # #812: a repetition LOOP is classified from the RAW reply, then the identical rows are dropped
    # — so `n_facts` and the stored `facts` mean "distinct schedules read", never "rows the model
    # emitted". Stroudsburg's 420-row `MCTI` loop recorded as a 420-fact extraction; it is 1.
    # #818: the RAW emitted-row count always rides the record — it is the ground-truth quantity the
    # #794 measurement was built on and the one #795's estimator would need; without it, every
    # sub-threshold duplicate case (the 7-identical-row call) becomes unrecoverable from the receipt.
    loop = PARSE.degenerate_repetition(facts)
    n_rows_raw = len(facts)
    facts = PARSE.dedupe_identical(facts)
    return {"model": model, "role": role, "ok": res.ok, "error": res.error,
            "error_kind": res.error_kind, "n_facts": len(facts), "n_rows_raw": n_rows_raw,
            **({"degenerate_repetition": loop} if loop else {}),
            "facts": facts, "prompt_tokens": res.prompt_tokens,
            "completion_tokens": res.completion_tokens, "cost_usd": res.cost_usd,
            "latency_ms": res.latency_ms, "finish_reason": res.finish_reason,
            "generation_id": res.generation_id, "truncation_retried": res.truncation_retried,
            # #711: a silent retry is its own auditability problem — the count rides the record so
            # the receipt shows a rung that survived provider weather rather than evidence.
            **({"transient_retries": res.transient_retries} if res.transient_retries else {}),
            "max_tokens_sent": res.max_tokens_sent}


def _model_dead(c: dict) -> bool:
    """A failed call whose model does not exist / has no endpoints. Reads the stored `error_kind`, and
    — for receipts written before #1121, which stored these 404s as 'transient' (or no kind) — the
    SAME base-layer predicate on the error text (#1155), so the #716 replay marks them too."""
    if c.get("ok"):
        return False
    return c.get("error_kind") == "model_unavailable" or (
        c.get("error_kind") in (None, "transient") and MF.is_model_unavailable(None, c.get("error")))


def council_degraded(calls: list) -> "dict | None":
    """#709/#793 (REQ-174): did a VOTER's call leave some or all of this rep's read incomplete
    for REQ-056 cross-family consensus?

      • `model_unavailable` — a voter's model does not exist / has no endpoints (#1121, #1122):
        it never read the document. A dead JUDGE is marked `judge_unavailable` (its unresolved
        rows were never adjudicated).
      • `transient_failure` — the final voter call failed with a transient error (#1145).
      • `context_refused`  — the call was refused pre-flight or 400'd (ok=False). Zero facts.
      • `window_truncated` — the call SUCCEEDED with `finish_reason == 'length'` (#793). The reply
        was cut mid-flight, so what parsed is not known to be all of it. Because #169 already
        retries a truncated reply whenever headroom remains (and keeps the retry's content), a
        `length` finish on the FINAL result means every available token was spent — this is the
        terminal state, not a transient one.
      • `degenerate_repetition` — the reply was one row repeated (#812). Outranks the truncation
        that usually stops it, and needs no truncation to occur (#814).

    Returns {models, reasons, kinds} or None. Reads the stored error kind, with positive
    transient/context text fallbacks for legacy calls, and `finish_reason`, so the #716 replay
    derives the SAME marker from receipts written
    before any of this existed (Memphis 3004896917ca and Orange 0e1bf02c3ea6 for the refusal;
    Baldwin 0100270 and Stroudsburg 4222860 for the truncation) at zero spend.

    A degraded rep's facts are evidence about the COUNCIL, never about the document: a zero is
    not "the document was empty", and a partial is not "that was the whole roster"."""
    found: dict = {}     # model -> {kind: reason}; precedence resolved ONCE, at the end
    for c in calls or []:
        if c.get("role") == "judge":
            # #1122: a judge never carries consensus, so only a DEAD one (404 / no endpoints, #1121)
            # is marked — its unresolved rows were never adjudicated, which is not "nothing found".
            if _model_dead(c):
                found.setdefault(c.get("model"), {})[MF.DEGRADED_JUDGE_UNAVAILABLE] = (
                    c.get("error") or "judge model unavailable")
            continue
        if c.get("role") != "voter":
            continue
        model, err = c.get("model"), (c.get("error") or "").lower()
        seen = found.setdefault(model, {})
        if not c.get("ok"):
            # #802: a PRESENT error_kind is authoritative in both directions — the text markers are
            # the fallback for legacy receipts only. Provider error strings routinely echo window
            # metadata, so letting the text override a correct 'transient' would re-route a URL
            # that genuinely timed out.
            ek = c.get("error_kind")
            if _model_dead(c):
                seen[MF.DEGRADED_UNAVAILABLE] = c.get("error") or "model unavailable"
            elif MF.is_transient_failure(ek, c.get("error"), OR.CONTEXT_ERROR_MARKERS):
                seen[MF.DEGRADED_TRANSIENT] = c.get("error") or "transient provider failure"
            elif (ek == "context") if ek else any(m in err for m in OR.CONTEXT_ERROR_MARKERS):
                seen[MF.DEGRADED_REFUSED] = c.get("error") or "context refusal"
        # #812: checked without an `ok` gate. NOT because live errored calls carry salvaged facts
        # — they don't: run_council parses only `if res.ok`, so a failed call records facts=[] and
        # this check is a harmless no-op on it (#817 corrected the earlier claim here). The
        # ungated form is for CALL RECORDS AS DATA: the stored marker or raw stored facts decide,
        # so any receipt row that DOES carry looped facts (whatever wrote it) classifies
        # identically on the #716 replay at zero spend (the same fallback shape as #802's
        # error_kind). #820: the reason states the counts and nothing more — Stroudsburg's loops
        # are 2-distinct and their surviving rows DID enter consensus, so "no usable read" was
        # the same assert-an-unverified-shape error the truncation wording just shed.
        loop = c.get("degenerate_repetition") or PARSE.degenerate_repetition(c.get("facts") or [])
        if loop:
            seen[MF.DEGRADED_LOOPED] = (
                f"reply was a repetition loop ({loop['n_rows']} rows, {loop['n_distinct']} "
                f"distinct) — row volume is the loop's, not the document's")
        # #816: truncation stays gated on `ok` — the mid-stream-error path returns ok=False with
        # `finish_reason` still populated, so an ungated check would mint DEGRADED_TRUNCATED from
        # a transiently-errored call and re-route a URL that genuinely timed out (the exact #802
        # shape, one field over).
        if c.get("ok") and c.get("finish_reason") == "length":
            seen[MF.DEGRADED_TRUNCATED] = (
                f"reply truncated at the window ({c.get('completion_tokens') or '?'} completion "
                f"tokens, {c.get('n_facts') or 0} distinct fact(s) kept) — the read is incomplete")
    # #810: ONE precedence rule, in the base layer, applied here rather than re-expressed as
    # overwrite-guards inline. A model in several states reports its strongest.
    hit, kinds = {}, {}
    for model, seen in found.items():
        if not seen:
            continue
        k = MF.strongest_kind(seen.keys())
        hit[model], kinds[model] = seen[k], k
    if not hit:
        return None
    return {"models": sorted(hit), "reasons": hit, "kinds": kinds}


def _stamp_degraded_kind(rep: dict) -> None:
    """Set/clear `rep['degraded_kind']` from BOTH degradation sources via the ONE base-layer fold
    (`MF.rep_degraded_kinds` + `strongest_kind`). Called by the live success path, the live failure
    path, and the #716 replay — #843/#845/#847 were three hand-written copies of this disagreeing."""
    kinds = MF.rep_degraded_kinds(rep)
    if kinds:
        rep["degraded_kind"] = MF.strongest_kind(kinds)
    else:
        rep.pop("degraded_kind", None)


def _rollup_tel(reps: list) -> dict:
    """Sum per-call telemetry across a set of reps (per-district or global)."""
    t = {"calls": 0, "judge_calls": 0, "errors": 0, "rep_errors": 0, "truncated": 0,
         "truncation_retries": 0, "degraded_reps": 0, "truncated_caps": [], "looped": 0,
         "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0,
         # #822: the per-kind split behind `degraded_reps`, plus the tri-state's third arm. An
         # un-assessable rep is NOT a clean one — counting it as such is how the vision tier
         # reported clean while being unmeasured — so it gets its own line, never a fold into zero.
         "degraded_kinds": {}, "overflow_reps": 0, "overflow_unassessable": 0,
         # #711: attempts that survived a transient provider error, and #710: reps whose facts were
         # ALL nameless (a document-level defect no other representation can fix).
         "transient_retries": 0, "nameless_yield_reps": 0}
    caps = set()
    for rep in reps:
        if rep.get("council_degraded") or rep.get("degraded_kind"):
            t["degraded_reps"] += 1       # #709: structurally un-votable, ≠ zero-yield
        if rep.get("degraded_kind"):
            k = rep["degraded_kind"]
            t["degraded_kinds"][k] = t["degraded_kinds"].get(k, 0) + 1
        if rep.get("nameless_yield"):
            t["nameless_yield_reps"] += 1
        if rep.get("overflow") is True and rep.get("overflow_reason") != MF.DEGRADED_REFUSED:
            t["overflow_reps"] += 1
        elif rep.get("overflow") is None and "overflow" in rep:
            t["overflow_unassessable"] += 1
        if rep.get("error"):        # a rep that couldn't be read/processed at all (#173) — no calls
            t["errors"] += 1
            t["rep_errors"] += 1
        for c in rep["calls"]:
            if c.get("truncation_retried"):
                t["truncation_retries"] += 1
            t["transient_retries"] += c.get("transient_retries") or 0
            t["calls"] += 1
            # .get: the live path (_call_record) always writes these, but the #716 replay now
            # derives its rollup from STORED call records (#843), and a receipt need not carry
            # every telemetry key to be a valid audit trail of who said what.
            t["prompt_tokens"] += c.get("prompt_tokens") or 0
            t["completion_tokens"] += c.get("completion_tokens") or 0
            t["cost_usd"] += (c.get("cost_usd") or 0.0)
            if not c.get("ok", True):
                t["errors"] += 1
            # #815: the same loop-outranks-truncation precedence the classifier applies — a
            # looped call counts LOOPED even when the ceiling stopped it, so the operator line
            # never says "truncated, check tail loss" about a loop (document size is not the
            # problem). Same stored-marker-else-derive fallback as council_degraded.
            if c.get("degenerate_repetition") or PARSE.degenerate_repetition(c.get("facts") or []):
                t["looped"] += 1
            elif c.get("ok") and c.get("finish_reason") == "length":
                # ok-gated for the same reason as the classifier (#816): the mid-stream-error path
                # leaves finish_reason populated on a transiently-errored call
                t["truncated"] += 1
                # #801: the ceiling that mattered is per-CALL now (mistral-small caps at 16,384
                # while the global constant says 32,000) — collect the real ones for the run line.
                # 0 = a legacy record without the field; skip rather than report a lie.
                if c.get("max_tokens_sent"):
                    caps.add(c["max_tokens_sent"])
            if c.get("role") == "judge":
                t["judge_calls"] += 1
    t["truncated_caps"] = sorted(caps)
    return t


def _check_image_councils(doc: dict) -> None:
    """Refuse a frozen handoff whose image-kind reps route to a council with a non-vision-capable
    member (#138 / #82 recurrence guard). The `councils.validate()` vision guard runs only at
    config-LOAD — a frozen handoff EMBEDS its configs, so a pre-swap doc still carries the dead
    text-only image judge and would 404 every judge call while paying for the voters. Scoped to the
    image hazard only (text councils validate at freeze time; test fixtures with synthetic text
    models stay valid). Raises ValueError naming the blind model(s) — re-freeze under current configs."""
    councils = doc.get("councils") or {}
    blind = {}
    for d in doc.get("districts", []):
        for rec in d.get("records", []):
            for rep in rec.get("reps", []):
                if not CONTENT.is_image_kind(rep.get("kind")):
                    continue
                for cid in rep.get("councils", []):
                    cfg = councils.get(cid) or {}
                    for m in list(cfg.get("voters") or []) + [cfg.get("judge")]:
                        if m and not MF.is_vision_capable(m):
                            blind.setdefault(cid, set()).add(m)
    if blind:
        detail = "; ".join(f"council '{cid}': {sorted(ms)}" for cid, ms in sorted(blind.items()))
        raise ValueError(
            f"frozen handoff routes image reps to non-vision-capable model(s) — {detail}. "
            f"Every call would 404 ('No endpoints found that support image input', #82). "
            f"Re-freeze the dispatch under the current council configs instead of re-running this doc.")


def _liveness_councils(by_district: dict, done: set, councils: dict, use_judge: bool) -> dict:
    """The council members this run would actually CALL (#1161): only councils reachable from districts
    not already done under `resume`, and the judge only when `use_judge`."""
    out = {}
    for did, groups in by_district.items():
        if did in done:
            continue
        for rg in groups:
            cid = rg["council_id"]
            entry = out.setdefault(cid, {"voters": [], "judge": None})
            entry["voters"] = sorted(set(entry["voters"]) | set(rg["voters"]))
            if use_judge:
                entry["judge"] = (councils.get(cid) or {}).get("judge")
    return out


def run_council_streaming(doc: dict, *, use_judge: bool = True, persist: bool = False,
                          gt_data: dict = None, created_by: str = "auto:stage7", resume: bool = True,
                          on_district=None) -> dict:
    """The DURABLE, RESUMABLE run: process ONE district at a time and, if `persist`, commit it
    immediately (its extraction + school_fact rows + state_event + a per-district receipt) before
    the next — so a crash / network drop / OpenRouter outage at district N keeps districts 1..N-1
    and a re-run skips them (`resume` — query `extraction` for this handoff_hash). Streams a
    per-district progress line (+ a mini GT scorecard when `gt_data` is given). Returns the
    THIS-SESSION results (skipped districts are already durable in the DB, not re-collected)."""
    _check_image_councils(doc)      # #82-recurrence guard: fail BEFORE any paid call or key check
    councils = doc.get("councils") or {}
    by_district = _group_reps_by_district(R6.plan_requests(doc))
    ddirs = district_dirs(by_district.keys())
    _require_key()
    hh = doc.get("handoff_hash")

    done = set()
    if persist:
        gdb.init_precious_schema()
        if resume:
            done = _already_extracted(hh)
    # #1120/#1161: a delisted model 404s every call — refuse pre-spend, but only for councils the run
    # would actually call (districts already done under `resume` are skipped; the judge only if used).
    used = _liveness_councils(by_district, done, councils, use_judge)
    catalog = MC.load_catalog(None)
    catalog_check = MC.check_catalog_liveness(used, catalog=catalog)
    entries, ids = CP.council_prices(catalog, used)
    observed_at = M7.utcnow()

    # REQ-051 budget governor: seed from DURABLE recorded spend (so a resumed run continues under the
    # SAME ceiling) when persisting; else count only this session. A null cap disables its dimension.
    # #147: the three REQ-051 ceilings share ONE spend definition. This-run per-district spend seeds
    # both the per-district ceiling AND the run ceiling (run total = sum of the per-district dict —
    # never a separate query that could define "spend" differently).
    this_run = _spend_by_district(handoff_hash=hh) if persist else None
    gov = BUD.BudgetGovernor(BUD.load_budget(),
                             run_spent=sum(this_run.values()) if this_run else 0.0,
                             district_spent=this_run,
                             district_total_spent=(_spend_by_district(district_ids=by_district.keys())
                                                   if persist else None))
    try:
        cost_model = COST6.load_cost_model()
    except Exception:  # noqa: BLE001 — estimate is advisory (see _estimate_district_cost)
        cost_model = None

    run_kind = doc.get("run_kind") or "production"    # #148: probes (image_handoff_variant) stamp this
    # #662: a run against a BENCHMARK dispatch (#618) is never production, whatever #148's own axis
    # says. Without this, persist_run_session (below) writes run_kind='production' for every benchmark
    # harness run — which is exactly the mislabel #662's migration existed to correct retroactively.
    # Stamping it correctly HERE means a second benchmark batch/dispatch (#618/2c made this possible;
    # #620/mobility-property-2 is the point of building it) never needs that migration re-run. `probe`
    # takes precedence when both are true — #148's axis answers a narrower, more specific question
    # (which council variant) than #618's (production vs. benchmark harness), and #148 predates #618.
    if run_kind == "production" and BM.is_benchmark_dispatch(doc):
        run_kind = BM.RUN_KIND_BENCHMARK
    ms_params = load_mode_stability()
    ms_targets = (_drop_benchmark_provenance_districts(
                      _early_exit_targets(by_district.keys()), by_district)
                  if _early_exit_enabled(doc, run_kind, gt_data, ms_params) else {})
    results = {"handoff_hash": hh, "run_kind": run_kind, "catalog_check": catalog_check,   # #1159
               "districts": {}}
    if persist and any("pricing" in entry for entry in entries.values()):
        try:
            with gdb.session_scope() as s:
                CP.warn(s, results, entries, ids)
        except Exception:
            CP.log.exception("Price check session failed")
    breaker = VoterBreaker()
    for did in sorted(by_district):
        if did in done:
            print(f"[skip]  {did} — already extracted for handoff {hh}", flush=True)
            continue
        est = _estimate_district_cost(by_district[did], councils, cost_model)
        if gov.run_would_exceed(est):
            print(f"[budget] run cap ${gov.budget.per_run_usd:.2f} reached "
                  f"(spent ${gov.run_spent:.4f}, est +${est:.4f}) — HALTING before {did}", flush=True)
            break
        if gov.district_would_exceed(did, est):
            print(f"[budget] district {did} per-run cap ${gov.budget.per_district_usd:.2f} would be "
                  f"exceeded (spent ${gov.district_spent.get(did, 0.0):.4f}, est +${est:.4f}) — SKIPPING",
                  flush=True)
            continue
        if gov.district_total_would_exceed(did, est):
            print(f"[budget] district {did} TOTAL acquisition cap ${gov.budget.per_district_total_usd:.2f} "
                  f"would be exceeded (cumulative ${gov.district_total_spent.get(did, 0.0):.4f}, "
                  f"est +${est:.4f}) — SKIPPING", flush=True)
            continue
        # Per-district isolation (#173): the per-rep guard in _run_district already recovers a bad
        # rep, so this is the batch-level backstop — any OTHER unexpected failure computing a district
        # (a malformed rep group, an aggregation bug) is recorded and the batch moves on, rather than
        # aborting every remaining district (the original #122 symptom: 1 bad rep stranded 16→18).
        # BillingAuthError / SystemExit / KeyboardInterrupt still halt — they're not per-district.
        try:
            labels_by_rec = {r.get("rec_key"): r.get("label")
                             for d in (doc.get("districts") or []) if d.get("district_id") == did
                             for r in (d.get("records") or [])}
            pd = _run_district(did, _district_name(doc, did), by_district[did], councils,
                               ddirs.get(did), use_judge, breaker=breaker,
                               early_exit_bands=ms_targets.get(did), ms_params=ms_params,
                               ctx=consensus_context_for_district(did, labels_by_rec))
        except HALTING_EXCEPTIONS:
            raise                       # halt — never degrade a billing/auth failure to a skip (#189)
        except Exception as e:  # noqa: BLE001
            print(f"[fail]  {did} — {type(e).__name__}: {str(e)[:120]} — SKIPPING (batch continues)",
                  flush=True)
            results.setdefault("failed", []).append(
                {"district_id": did, "error": f"{type(e).__name__}: {e}"})
            continue
        pd["state"] = _district_state(doc, did)   # onto pd BEFORE receipt/persist (#165)
        gov.record(did, (pd.get("telemetry") or {}).get("cost_usd", 0.0))
        results["districts"][did] = pd
        if persist:
            flags = results.get("price_flags")
            rp, payload = district_receipt(pd, hh, catalog_check, flags)
            with gdb.session_scope() as s:
                persist_run_session(s, {"handoff_hash": hh, "run_kind": run_kind,
                                        "catalog_check": catalog_check, "districts": {did: pd},
                                        "receipt_json": json.dumps(payload)},
                                    created_by=created_by, receipt_path=rp)
                # Request-more-evidence, same txn — PRODUCTION only (#148 review): the console's
                # pending counts + detail cards are district-scoped across all handoffs, so a probe's
                # directives would surface as reviewable production work (and an approved one could be
                # swept into a paid follow-up). A probe is a measurement, never a remedy driver.
                if run_kind == "production" and not pd.get("halted"):
                    # ONE closing-argument load serves both calls (#703 review): detect + withdraw
                    # both need the district's slot view, same txn — share the cache dict.
                    ca_cache: dict = {}
                    detect_and_persist_requests(s, pd, hh, ca_cache=ca_cache)
                    # #233, same txn: this round's facts may have satisfied EARLIER rounds' still-open
                    # directives — retire them so the gate@7 queue reflects the cumulative truth.
                    withdraw_satisfied_requests(s, did, ca_cache=ca_cache)
                # Only the last successful district can acknowledge the full run's prices.
                if entries and not pd.get("halted") and results["districts"].keys() == by_district.keys() - done:
                    CP.record_prices(s, entries, ids, observed_at)
            write_district_receipt(pd, hh, path=rp, catalog_check=catalog_check, price_flags=flags)
        if pd.get("halted"):
            raise SystemExit(pd["halted"])  # console control halt, AFTER the spend transaction commits and the receipt is published
        _print_district_progress(did, pd, gt_data)
        if on_district:
            on_district(did, pd)

    if persist:
        try:   # refresh the git-swept backup ONCE at the end (per-district would re-dump 24×)
            with gdb.session_scope() as s:
                DS.export_status(s)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] district_status.json backup refresh failed ({type(e).__name__}: {e})")

    results["telemetry"] = _rollup_tel(
        [rep for pd in results["districts"].values() for rep in pd["reps"]])
    return results


def _pick_png(capture_dir: Path, *, preferred: str = "raster_p-1.png"):
    """The best in-store PNG for a capture — `raster_p-1.png` (Stage-4's rasterized-PDF-page
    rep) if present, else any other `.png` (e.g. a native image capture's `original.png`).
    Deliberately PNG-only: never `.webp`/`.jpg`/`.jpeg` (Ian, 2026-07-03 — the pipeline doesn't
    produce webp; jpg/jpeg-only captures are excluded from the image pathway, not converted)."""
    pref = capture_dir / preferred
    if pref.exists():
        return pref.name
    pngs = sorted(capture_dir.glob("*.png")) if capture_dir.exists() else []
    return pngs[0].name if pngs else None


def image_handoff_variant(doc: dict, *, council_id: str = "image") -> dict:
    """Rewrite a text handoff so each record routes its best in-store PNG (`_pick_png` — Stage 4's
    rasterized page, or a native PNG capture) to the VISION `image` council — a text-vs-vision
    comparison on the SAME documents. Records with no PNG on disk (jpg/jpeg/webp-only captures)
    are dropped, never converted. NOT a production dispatch (it bypasses release/routing) — a
    controlled probe of the vision path; a real image dispatch comes from routing on
    `visual_text_gap`/`needs_vision`."""
    import copy
    v = copy.deepcopy(doc)
    v.setdefault("councils", {})[council_id] = C6.load_configs()[council_id]
    ddirs = district_dirs({d["district_id"] for d in v["districts"]})
    kept = []
    for d in v["districts"]:
        ddir = ddirs.get(d["district_id"])
        recs = []
        for rec in d["records"]:
            h = _probe_capture_hash(rec["rec_key"])
            if h is None:
                continue
            capdir = (paths.RAW_CAPTURES / ddir / "captures" / h) if ddir else None
            png = _pick_png(capdir) if capdir else None
            if png:
                rec = copy.deepcopy(rec)
                rec["reps"] = [{"file": png, "kind": "image", "councils": [council_id],
                                "fidelity_suspect": False, "route_reason": "image-test-override"}]
                recs.append(rec)
        if recs:
            d = copy.deepcopy(d)
            d["records"] = recs
            kept.append(d)
    v["districts"] = kept
    # Distinct handoff_hash (Ian, 2026-07-03): the variant is a materially different package
    # (different reps/council) from the text handoff it was built from — sharing the hash would
    # make run_council_streaming's resume check see the text run's extraction rows and SKIP every
    # district on the image pass, wrongly treating it as already done. Suffixed, not re-derived, so
    # the lineage (which text handoff this probe came from) stays legible in the DB/receipts.
    base_hash = v.get("handoff_hash")
    if base_hash:
        v["handoff_hash"] = f"{base_hash}-{council_id}"
    # #148: mark this as a PROBE so its extraction rows carry run_kind='probe' and stay out of the
    # gate@7 console — a first-class flag, independent of the hash suffix (which now serves only
    # resume-isolation + lineage). Any council_id, not just 'image', is a probe.
    v["run_kind"] = "probe"
    return v


def _district_name(doc: dict, did: str) -> str:
    for d in doc.get("districts", []):
        if d.get("district_id") == did:
            return d.get("name", "")
    return ""


def _district_state(doc: dict, did: str) -> str | None:
    """The district's US state from the frozen handoff entry — carried onto pd so the persist
    path's state_event doesn't write state NULL (#165: the old NULL nulled the current_state
    header for every extracted district)."""
    for d in doc.get("districts", []):
        if d.get("district_id") == did:
            return d.get("state") or None
    return None


# ---------------------------------------------------------------------------
# Slice 3 — receipt (disk) + governance persistence (DB, never the LCT DB)
# ---------------------------------------------------------------------------
def _fs_ts() -> str:
    return TU.fs_stamp()


def write_receipt(results: dict, *, root=None) -> str:
    """Write the full run — per-rep, per-model detail incl. what each model read — as the auditable
    on-disk receipt (the DB holds the queryable per-school facts; disk holds the audit trail,
    governance §1). Returns the path."""
    hh = results.get("handoff_hash") or "nohash"
    d = Path(root) if root else (paths.ACQUISITION / "extractions")
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"extraction_{hh}_{_fs_ts()}.json"
    paths.atomic_write_json(path, results)   # crash-safe (was a bare write_text — the one non-atomic receipt)
    return str(path)


def district_receipt(pd, handoff_hash, catalog_check, price_flags, root=None, path=None):
    d = Path(root) if root else (paths.ACQUISITION / "extractions")
    path = Path(path) if path else d / f"extraction_{handoff_hash or 'nohash'}_{pd['district_id']}_{_fs_ts()}.json"
    return path, {"handoff_hash": handoff_hash, "district": pd,
                  **({"price_flags": price_flags} if price_flags else {}),
                  **({"catalog_check": catalog_check} if catalog_check else {})}


def write_district_receipt(pd: dict, handoff_hash: str, *, root=None, catalog_check=None, price_flags=None, path=None) -> str:
    """One district's run as an immutable receipt (`extraction_<hash>_<did>_<ts>.json`), written the
    moment the district completes — durable independent of the rest of the batch (the streaming path).
    ALSO drops a per-district capture-dir audit receipt (REQ-164) pointing at this authoritative file."""
    path, payload = district_receipt(pd, handoff_hash, catalog_check, price_flags, root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.atomic_write_json(path, payload)
    _stage7_capture_receipt(pd, handoff_hash, path, price_flags)
    return str(path)


def _stage7_capture_receipt(pd: dict, handoff_hash: str, central_path: Path, price_flags=None) -> None:
    """Faithful per-district Stage-7 receipt into the capture dir (REQ-164), carrying the district's
    extraction detail + a pointer to the authoritative central file (acquisition/extractions/) and the
    gov DB (extraction/school_fact). Best-effort — those two ARE authoritative, so a disk hiccup is
    logged, never a failed extraction (the receipt is regenerable)."""
    try:
        RCPT.write_receipt(pd["district_id"], "", "stage7_extract", {
            "stage": 7, "stage_name": "extract", "district_id": pd["district_id"],
            "handoff_hash": handoff_hash,
            **({"price_flags": price_flags} if price_flags else {}),
            "authoritative": f"gov_db:extraction/school_fact + acquisition/extractions/{central_path.name}",
            "central_receipt": central_path.name, "district": pd})
    except Exception as e:  # noqa: BLE001 — the receipt is regenerable; never fail an extraction
        print(f"[warn] Stage 7 capture-dir receipt failed for {pd.get('district_id')} "
              f"({type(e).__name__}: {e}); regenerable from gov_db + the central receipt")


def _already_extracted(handoff_hash: str) -> set:
    """District ids already persisted for this handoff (the resume skip-set). Schema must exist."""
    with gdb.session_scope() as s:
        return {r[0] for r in s.execute(
            text("SELECT DISTINCT district_id FROM extraction WHERE handoff_hash = :h"),
            {"h": handoff_hash or ""})}


def _spend_by_district(*, handoff_hash: str = None, district_ids=None) -> dict:
    """Completed plus interrupted spend by district — the ONE seed query behind all three REQ-051
    governor ceilings (#147), so "spend" is defined once and can't drift between them.
      • `handoff_hash` — THIS run's per-district durable spend (the resume seed; the run total is its
        SUM, never a separate query). Kept consistent with `_already_extracted`'s scope.
      • `district_ids` — CUMULATIVE per-district spend across ALL handoffs (the per-district TOTAL
        acquisition ceiling — bounds a hard district's runaway spend over every follow-up round).
    Exactly one scope; `district_ids` wins if both are given. Empty `district_ids` → {} (no query)."""
    if district_ids is not None:
        ids = list(district_ids)
        if not ids:
            return {}
        where, params = "district_id = ANY(:d)", {"d": ids}
    else:
        where, params = "handoff_hash = :h", {"h": handoff_hash or ""}
    with gdb.session_scope() as s:
        rows = s.execute(text(f"""
            SELECT district_id, COALESCE(SUM(cost_usd), 0.0) FROM (
                SELECT district_id, handoff_hash, cost_usd FROM extraction
                UNION ALL
                SELECT district_id, note, CAST(fingerprints_json::jsonb ->> 'cost_usd' AS float)
                FROM state_event WHERE stage_name='extract' AND event_type='failed'
            ) spend WHERE {where} GROUP BY district_id"""), params)
        return {r[0]: float(r[1] or 0.0) for r in rows}


def _estimate_district_cost(rep_groups: list, councils: dict, cost_model) -> float:
    """Best-effort pre-run cost estimate for one district (the per-rep council estimate summed) — the
    number the governor checks BEFORE a paid district so a per-district/run cap can pre-empt rather
    than only halt after a breach. Best-effort: any estimator gap ⇒ 0.0 (the actuals-recorded run-cap
    halt is the hard guarantee), so a missing/broken cost model never blocks a legitimate run."""
    if not cost_model:
        return 0.0
    total = 0.0
    for rg in rep_groups:
        cfg = councils.get(rg["council_id"]) or {}
        try:
            total += COST6.estimate_council_cost({"n_chars": 0, "n_schools": 1}, cfg, cost_model)
        except Exception:  # noqa: BLE001 — estimate is advisory; never let it abort the run
            return 0.0
    return total


def _print_district_progress(did: str, pd: dict, gt_data: dict = None) -> None:
    tel = pd.get("telemetry") or {}
    bands = pd.get("bands") or {}
    band_str = " ".join(f"{b[0].upper()}={v['gross_minutes']}" for b, v in bands.items()) or "(none)"
    line = (f"[done]  {did} {pd['name'][:22]:22s} reps={pd['n_reps']:2d} "
            f"acc={len(pd['accepted']):2d} unres={len(pd['unresolved']):2d} "
            f"err={tel.get('errors', 0)} ${tel.get('cost_usd', 0):.4f} | {band_str}")
    # #801: the ceiling is PER-MODEL now (mistral-small caps at 16,384 while the global constant
    # says 32,000) — report the caps actually sent, and name the cause honestly: a completion-cap
    # bound is the model's window, not necessarily an oversized roster. The operator reads exactly
    # this line at gate@7 to pick a re-route.
    caps = tel.get("truncated_caps") or []
    cap_str = "/".join(f"{c // 1000}k" if c % 1000 == 0 else str(c) for c in caps) \
        if caps else f"≤{OR.MAX_TOKENS_CEILING // 1000}k"
    if tel.get("truncation_retries"):
        line += f"  ↻ {tel['truncation_retries']} retried@model-cap"
    if tel.get("looped"):
        line += (f"  ⚠ {tel['looped']} REPETITION-LOOP (#812) — the model repeated one row; "
                 f"row volume is the loop's, not the document's; re-route, don't resize")
    if tel.get("truncated"):
        line += (f"  ⚠ {tel['truncated']} STILL TRUNCATED at {cap_str} (the model's usable "
                 f"window) — the reply could not fit; check tail loss")
    if gt_data and did in gt_data:
        card = VALID.score_district(pd, gt_data[did])
        hit = sum(1 for b in card["bands"] if b["status"] == "hit")
        cmp = sum(1 for b in card["bands"] if b["status"] in ("hit", "miss"))
        gap = sum(1 for b in card["bands"] if b["status"] == "gap")
        line += f"  || GT bands {hit}/{cmp} hit, {gap} gap"
    print(line, flush=True)


def persist_run_session(s, results: dict, *, created_by: str = "auto:stage7",
                        receipt_path=None) -> dict:
    """The DB writes for one Stage-7 run on a GIVEN session (no commit — the caller's transaction
    owns it, so this is unit-testable under the rollback fixture). Per district: one `extraction`
    row (telemetry rollup + receipt pointer) + its `school_fact` rows (accepted + unresolved) + a
    `stage=7` `extracted` state_event (furthest_stage -> 7). A halt records only a failed event."""
    hh = results.get("handoff_hash")
    run_kind = results.get("run_kind") or "production"   # #148: probe vs production, console discriminator
    summary = {"handoff_hash": hh, "districts": [], "n_facts": 0,
               "catalog_check": results.get("catalog_check")}       # #1159
    for did, pd in results["districts"].items():
        tel = pd.get("telemetry") or {}
        if pd.get("halted"):
            # A failed event has no stage number: retain spend without advancing current_state
            # or creating an extraction that the gates, lineage and resume would count.
            s.add(DS.StateEvent(district_id=did, name=pd.get("name"), state=pd.get("state"),
                                stage_name="extract", event_type="failed", note=hh or "",
                                fingerprints_json=json.dumps(tel), actor=created_by, created_at=M7.utcnow()))
            continue
        ex = M7.Extraction(
            handoff_hash=hh or "", district_id=did, created_by=created_by, run_kind=run_kind,
            n_reps=pd.get("n_reps", 0),
            n_reps_skipped=len(pd.get("skipped_reps") or []),   # #120: the early-exit receipt count
            n_calls=tel.get("calls", 0),
            n_judge_calls=tel.get("judge_calls", 0), n_errors=tel.get("errors", 0),
            prompt_tokens=tel.get("prompt_tokens", 0),
            completion_tokens=tel.get("completion_tokens", 0), cost_usd=tel.get("cost_usd", 0.0),
            n_accepted=len(pd["accepted"]), n_unresolved=len(pd["unresolved"]),
            # #822: always written, so a degraded run can never be read as a clean zero. `{}` is the
            # honest empty — an absent key would be indistinguishable from a pre-#822 row.
            degraded_json=json.dumps({
                "n": tel.get("degraded_reps", 0),
                "kinds": tel.get("degraded_kinds", {}),
                "unassessable": tel.get("overflow_unassessable", 0),
            } if (tel.get("degraded_reps") or tel.get("overflow_unassessable")) else {}),
            receipt_json=results.get("receipt_json"), receipt_path=paths.to_stored(receipt_path))
        s.add(ex)
        s.flush()   # assign extraction_id
        for f in pd["accepted"]:
            s.add(M7.SchoolFact(
                extraction_id=ex.extraction_id, district_id=did, band=f["band"],
                school=f["school"], status="accepted", start_time=f["start"], end_time=f["end"],
                gross_minutes=f["gross"], method=f["method"],
                models_json=json.dumps(f.get("models") or []),
                evidence_json=json.dumps(f["evidence"]) if f.get("evidence") else None,
                school_year=f.get("school_year"), applies_to=f.get("applies_to"),   # v3 readings (#254)
                campus_names_json=(json.dumps(f["campus_names"])
                                   if f.get("campus_names") else None),      # v4 reading (#499)
                identity_json=(json.dumps(f["identity"])
                               if f.get("identity") else None),              # v5 marking (#693/#721)
                rec_key=f.get("rec_key"), source_file=f.get("source_file")))
        for u in pd["unresolved"]:
            s.add(M7.SchoolFact(
                extraction_id=ex.extraction_id, district_id=did, band=u.get("band", ""),
                school=u.get("school", ""), status="unresolved", gross_minutes=u.get("gross"),
                method=u.get("reason", "disagree"),
                detail_json=json.dumps({k: u[k] for k in ("starts", "ends", "gross") if k in u}),
                identity_json=(json.dumps(u["identity"])
                               if u.get("identity") else None),              # v5 marking (#693/#721)
                rec_key=u.get("rec_key"), source_file=u.get("source_file")))
        s.execute(DS.INSERT_STATE_EVENT, {
            "district_id": did, "name": pd.get("name", ""), "state": pd.get("state"), "stage": 7,
            "stage_name": "extract", "checkpoint": None, "event_type": "extracted",
            "outcome": "extracted", "topology": None, "batch_id": None,
            "fingerprints_json": None, "actor": created_by, "note": hh,
            "created_at": M7.utcnow()})
        summary["districts"].append(
            {"district_id": did, "extraction_id": ex.extraction_id,
             "n_accepted": len(pd["accepted"]), "n_unresolved": len(pd["unresolved"])})
        summary["n_facts"] += len(pd["accepted"]) + len(pd["unresolved"])
    # Flush the SchoolFact adds before returning (PR #240 review, HIGH): the session factory runs
    # autoflush=False, so without this the caller's same-transaction raw-SQL reads — detect's
    # covered-bands check and #233's withdraw pass, which exist precisely to react to THIS round's
    # facts — silently cannot see them. (The tests masked this: gov_session defaults autoflush=True.)
    s.flush()
    return summary


def persist_run(results: dict, *, created_by: str = "auto:stage7", receipt_path=None) -> dict:
    """Standalone entry: ensure the precious schema (never the LCT DB — benchmark stays walled off,
    Stage 9 is the only LCT promoter), open a session (commit on success), persist. Append-only —
    a re-run is a new extraction row, history preserved. Returns the summary."""
    gdb.init_precious_schema()   # M7 imported at module top → extraction/school_fact register + create
    with gdb.session_scope() as s:
        summary = persist_run_session(s, results, created_by=created_by, receipt_path=receipt_path)
    # Refresh the git-swept state_event backup so the stage=7 events survive a DB loss (best-effort,
    # after the commit — the DB is authoritative; mirrors stage6_dispatch's post-write export).
    try:
        with gdb.session_scope() as s:
            DS.export_status(s)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] district_status.json backup refresh failed after persist "
              f"({type(e).__name__}: {e}); the DB is authoritative — re-export later")
    return summary


# ---------------------------------------------------------------------------
# The request-more-evidence loop: detect (pure) + persist (app-layer DB inputs)
# ---------------------------------------------------------------------------
def covered_bands_for_district(session, district_id: str) -> set:
    """Bands with a cumulative accepted fact across ALL production runs — the ONE per-district
    'covered' predicate (REQ-122 semantics; probes are measurements, never coverage). Shared by
    _district_request_inputs (detect) and withdraw_satisfied_requests (#233) so the two can never
    disagree within a transaction; stage7_execute._covered_bands_now is the BATCHED twin of this
    query (different shape, same predicate — keep aligned)."""
    return {b for (b,) in session.execute(
        text("SELECT DISTINCT f.band FROM school_fact f "
             "JOIN extraction e ON e.extraction_id = f.extraction_id "
             "WHERE f.district_id = :d AND f.status = 'accepted' AND f.band IS NOT NULL "
             "AND e.run_kind = 'production'"), {"d": district_id}).all()}


def _slot_gaps_for_district(session, district_id: str, sbb: dict, ca_cache: dict = None):
    """#694: the detector's slot-grain view — the live gate@8 closing argument (the SAME projection
    Stage 8 and the compose gate read; slot state has ONE home, slot_spine via closing_argument)
    compressed by the pure `RQ.slot_gap_summary`, with the Stage-1 pool (`schools_by_band_json`,
    extracted by the ONE shared `SS.stage1_pool_ids` — the same spelling gate@8's outside-pool
    count uses) marking which unfilled slots follow-up chases vs the bounded #696 mode-check class.

    `ca_cache` ({district_id: closing_argument}) is the stage7_execute `_load_ca_cached` pattern:
    detect + withdraw run back-to-back per district in one transaction (#703 review), so the caller
    shares one dict to pay for the ~9-query + CCD-roster assembly ONCE, not twice.

    Best-effort (the `_satisfied_bands_now` posture): any failure — CCD roster unavailable, no
    projection — returns None and the detector falls back to the covered-band boolean; degradation
    costs precision, never correctness. The failure is PRINTED (#703 review): a genuine bug in this
    path would otherwise be indistinguishable from the benign no-roster case and silently disable
    slot-grain detection for the district with no trace in the run log."""
    try:
        if ca_cache is not None and district_id in ca_cache:
            ca = ca_cache[district_id]
        else:
            ca = CA8.load_closing_argument(session, district_id, record_drift_event=False)
            if ca_cache is not None:
                ca_cache[district_id] = ca
        return RQ.slot_gap_summary(ca, pool_by_band=SS.stage1_pool_ids(sbb))
    except Exception as e:  # noqa: BLE001 — best-effort; the covered-band hard gate remains
        print(f"  [requests] {district_id}: slot view unavailable ({type(e).__name__}: "
              f"{str(e)[:80]}) — detection falls back to the covered-band boolean", flush=True)
        return None


def request_params_by_target(session, district_id: str, *, routes=None,
                             altitude: str = None) -> list:
    """[(target, params)] over the district's persisted `extraction_request` rows — the ONE reader
    of `params_json` (#858). Three call sites used to hand-roll the same SELECT + json.loads loop
    with three different error postures (two would raise on a malformed row, one skipped it), the
    implemented-twice-drifts class. Posture, decided once: a malformed `params_json` is skipped as
    `{}` — it is not evidence of anything (a prior nameless round, a sent file), and one bad row
    must not take a whole district's request lineage down. Optional filters: `routes` (an iterable
    of ROUTE_* values) and `altitude`."""
    where, binds = ["district_id = :d"], {"d": district_id}
    if routes:
        where.append("route IN :routes")
        binds["routes"] = sorted(routes)
    if altitude:
        where.append("altitude = :alt")
        binds["alt"] = altitude
    q = text(f"SELECT target, params_json FROM extraction_request WHERE {' AND '.join(where)}")
    if routes:
        q = q.bindparams(bindparam("routes", expanding=True))
    out = []
    for tgt, pj in session.execute(q, binds).all():
        try:
            p = json.loads(pj or "{}") or {}
        except (TypeError, ValueError):
            p = {}
        out.append((tgt, p if isinstance(p, dict) else {}))
    return out


def sent_files_by_target(session, district_id: str) -> dict:
    """{target: {files}} — every file a persisted 7->6 / 7->3 request records as SENT for the
    record (#231: emission itself proves the send, so status is irrelevant). Reads BOTH
    `sent_files` (the full set one dispatch sent) and the legacy single `sent_file`. ONE home
    (#858) for the two readers: `_district_request_inputs` (so a new round never re-offers a
    known-barren rep) and stage7_execute's compose gate (a failed-and-requested rep is never
    re-dispatched, not even in a later round for a sibling request)."""
    out: dict = {}
    for tgt, p in request_params_by_target(session, district_id,
                                           routes=(RQ.ROUTE_ALT_REP, RQ.ROUTE_RECAPTURE)):
        files = set(p.get("sent_files") or [])
        if p.get("sent_file"):
            files.add(p["sent_file"])
        if files:
            out.setdefault(tgt, set()).update(files)
    return out


def _district_request_inputs(session, result: dict, ca_cache: dict = None):
    """The DB-derived inputs the pure detector (`requests.detect_requests`) needs for one district:
    claimed bands + the band's schools (`district_target`), the alternate reps per sent record
    (`representation`, the usable reps of a rec_key other than the one we sent — drives 7→6 vs 7→3),
    the district-wide covered bands (`school_fact` across all extractions — so a partial result
    can't fabricate band gaps), the real (fillable) bands (#175/#176), and the #694 slot-gap
    summary (None when unavailable).
    Returns (claimed, band_schools, alts, covered, real_bands, slot_gaps) — a 6-tuple."""
    did = result["district_id"]
    # ALL files sent per rec_key (#145): Stage 6 may dispatch several reps of one record, and a rep we
    # already sent (and that just failed) must never be offered back as its own 7->6 "alternate".
    sent: dict = {}
    for rep in result.get("reps", []):
        sent.setdefault(rep["rec_key"], set()).add(rep["file"])
    # #231: that invariant must hold across ROUNDS, not just within this dispatch — the record's own
    # request lineage IS its dispatch history (every barren round persisted a request naming what it
    # sent; emission itself proves the send, so status doesn't matter). Union those files in too.
    # Without this, round 2's detect re-offers round 1's failed rep and the bounded retry budget
    # circles known-barren reps instead of reaching the untried ones (live #122: Union Hill #3624
    # re-asked for round-1's tesseract_raster.txt, Brownsville #3622 for page.txt).
    for tgt, hist in sent_files_by_target(session, did).items():
        sent.setdefault(tgt, set()).update(hist)
    row = session.execute(text("SELECT lea_claimed_bands_json, schools_by_band_json, nces_by_level_json "
                               "FROM district_target WHERE district_id = :d"), {"d": did}).fetchone()
    claimed = json.loads(row[0]) if row and row[0] else []
    sbb = json.loads(row[1]) if row and row[1] else {}
    band_schools = {b: [x["name"] for x in (sbb.get(b, {}) or {}).get("schools", [])] for b in RQ.BANDS}
    # real_bands (#175/#176): the bands SERVED by ≥1 real NCES school — derived by the ONE shared
    # helper (it owns the sbb traversal too, so the detector's gate and the compose gate in
    # stage7_execute can never diverge on the definition). Fillability, incl. Stage 1's gap-fill.
    # #498 (PR #500 review round): the LIVE roster rides along so the carve-out-blind aggregate
    # signal can't keep the spend gate chasing a phantom band (56-district corpus class).
    by_level = json.loads(row[2]) if row and row[2] else {}
    real_bands = SS.real_bands_for_district(by_level, sbb,
                                            band_rosters=SS.band_rosters_for_district(did))
    alts = {}
    for rec_key, sent_files in sent.items():
        # Dispatchable kinds only (#140): binaries (pdf/bin) and chrome segments are usable=1 in the
        # Stage-4 sense ("produced"), but a 7->6 alternate must be something a council can READ —
        # a pdf alternate would route to the text council and be read as raw bytes (paid mojibake).
        # n_times drives the yield-aware ranking (#155): a fuller text extraction beats a raster image.
        for fn, kind, nt in session.execute(
                text("SELECT filename, file_kind, n_times FROM representation WHERE rec_key = :k "
                     "AND usable = 1 AND file_kind IN ('text', 'image') "
                     # #841: ONE rule — release.NON_SWAPPABLE_SOURCES (chrome + slices), the same
                     # set release.alternates and stage7_execute.live_alternates read. It replaces
                     # BOTH this site's old `NOT LIKE 'segment:%'` (which also excluded
                     # segment:main, admitted by release) and the separate slice clause, which was
                     # a subset of it. Three collectors, three spellings, is the drift class.
                     "AND (source IS NULL OR source NOT IN :nonswap)"
                     ).bindparams(bindparam("nonswap", expanding=True)),
                {"k": rec_key, "nonswap": sorted(REL.NON_SWAPPABLE_SOURCES)}).all():
            if fn not in sent_files:
                alts.setdefault(rec_key, []).append({"file": fn, "kind": kind, "n_times": nt})
    # District-WIDE band coverage across ALL extractions (this run's facts are already flushed on
    # this session by persist_run_session, so they're visible too). Without this, a PARTIAL result
    # (a 1-record 7->6 re-dispatch) fabricates a gap for every claimed band the single record
    # doesn't cover — the live Las Cruces #285-287/#289-291 spurious 7->2s.
    # `band IS NOT NULL` keeps the covered set band-only — aligned with the batched twin
    # `stage7_execute._covered_bands_now` (the compose gate) so the two never disagree on membership.
    # run_kind='production' only, matching the twin: a probe's accepted fact must not mask a real gap.
    covered = covered_bands_for_district(session, did)
    # #694: this run's facts are already flushed on this session (persist_run_session), so the
    # closing argument the summary reads includes them — the slot view is never behind `covered`.
    slot_gaps = _slot_gaps_for_district(session, did, sbb, ca_cache=ca_cache)
    return claimed, band_schools, alts, covered, real_bands, slot_gaps


def detect_and_persist_requests(session, result: dict, handoff_hash: str,
                                ca_cache: dict = None) -> int:
    """Detect the request-more-evidence directives for one district's result and persist the NEW ones.
    Dedup is two-layered (#234): (a) same handoff, ANY status — a re-detect/backfill is idempotent and
    never resurrects a directive a human already actioned this round; (b) ANY handoff, OPEN status
    (pending/approved) — a still-open ask is the same logical ask, so a fresh round triggered by
    actioning a SIBLING request must not duplicate it. An executed/rejected/withdrawn prior round does
    NOT block re-emission: a new round's identical gap is a genuinely new ask (the depth guard, not
    dedup, bounds how many rounds may fire). Returns the count newly persisted."""
    claimed, band_schools, alts, covered, real_bands, slot_gaps = \
        _district_request_inputs(session, result, ca_cache=ca_cache)
    # #710: which of this district's records ALREADY produced a nameless-yield round? The history
    # lives in the persisted request chain — the first nameless round tags its 7->6 with
    # `params.nameless_yield`, so its presence on any prior request for the record IS the second
    # occurrence. Read here (the app layer owns DB access) and passed into the pure detector.
    # PARSED, not LIKE-matched: `params_json` is Text, and a SQL LIKE against serialized JSON breaks
    # on any whitespace/ordering change in the writer — a predicate that silently stops matching is
    # how a ladder-stop quietly turns back into a money burner. Through the ONE reader (#858).
    prior_nameless = {tgt for tgt, p in request_params_by_target(
        session, result.get("district_id"), altitude="representation") if p.get("nameless_yield")}
    explain: dict = {}
    reqs = RQ.detect_requests(result, claimed_bands=claimed, alternates_by_rec=alts,
                              band_schools=band_schools, covered_bands=covered, real_bands=real_bands,
                              slot_gaps=slot_gaps, prior_nameless=prior_nameless, explain=explain)
    # Detect-time suppression is NON-emission (nothing persists; re-detection re-emits if coverage
    # regresses) — log it so a barren rep with no request next to it is explicable from the run log.
    # #807: every counter detect_requests writes MUST have a print path — the comment justifying
    # non-emission ("explain carries the count so the run log isn't silent") only holds if the log
    # actually prints it. Degraded/truncated are worded apart from barren: those suppressions mean
    # the council could not (fully) read the document, never that the document was empty.
    if any(explain.get(k) for k in ("suppressed_barren_reps", "phantom_bands",
                                    "suppressed_degraded_reps", "suppressed_truncated_reps",
                                    "suppressed_looped_reps", "suppressed_nameless_reps",
                                    "suppressed_unavailable_reps", "suppressed_ambiguous_reps")):
        did = result.get("district_id")
        bits = []
        if explain.get("suppressed_barren_reps"):
            bits.append(f"{explain['suppressed_barren_reps']} barren-rep remedy(ies) suppressed — "
                        f"no fillable band gap remains")
        if explain.get("suppressed_ambiguous_reps"):
            bits.append(f"{explain['suppressed_ambiguous_reps']} rep(s) suppressed — "
                        "a reread cannot resolve a roster name collision")
        if explain.get("suppressed_nameless_reps"):
            bits.append(f"{explain['suppressed_nameless_reps']} NAMELESS-YIELD rep(s) — real "
                        f"schedules read but not one names a school, on a SECOND representation: "
                        f"the ladder is STOPPED (#710). No other rep of this document can supply a "
                        f"name the document does not contain; this record needs a human to identify "
                        f"the school")
        if explain.get("suppressed_degraded_reps"):
            bits.append(f"{explain['suppressed_degraded_reps']} COUNCIL-DEGRADED rep remedy(ies) "
                        f"suppressed — no fillable gap, but a voter's window refused these reps "
                        f"(the zero is not evidence the document is empty)")
        if explain.get("suppressed_truncated_reps"):
            bits.append(f"{explain['suppressed_truncated_reps']} TRUNCATED-read remedy(ies) "
                        f"suppressed — no fillable gap, but these reps' replies were cut at the "
                        f"model window (the read was partial, not complete)")
        if explain.get("suppressed_looped_reps"):
            bits.append(f"{explain['suppressed_looped_reps']} REPETITION-LOOP rep remedy(ies) "
                        f"suppressed — no fillable gap, but a voter looped on these reps (#812): "
                        f"the model could not read them, and a bigger window would only buy "
                        f"more duplicate rows")
        if explain.get("suppressed_unavailable_reps"):
            bits.append(f"{explain['suppressed_unavailable_reps']} MODEL-UNAVAILABLE rep(s) — a council "
                        f"model has no endpoints (#1156): the rep was never read, so no remedy was "
                        f"emitted; fix the council config and re-dispatch")
        if explain.get("phantom_bands"):
            bits.append(f"phantom claimed band(s) {explain['phantom_bands']} — no school serves "
                        f"those grades, no 7->2 emitted")
        print(f"  [requests] {did}: " + "; ".join(bits), flush=True)
    n = 0
    if reqs:
        # Serialize concurrent detects and gate@8 approvals for this district (PR #240, #1420):
        # the check-then-insert below has no DB unique constraint behind it, and gate@8 approval
        # takes the same xact lock so a request cannot commit between approval's guard and INSERT.
        ERQ.lock_district_requests(session, result.get("district_id", ""))
    for r in reqs:
        exists = session.execute(
            text("SELECT 1 FROM extraction_request WHERE district_id = :d AND target = :t "
                 "AND altitude = :a AND route = :r AND band IS NOT DISTINCT FROM :b "
                 f"AND (handoff_hash = :h OR status IN {RQ.OPEN_STATUSES_SQL})"),
            {"d": r["district_id"], "h": handoff_hash, "t": r["target"], "a": r["altitude"],
             "r": r["route"], "b": r["band"]}
        ).first()
        if exists:
            continue
        session.add(M7.ExtractionRequest(
            district_id=r["district_id"], handoff_hash=handoff_hash, altitude=r["altitude"],
            route=r["route"], target=r["target"], band=r["band"],
            params_json=json.dumps(r["params"]), reason=r["reason"]))
        n += 1
    return n


def withdraw_satisfied_requests(session, district_id: str, ca_cache: dict = None) -> list:
    """#233: retire OPEN directives whose premise the CUMULATIVE state has satisfied — requests must
    not only grow per round (observed live: Redbank 5->6, Aspen 3->5, Union Hill 4->7 pending), each
    stale one adding to the human's gate@7 load. The premise-check is deterministic code against the
    cumulative production truth (merge_fact_runs semantics, REQ-122), never an LLM judgment:
      - a BAND-scoped directive (7->2/7->1 with band) is withdrawn once that band is DONE — #694:
        the ONE shared `RQ.band_done` predicate (satisfied / no open unfilled slots at slot grain
        when the slot view is available, the covered-band boolean otherwise). Emission and
        withdrawal MUST share this predicate: a directive detect emits for a covered-but-
        unsatisfied band that a weaker withdraw predicate then retires would churn
        (emit → withdraw → re-emit) every round;
      - a RECORD/DISTRICT-scoped directive (band NULL: 7->6/7->3 retries) is withdrawn only when NO
        fillable band remains un-done — the conservative mirror of detect-time's no-fillable-gap
        suppression (a record retry might fill ANY remaining gap, so it stays while one exists).
    Withdrawal is reversible by construction: 'withdrawn' is not an OPEN status, so if the gap ever
    re-opens a fresh re-detection re-emits (#234's dedup only blocks on pending/approved); a human
    Reopen re-runs this check server-side. The request row itself is the durable audit — machine
    actor, timestamp, and the satisfied premise in the note (same pattern as compose's
    _reject_suppressed). Returns [(request_id, note), ...] ACTUALLY withdrawn (rowcount-checked: a
    concurrent review/execute that wins the row must not fabricate an audit entry).

    Band-NULL semantics mirror detect_requests EXACTLY (PR #240 review): fillable = claimed ∩ real,
    and 'no gap left' is VACUOUSLY true when nothing is fillable (an all-phantom district — detect
    has permanently suppressed it, so a record retry can never fill anything). The one asymmetry: a
    MISSING district_target row means the target data is unknown, and unknown is never satisfied."""
    open_rows = session.execute(text(
        f"SELECT request_id, band FROM extraction_request "
        f"WHERE district_id = :d AND status IN {RQ.OPEN_STATUSES_SQL}"), {"d": district_id}).all()
    if not open_rows:
        return []                     # nothing open — skip the coverage/target queries entirely
    covered = covered_bands_for_district(session, district_id)
    row = session.execute(text("SELECT lea_claimed_bands_json, schools_by_band_json, nces_by_level_json "
                               "FROM district_target WHERE district_id = :d"), {"d": district_id}).fetchone()
    if row is None:
        fillable, no_gap_left, slot_gaps = [], False, None  # target data UNKNOWN — never satisfied
    else:
        claimed = json.loads(row[0]) if row[0] else []
        sbb = json.loads(row[1]) if row[1] else {}
        by_level = json.loads(row[2]) if row[2] else {}
        real_bands = SS.real_bands_for_district(by_level, sbb,
                                                band_rosters=SS.band_rosters_for_district(district_id))
        fillable = [b for b in claimed if b in real_bands]
        # #694: the SAME slot-grain done predicate detect uses (RQ.band_done over the same summary)
        # — see the docstring's churn rationale. Vacuously True when nothing fillable.
        slot_gaps = _slot_gaps_for_district(session, district_id, sbb, ca_cache=ca_cache)
        no_gap_left = all(RQ.band_done(b, covered, slot_gaps) for b in fillable)
    withdrawn, now = [], M7.utcnow()
    for req_id, band in open_rows:
        if band is not None and RQ.band_done(band, covered, slot_gaps):
            g = (slot_gaps or {}).get(band)
            note = (f"auto-withdrawn: band '{band}' is done at slot grain — satisfied (REQ-149) or "
                    f"no open unfilled slots (#233/#694)") if g is not None else \
                   f"auto-withdrawn: band '{band}' now has a cumulative accepted fact (#233)"
        elif band is None and no_gap_left:
            note = (f"auto-withdrawn: every fillable band ({', '.join(fillable)}) now covered — "
                    f"no fillable gap remains (#233)") if fillable else \
                ("auto-withdrawn: no fillable band exists (every claimed band is phantom) — "
                 "nothing a record retry could fill (#233)")
        else:
            continue
        res = session.execute(text(
            f"UPDATE extraction_request SET status = 'withdrawn', reviewed_by = 'auto:premise-satisfied', "
            f"reviewed_at = :t, review_note = :n "
            f"WHERE request_id = :id AND status IN {RQ.OPEN_STATUSES_SQL}"),
            {"t": now, "n": note, "id": req_id})
        if res.rowcount == 1:
            withdrawn.append((req_id, note))
    if withdrawn:
        print(f"  [requests] {district_id}: auto-withdrew {len(withdrawn)} satisfied directive(s) "
              f"(#233)", flush=True)
    return withdrawn


def backfill_requests(handoff_hash: str, *, root=None) -> int:
    """Detect + persist requests for every persisted district of a handoff, from its receipts on disk
    — no re-extraction, no paid calls. Idempotent. Returns the count newly persisted."""
    gdb.init_precious_schema()
    d = Path(root) if root else (paths.ACQUISITION / "extractions")
    total = 0
    with gdb.session_scope() as s:
        dids = set()
        ca_cache: dict = {}   # one closing-argument load per district across detect + withdraw (#703)
        for f in sorted(d.glob(f"extraction_{handoff_hash}_*.json")):
            doc = json.loads(f.read_text())
            pd = doc.get("district")
            if pd and not pd.get("halted"):
                total += detect_and_persist_requests(s, pd, handoff_hash, ca_cache=ca_cache)
                dids.add(pd.get("district_id"))
        # #233 must hold on THIS entry point too (PR #240 review): a backfill sweep that persists
        # new requests but never retires satisfied ones would re-accumulate the stale gate@7 load.
        for did in sorted(x for x in dids if x):
            withdraw_satisfied_requests(s, did, ca_cache=ca_cache)
    return total


# ---------------------------------------------------------------------------
# Slice 4 — GT scoring (batch_00000)
# ---------------------------------------------------------------------------
def default_gt_path():
    """The newest curated `gt_proposals.json` under data/benchmark/gt_curation_*/ (or None)."""
    import glob
    hits = sorted(glob.glob(str(paths.DATA_ROOT / "benchmark" / "gt_curation_*" / "gt_proposals.json")))
    return hits[-1] if hits else None


def _print_scorecard(card_run: dict) -> None:
    marks = {"hit": "HIT ", "miss": "MISS", "gap": "gap ", "extra": "xtra", "neither": "  - "}
    print("\n=== GT SCORECARD (±%d min) ===" % VALID.TOL)
    for c in card_run["cards"]:
        print(f"  {c['district_id']}")
        for b in c["bands"]:
            if b["status"] == "neither":
                continue
            print(f"     {marks[b['status']]}  {b['band']:10s} ours={b['our']} gt={b['gt']}")
        for s in c["schools"]:
            if not s["matched"]:
                continue
            print(f"        {'HIT ' if s['hit'] else 'MISS'}  {s['band'][:4]}/{s['school'][:24]:24s} "
                  f"ours={s['our']} gt={s['gt']}")
    b, s = card_run["bands"], card_run["schools"]
    print(f"\n  BANDS:   {b['hit']}/{b['compared']} hit = {b['pct']}%  "
          f"(+{b['gap']} coverage gaps, {b['extra']} extra bands vs GT)")
    print(f"  SCHOOLS: {s['hit']}/{s['matched']} matched-hit = {s['pct']}%  "
          f"({s['matched']}/{s['total']} of our accepted schools matched a GT school)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    import argparse
    ap = argparse.ArgumentParser(description="Stage 7 run (slice 1 plumbing / slice 2 council)")
    ap.add_argument("handoff", help="path to a frozen handoff_<hash>_<ts>.json")
    ap.add_argument("--mode", choices=["plumbing", "council", "image"], default="council")
    ap.add_argument("--limit", type=int, default=1, help="plumbing mode: number of voter calls")
    ap.add_argument("--no-judge", action="store_true", help="skip judge escalation")
    ap.add_argument("--persist", action="store_true",
                    help="council/image: write the receipt + persist facts to the governance DB")
    ap.add_argument("--validate", action="store_true",
                    help="council/image: score the run vs the curated GT (gt_proposals.json)")
    ap.add_argument("--gt", default=None, help="path to gt_proposals.json (default: newest gt_curation)")
    ap.add_argument("--no-resume", action="store_true",
                    help="council/image + persist: re-run districts already extracted for this handoff")
    args = ap.parse_args()

    if args.mode == "plumbing":
        for r in run_plumbing(args.handoff, limit=args.limit):
            print(f"\n=== {r['district_id']} {r['model']} ({r['council_id']}) ok={r['ok']} "
                  f"{r['latency_ms']}ms in={r['prompt_tokens']} out={r['completion_tokens']} "
                  f"cost={r['cost_usd']} ===")
            if r["error"]:
                print("  ERROR:", r["error"])
            for f in r["facts"]:
                print(f"    - {f.get('grade_level','?'):10s} {f.get('start_time','?')}-"
                      f"{f.get('end_time','?')} {f.get('school_name','?')}")
        return

    doc = load_handoff(args.handoff)
    if args.mode == "image":
        doc = image_handoff_variant(doc)
    gt_data = None
    if args.validate:
        gt_path = args.gt or default_gt_path()
        if not gt_path:
            raise SystemExit("no GT found — pass --gt <gt_proposals.json>")
        gt_data = VALID.load_gt(gt_path)

    # The streaming/resumable path: each district is persisted + printed as it finishes, so a
    # mid-run failure keeps completed districts and a re-run skips them.
    print(f"Running {sum(len(v) for v in _group_reps_by_district(R6.plan_requests(doc)).values())} "
          f"reps across {len(doc.get('districts', []))} districts "
          f"(mode={args.mode}, persist={args.persist}, resume={not args.no_resume})...", flush=True)
    out = run_council_streaming(doc, use_judge=not args.no_judge, persist=args.persist,
                                gt_data=gt_data, created_by="ian:batch0-stage7-dev",
                                resume=not args.no_resume)
    _print_council(out)
    if gt_data:
        _print_scorecard(VALID.score_run(out, gt_data))


def _print_council(out: dict) -> None:
    tel = out["telemetry"]
    for did, pd in out["districts"].items():
        print(f"\n=== {did} {pd['name']} — {pd['n_reps']} reps, {pd['n_judged']} judged, "
              f"{len(pd['accepted'])} schools accepted, {len(pd['unresolved'])} unresolved ===")
        for band, b in pd["bands"].items():
            print(f"  {band:10s} {b['gross_minutes']:>3} min ({b['start_time']}-{b['end_time']}) "
                  f"n={b['n_schools']} [{b['method']}]")
        for u in pd["unresolved"]:
            print(f"    UNRESOLVED {u.get('band')}/{u.get('school')} {u.get('reason','disagree')}")
    # #188: a district-level failure isolates + continues the batch (#173) — surface it in the CLI
    # summary too, so a redirected-to-log run doesn't read as clean when N districts were skipped.
    failed = out.get("failed") or []
    if failed:
        print(f"\n⚠ {len(failed)} districts FAILED (skipped, batch continued): "
              f"{', '.join(f['district_id'] for f in failed)}")
        for f in failed:
            print(f"    {f['district_id']}: {f['error']}")
    print(f"\nTELEMETRY: {tel['calls']} calls ({tel['judge_calls']} judge), "
          f"{tel['prompt_tokens']}+{tel['completion_tokens']} tok, "
          f"${tel['cost_usd']:.4f}, {tel['errors']} errors, "
          f"{tel.get('truncated', 0)} truncated, {tel.get('looped', 0)} looped")


if __name__ == "__main__":
    main()
