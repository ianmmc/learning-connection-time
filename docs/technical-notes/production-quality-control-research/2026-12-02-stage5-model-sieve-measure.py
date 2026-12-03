#!/usr/bin/env python3
"""Stage 5 (gate@5) model sieve — can two cheap cross-family models do the gate@5 screen AND say WHERE the
bell schedule is, and what happens downstream when they are wrong?

READ-ONLY against both databases (SELECT only); no pipeline stage runs, no stage state changes. Default
mode reads ONLY the response cache (`data/cache/stage5-sieve/`, gitignored) and reproduces every table
at zero spend. `--spend --part N [--phase pilot|main]` makes the missing paid calls (OpenRouter).

Reused from the 2026-12-01 bake-off script (imported via importlib, not re-spelled): population loader
(`load_population`: canonical non-gt records, labels, pilot hold-out of 6 seeded districts), payload
builder (`build_payload`: `release.best_send` with human facets removed, densest-text fallback, URL
prepended, head-truncated at 60,000 chars), `post` (requests; no attribution headers), `_key`
(`stage7_extract.openrouter.resolve_key`, never printed), `live_models`, `key_usage`, `wilson`, `sha`,
`parse_content`, and its cache readers (`cached_llm`, for yesterday's binary verdicts on the SAME
payloads). Mirrored (the bake-off's `Budget` hard-codes its own ledger): the budget governor, here with
a $10.00 total cap and per-part sub-caps; each call's cost is OpenRouter's returned `usage.cost`.

Production predicates/functions imported LIVE:
  * positive class ....... `release.TARGET_LABELS` (via the bake-off loader); facets via its loader
  * Q1 population ........ Stage-5 signal `n_times_in_window >= 1`
  * time matching ........ `stage5_filter.build_signals.time_positions` (the Stage-5 TIME_RE + to_minutes);
                           compared on the 12-hour clock face (minutes mod 720) because to_minutes'
                           bare-time heuristic maps 1-6 to PM
  * extraction (Parts 2/3) `process_governance.stage7_run._call` (= stage6 `build_request` + the production
                           prompt id from the council config + `openrouter.call` with `size_max_tokens`),
                           `stage7_extract.parse.parse_schedules`, `aggregate.consensus_school_facts`
                           (voters, then the judge ONLY on unresolved — as `_run_district` does), the
                           per-district consensus context `stage7_run.consensus_context_for_district`
                           (live labels + live CCD roster; read-only), council configs from
                           `stage6_handoff.councils.load_configs`. ONE runtime deviation: the production
                           client's attribution headers (repo/project name) are blanked IN THIS PROCESS
                           (`OR.ATTRIBUTION_HEADERS = {}`) so no project identity is sent.
  * plausibility ......... `aggregate.gross_from_times` / `aggregate.PLAUSIBLE` (240-510)
  * band value ........... `aggregate.aggregate_band` over the approved receipt's non-excluded schools
                           (C0 asserts it reproduces all written band values first)
  * school year .......... `utilities.school_year.content_school_year` (the Stage-5 signal's own parser)
  * out-of-window facet .. `release.human_held_out_of_window`
  * name key ............. `common.school_match.norm_school`

VERIFIED TRUTH = the latest `approved` stage8_approval receipt per district behind `bell_schedules`
(LCT DB). gt:// records excluded everywhere; the GT curation corpus is not used.

Check-map:
  C0  verified-truth reproduction: aggregate_band(receipt schools) == receipt band == bell_schedules rows.
  C1  population, truncation, schema-valid rate, spend by part, per-model cost & latency per 1k docs.
  C2  Q2 accuracy vs human (each model raw / region-gated; both-agree + human-on-disagreement; Wilson 95%)
      and yesterday's binary-only verdicts on the SAME records.
  C3  anchor verification in code (verbatim; whitespace/case-normalised), by model.
  C4  Q3 facet agreement per facet, positives and negatives separately; social_feed frequency only.
  C5  region value vs verified truth: per-fact / per-record coverage of receipt start+end; region share.
  C6  Q5/Q6 day_type vs `nonstandard_day`; school_year vs `content_school_year` (URL) and out_of_window.
  P2  region-only vs full-representation production extraction vs receipt facts (±15 on the pair).
  P3  false-keep harm: production extraction on labelled negatives; band-value impact on written bands.
  P4  stronger-model referee on both-models-vs-human disagreements (proposal list, NOT relabelling).
Every check prints `NOTHING MEASURED` on an empty sweep; verdict lines are computed from the counts.

Findings at the 2026-12-02/03 run (RE-RUN for current numbers; ledger $4.56 = sum of returned usage.cost):
  * Part 1 shrunk by the governor to 1,290 of 1,957 docs (645 pos / 645 neg, seeded). Pair with human on
    disagreement: R .980 / S .969 / 7.4% to human; yesterday's binary pair on the same docs R .991 / S .967 /
    5.2% — the structured ask cost recall (gemini R .966 -> .943). Anchors: deepseek 99.6% verified
    (normalised), gemini 90.2%. Union regions cover 395/439 receipt facts (ceiling 398) at median 17% of chars.
  * Part 2: region-only text reproduces 186/287 receipt facts vs 261/287 from the full representation.
  * Part 3: 56% of screen-kept negatives yield >=1 accepted fact; if unreviewed, 6/160 written band values
    move (-43..+2 min). Part 4: the referee sides with the two models on 29/33 disagreements.
  * The production image council's voter google/gemini-2.5-flash is absent from the live catalog.

Usage:
  python3 <this>                                    # cache only, zero spend, all tables + CSVs
  python3 <this> --spend --part 1 --phase pilot     # prompt tuning on the pilot districts only
  python3 <this> --spend --part 1|2|3|4             # main runs (20-doc dry estimate first, auto-shrink)
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import random
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common.school_match import norm_school
from infrastructure.acquisition.common.timeutil import hhmm_to_min
from infrastructure.acquisition.process_governance import stage7_run as S7
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage6_handoff import prompts as P6
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.acquisition.stage7_extract import parse as PARSE
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.database.connection import session_scope
from infrastructure.utilities import school_year as SY

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
_spec = importlib.util.spec_from_file_location(
    "bakeoff_20261201", HERE / "2026-12-01-stage5-classifier-bakeoff-measure.py")
BK = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BK)

NOTHING = "NOTHING MEASURED"
CACHE = REPO / "data" / "cache" / "stage5-sieve"          # gitignored (data/cache/)
LEDGER = CACHE / "ledger.jsonl"
REFEREE_CSV = HERE / "2026-12-02-stage5-model-sieve-referee.csv"
FALSEKEEP_CSV = HERE / "2026-12-02-stage5-model-sieve-false-keeps.csv"
SEED = 20261202
TOTAL_CAP = 10.00
PART_CAPS = {1: 4.50, 2: 1.50, 3: 1.00, 4: 2.60}   # P4 lowered from 3.00 after part 1: key-usage delta ran 1.37 USD above the ledger
N_DRY = 20
N_P2, N_P3, N_P4 = 120, 200, 150
DSK, GEM = "deepseek/deepseek-v4.1-flash-1017", "google/gemini-3.1-flash-lite"
REFEREE = "anthropic/claude-sonnet-5.5"
SHORT = {DSK: "dsk", GEM: "gem", REFEREE: "ref"}
HUMAN_FACETS = ["news_feed", "community_calendar", "academic_calendar", "office_building_hours",
                "other_schedule", "board", "sports", "transportation"]
OTHER_ENUM = HUMAN_FACETS + ["social_feed", "none"]

# ============================== Part-1 screen: frozen prompt + schema ==============================
SCREEN_VERSION = "sieve-v2-2026-12-02"     # tuned on the pilot districts only (see PILOT_NOTES)
PILOT_NOTES = ("v1 pilot (45 docs): deepseek finish=length with empty output on 6/45 at max_tokens 5000 (reasoning "
               "consumed the budget); gemini anchors verified 19/29 — it dropped the '|' cell separators of table "
               "representations and assembled anchors across cells. v2: anchor instructions name the '|' "
               "separators and single-line copying; deepseek max_tokens 16000.")
REGION = {
    "type": "object",
    "properties": {
        "start_anchor": {"type": "string"},
        "end_anchor": {"type": "string"},
        "schools": {"type": "array", "items": {"type": "string"}},
        "day_type": {"type": "string", "enum": ["regular", "nonstandard", "unclear"]},
        "school_year": {"type": ["string", "null"]},
    },
    "required": ["start_anchor", "end_anchor", "schools", "day_type", "school_year"],
    "additionalProperties": False,
}
SCREEN_SCHEMA = {
    "type": "object",
    "properties": {
        "has_bell_schedule": {"type": "boolean"},
        "bell_regions": {"type": "array", "items": REGION},
        "other_time_content": {"type": "array", "items": {"type": "string", "enum": OTHER_ENUM}},
    },
    "required": ["has_bell_schedule", "bell_regions", "other_time_content"],
    "additionalProperties": False,
}
REFEREE_SCHEMA = {
    "type": "object",
    "properties": {**SCREEN_SCHEMA["properties"], "reason": {"type": "string"},
                   "supporting_quote": {"type": "string"}},
    "required": SCREEN_SCHEMA["required"] + ["reason", "supporting_quote"],
    "additionalProperties": False,
}
SCREEN_PROMPT = """You screen public school-district web documents for a research project that measures instructional time. Read the document and answer with a JSON object.

has_bell_schedule: true only when the document text itself states, for one or more K-12 schools or grade levels, the REGULAR school day's start AND end times: a bell or period schedule, a list of schools with start and end times, a sentence such as "School hours are 8:00 a.m. to 3:10 p.m.", or an explicit statement of daily instructional minutes. It is false when the only clock times are for something else (calendars, events, news, athletics, board meetings, office or building hours, bus times), when the page only links to or mentions a schedule without its times, or when the only school-day times are for early-release, late-start, half-day, exam, testing or summer days. Other material on the page does not change the answer; the school year does not matter.

bell_regions: one entry per contiguous block of the document that states school-day times (regular OR non-regular days). A table or list of many schools is ONE block, not one entry per row. For each block:
- start_anchor: 3 to 12 consecutive words copied character for character from ONE line at the very beginning of the block (its heading or first line).
- end_anchor: 3 to 12 consecutive words copied character for character from ONE line at the very end of the block (the last line that belongs to the schedule). It must come after start_anchor in the document.
  Anchors are located by exact text search, so copy them exactly as the characters appear in the document: keep every punctuation mark, dash and table separator "|" (tables are often rendered with "|" between cells), and never assemble an anchor from different rows or columns.
- schools: the school names or grade levels the block applies to, exactly as written; [] if none are named.
- day_type: "regular" for a normal full school day; "nonstandard" for early-release, late-start, minimum or half day, exam, testing, summer or other special days; "unclear" if the document does not say.
- school_year: the school year exactly as written for that block (e.g. "2025-2026"), or null if none is stated. Do not infer it.
Use [] when the document states no school-day times. Never calculate minutes; only copy what the document says.

other_time_content: every kind of clock-time content in the document that is NOT a school-day bell schedule, chosen from: news_feed (news posts, announcements, blog entries), community_calendar (event listings or calendars of events), academic_calendar (school-year calendar: holidays, first and last day), office_building_hours (office, front-desk, building, registration or staff hours), other_schedule (other schedules such as before/after care, meals, library, testing logistics), board (board or public meetings), sports (athletics and activities), transportation (bus routes, pick-up and drop-off times), social_feed (embedded social-media posts). Use ["none"] when there is no such content.

Reply with the JSON object only."""
REFEREE_PROMPT = SCREEN_PROMPT.replace(
    "Reply with the JSON object only.",
    "reason: one sentence explaining the has_bell_schedule answer.\n"
    "supporting_quote: copy verbatim, up to 200 characters, the document text that best supports the "
    "has_bell_schedule answer (\"\" only if the document is empty).\n\nReply with the JSON object only.")
SCREEN_MODELS = {
    # bake-off settings carried over (deepseek needs low reasoning effort + headroom); output budgets raised
    # for the larger structured reply.
    DSK: {"max_tokens": 16000, "extra": {"reasoning": {"effort": "low"}}, "seed": True},
    GEM: {"max_tokens": 3000, "extra": {}, "seed": True},
    REFEREE: {"max_tokens": 3000, "extra": {}, "seed": False},
}


# ============================== budget (mirrors BK.Budget with part caps) ==============================
_lock = threading.Lock()


def ledger_rows():
    if not LEDGER.exists():
        return []
    return [json.loads(x) for x in LEDGER.read_text().splitlines() if x.strip()]


def spent_by_part():
    out = Counter()
    for r in ledger_rows():
        out[r["part"]] += r["cost"]
    return out


class Budget:
    def __init__(self, part):
        self.part = part
        sp = spent_by_part()
        self.part_spent, self.total_spent = sp[part], sum(sp.values())
        self.reserved, self.refused = 0.0, 0

    def remaining(self):
        return min(PART_CAPS[self.part] - self.part_spent, TOTAL_CAP - self.total_spent) - self.reserved

    def reserve(self, est):
        with _lock:
            if est > self.remaining():
                self.refused += 1
                return False
            self.reserved += est
            return True

    def settle(self, est, actual, entry):
        with _lock:
            self.reserved -= est
            self.part_spent += actual
            self.total_spent += actual
            CACHE.mkdir(parents=True, exist_ok=True)
            with open(LEDGER, "a") as fh:
                fh.write(json.dumps({**entry, "part": self.part, "cost": actual, "ts": time.time()}) + "\n")


def snapshot_key_usage(tag):
    """The key's cumulative usage figure (a dollar number from GET /key; the key itself is never printed)."""
    try:
        u = BK.key_usage()
    except Exception as e:  # noqa: BLE001
        u = f"unavailable ({type(e).__name__})"
    CACHE.mkdir(parents=True, exist_ok=True)
    with open(CACHE / "key_usage.jsonl", "a") as fh:
        fh.write(json.dumps({"tag": tag, "usage": u, "ledger": sum(spent_by_part().values()), "ts": time.time()}) + "\n")
    print(f"  key usage [{tag}]: {u}   ledger total ${sum(spent_by_part().values()):.4f}")


# ============================== screen calls (Parts 1 + 4) ==============================
def screen_path(model, version, payload):
    return CACHE / "screen" / f"{BK.sha(model, version, payload)}.json"


def cached_screen(model, payload, version=SCREEN_VERSION):
    fp = screen_path(model, version, payload)
    return json.loads(fp.read_text()) if fp.exists() else None


def call_screen(model, payload, live, budget, version=SCREEN_VERSION):
    fp = screen_path(model, version, payload)
    if fp.exists():
        return json.loads(fp.read_text())
    cfg = SCREEN_MODELS[model]
    is_ref = model == REFEREE
    price = (live.get(model) or {}).get("pricing") or {}
    pin, pout = float(price.get("prompt") or 0), float(price.get("completion") or 0)
    est = (len(payload) / 2.5 + 2000) * pin + cfg["max_tokens"] * pout
    if not budget.reserve(est):
        return {"error": "budget_refused"}
    sp = set((live.get(model) or {}).get("supported_parameters") or [])
    body = {"model": model,
            "messages": [{"role": "system", "content": REFEREE_PROMPT if is_ref else SCREEN_PROMPT},
                         {"role": "user", "content": "DOCUMENT START\n" + payload + "\nDOCUMENT END"}],
            "max_tokens": cfg["max_tokens"],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "bell_referee" if is_ref else "bell_sieve", "strict": True,
                "schema": REFEREE_SCHEMA if is_ref else SCREEN_SCHEMA}},
            "provider": {"require_parameters": True},
            "usage": {"include": True}}
    if "temperature" in sp:
        body["temperature"] = 0
    if cfg["seed"] and "seed" in sp:
        body["seed"] = SEED
    for k, v in cfg["extra"].items():
        if k in sp:
            body[k] = v
    t0 = time.monotonic()
    resp, err = BK.post("/chat/completions", body, timeout=240)
    ms = int((time.monotonic() - t0) * 1000)
    if resp is None or resp.status_code != 200:
        budget.settle(est, 0.0, {"kind": "screen-error", "model": model})
        return {"error": f"http {resp.status_code if resp is not None else err[0]}"}
    d = resp.json()
    if "error" in d and not d.get("choices"):
        budget.settle(est, 0.0, {"kind": "screen-error", "model": model})
        return {"error": f"api error: {json.dumps(d['error'])[:200]}"}
    u = d.get("usage") or {}
    cost = u.get("cost")
    cost_est = cost is None
    if cost is None:
        cost = (u.get("prompt_tokens") or 0) * pin + (u.get("completion_tokens") or 0) * pout
    ch = (d.get("choices") or [{}])[0]
    rec = {"model": model, "version": version, "provider": d.get("provider"), "served_model": d.get("model"),
           "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens"),
           "cost": cost, "cost_estimated": cost_est, "latency_ms": ms, "finish_reason": ch.get("finish_reason"),
           "raw": (ch.get("message") or {}).get("content") or "",
           "sent_params": sorted(k for k in body if k != "messages")}
    budget.settle(est, cost, {"kind": "screen", "model": model})
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(rec))
    return rec


def schema_check(obj, referee=False):
    """Strict-schema conformance checked in code (OpenRouter: enforcement varies by provider)."""
    if not isinstance(obj, dict):
        return False
    req = REFEREE_SCHEMA["required"] if referee else SCREEN_SCHEMA["required"]
    if set(obj) != set(req) or not isinstance(obj["has_bell_schedule"], bool):
        return False
    if not isinstance(obj["bell_regions"], list) or not isinstance(obj["other_time_content"], list):
        return False
    if any(x not in OTHER_ENUM for x in obj["other_time_content"]):
        return False
    for g in obj["bell_regions"]:
        if not isinstance(g, dict) or set(g) != set(REGION["required"]):
            return False
        if not (isinstance(g["start_anchor"], str) and isinstance(g["end_anchor"], str)
                and isinstance(g["schools"], list) and g["day_type"] in ("regular", "nonstandard", "unclear")
                and (g["school_year"] is None or isinstance(g["school_year"], str))):
            return False
    if referee and not (isinstance(obj.get("reason"), str) and isinstance(obj.get("supporting_quote"), str)):
        return False
    return True


def screen_view(c, payload, referee=False):
    """Parsed + code-verified view of one cached screen call."""
    if not c or c.get("error"):
        return None
    obj = BK.parse_content(c.get("raw"))
    ok = schema_check(obj, referee)
    v = {"ok": ok, "verdict": obj["has_bell_schedule"] if ok else None, "regions": [], "other": [],
         "cost": c["cost"], "latency_ms": c["latency_ms"], "finish": c.get("finish_reason"),
         "provider": c.get("provider"), "obj": obj if ok else None}
    if not ok:
        return v
    v["other"] = obj["other_time_content"]
    nt = None
    for g in obj["bell_regions"]:
        vb = region_span(payload, g["start_anchor"], g["end_anchor"], normalised=False)
        if nt is None:
            nt = _norm_index(payload)
        nm = region_span(payload, g["start_anchor"], g["end_anchor"], normalised=True, nt=nt)
        v["regions"].append({**g, "span_verbatim": vb, "span_norm": nm})
    return v


# ============================== anchor verification (code, not model) ==============================
MIN_ANCHOR = 4


def _norm_index(s):
    """(normalised string, map normalised-index -> original index): lowercase, whitespace runs -> one space."""
    out, idx, prev_ws = [], [], False
    for i, ch in enumerate(s):
        if ch.isspace():
            if prev_ws:
                continue
            out.append(" ")
            idx.append(i)
            prev_ws = True
        else:
            out.append(ch.lower())
            idx.append(i)
            prev_ws = False
    return "".join(out), idx


def _norm(s):
    return " ".join(s.split()).lower()


def region_span(payload, sa, ea, normalised, nt=None):
    """(start, end) original-text offsets of the region bounded by the two anchors, or None. The end
    anchor must occur at/after the start anchor's position."""
    if not sa or not ea or len(sa.strip()) < MIN_ANCHOR or len(ea.strip()) < MIN_ANCHOR:
        return None
    if not normalised:
        i = payload.find(sa)
        if i < 0:
            return None
        k = payload.find(ea, i)
        return None if k < 0 else (i, k + len(ea))
    ns, idx = nt or _norm_index(payload)
    a, b = _norm(sa), _norm(ea)
    i = ns.find(a)
    if i < 0:
        return None
    k = ns.find(b, i)
    if k < 0:
        return None
    end_n = k + len(b) - 1
    return (idx[i], idx[end_n] + 1)


def merge_spans(spans):
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def verified_spans(view):
    return [g["span_norm"] for g in (view or {}).get("regions", []) if g["span_norm"]]


def clock_face_minutes(txt):
    """Stage-5 time tokens (time_positions) on the 12-hour clock face."""
    return {m % 720 for _p, m in BS.time_positions(txt)}


# ============================== production extraction (Parts 2 + 3) ==============================
def _blank_attribution():
    # runtime-only: the production client's attribution headers carry the repo/project name.
    OR.ATTRIBUTION_HEADERS = {}
    OR._client.cache_clear()


def extract_path(model, prompt_id, kind, content):
    mt = OR.size_max_tokens(S7._content_n_times(kind, content))
    return CACHE / "extract" / f"{BK.sha(model, prompt_id, kind, str(mt), BK.sha(content))}.json"


def call_extract(model, prompt_id, kind, content, live, budget):
    """One production `_call` (cached). budget=None -> cache only."""
    fp = extract_path(model, prompt_id, kind, content)
    if fp.exists():
        return json.loads(fp.read_text())
    if budget is None:
        return None
    price = (live.get(model) or {}).get("pricing") or {}
    pin, pout = float(price.get("prompt") or 0), float(price.get("completion") or 0)
    mt = OR.size_max_tokens(S7._content_n_times(kind, content))
    n_in = (len(content) / 2.5 if isinstance(content, str) and kind == "text" else 3000) + 3000
    est = n_in * pin * 2 + mt * pout      # x2: a truncation retry re-bills the prompt
    if not budget.reserve(est):
        return {"error": "budget_refused", "ok": False}
    res = S7._call(model, prompt_id, kind, content)   # BillingAuthError propagates
    rec = asdict(res)
    cost = res.cost_usd
    if cost is None:
        cost = (res.prompt_tokens or 0) * pin + (res.completion_tokens or 0) * pout
    rec["cost"] = cost
    budget.settle(est, cost if res.was_billed else 0.0, {"kind": "extract", "model": model})
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(rec))
    return rec


def run_council(content, kind, cfg, rep_ctx, live, budget):
    """The `_run_district` per-rep council: both voters -> consensus -> judge only on unresolved."""
    model_rows, calls = {}, []
    for m in cfg["voters"]:
        c = call_extract(m, P6.select_prompt_id(cfg, m), kind, content, live, budget)
        if c is None or c.get("error") == "budget_refused":
            return None
        model_rows[m] = PARSE.parse_schedules(c["content"]) if c["ok"] else []
        calls.append(c)
    v_acc, v_unres = AGG.consensus_school_facts(model_rows, context=rep_ctx)
    acc, unres, jrows = v_acc, v_unres, []
    if v_unres and cfg.get("judge"):
        jm = cfg["judge"]
        j = call_extract(jm, P6.select_prompt_id(cfg, jm), kind, content, live, budget)
        if j is None or j.get("error") == "budget_refused":
            return None
        jrows = PARSE.parse_schedules(j["content"]) if j["ok"] else []
        calls.append(j)
        acc, unres = AGG.consensus_school_facts(model_rows, {jm: jrows}, context=rep_ctx)
    raw = [f for rows in model_rows.values() for f in rows] + jrows
    return {"voter_accepted": v_acc, "accepted": acc, "unresolved": unres, "raw": raw,
            "judged": bool(jrows) or len(calls) > len(cfg["voters"]),
            "cost": sum(c.get("cost") or 0 for c in calls),
            "errors": [c.get("error_kind") or "err" for c in calls if not c.get("ok")]}


# ============================== data ==============================
def payload_file(r):
    """The file behind BK.build_payload (same selection, so Parts 2/3 can resolve the untruncated file)."""
    bs = REL.best_send(r["reps"], r["signals"], {})
    if bs and bs[0]["kind"] == "text":
        return bs[0]["file"]
    pool = REL.sendable_text_reps(r["reps"])
    return max(pool, key=lambda x: ((x.get("n_times") or 0), (x.get("n_chars") or 0)))["filename"] if pool else None


def load_truth():
    """Latest approved receipt per district + school_fact rows + bell_schedules band values."""
    with gdb.get_engine().connect() as c:
        rows = c.execute(text(
            "SELECT DISTINCT ON (district_id) district_id, approval_id, receipt_json FROM stage8_approval "
            "WHERE disposition = 'approved' ORDER BY district_id, created_at DESC")).all()
        sf = {r.fact_id: r for r in c.execute(text(
            "SELECT fact_id, rec_key, source_file, band, school, start_time, end_time FROM school_fact"))}
        labels = dict(c.execute(text("SELECT rec_key, primary_label FROM label")).fetchall())
    with session_scope() as s:
        bsched = {(str(d), b): m for d, b, m in s.execute(text(
            "SELECT district_id, grade_level, instructional_minutes FROM bell_schedules"))}
    receipts = {d: (json.loads(rj) if isinstance(rj, str) else rj) for d, _a, rj in rows}
    return receipts, sf, bsched, labels


def receipt_facts(receipts, sf):
    """{rec_key: [fact dicts]} — receipt schools that are council facts (not excluded, not human-added)."""
    out = defaultdict(list)
    for d, rc in receipts.items():
        for b, bd in (rc.get("bands") or {}).items():
            for s in bd.get("schools") or []:
                if s.get("excluded") or s.get("human_added"):
                    continue
                f = sf.get(s.get("fact_id"))
                if not f:
                    continue
                out[s["rec_key"]].append({"district_id": d, "band": b, "school": f.school,
                                          "start": f.start_time, "end": f.end_time,
                                          "source_file": f.source_file})
    return out


def interleave(strata, seed):
    """Round-robin over seeded-shuffled strata, so every prefix is (approximately) stratified."""
    rng = random.Random(seed)
    lists = []
    for k in sorted(strata):
        xs = sorted(strata[k], key=lambda r: r["rec_key"])
        rng.shuffle(xs)
        lists.append(xs)
    out = []
    while any(lists):
        for xs in lists:
            if xs:
                out.append(xs.pop(0))
    return out


def plan_path(part):
    return CACHE / f"plan_part{part}.json"


def read_plan(part):
    fp = plan_path(part)
    return json.loads(fp.read_text()) if fp.exists() else None


# ============================== populations ==============================
def nwin(r):
    return (r["signals"] or {}).get("n_times_in_window") or 0


def part1_population(recs):
    ev = [r for r in recs if not r["pilot"] and r["cls"] in ("pos", "neg") and nwin(r) >= 1]
    BK.attach_payloads(ev)
    return [r for r in ev if r["payload"]]


def screened_pop(recs):
    p1 = read_plan(1)
    return part1_order(part1_population(recs))[:p1["n_chosen"]] if p1 else []


def part1_order(pop):
    return interleave({"pos": [r for r in pop if r["cls"] == "pos"],
                       "neg": [r for r in pop if r["cls"] == "neg"]}, SEED)


def views_for(rows, model):
    return {r["rec_key"]: screen_view(cached_screen(model, r["payload"]), r["payload"]) for r in rows}


def keep(v):
    """Screen decision for one model: KEEP when it says yes or failed (fail-open, as the bake-off)."""
    return v is None or not v["ok"] or v["verdict"] is True


def part3_units(pop, V):
    negs = [r for r in pop if r["cls"] == "neg"]
    kept = [r for r in negs if V[DSK].get(r["rec_key"]) and V[GEM].get(r["rec_key"])
            and (keep(V[DSK][r["rec_key"]]) or keep(V[GEM][r["rec_key"]]))]
    kk = {r["rec_key"] for r in kept}
    strata = {"screen_kept": kept}
    for fct in ("office_building_hours", "other_schedule", "board", "sports", "transportation"):
        strata[fct] = [r for r in negs if r["rec_key"] not in kk and (r["facets"] or {}).get(fct) == "yes"]
    strata["no_facet"] = [r for r in negs if r["rec_key"] not in kk
                          and not any(v == "yes" for v in (r["facets"] or {}).values())]
    # all screen-kept negatives first (the population the question is about), then the facet strata
    rest = interleave({k: v for k, v in strata.items() if k != "screen_kept"}, SEED + 3)
    seen, out = set(), []
    for r in sorted(kept, key=lambda x: x["rec_key"]) + rest:
        if r["rec_key"] in seen:
            continue
        seen.add(r["rec_key"])
        st = "screen_kept" if r["rec_key"] in kk else next(
            k for k, v in strata.items() if k != "screen_kept" and any(x["rec_key"] == r["rec_key"] for x in v))
        out.append((r, st))
    return out[:N_P3]


def part4_units(pop, V):
    dis = defaultdict(list)
    for r in pop:
        a, b = V[DSK].get(r["rec_key"]), V[GEM].get(r["rec_key"])
        if not (a and b and a["ok"] and b["ok"]) or a["verdict"] != b["verdict"]:
            continue
        if a["verdict"] != (r["cls"] == "pos"):
            dis["human_pos/models_no" if r["cls"] == "pos" else "human_neg/models_yes"].append(r)
    total = sum(len(v) for v in dis.values())
    return interleave(dis, SEED + 4)[:N_P4], {k: len(v) for k, v in dis.items()}, total


# ============================== spend ==============================
def run_jobs(jobs, workers=12):
    out = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(f) for f in jobs]
        for i, f in enumerate(as_completed(futs), 1):
            out.append(f.result())
            if i % 200 == 0:
                print(f"    {i}/{len(jobs)}  ledger=${sum(spent_by_part().values()):.4f}", flush=True)
    return out


def estimate_and_shrink(part, units, size_of, unit_cost_of, budget):
    """Run the first N_DRY units (dry sample), estimate the whole list by cost-per-char, shrink if over cap."""
    dry = units[:N_DRY]
    costs = [unit_cost_of(u) for u in dry]
    chars = [size_of(u) for u in dry]
    cpc = sum(costs) / max(1, sum(chars))
    est_all = cpc * sum(size_of(u) for u in units)
    room = budget.remaining() + sum(costs)        # dry spend is already part of the estimate
    n = len(units)
    if est_all > room:
        acc, n = 0.0, 0
        for u in units:
            acc += cpc * size_of(u)
            if acc > 0.9 * room:
                break
            n += 1
    plan = {"part": part, "n_units": len(units), "n_chosen": n, "dry_n": len(dry), "dry_cost": sum(costs),
            "est_cost_all": round(est_all, 4), "room_at_start": round(room, 4), "shrunk": n < len(units)}
    plan_path(part).write_text(json.dumps(plan))
    print(f"  part {part} dry estimate: {plan}")
    return units[:n]


def spend(args, recs):
    CACHE.mkdir(parents=True, exist_ok=True)
    budget = Budget(args.part)
    print(f"part {args.part}: part spent ${budget.part_spent:.4f} / cap ${PART_CAPS[args.part]}; "
          f"total ${budget.total_spent:.4f} / ${TOTAL_CAP}")
    snapshot_key_usage(f"before part{args.part} {args.phase}")
    live = BK.live_models()
    pop = screened_pop(recs)
    if args.part == 1:
        for m in (DSK, GEM):
            if m not in live:
                raise SystemExit(f"{m} not in the live catalog")
        if args.phase == "pilot":
            rows = [r for r in recs if r["pilot"] and r["cls"] in ("pos", "neg") and nwin(r) >= 1]
            BK.attach_payloads(rows)
            rows = [r for r in rows if r["payload"]]
        else:
            order = part1_order(part1_population(recs))

            def unit_cost(r):
                return sum((call_screen(m, r["payload"], live, budget) or {}).get("cost") or 0 for m in (DSK, GEM))
            rows = estimate_and_shrink(1, order, lambda r: len(r["payload"]), unit_cost, budget)
        for m in (DSK, GEM):
            res = run_jobs([(lambda r=r, m=m: call_screen(m, r["payload"], live, budget)) for r in rows])
            print(f"  {m}: {len(res)} calls; errors {Counter(x.get('error') for x in res if x.get('error'))}")
    elif args.part in (2, 3):
        _blank_attribution()
        cfgs = C6.load_configs()
        for cfg in [_council_for("text", cfgs)]:
            for m in cfg["voters"] + [cfg["judge"]]:
                if m not in live:
                    raise SystemExit(f"production council model {m} not in the live catalog")
        units = part2_units(pop, recs) if args.part == 2 else [
            u for u, _st in part3_units(pop, {DSK: views_for(pop, DSK), GEM: views_for(pop, GEM)})]
        ctxs = {}
        jobs_for = part2_jobs if args.part == 2 else part3_jobs

        def unit_cost(u):
            return sum(x["cost"] for x in (jobs_for(u, cfgs, ctxs, live, budget) or []) if x)
        chosen = estimate_and_shrink(args.part, units, lambda u: unit_size(u, args.part), unit_cost, budget)
        run_jobs([(lambda u=u: jobs_for(u, cfgs, ctxs, live, budget)) for u in chosen], workers=8)
    elif args.part == 4:
        if REFEREE not in live:
            raise SystemExit(f"{REFEREE} not in the live catalog")
        V = {DSK: views_for(pop, DSK), GEM: views_for(pop, GEM)}
        units, _dirs, _t = part4_units(pop, V)

        def unit_cost(r):
            return (call_screen(REFEREE, r["payload"], live, budget) or {}).get("cost") or 0
        chosen = estimate_and_shrink(4, units, lambda r: len(r["payload"]), unit_cost, budget)
        res = run_jobs([(lambda r=r: call_screen(REFEREE, r["payload"], live, budget)) for r in chosen], 6)
        print(f"  referee: {len(res)} calls; errors {Counter(x.get('error') for x in res if x.get('error'))}")
    print(f"  refused for budget: {budget.refused}; part spent ${budget.part_spent:.4f}")
    snapshot_key_usage(f"after part{args.part} {args.phase}")


# ---- Part 2 / 3 units
_ctx_lock = threading.Lock()


def district_ctx(did, ctxs, labels):
    with _ctx_lock:
        if did not in ctxs:
            ctxs[did] = S7.consensus_context_for_district(did, labels)
        return ctxs[did]


_TRUTH = {}


def truth():
    if not _TRUTH:
        receipts, sf, bsched, labels = load_truth()
        _TRUTH.update(receipts=receipts, sf=sf, bsched=bsched, labels=labels,
                      rfacts=receipt_facts(receipts, sf))
    return _TRUTH


def union_region_text(r):
    spans = []
    for m in (DSK, GEM):
        spans += verified_spans(screen_view(cached_screen(m, r["payload"]), r["payload"]))
    spans = merge_spans(spans)
    return "\n...\n".join(r["payload"][a:b] for a, b in spans)


_P2_SKIP = Counter()


def part2_units(pop, recs):
    _P2_SKIP.clear()
    T = truth()
    byk = {r["rec_key"]: r for r in pop}
    units = []
    for rk in sorted(T["rfacts"]):
        r = byk.get(rk)
        if not r:
            continue
        rt = union_region_text(r)
        if not rt.strip():
            continue
        sfile = Counter(f["source_file"] for f in T["rfacts"][rk]).most_common(1)[0][0]
        kind = next((x.get("file_kind") for x in r["reps"] if x.get("filename") == sfile), "text")
        if kind == "image":
            # the production image council's voter google/gemini-2.5-flash is absent from the live
            # OpenRouter catalog (checked 2026-12-02) — the full arm cannot run as configured.
            _P2_SKIP["image_source_file"] += 1
            continue
        kind = "text"
        units.append({"rec": r, "region": rt, "source_file": sfile, "kind": kind})
    random.Random(SEED + 2).shuffle(units)
    return units[:N_P2]


def unit_size(u, part):
    if part == 2:
        return len(u["region"]) + (4000 if u["kind"] == "image" else len(u["rec"]["payload"]))
    return len(u["payload"])


def _council_for(kind, cfgs):
    return next(c for c in cfgs.values() if kind in c["input_kinds"])


def part2_jobs(u, cfgs, ctxs, live, budget):
    T = truth()
    r = u["rec"]
    ctx = S7._rep_consensus_context(district_ctx(r["district_id"], ctxs, T["labels"]), r["rec_key"])
    try:
        full = S7.resolve_content(r["ddir"], r["rec_key"], u["source_file"], u["kind"])
    except OSError:
        return [None]
    a = run_council(u["region"], "text", _council_for("text", cfgs), ctx, live, budget)
    b = run_council(full, u["kind"], _council_for(u["kind"], cfgs), ctx, live, budget)
    return [a, b]


def part3_content(r):
    f = payload_file(r)
    return S7.resolve_content(r["ddir"], r["rec_key"], f, "text") if f else None


def part3_jobs(r, cfgs, ctxs, live, budget):
    T = truth()
    ctx = S7._rep_consensus_context(district_ctx(r["district_id"], ctxs, T["labels"]), r["rec_key"])
    content = part3_content(r)
    if not content:
        return [None]
    return [run_council(content, "text", _council_for("text", cfgs), ctx, live, budget)]


# ============================== report helpers ==============================
def rs(dec, rows):
    """dec: rec_key -> send|reject|human. Returns recall/specificity (human counted as correct) + shares."""
    c = Counter((r["cls"], dec.get(r["rec_key"], "missing")) for r in rows)
    P = sum(v for (k, _d), v in c.items() if k == "pos")
    N = sum(v for (k, _d), v in c.items() if k == "neg")
    kr = c[("pos", "send")] + c[("pos", "human")]
    ks = c[("neg", "reject")] + c[("neg", "human")]
    hum = c[("pos", "human")] + c[("neg", "human")]
    return P, N, kr, ks, hum, c[("pos", "missing")] + c[("neg", "missing")]


def fmt_rs(name, dec, rows):
    P, N, kr, ks, hum, miss = rs(dec, rows)
    if not P or not N:
        return f"  {name:44s} {NOTHING}"
    return (f"  {name:44s} P={P:4d} N={N:4d} R={kr / P:.3f} {BK.wilson(kr, P)}  S={ks / N:.3f} {BK.wilson(ks, N)}"
            f"  FN={P - kr:3d} FP={N - ks:3d} human={hum / (P + N):6.1%}" + (f" missing={miss}" if miss else ""))


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def pair_dec(a, b):
    """Two single-model send/reject decisions -> agreement decides, disagreement -> human."""
    out = {}
    for k in a.keys() & b.keys():
        out[k] = a[k] if a[k] == b[k] else "human"
    return out


# ============================== report ==============================
def report(args, recs):
    pop_all = part1_population(recs)
    plan1 = read_plan(1)
    order = part1_order(pop_all)
    pop = order[:plan1["n_chosen"]] if plan1 else []
    T = truth()
    print(f"######## Stage-5 model sieve — SCREEN_VERSION={SCREEN_VERSION}  (cache-only report)")
    # ---------------- C0
    print("\n== C0: verified truth reproduces ==")
    n_b = mis = mis_bs = 0
    for d, rc in T["receipts"].items():
        for b, bd in (rc.get("bands") or {}).items():
            n_b += 1
            v, _m = AGG.aggregate_band([s.get("gross") for s in bd["schools"] if not s.get("excluded")])
            mis += v != bd.get("gross_minutes")
            mis_bs += T["bsched"].get((d, b)) != bd.get("gross_minutes")
    print(f"  approved receipts={len(T['receipts'])} bands={n_b} bell_schedules rows={len(T['bsched'])}; "
          f"aggregate_band mismatches={mis}; receipt-vs-bell_schedules mismatches={mis_bs}")
    print(f"  receipt council facts={sum(len(v) for v in T['rfacts'].values())} from {len(T['rfacts'])} records")
    # ---------------- C1
    print("\n== C1: population, spend, truncation, schema validity, cost/latency ==")
    if not pop:
        print(f"  {NOTHING} — part 1 not run")
        return
    sp = spent_by_part()
    print(f"  labelled non-gt records with n_times_in_window>=1, pilot excluded: {len(pop_all)} "
          f"({dict(Counter(r['cls'] for r in pop_all))}); screened: {len(pop)} ({dict(Counter(r['cls'] for r in pop))}); "
          f"plan={plan1}")
    lab = [r for r in recs if not r["pilot"] and r["cls"] in ("pos", "neg")]
    print(f"  Q1 filter: labelled eval records {len(lab)} -> {len(pop_all)} "
          f"(dropped pos={sum(1 for r in lab if r['cls'] == 'pos' and nwin(r) < 1)}, "
          f"neg={sum(1 for r in lab if r['cls'] == 'neg' and nwin(r) < 1)})")
    print(f"  representation: {dict(Counter(r['pnote'].split('(')[0] for r in pop))}; "
          f"truncated at {BK.MAX_CHARS} chars: {sum(1 for r in pop if r['trunc'])}")
    print(f"  spend by part (ledger): " + ", ".join(f"part{k}=${v:.4f}" for k, v in sorted(sp.items()))
          + f"; TOTAL=${sum(sp.values()):.4f} (cap ${TOTAL_CAP})")
    ku = CACHE / "key_usage.jsonl"
    if ku.exists():
        snaps = [json.loads(x) for x in ku.read_text().splitlines() if x.strip()]
        nums = [s for s in snaps if isinstance(s["usage"], (int, float))]
        if len(nums) >= 2:
            print(f"  key usage first->last snapshot: {nums[0]['usage']:.4f} -> {nums[-1]['usage']:.4f} "
                  f"(delta ${nums[-1]['usage'] - nums[0]['usage']:.4f}; ledger delta "
                  f"${nums[-1]['ledger'] - nums[0]['ledger']:.4f})")
    V = {}
    for m in (DSK, GEM):
        V[m] = views_for(pop, m)
        got = [v for v in V[m].values() if v]
        if not got:
            print(f"  {m}: {NOTHING}")
            continue
        print(f"  {m}: calls {len(got)}/{len(pop)} schema-valid {sum(v['ok'] for v in got) / len(got):.3%} "
              f"cost/1k=${1000 * sum(v['cost'] for v in got) / len(got):.3f} latency mean "
              f"{statistics.mean(v['latency_ms'] for v in got) / 1000:.1f}s p90 "
              f"{pct([v['latency_ms'] for v in got], .9) / 1000:.1f}s finish={dict(Counter(v['finish'] for v in got))} "
              f"providers={dict(Counter(v['provider'] for v in got))}")
    # ---------------- C2
    print("\n== C2: Q2 has_bell_schedule vs human label (parse failure -> keep; human-on-disagreement) ==")
    D = {}
    for m in (DSK, GEM):
        D[f"{SHORT[m]} raw"] = {k: ("send" if keep(v) else "reject") for k, v in V[m].items() if v}
        D[f"{SHORT[m]} region-gated (yes AND >=1 verified region)"] = {
            k: ("send" if (v is None or not v["ok"] or (v["verdict"] and verified_spans(v))) else "reject")
            for k, v in V[m].items() if v}
    D["pair raw: agree decides, else human"] = pair_dec(D["dsk raw"], D["gem raw"])
    D["pair region-gated: agree decides, else human"] = pair_dec(
        D["dsk region-gated (yes AND >=1 verified region)"], D["gem region-gated (yes AND >=1 verified region)"])
    for name, dec in D.items():
        print(fmt_rs(name, dec, pop))
    print("  -- yesterday's binary-only prompt (bake-off cache, same payloads) --")
    Y = {}
    for m in (DSK, GEM):
        Y[m] = {}
        for r in pop:
            c = BK.cached_llm(m, r["payload"])
            if c:
                Y[m][r["rec_key"]] = "reject" if c.get("verdict") is False else "send"
        print(fmt_rs(f"{SHORT[m]} binary (2026-12-01)", Y[m], pop))
    print(fmt_rs("pair binary: agree decides, else human", pair_dec(Y[DSK], Y[GEM]), pop))
    flips = Counter()
    for m in (DSK, GEM):
        for r in pop:
            a, b = Y[m].get(r["rec_key"]), D[f"{SHORT[m]} raw"].get(r["rec_key"])
            if a and b and a != b:
                flips[(SHORT[m], r["cls"], f"{a}->{b}")] += 1
    print(f"  verdict changes binary->structured: {dict(sorted(flips.items()))}")
    # ---------------- C3
    print("\n== C3: anchor verification in code ==")
    for m in (DSK, GEM):
        regs = [(r, g) for r in pop for g in (V[m].get(r["rec_key"]) or {}).get("regions", [])]
        if not regs:
            print(f"  {SHORT[m]}: {NOTHING}")
            continue
        yes = [r for r in pop if (V[m].get(r["rec_key"]) or {}).get("verdict")]
        nov = [r for r in yes if not verified_spans(V[m][r["rec_key"]])]
        short = sum(1 for _r, g in regs if min(len(g["start_anchor"].strip()), len(g["end_anchor"].strip())) < MIN_ANCHOR)
        print(f"  {SHORT[m]}: regions={len(regs)} on {len({r['rec_key'] for r, _ in regs})} docs; verbatim-verified "
              f"{sum(1 for _r, g in regs if g['span_verbatim']) / len(regs):.1%}; normalised-verified "
              f"{sum(1 for _r, g in regs if g['span_norm']) / len(regs):.1%}; anchors < {MIN_ANCHOR} chars {short}; "
              f"'yes' docs with NO verified region {len(nov)}/{len(yes)}; regions/yes-doc median "
              f"{statistics.median([len(V[m][r['rec_key']]['regions']) for r in yes]) if yes else 'n/a'}")
    # ---------------- C4
    print("\n== C4: Q3 other_time_content vs human facets (precision / recall; human 'yes' only) ==")
    for m in (DSK, GEM):
        print(f"  {SHORT[m]}:")
        okv = [r for r in pop if (V[m].get(r["rec_key"]) or {}).get("ok")]
        if not okv:
            print(f"    {NOTHING}")
            continue
        for fct in HUMAN_FACETS:
            line = f"    {fct:22s}"
            for cls in ("pos", "neg"):
                rr = [r for r in okv if r["cls"] == cls]
                h = {r["rec_key"] for r in rr if (r["facets"] or {}).get(fct) == "yes"}
                mm = {r["rec_key"] for r in rr if fct in V[m][r["rec_key"]]["other"]}
                tp = len(h & mm)
                line += (f" | {cls}: human={len(h):4d} model={len(mm):4d} "
                         f"P={tp / len(mm):.2f}" if mm else f" | {cls}: human={len(h):4d} model={len(mm):4d} P= n/a")
                line += f" R={tp / len(h):.2f}" if h else " R= n/a"
            print(line)
        print(f"    social_feed (no human facet): flagged on {sum(1 for r in okv if 'social_feed' in V[m][r['rec_key']]['other'])}"
              f"/{len(okv)} docs; 'none' on {sum(1 for r in okv if 'none' in V[m][r['rec_key']]['other'])}")
    # ---------------- C5
    print("\n== C5: region value vs verified truth (receipt facts; times on the 12-h clock face) ==")
    byk = {r["rec_key"]: r for r in pop}
    rk5 = [rk for rk in T["rfacts"] if rk in byk]
    print(f"  receipt records {len(T['rfacts'])}; in the screened population {len(rk5)} "
          f"(others: pilot or not sampled)")
    if not rk5:
        print(f"  {NOTHING}")
    else:
        for arm in ("dsk", "gem", "union"):
            fact_ok = fact_n = rec_ok = 0
            ceil = 0
            same_file = Counter()
            shares = []
            for rk in rk5:
                r = byk[rk]
                spans = []
                for m in ((DSK, GEM) if arm == "union" else ((DSK,) if arm == "dsk" else (GEM,))):
                    spans += verified_spans(V[m].get(rk))
                spans = merge_spans(spans)
                region = "".join(r["payload"][a:b] for a, b in spans)
                if spans:
                    shares.append(sum(b - a for a, b in spans) / len(r["payload"]))
                rmin, amin = clock_face_minutes(region), clock_face_minutes(r["payload"])
                pf = payload_file(r)
                all_ok = True
                for f in T["rfacts"][rk]:
                    s, e = hhmm_to_min(f["start"]), hhmm_to_min(f["end"])
                    fact_n += 1
                    ok = s is not None and e is not None and s % 720 in rmin and e % 720 in rmin
                    anyw = s is not None and e is not None and s % 720 in amin and e % 720 in amin
                    ceil += anyw
                    fact_ok += ok
                    same_file[(f["source_file"] == pf, ok, anyw)] += 1
                    all_ok &= ok
                rec_ok += all_ok
            print(f"  {arm:5s}: facts covered {fact_ok}/{fact_n}={fact_ok / fact_n:.3f} (ceiling: both times anywhere "
                  f"in payload {ceil}/{fact_n}={ceil / fact_n:.3f}); records fully covered {rec_ok}/{len(rk5)}; "
                  f"region share of chars median={statistics.median(shares) if shares else float('nan'):.3f} "
                  f"p90={pct(shares, .9) or float('nan'):.3f} (records with a region {len(shares)})")
            if arm == "union":
                print(f"         (payload file == fact's source file, covered, in-payload): {dict(sorted(same_file.items()))}")
    # ---------------- C6
    print("\n== C6: Q5 day_type / Q6 school_year vs weak references ==")
    for m in (DSK, GEM):
        okv = [r for r in pop if (V[m].get(r["rec_key"]) or {}).get("ok")]
        if not okv:
            print(f"  {SHORT[m]}: {NOTHING}")
            continue
        conf = Counter()
        for r in okv:
            vr = [g for g in V[m][r["rec_key"]]["regions"] if g["span_norm"]]
            conf[(any(g["day_type"] == "nonstandard" for g in vr), bool((r["signals"] or {}).get("nonstandard_day")))] += 1
        agree = conf[(True, True)] + conf[(False, False)]
        print(f"  {SHORT[m]} day_type: (model nonstandard region, signal nonstandard_day) -> {dict(conf)}; "
              f"agreement {agree / len(okv):.3f}")
        both = agree_y = 0
        oow = Counter()
        cur = int(SY.current_school_year()[:4])
        for r in okv:
            ys = [SY.content_school_year(g["school_year"]) for g in V[m][r["rec_key"]]["regions"]
                  if g["span_norm"] and g["school_year"]]
            ys = [y for y in ys if y]
            my = max(ys) if ys else None
            sig = (r["signals"] or {}).get("content_school_year")
            if my and sig:
                both += 1
                agree_y += my == sig
            out = (my is not None and (int(my[:4]) < 2023 or int(my[:4]) > cur + 1 or my in SY.COVID_EXCLUDED_YEARS))
            oow[(("stated-out" if out else "stated-in") if my else "unstated",
                 REL.human_held_out_of_window(r["facets"]))] += 1
        print(f"  {SHORT[m]} school_year: stated on {sum(v for (k, _h), v in oow.items() if k != 'unstated')}/{len(okv)} docs; "
              f"vs URL-derived content_school_year (both present n={both}) agree {agree_y}/{both}; "
              f"(model year, human out_of_window) -> {dict(sorted(oow.items()))}")
    print("  CAVEAT: nonstandard_day is a keyword hit anywhere in the document and content_school_year is read "
          "from the URL; neither is a per-region truth. Agreement here is weak evidence either way.")
    report_part2(T)
    report_part3(pop, V, T)
    report_part4(pop, V)
    report_e2e(D)


def match_facts(truth_facts, accepted):
    """Receipt facts vs extracted accepted facts: name+band+pair within TOL; pair-only fallback."""
    used, named, paired = set(), 0, 0
    for f in truth_facts:
        s, e = hhmm_to_min(f["start"]), hhmm_to_min(f["end"])
        hit = None
        for i, a in enumerate(accepted):
            if i in used:
                continue
            sa, ea = hhmm_to_min(a.get("start")), hhmm_to_min(a.get("end"))
            if None in (s, e, sa, ea) or abs(sa - s) > AGG.TOL or abs(ea - e) > AGG.TOL:
                continue
            if a.get("band") == f["band"] and norm_school(a.get("school")) == norm_school(f["school"]):
                hit = (i, "named")
                break
            if hit is None:
                hit = (i, "pair")
        if hit:
            used.add(hit[0])
            named += hit[1] == "named"
            paired += 1
    return named, paired, len(accepted) - len(used)


def report_part2(T):
    print("\n== P2: region-only vs full-representation production extraction (vs receipt facts, ±15 min pair) ==")
    plan = read_plan(2)
    if not plan:
        print(f"  {NOTHING} — part 2 not run")
        return
    recs_all = _RECS
    units = part2_units(screened_pop(recs_all), recs_all)[:plan["n_chosen"]]
    cfgs = C6.load_configs()
    ctxs = {}
    agg = {a: Counter() for a in ("region", "full")}
    for u in units:
        out = part2_jobs(u, cfgs, ctxs, {}, None)
        if not out or out[0] is None or out[1] is None:
            agg["region"]["not_cached"] += 1
            continue
        tf = T["rfacts"][u["rec"]["rec_key"]]
        for arm, res in (("region", out[0]), ("full", out[1])):
            n, p, extra = match_facts(tf, res["accepted"])
            c = agg[arm]
            c["records"] += 1
            c["truth"] += len(tf)
            c["named"] += n
            c["pair"] += p
            c["extra"] += extra
            c["all_named"] += n == len(tf)
            c["zero"] += p == 0
            c["cost_milli"] += res["cost"] * 1000
            c["judged"] += res["judged"]
            c["errors"] += len(res["errors"])
            c["chars"] += len(u["region"]) if arm == "region" else 0
    print(f"  plan={plan}; receipt records skipped (production source file is an image; image-council voter "
          f"google/gemini-2.5-flash not in the live catalog): {_P2_SKIP['image_source_file']}")
    for arm, c in agg.items():
        if not c["records"]:
            print(f"  {arm:6s}: {NOTHING}")
            continue
        print(f"  {arm:6s}: records={c['records']} receipt facts={c['truth']} reproduced named={c['named']} "
              f"({c['named'] / c['truth']:.3f}) pair-only-any-name={c['pair']} ({c['pair'] / c['truth']:.3f}) "
              f"missed={c['truth'] - c['pair']} extra accepted={c['extra']} records all-named={c['all_named']} "
              f"records zero-match={c['zero']} judged={c['judged']} call-errors={c['errors']} "
              f"cost=${c['cost_milli'] / 1000:.4f}")
    if agg["region"]["records"] and agg["full"]["records"]:
        d = agg["region"]["pair"] - agg["full"]["pair"]
        print(f"  VERDICT: region-only reproduces {d:+d} facts vs full ({agg['region']['pair']} vs {agg['full']['pair']} "
              f"of {agg['full']['truth']}); extras {agg['region']['extra']} vs {agg['full']['extra']}")


def report_part3(pop, V, T):
    print("\n== P3: false-keep harm — production extraction on labelled negatives ==")
    plan = read_plan(3)
    if not plan:
        print(f"  {NOTHING} — part 3 not run")
        return
    units = part3_units(pop, V)[:plan["n_chosen"]]
    cfgs = C6.load_configs()
    ctxs = {}
    by = defaultdict(Counter)
    rows_csv, add = [], defaultdict(list)
    for r, st in units:
        out = part3_jobs(r, cfgs, ctxs, {}, None)
        res = out[0] if out else None
        if res is None:
            by[st]["not_cached"] += 1
            continue
        c = by[st]
        c["n"] += 1
        c["any_fact"] += bool(res["raw"])
        plaus = [f for f in res["raw"] if AGG.gross_from_times(f.get("start_time"), f.get("end_time"))[0] is not None]
        c["plausible"] += bool(plaus)
        c["voter_consensus"] += bool(res["voter_accepted"])
        c["accepted_post_judge"] += bool(res["accepted"])
        c["n_accepted_facts"] += len(res["accepted"])
        c["cost_milli"] += res["cost"] * 1000
        if res["raw"]:
            for f in res["accepted"] or [{"band": x.get("grade_level"), "school": x.get("school_name"),
                                          "start": x.get("start_time"), "end": x.get("end_time"), "_raw": 1}
                                         for x in res["raw"]]:
                rows_csv.append([r["rec_key"], r["district_id"], r["url"], r["label"],
                                 json.dumps({k: v for k, v in (r["facets"] or {}).items() if v == "yes"}), st,
                                 f.get("school"), f.get("band"), f.get("start"), f.get("end"),
                                 AGG.gross_from_times(f.get("start"), f.get("end"))[0] is not None,
                                 "raw_only" if f.get("_raw") else f.get("method")])
        if r["district_id"] in T["receipts"]:
            c["in_written_district"] += 1
            for f in res["accepted"]:
                add[r["district_id"]].append((f, f.get("method") != "judge"))
    for st, c in sorted(by.items()):
        n = c["n"] or 1
        print(f"  {st:22s} n={c['n']:3d} >=1 fact {c['any_fact'] / n:.2f} | >=1 plausible {c['plausible'] / n:.2f} | "
              f">=1 voter-consensus {c['voter_consensus'] / n:.2f} | >=1 accepted post-judge {c['accepted_post_judge'] / n:.2f}"
              f" | accepted facts={c['n_accepted_facts']} | in written districts={c['in_written_district']}"
              f" | cost=${c['cost_milli'] / 1000:.4f}" + (f" | NOT CACHED {c['not_cached']}" if c["not_cached"] else ""))
    if not by:
        print(f"  {NOTHING}")
        return
    with open(FALSEKEEP_CSV, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["rec_key", "district_id", "url", "human_label", "human_facets_yes", "stratum", "school", "band",
                    "start", "end", "plausible", "consensus_method_or_raw_only"])
        w.writerows(sorted(rows_csv, key=lambda x: (x[0], str(x[6]))))
    print(f"  wrote {FALSEKEEP_CSV.name} ({len(rows_csv)} rows)")
    for label, only_voters in (("accepted post-judge", False), ("voter consensus only", True)):
        changed, deltas, touched = 0, [], 0
        for d, facts in add.items():
            rc = T["receipts"][d]
            for b, bd in rc["bands"].items():
                extra = [f["gross"] for f, isv in facts if f.get("band") == b and (isv or not only_voters)]
                if not extra:
                    continue
                touched += 1
                v, _m = AGG.aggregate_band([s.get("gross") for s in bd["schools"] if not s.get("excluded")] + extra)
                if v != bd["gross_minutes"]:
                    changed += 1
                    deltas.append(v - bd["gross_minutes"])
        print(f"  band impact ({label}): districts with false-keep facts={sum(1 for f in add.values() if f)}; "
              f"bands receiving a fact={touched}; written band values changed={changed}/160; "
              f"deltas(min)={sorted(deltas)}")
    print("  CAVEAT: this assumes the facts reach the band unreviewed; gate@8 slot matching, contamination "
          "flags and the human would see them first. It is an upper bound on silent harm, measured on a SAMPLE.")


def report_part4(pop, V):
    print("\n== P4: stronger-model referee on both-models-agree-vs-human disagreements (proposals only) ==")
    plan = read_plan(4)
    units, dirs, total = part4_units(pop, V)
    print(f"  disagreements available: {total} {dirs}")
    if not plan:
        print(f"  {NOTHING} — part 4 not run")
        return
    units = units[:plan["n_chosen"]]
    tally, rows = Counter(), []
    for r in units:
        v = screen_view(cached_screen(REFEREE, r["payload"]), r["payload"], referee=True)
        direction = "human_pos/models_no" if r["cls"] == "pos" else "human_neg/models_yes"
        if not v or not v["ok"]:
            tally[(direction, "referee_unparsed")] += 1
            continue
        side = "sides_with_human" if v["verdict"] == (r["cls"] == "pos") else "sides_with_models"
        q = v["obj"]["supporting_quote"]
        qv = bool(q.strip()) and _norm(q) in _norm(r["payload"])
        tally[(direction, side)] += 1
        tally[(direction, "quote_verified")] += qv
        rows.append([r["rec_key"], r["district_id"], r["url"], r["label"],
                     json.dumps({k: x for k, x in (r["facets"] or {}).items() if x == "yes"}),
                     V[DSK][r["rec_key"]]["verdict"], V[GEM][r["rec_key"]]["verdict"], v["verdict"], side,
                     v["obj"]["reason"], q, qv])
    print(f"  plan={plan}; referee={REFEREE}")
    for dr in sorted({k[0] for k in tally}):
        n = tally[(dr, "sides_with_human")] + tally[(dr, "sides_with_models")]
        print(f"  {dr:22s} judged={n} sides_with_human={tally[(dr, 'sides_with_human')]} "
              f"sides_with_models={tally[(dr, 'sides_with_models')]} quote verbatim-verified={tally[(dr, 'quote_verified')]}"
              f" unparsed={tally[(dr, 'referee_unparsed')]}")
    if not rows:
        print(f"  {NOTHING}")
        return
    with open(REFEREE_CSV, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["rec_key", "district_id", "url", "human_label", "human_facets_yes", "dsk_verdict", "gem_verdict",
                    "referee_verdict", "referee_side", "referee_reason", "referee_quote", "quote_verified"])
        w.writerows(sorted(rows, key=lambda x: x[0]))
    print(f"  wrote {REFEREE_CSV.name} ({len(rows)} rows) — for the human to review; the referee is not truth")


def report_e2e(D):
    print("\n== END-TO-END (screen replaces the human at gate@5; human sees only the two models' disagreements) ==")
    for k in ("pair raw: agree decides, else human", "pair region-gated: agree decides, else human"):
        if k in D:
            print(fmt_rs(k, D[k], [r for r in _POP if r["rec_key"] in D[k]]))


def pilot_report(recs):
    rows = [r for r in recs if r["pilot"] and r["cls"] in ("pos", "neg") and nwin(r) >= 1]
    BK.attach_payloads(rows)
    rows = [r for r in rows if r["payload"]]
    print(f"PILOT ({len(rows)} docs, {dict(Counter(r['cls'] for r in rows))}) — {SCREEN_VERSION}")
    for m in (DSK, GEM):
        vs = {r["rec_key"]: screen_view(cached_screen(m, r["payload"]), r["payload"]) for r in rows}
        got = [v for v in vs.values() if v]
        if not got:
            print(f"  {m}: {NOTHING}")
            continue
        regs = [g for v in got if v["ok"] for g in v["regions"]]
        print(f"  {m}: n={len(got)} schema-ok={sum(v['ok'] for v in got)} "
              f"R={sum(1 for r in rows if r['cls'] == 'pos' and keep(vs[r['rec_key']]))}/{sum(r['cls'] == 'pos' for r in rows)} "
              f"S={sum(1 for r in rows if r['cls'] == 'neg' and not keep(vs[r['rec_key']]))}/{sum(r['cls'] == 'neg' for r in rows)} "
              f"regions={len(regs)} verbatim={sum(1 for g in regs if g['span_verbatim'])} "
              f"norm={sum(1 for g in regs if g['span_norm'])} cost=${sum(v['cost'] for v in got):.4f} "
              f"finish={dict(Counter(v['finish'] for v in got))}")
        for r in rows:
            v = vs[r["rec_key"]]
            if not v:
                continue
            bad = [(g["start_anchor"][:50], g["end_anchor"][:50]) for g in v["regions"] if not g["span_norm"]]
            print(f"    {r['rec_key']} {r['cls']} v={v['verdict']} ok={v['ok']} regs={len(v['regions'])} "
                  f"unverified={bad[:2]} other={v['other']} "
                  f"days={[g['day_type'] for g in v['regions']]} yrs={[g['school_year'] for g in v['regions']]}"
                  + ("" if v["ok"] else f" RAW={(cached_screen(m, r['payload']) or {}).get('raw', '')[:200]!r}"))


_RECS, _POP = [], []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spend", action="store_true")
    ap.add_argument("--part", type=int, choices=(1, 2, 3, 4))
    ap.add_argument("--phase", default="main", choices=("pilot", "main"))
    ap.add_argument("--pilot-report", action="store_true")
    args = ap.parse_args()
    recs, _pilot = BK.load_population()
    _RECS.extend(recs)
    if args.pilot_report:
        return pilot_report(recs)
    if args.spend:
        if not args.part:
            raise SystemExit("--spend needs --part")
        spend(args, recs)
        return
    if "openai" in sys.modules:
        raise SystemExit("report mode must not load the openai SDK (no network)")
    _POP.extend(screened_pop(recs))
    report(args, recs)


if __name__ == "__main__":
    main()
