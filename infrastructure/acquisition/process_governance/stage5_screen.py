#!/usr/bin/env python3
"""Stage 5 screening council runner (P2b #1134) — SHADOW mode.

Two cross-family voters answer the ONE yes/no question of `stage5_filter/screen.py` on exactly the text
`release.best_send` would send; `hold_on_disagreement` turns their two answers into keep / reject / hold.
Each verdict is stored in the precious `screen_verdict` table (never in `label`, which stays human-only)
and each paid run writes one receipt through `common/receipts.py::write_receipt`.

SHADOW: nothing here changes a dispatch decision. `release_core`, `decide`, `server.handoff_candidates`
and gate@5 never read `screen_verdict` in this phase; wiring the verdict into release is P3 (epic #1139).

Standalone, explicit trigger (this CLI), per district, idempotent: a verdict is keyed
(rec_key, screen_config_id, prompt_version, send_hash) and a record whose key already has a row is
skipped with zero calls, so a re-run spends only on records whose sent text changed (or that were never
screened). Not hung on `ingest_batch`. Every paid voter call is kept in `screen_call` as it returns: a
COMPLETED call (a reply came back) is reused by later runs, so a run that halts between the two voters
never re-buys the first answer (#1271); a FAILED call is kept for audit only, produces no verdict, and the
record is screened again next run (#1268). After a failed first voter the second is not called; a 429
halts the run at once (a strictly pinned provider never falls back); N consecutive voter errors halt it
(`screen_max_consecutive_voter_errors` in budget.json). An interrupted or crashed paid run books the
interrupted call at its estimate and writes a receipt naming why it halted (#1270).

Before any paid call: the config is validated, the OpenRouter catalog is fetched and every voter must be
in it (`model_catalog.check_catalog_liveness`, the ONE refusal rule). Unlike Stage 7 the catalog check
FAILS CLOSED: the request's optional parameters are chosen from each voter's catalog entry
(`screen.build_request`), so without the entry the measured request cannot be reproduced — and when the
parameter set the entry yields differs from the set recorded as measured (`measured_sent_params`), the run
is refused too (#1269).

Spend: the screen's own caps in `budget.json` (`screen_per_district_usd`, `screen_per_run_usd`), held by the
same `BudgetGovernor` Stage 7 uses, checked before each record against the worst-case estimate of its two
calls (run cap -> HALT; district cap -> stop that district) and booked after each call at
`openrouter.reconcile_cost` (reported usage; else the estimate when the provider may have billed).

Usage:  python3 -m infrastructure.acquisition.process_governance.stage5_screen --district D [--district D2 ...]
        python3 -m infrastructure.acquisition.process_governance.stage5_screen --batch batch_00058
        (add --spend to make the paid calls; without it the run only reports what it would screen)
"""
from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from infrastructure.acquisition.common import batch_guard as BG
from infrastructure.acquisition.common import budget as BUD
from infrastructure.acquisition.common import config_loader as CFG
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.common import catalog_prices as CP
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import receipts as RCPT
from infrastructure.acquisition.common.model_catalog import check_catalog_liveness
from infrastructure.acquisition.common.model_families import family_of
from infrastructure.acquisition.common.timeutil import fs_stamp, utcnow
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage5_filter import screen as S5
from infrastructure.acquisition.stage5_filter.models import ScreenCall, ScreenVerdict
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage7_extract import openrouter as OR

KNOB = "screen_councils"
RULE = "hold_on_disagreement"
TIERS = ("A", "B")
RECEIPT_DIR = paths.ACQUISITION / "stage5_screen" / "receipts"
RECEIPT_OWNER = "stage5-screen"          # write_receipt's district slot: a run spans districts
RUN_LOCK_KEY = 5_134_000_001             # pg advisory lock: one screen run at a time (no double spend)
ERROR_TEXT_MAX = 500
CONTENT_MAX = 4000


class ScreenConfigError(ValueError):
    """The screen composition is malformed or violates the screen's rules."""


class ScreenRefused(RuntimeError):
    """The run cannot start (catalog unreadable, a voter absent, no key, another run in flight)."""


# ------------------------------------------------------------------ the payload (shared with the lab)
def payload_for(rec: dict):
    """(payload|None, note): `release.best_send` with human facets removed (the machine's own pick);
    the record is screenable only when that pick is TEXT. URL prepended, head-truncated at 60,000."""
    bs = REL.best_send(rec["reps"], rec["signals"], {})
    if not bs or bs[0]["kind"] != "text":
        return None, f"not_text(best_send={bs[0]['kind'] if bs else 'none'})"
    try:
        t = R7.resolve_content(rec["ddir"], rec["rec_key"], bs[0]["file"], "text")
    except OSError:
        return None, "missing_file"
    return f"URL: {rec['url']}\n\n{t[:S5.MAX_CHARS]}", ("truncated" if len(t) > S5.MAX_CHARS else "ok")


def send_hash(payload: str) -> str:
    """sha256 of the exact payload the voters read (URL line + the head-truncated text): a stored verdict
    is reused only while this is unchanged."""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def call_voter(model: str, payload: str, entry: dict, pin: dict = None) -> "OR.CallResult":
    """One screen call through the production client, built by `screen.build_request` (the lab sends
    exactly this)."""
    body, extra, mt, temp = S5.build_request(model, payload, entry, pin)
    return OR.call(body, max_tokens=mt, temperature=temp, extra_body=extra)


def call_estimate(model: str, payload: str, entry: dict, pin: dict = None) -> tuple:
    """(worst-case cost of the whole call, worst-case cost of one attempt) for `call_voter`."""
    _body, _extra, mt, _temp = S5.build_request(model, payload, entry, pin)
    pt = OR.estimate_payload_tokens(payload)
    return OR.estimate_call_cost(entry, pt, mt), OR.estimate_attempt_cost(entry, pt, mt)


# ------------------------------------------------------------------ the composition
def validate_config(cfg: dict) -> None:
    """Raise ScreenConfigError unless `cfg` is a screen composition this runner can run as measured."""
    cid = cfg.get("id")
    if not isinstance(cid, str) or not cid:
        raise ScreenConfigError(f"screen config missing a non-empty string 'id': {cfg!r}")
    voters = cfg.get("voters")
    if not isinstance(voters, list) or len(voters) != 2 or not all(isinstance(v, str) and v for v in voters):
        raise ScreenConfigError(f"screen '{cid}': exactly two voter model ids are required, got {voters!r}")
    if "judge" in cfg:
        raise ScreenConfigError(f"screen '{cid}': the screen has no judge (disagreement is held for a person)")
    err = C6.diversity_error(voters, None)
    if err:
        raise ScreenConfigError(f"screen '{cid}': {err}")
    unmeasured = [v for v in voters if v not in S5.MODEL_SETTINGS]
    if unmeasured:
        raise ScreenConfigError(
            f"screen '{cid}': no frozen request settings for {unmeasured} in stage5_filter/screen.MODEL_SETTINGS "
            f"— a voter must be one the Council Lab measured with this request")
    pins = cfg.get("pins") or {}
    if not isinstance(pins, dict):
        raise ScreenConfigError(f"screen '{cid}': pins must be an object keyed by voter")
    for m, pin in pins.items():
        if m not in voters:
            raise ScreenConfigError(f"screen '{cid}': pin for '{m}', which is not a voter")
        order = (pin or {}).get("order")
        if (not isinstance(order, list) or not order or not all(isinstance(p, str) and p for p in order)
                or not isinstance((pin or {}).get("allow_fallbacks"), bool)):
            raise ScreenConfigError(f"screen '{cid}': pin for '{m}' needs a non-empty 'order' list and a "
                                    f"boolean 'allow_fallbacks', got {pin!r}")
    if cfg.get("prompt_version") != S5.PROMPT_VERSION:
        raise ScreenConfigError(f"screen '{cid}': prompt_version {cfg.get('prompt_version')!r} is not the "
                                f"prompt the code defines ({S5.PROMPT_VERSION!r})")
    if cfg.get("decision_rule") != RULE:
        raise ScreenConfigError(f"screen '{cid}': decision_rule must be {RULE!r}, got {cfg.get('decision_rule')!r}")
    msp = cfg.get("measured_sent_params")
    if (not isinstance(msp, dict) or set(msp) != set(voters)
            or not all(isinstance(ps, list) and ps and all(isinstance(x, str) and x for x in ps)
                       and len(set(ps)) == len(ps) and "messages" not in ps for ps in msp.values())):
        raise ScreenConfigError(f"screen '{cid}': measured_sent_params needs, for each voter and only the voters, the "
                                f"non-empty list of request parameter names the measured screen sent (#1269), got {msp!r}")
    prov = cfg.get("provenance")
    bad = [k for k in C6.PROVENANCE_KEYS
           if not isinstance((prov or {}).get(k), str) or not (prov or {}).get(k).strip()]
    if not isinstance(prov, dict) or bad:
        raise ScreenConfigError(f"screen '{cid}': provenance needs non-empty string(s) {list(C6.PROVENANCE_KEYS)} "
                                f"(the Council Lab run id and its reference-set fingerprint)")


def config_id(cfg: dict) -> str:
    """`<id>@<h8>` over what changes the verdict (voters, pins, prompt version, rule, the measured request
    parameter sets) — so an edit to the composition can never reuse a verdict made by another one, whatever
    the entry's id says."""
    core = {k: cfg.get(k) for k in ("voters", "pins", "prompt_version", "decision_rule")}
    core["measured_sent_params"] = {m: sorted(ps) for m, ps in (cfg.get("measured_sent_params") or {}).items()}
    h = hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:8]
    return f"{cfg['id']}@{h}"


def load_config(doc: dict = None) -> dict:
    """The ACTIVE screen composition, validated, with its derived `screen_config_id`."""
    doc = doc if doc is not None else CFG.load(KNOB)
    entries = [e.get("value") or {} for e in doc.get("entries") or []]
    ids = [e.get("id") for e in entries]
    if len(ids) != len(set(ids)):
        raise ScreenConfigError(f"duplicate screen config ids: {ids}")
    active = [e for e in entries if e.get("id") == doc.get("active")]
    if not active:
        raise ScreenConfigError(f"active screen config {doc.get('active')!r} is not an entry ({ids})")
    for e in entries:
        validate_config(e)
    return {**active[0], "screen_config_id": config_id(active[0])}


def check_request_params(cfg: dict, entries: dict) -> None:
    """Refuse (ScreenRefused) when, for any voter, the request parameter set this run would send differs from
    the set the measured screen sent (#1269). Computed with `screen.sent_params` — the SAME function the lab
    records `sent_params` with — over the voter's live catalog entry and its pin. Like for like: the set is
    the request's top-level keys minus `messages`; `provider` is always one of them (every screen request
    carries `provider.require_parameters`), so a pin changes the contents of `provider`, never the set; and
    `stream`, added later by `openrouter.call`, is in neither."""
    bad = []
    for m in cfg["voters"]:
        got = set(S5.sent_params(m, "", entries[m], (cfg.get("pins") or {}).get(m)))
        want = set(cfg["measured_sent_params"][m])
        if got != want:
            bad.append(f"{m}: would not send {sorted(want - got)}, would add {sorted(got - want)}")
    if bad:
        raise ScreenRefused("the request differs from the measured screen request — " + "; ".join(bad) +
                            ". The catalog no longer offers what was measured; re-measure in the Council Lab "
                            "before screening (#1269)")


def load_catalog(fetcher=None) -> dict:
    """{model_id: catalog entry}. Refuses (ScreenRefused) when the catalog cannot be read — fail closed."""
    try:
        catalog = (fetcher or MC.fetch_catalog_entries)() or {}
    except Exception as e:  # noqa: BLE001 — any fetch failure refuses the run (fail closed)
        raise ScreenRefused(f"OpenRouter catalog unreadable ({type(e).__name__}: {e}); the screen request's "
                            f"parameters come from each voter's catalog entry — refusing to run") from e
    if not catalog:
        raise ScreenRefused("OpenRouter catalog returned no models — refusing to run")
    return catalog


# ------------------------------------------------------------------ one record
def _voter_detail(model: str, res, booked: float, source: str, payload: str, entry: dict, pin) -> dict:
    return {"model": model, "family": family_of(model), "ok": res.ok,
            "answer": S5.answer_of(res.content) if res.ok else None,
            "error_kind": res.error_kind, "error": (res.error or "")[:ERROR_TEXT_MAX] or None,
            "content": (res.content or "")[:CONTENT_MAX], "provider": res.provider,
            "generation_id": res.generation_id, "reported_cost_usd": res.cost_usd, "booked_cost_usd": booked,
            "cost_source": source, "latency_ms": res.latency_ms, "finish_reason": res.finish_reason,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "transient_retries": res.transient_retries, "truncation_retried": res.truncation_retried,
            "pin": pin, "sent_params": S5.sent_params(model, payload, entry, pin)}


def hold_cause(a: dict, b: dict):
    """Why two COMPLETED voter calls are not an agreement: None when they agree, else 'disagreement'
    (both answered, differently) or 'unparseable' (a reply carried no yes/no). A failed call never reaches
    a verdict (#1268): it is recorded in `screen_call` and the record is screened again next run."""
    if a["answer"] is not None and a["answer"] == b["answer"]:
        return None
    if a["answer"] is not None and b["answer"] is not None:
        return "disagreement"
    return "unparseable"


def verdict_row(item: dict, did: str, cfg: dict, run_id: str, a: dict, b: dict) -> dict:
    d = S5.decide_rule(cfg["decision_rule"], a["answer"], b["answer"])
    return {"rec_key": item["rec_key"], "screen_config_id": cfg["screen_config_id"],
            "prompt_version": cfg["prompt_version"], "send_hash": item["send_hash"], "district_id": did,
            "run_id": run_id, "final": d["final"], "hold_cause": hold_cause(a, b) if d["final"] == "hold" else None,
            "voter_a": a["model"], "voter_a_answer": a["answer"], "voter_a_provider": a["provider"],
            "voter_a_generation_id": a["generation_id"],
            "voter_b": b["model"], "voter_b_answer": b["answer"], "voter_b_provider": b["provider"],
            "voter_b_generation_id": b["generation_id"],
            "send_file": item["send_file"], "payload_chars": len(item["payload"]),
            "cost_usd": a["booked_cost_usd"] + b["booked_cost_usd"],
            "calls_json": json.dumps([a, b], sort_keys=True), "created_at": utcnow()}


def call_row(item: dict, did: str, cfg: dict, run_id: str, detail: dict) -> dict:
    """One voter call for `screen_call`: every paid attempt, completed or not, is kept for audit; only a
    `completed` one (a reply came back) is reused (#1268, #1271)."""
    return {"rec_key": item["rec_key"], "screen_config_id": cfg["screen_config_id"],
            "prompt_version": cfg["prompt_version"], "send_hash": item["send_hash"], "voter": detail["model"],
            "district_id": did, "run_id": run_id, "completed": bool(detail["ok"]), "answer": detail["answer"],
            "error_kind": detail["error_kind"], "provider": detail["provider"],
            "generation_id": detail["generation_id"], "booked_cost_usd": detail["booked_cost_usd"],
            "detail_json": json.dumps(detail, sort_keys=True), "created_at": utcnow()}


def persist_verdict(session, row: dict) -> None:
    """Insert one verdict; a row already holding this key (a concurrent writer) is left as it is."""
    session.execute(insert(ScreenVerdict).values(**row).on_conflict_do_nothing())


def persist_call(session, row: dict) -> None:
    session.execute(insert(ScreenCall).values(**row))


def is_rate_limited(res) -> bool:
    """HTTP 429 after the client's own transient retries (the SDK's message format "Error code: 429")."""
    return not res.ok and "Error code: 429" in (res.error or "")


# ------------------------------------------------------------------ one district
def plan_district(records: list, ddir: str, existing: set, completed: dict = None) -> tuple:
    """(to_screen, counts) over a district's canonical records: tier A/B only; a record with no text pick
    is not screened (noted by reason); a record whose (rec_key, send_hash) already has a verdict is reused.
    `completed` = {(rec_key, send_hash): {voter: detail}} of earlier completed calls, carried on the item
    so a paid answer is never bought twice (#1271)."""
    todo, counts = [], {"candidates": 0, "reused": 0, "not_screenable": {}}
    for r in records:
        if r.get("tier") not in TIERS:
            continue
        counts["candidates"] += 1
        payload, note = payload_for({**r, "ddir": ddir})
        if payload is None:
            counts["not_screenable"][note] = counts["not_screenable"].get(note, 0) + 1
            continue
        sh = send_hash(payload)
        if (r["rec_key"], sh) in existing:
            counts["reused"] += 1
            continue
        send = REL.best_send(r["reps"], r["signals"], {})
        todo.append({"rec_key": r["rec_key"], "payload": payload, "send_hash": sh,
                     "send_file": send[0]["file"], "truncated": note == "truncated",
                     "done": dict((completed or {}).get((r["rec_key"], sh)) or {})})
    return todo, counts


def new_summary() -> dict:
    return {"screened": 0, "finals": {"keep": 0, "reject": 0, "hold": 0}, "hold_causes": {},
            "voter_errors": 0, "reused_calls": 0, "budget_skipped": 0, "spend_usd": 0.0, "halted": None,
            "district_capped": False}


def screen_district(did: str, todo: list, cfg: dict, entries: dict, gov, persist, run_id: str,
                    call=call_voter, out: dict = None, persist_call_row=None, breaker: dict = None) -> dict:
    """Screen `todo` for one district under `gov`, filling `out` (a `new_summary()`, kept by the caller so a
    halt mid-district still reports what was done). Each paid call is recorded through `persist_call_row`
    the moment it returns, so a halt never discards a paid answer (#1271). A failed call writes no verdict
    and skips the second voter; `breaker` = {"max": N, "consecutive": n} halts the run after N consecutive
    voter errors, a 429 halts it at once (#1268). `halted` is set when the whole run must stop (run cap,
    a voter no longer served, rate limit, the breaker). BillingAuthError (401/402) and any interruption
    propagate after the interrupted call is booked at its estimate (#1270)."""
    out = out if out is not None else new_summary()
    breaker = breaker if breaker is not None else {"max": 3, "consecutive": 0}
    persist_call_row = persist_call_row or (lambda row: None)
    pins = cfg.get("pins") or {}
    for i, item in enumerate(todo):
        pending = [m for m in cfg["voters"] if m not in item["done"]]
        ests = {m: call_estimate(m, item["payload"], entries[m], pins.get(m)) for m in pending}
        est = sum(e[0] for e in ests.values())
        if gov.run_would_exceed(est):
            out["halted"] = (f"run cap ${gov.budget.per_run_usd:.2f} (spent ${gov.run_spent:.4f}, "
                             f"next record est +${est:.4f})")
            out["budget_skipped"] = len(todo) - i
            return out
        if gov.district_would_exceed(did, est):
            out["district_capped"] = True
            out["budget_skipped"] = len(todo) - i
            return out
        out["reused_calls"] += len(cfg["voters"]) - len(pending)
        voters = dict(item["done"])
        for m in pending:
            try:
                res = call(m, item["payload"], entries[m], pins.get(m))
            except OR.BillingAuthError:
                raise                       # refused for the key or balance: never billed (the lab books 0)
            except BaseException:
                gov.record(did, ests[m][0])  # interrupted mid-call: it may have been billed (the lab's rule)
                out["spend_usd"] += ests[m][0]
                raise
            booked, source = OR.reconcile_cost(res, ests[m][0], None, ests[m][1])
            gov.record(did, booked)
            out["spend_usd"] += booked
            detail = _voter_detail(m, res, booked, source, item["payload"], entries[m], pins.get(m))
            persist_call_row(call_row(item, did, cfg, run_id, detail))
            if res.ok:
                voters[m] = detail
                continue
            out["voter_errors"] += 1
            breaker["consecutive"] += 1
            pin = pins.get(m)
            if res.error_kind == "model_unavailable":
                out["halted"] = f"model_unavailable: {m} ({(res.error or '')[:200]})"
            elif is_rate_limited(res):
                out["halted"] = (f"rate_limited: {m} returned 429 after {res.transient_retries} retries"
                                 + (f"; pinned to {pin['order']} with allow_fallbacks={pin['allow_fallbacks']}, "
                                    f"so OpenRouter does not fall back to another provider" if pin else "")
                                 + " — run again later")
            elif breaker["consecutive"] >= breaker["max"]:
                out["halted"] = (f"{breaker['consecutive']} consecutive voter errors (max {breaker['max']}); "
                                 f"last: {m} {res.error_kind}: {(res.error or '')[:200]}")
            if out["halted"]:
                out["budget_skipped"] = len(todo) - i
                return out
            break                           # the second voter is not called; no verdict, re-screened next run
        if len(voters) < len(cfg["voters"]):
            continue
        breaker["consecutive"] = 0
        row = verdict_row(item, did, cfg, run_id, *(voters[m] for m in cfg["voters"]))
        persist(row)
        out["screened"] += 1
        out["finals"][row["final"]] += 1
        if row["hold_cause"]:
            out["hold_causes"][row["hold_cause"]] = out["hold_causes"].get(row["hold_cause"], 0) + 1
    return out


# ------------------------------------------------------------------ the run
def existing_verdicts(session, rec_keys: list, cfg: dict) -> set:
    """{(rec_key, send_hash)} already screened under this composition and prompt (none when the table
    does not exist yet — a report-only run never creates it)."""
    if not rec_keys or session.execute(text("SELECT to_regclass('screen_verdict')")).scalar() is None:
        return set()
    return {(r[0], r[1]) for r in session.execute(text(
        "SELECT rec_key, send_hash FROM screen_verdict WHERE rec_key = ANY(:k) "
        "AND screen_config_id = :c AND prompt_version = :p"),
        {"k": rec_keys, "c": cfg["screen_config_id"], "p": cfg["prompt_version"]})}


def completed_calls(session, rec_keys: list, cfg: dict) -> dict:
    """{(rec_key, send_hash): {voter: detail}} — the newest COMPLETED call per voter under this composition
    and prompt (#1271). A failed call is never returned, so it is attempted again."""
    if not rec_keys or session.execute(text("SELECT to_regclass('screen_call')")).scalar() is None:
        return {}
    out = {}
    for r in session.execute(text(
            "SELECT DISTINCT ON (rec_key, send_hash, voter) rec_key, send_hash, voter, detail_json "
            "FROM screen_call WHERE rec_key = ANY(:k) AND screen_config_id = :c AND prompt_version = :p "
            "AND completed ORDER BY rec_key, send_hash, voter, call_id DESC"),
            {"k": rec_keys, "c": cfg["screen_config_id"], "p": cfg["prompt_version"]}):
        out.setdefault((r[0], r[1]), {})[r[2]] = json.loads(r[3])
    return out


def batch_districts(batch_id: str) -> list:
    """A batch is a selector that expands to its districts (Stage-5 state is district-scoped)."""
    with gdb.session_scope() as s:
        BG.assert_runnable(s, batch_id)
        return [r[0] for r in s.execute(text(
            "SELECT district_id FROM batch_district WHERE batch_id = :b ORDER BY district_id"), {"b": batch_id})]


@contextmanager
def run_lock():
    """One screen run at a time (a session-level advisory lock on its own connection)."""
    conn = gdb.get_engine().connect()
    try:
        if not conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": RUN_LOCK_KEY}).scalar():
            raise ScreenRefused("another stage5_screen run holds the run lock")
        try:
            yield
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": RUN_LOCK_KEY})
    finally:
        conn.close()


def write_run_receipt(payload: dict, ddir=None):
    return RCPT.write_receipt(RECEIPT_OWNER, "", "stage5_screen", payload, ddir=ddir or RECEIPT_DIR)


def run_screen(district_ids, *, spend: bool = False, fetcher=None, receipt_dir=None, call=call_voter,
               lock=run_lock) -> dict:
    """Plan (spend=False: no call, no write) or run (spend=True) the shadow screen over `district_ids`."""
    cfg = load_config()
    catalog = load_catalog(fetcher)
    # a voter absent from the catalog raises ModelAbsentError here, before any call (#1120)
    rows = getattr(catalog, "rows", None)
    if rows is None:    # an injected plain mapping is keyed by id; its values need not repeat it
        rows = [{"id": k, **v} for k, v in catalog.items() if isinstance(v, dict)]
    check_catalog_liveness({cfg["screen_config_id"]: {"voters": cfg["voters"], "judge": None}},
                           catalog={"ids": set(catalog), "status": "checked", "rows": rows})
    entries = {v: catalog[v] for v in cfg["voters"]}
    check_request_params(cfg, entries)      # fail closed before any call (#1269)
    if spend and not OR.has_key():
        raise ScreenRefused("no OPENROUTER_API_KEY (env or config/secrets.local.json) — the screen is paid")
    if spend:
        gdb.init_precious_schema()
    budget = BUD.load_screen_budget()
    gov = BUD.BudgetGovernor(budget)
    breaker = {"max": BUD.load_screen_max_consecutive_errors(), "consecutive": 0}
    run_id = f"screen-{fs_stamp()}-{cfg['screen_config_id'].rsplit('@', 1)[1]}"
    result = {"stage": 5, "stage_name": "screen", "mode": "shadow", "run_id": run_id, "spend": spend,
              "generated_at": utcnow(), "screen_config_id": cfg["screen_config_id"],
              "prompt_version": cfg["prompt_version"], "decision_rule": cfg["decision_rule"],
              "voters": cfg["voters"], "pins": cfg.get("pins") or {}, "provenance": cfg["provenance"],
              "catalog_check": "checked",
              "caps": {"screen_per_district_usd": budget.per_district_usd, "screen_per_run_usd": budget.per_run_usd,
                       "screen_max_consecutive_voter_errors": breaker["max"]},
              "districts": {}, "halted": None, "run_spend_usd": 0.0}
    dids = sorted(set(district_ids))

    def persist(row):
        with gdb.session_scope() as s:
            persist_verdict(s, row)

    def persist_call_row(row):
        with gdb.session_scope() as s:
            persist_call(s, row)

    with (lock() if spend else _no_lock()):
        try:
            ddirs = R7.district_dirs(dids)
            for did in dids:
                d = new_summary()
                try:
                    with gdb.session_scope() as s:
                        if spend and did == dids[0]:
                            CP.warn(s, result, entries, cfg["voters"])
                        recs = REL.load_district_records(s, did)
                        keys = [r["rec_key"] for r in recs]
                        existing = existing_verdicts(s, keys, cfg)
                        done = completed_calls(s, keys, cfg)
                    todo, counts = plan_district(recs, ddirs.get(did), existing, done)
                    summ = {**counts, "to_screen": len(todo)}
                    if not spend:
                        summ["worst_case_estimate_usd"] = round(sum(
                            call_estimate(m, it["payload"], entries[m], (cfg.get("pins") or {}).get(m))[0]
                            for it in todo for m in cfg["voters"] if m not in it["done"]), 6)
                        result["districts"][did] = summ
                        continue
                    result["districts"][did] = summ
                    screen_district(did, todo, cfg, entries, gov, persist, run_id, call=call, out=d,
                                    persist_call_row=persist_call_row, breaker=breaker)
                finally:
                    if spend and did in result["districts"]:
                        result["districts"][did].update({k: v for k, v in d.items() if k != "halted"})
                    result["halted"] = d["halted"]
                if d["halted"]:
                    break
        except BaseException as e:  # any interruption or crash halts the run, says so in the receipt, re-raises
            result["halted"] = result["halted"] or f"{type(e).__name__}: {e}"
            raise
        finally:
            result["run_spend_usd"] = round(gov.run_spent, 6)
            # Calls and verdicts commit individually. The receipt is the only run-level success record.
            summaries = result["districts"].values()
            if (spend and not result["halted"] and any(d["screened"] for d in summaries)
                    and not any(d["budget_skipped"] or d["voter_errors"] for d in summaries)):
                writing = False
                try:
                    with gdb.session_scope() as s:
                        CP.record_prices(s, entries, cfg["voters"], result["generated_at"])
                        writing = True
                        result["receipt"] = str(write_run_receipt(result, receipt_dir))
                except Exception:
                    if writing and "receipt" not in result:
                        raise
                    CP.log.exception("Price recording session failed")
            if spend and "receipt" not in result:
                result["receipt"] = str(write_run_receipt(result, receipt_dir))
    return result


@contextmanager
def _no_lock():
    yield


def _print(result: dict) -> None:
    print(f"stage5 screen [{result['mode']}] {result['screen_config_id']} prompt={result['prompt_version']} "
          f"spend={result['spend']} run={result['run_id']}")
    for did, d in result["districts"].items():
        tail = (f"est<=${d['worst_case_estimate_usd']:.4f}" if "worst_case_estimate_usd" in d else
                f"screened={d.get('screened', 0)} finals={d.get('finals')} holds={d.get('hold_causes')} "
                f"voter_errors={d.get('voter_errors', 0)} reused_calls={d.get('reused_calls', 0)} "
                f"spend=${d.get('spend_usd', 0.0):.4f}" + (" DISTRICT CAP" if d.get("district_capped") else ""))
        print(f"  {did}: tierAB={d['candidates']} reused={d['reused']} not_screenable={d['not_screenable']} "
              f"to_screen={d['to_screen']} {tail}")
    if result["halted"]:
        print(f"  HALTED: {result['halted']}")
    print(f"  run spend ${result['run_spend_usd']:.4f}" + (f"; receipt {result['receipt']}" if result.get("receipt") else ""))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Stage 5 screening council — SHADOW runner (P2b #1134)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--district", action="append", help="district_id (repeatable)")
    g.add_argument("--batch", help="a batch id: screens its districts")
    ap.add_argument("--spend", action="store_true", help="make the paid calls (default: report only)")
    a = ap.parse_args(argv)
    dids = a.district or batch_districts(a.batch)
    try:
        result = run_screen(dids, spend=a.spend)
    except (ScreenRefused, ScreenConfigError, MC.ModelAbsentError, MC.ModelRetiringError) as e:
        raise SystemExit(f"refused: {e}")
    _print(result)


if __name__ == "__main__":
    main()
