#!/usr/bin/env python3
"""Stage 5 (gate@5) classifier bake-off — can any screen reach the automation bar on the labeled corpus?

READ-ONLY against both databases (one SELECT pass). No pipeline stage runs. Default mode reads ONLY the
response cache and reproduces every table at zero spend; `--spend --budget-usd N --phase P` makes the
missing paid calls (OpenRouter, `requests` directly — the key comes from the production loader
`stage7_extract.openrouter.resolve_key` and is never printed or written). Every call's
`usage.cost` is appended to a ledger in the cache directory; `--budget-usd` caps the LEDGER TOTAL
(cumulative across runs, pilot included) and a call whose worst-case estimate would cross it is refused.

Imports the LIVE production predicates rather than re-spelling them (#879):
  * canonical population ........ `release.load_districts_records` (`CANONICAL_RECORD_WHERE`)
  * "labeled" ................... `harness._labeled_records` (status != unlabeled AND primary_label set);
                                  status 'unsure' dropped
  * positive class .............. `release.TARGET_LABELS`; negative = `target_absent`; `unusable` is a
                                  third class reported on its own (never in recall/specificity)
  * benchmark ................... `benchmark.is_benchmark_url` (gt:// excluded everywhere) +
                                  `benchmark.all_benchmark_district_ids` (BENCH vs PRIMARY cohort)
  * the payload ................. `release.best_send(reps, signals, {})` — human facets REMOVED (the
                                  machine's counterfactual pick); when it picks an image/pdf, the densest
                                  `release.sendable_text_reps` rep (best_send's own key) is used and the
                                  record is flagged; no sendable text -> "no text", excluded from text arms.
                                  Content via `stage7_run.resolve_content` (slice relocation aware).
                                  Head-truncated at 60,000 chars; URL prepended (no page title is stored).

Experiment discipline: 6 seeded PILOT districts are excluded from every final metric; the prompt was
debugged on the pilot only and frozen as PROMPT_VERSION before the evaluation run.

Check-map:
  C1  population + payload: classes per cohort, pilot exclusion, no-text / fallback / truncated counts.
  C2  spend + per-model telemetry: ledger total, providers served, tokens, cost/1k docs, latency,
      finish_reason, parse failures, HTTP errors.
  C3  single arms (A tiers, B learned combiner, C embeddings, C+B stacked, D zero-shot LLMs, D' gpt-oss
      logprob score): recall/specificity with Wilson 95% CI on PRIMARY / BENCH / ALL, per-tier errors,
      unusable outcomes, truncated-doc error rate, CERTIFIED/REFUTED/UNCERTIFIED vs the bar.
  C4  score thresholds by district-grouped CV (threshold chosen on the other folds, applied to the
      held-out fold): (i) max specificity at recall >= 0.95; (ii) a two-threshold abstain band meeting
      recall >= 0.95 and specificity >= 0.997 on the auto-decided part -> human fraction.
  C5  combinations from cached verdicts (zero spend): cross-family pairs with human-on-disagreement,
      pairs with a 3rd-model tiebreak, 4-way unanimity, tier-D auto-reject cascades; residual human
      workload vs today's A+B review.
  C6  repeatability: verdict flip rate on 150 seeded eval docs re-called with the cache bypassed.
  C7  unlabeled probe: the cheapest LLM with ALL-cohort recall >= 0.95 over 300 seeded unlabeled tier-D
      + all unlabeled tier-C records -> CANDIDATES (CSV) for human audit, not verdicts.
  C8  disagreements CSV: eval records where >= 2 LLMs contradict the human label.

Every check prints `NOTHING MEASURED` on an empty sweep. Verdicts are computed from the measured counts.

Arm H (decision models, added mid-run at the owner's request): `typesafe/jev-1.14` and `liquid/d1.3-ultra`
via the Decisions API, one `noul` per document (DECISION_VERSION), probabilities scored like the other
score arms in C4 (+ recall at spec >= .997, a reliability table, TypeSafe's 0.3/0.7 band) and folded into
C5 / C6 / C8. `--variant diag` adds four diagnostic nouls (pilot only — measured cost +~5%).

Findings at the 2026-12-01 run (eval n = 875 pos / 1610 target_absent / 30 unusable; ledger $5.33, equal to
the OpenRouter key-usage delta). RE-RUN for current numbers; these are the run's, not the corpus's:
  * No arm and no combination certifies specificity >= 0.997 (with 1,610 negatives a Wilson lower bound
    clears 0.997 only at ZERO false advances). Best single LLM: gemini-3.1-flash-lite R .963 / S .945;
    deepseek R .946 / S .979. Jev @0.5 R .883 / S .965 (AUC .982); liquid AUC .989.
  * Human-on-disagreement pairs cut the A+B review load (1,833 docs) to ~5% and reach R ~.98 but S ~.98;
    4-way unanimity R .987 / S .986 at 9.4% human. Score abstain bands reach e2e S .996-.998 only by
    sending 20-90% to the human, and their AUTO-decided specificity still misses .997 held-out.
  * Verdict flips on re-call <= 1/150 for every model. Unlabeled probe: 1 flag in 321 (a summer site list).

Usage:
  python3 <this> [--report eval|pilot]                       # cache only, zero spend
  python3 <this> --spend --budget-usd 9.5 --phase pilot|eval|embed|repeat|probe [--models m1,m2]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import combinations
from pathlib import Path

import numpy as np
import requests
from sqlalchemy import text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.process_governance import stage7_run as S7
from infrastructure.acquisition.stage5_filter import harness as H
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage7_extract import openrouter as OR   # resolve_key ONLY (no SDK call)

NOTHING = "NOTHING MEASURED"
BAR_RECALL, BAR_SPEC = 0.95, 0.997
TIERS = ("A", "B", "C", "D")
HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CACHE = REPO / "data" / "cache" / "stage5-bakeoff"          # gitignored (data/cache/)
DISAGREE_CSV = HERE / "2026-12-01-stage5-classifier-bakeoff-disagreements.csv"
PROBE_CSV = HERE / "2026-12-01-stage5-classifier-bakeoff-unlabeled-probe.csv"
BASE = "https://openrouter.ai/api/v1"
SEED = 20261201
N_PILOT_DISTRICTS = 6
MAX_CHARS = 60_000
N_REPEAT = 150
N_PROBE_D = 300

PROMPT_VERSION = "v1-2026-12-01"
SCHEMA_KINDS = ["bell_table", "start_end_list", "start_end_prose", "district_hub",
                "instructional_minutes_statement", "non_regular_day_only",
                "other_times_not_school_day", "none"]
SCHEMA = {
    "type": "object",
    "properties": {
        "contains_bell_schedule": {"type": "boolean"},
        "schedule_kind": {"type": "string", "enum": SCHEMA_KINDS},
        "evidence_quote": {"type": "string"},
    },
    "required": ["contains_bell_schedule", "schedule_kind", "evidence_quote"],
    "additionalProperties": False,
}
SYSTEM_PROMPT = """You screen public school-district web documents for a research project that measures instructional time. Decide whether THIS document itself states regular-school-day times.

POSITIVE (contains_bell_schedule = true) only when the document text itself states, for one or more K-12 schools, the regular school day's start AND end times, or the total daily instructional minutes/hours. Qualifying shapes (schedule_kind):
- bell_table: a bell or period schedule table with times for a regular school day
- start_end_list: a list of schools (or grade levels) with their start and end times
- start_end_prose: sentences stating when the school day starts and ends (e.g. "School hours are 8:00 a.m. to 3:10 p.m.")
- district_hub: a district page listing regular-day start/end times by school or by grade band (elementary/middle/high)
- instructional_minutes_statement: an explicit statement of the daily instructional minutes or hours for a regular day

NEGATIVE (contains_bell_schedule = false), even when the page contains clock times:
- academic or community calendars, event listings, news feeds and announcements
- athletics/sports, clubs and activities, board-meeting or public-meeting times
- office, front-desk or building hours, registration hours, staff duty hours only
- bus/transportation pickup and drop-off times
- pages that only link to or mention a bell schedule without stating its times
- pages whose only school-day times are for early-release, late-start, minimum-day, half-day, exam/testing or other non-regular days (schedule_kind = non_regular_day_only)
- login walls, error pages, empty or unreadable pages
Use schedule_kind = other_times_not_school_day when the clock times present are for something other than the school day, and none when there are no relevant times.

A document that contains a regular-day schedule together with other material is POSITIVE. The school year of the schedule does not matter.
evidence_quote: copy up to 200 characters verbatim from the document that best supports a positive verdict (e.g. the line with the start/end times); use an empty string when the verdict is negative.
Reply with the JSON object only."""

# Verified 2026-12-01 against https://openrouter.ai/api/v1/models (ids present; params below are all in
# each model's supported_parameters — re-checked live at spend time, an unsupported one is dropped).
MODELS = {
    # pilot fix (schema handling, not the prompt): at max_tokens=600 the default reasoning ran out on
    # 17/61 pilot docs (finish=length -> no JSON). Raised to 3000 with low reasoning effort.
    "deepseek/deepseek-v4.1-flash-1017": {"family": "deepseek", "temperature": True, "seed": True,
                                          "max_tokens": 3000, "logprobs": False,
                                          "extra": {"reasoning": {"effort": "low"}}},
    "openai/gpt-oss-120b": {"family": "openai", "temperature": True, "seed": True, "max_tokens": 3000,
                            "logprobs": True, "extra": {"reasoning": {"effort": "low"}}},
    "anthropic/claude-haiku-5.5": {"family": "anthropic", "temperature": False, "seed": False,
                                   "max_tokens": 600, "logprobs": False, "extra": {}},
    "google/gemini-3.1-flash-lite": {"family": "google", "temperature": True, "seed": True,
                                     "max_tokens": 600, "logprobs": False, "extra": {}},
}
SHORT = {"deepseek/deepseek-v4.1-flash-1017": "dsk", "openai/gpt-oss-120b": "oss",
         "anthropic/claude-haiku-5.5": "hku", "google/gemini-3.1-flash-lite": "gem"}
EMB_MODEL = "baai/bge-m3"          # verified at /api/v1/embeddings/models: context 8194 tokens
EMB_VERSION = "chunk12k-meanpool-l2"
EMB_CHUNK = 12_000                 # chars; <= ~6k tokens even at 2 chars/token -> inside 8194


# ============================== statistics helpers (not pipeline predicates) ==============================
def wilson(k, n, z=1.96):
    if n == 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(c - h, 4), round(c + h, 4))


def cert(k, n, bar):
    lo, hi = wilson(k, n)
    if lo is None:
        return NOTHING
    if lo >= bar:
        return "CERTIFIED"
    if hi < bar:
        return "REFUTED"
    return "UNCERTIFIED(meets)" if k / n >= bar else "UNCERTIFIED(misses)"


def max_errors_certifiable(n, bar):
    k = -1
    while wilson(n - (k + 1), n)[0] is not None and wilson(n - (k + 1), n)[0] >= bar:
        k += 1
    return k


def auc(pos, neg):
    if not pos or not neg:
        return None
    allv = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg])
    i, rs = 0, 0.0
    while i < len(allv):
        j = i
        while j < len(allv) and allv[j][0] == allv[i][0]:
            j += 1
        rs += (i + 1 + j) / 2.0 * sum(1 for x in allv[i:j] if x[1])
        i = j
    return round((rs - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)), 4)


def sha(*parts):
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "replace")).hexdigest()


# ============================== population ==============================
def load_population():
    with gdb.session_scope() as s:
        dids = [r[0] for r in s.execute(text("SELECT DISTINCT district_id FROM record ORDER BY 1"))]
        rbd = REL.load_districts_records(s, dids)
        labeled = {rk: lab for _t, _c, lab, _sj, _fj, rk in H._labeled_records(s)}
        status = dict(s.execute(text("SELECT rec_key, status FROM label")).fetchall())
        bench = BM.all_benchmark_district_ids(s)
    ddirs = S7.district_dirs(list(rbd))
    recs = []
    for did, rows in rbd.items():
        for r in rows:
            if BM.is_benchmark_url(r["url"]):
                continue
            rk = r["rec_key"]
            stt = status.get(rk, "unlabeled")
            lab = labeled.get(rk)
            if stt == "unsure":
                cls = "unsure"
            elif rk in labeled:
                cls = ("pos" if lab in REL.TARGET_LABELS else "neg" if lab == "target_absent"
                       else "unusable" if lab == "unusable" else "other")
            else:
                cls = "unlabeled"
            r.update(district_id=did, cohort="BENCH" if did in bench else "PRIMARY", status=stt,
                     cls=cls, ddir=ddirs.get(did))
            recs.append(r)
    lab_d = sorted({r["district_id"] for r in recs if r["cls"] in ("pos", "neg", "unusable")})
    pilot = set(random.Random(SEED).sample(lab_d, N_PILOT_DISTRICTS))
    for r in recs:
        r["pilot"] = r["district_id"] in pilot
    return recs, pilot


def build_payload(r):
    """(payload|None, note, truncated). The council's own read, with the human facets removed."""
    bs = REL.best_send(r["reps"], r["signals"], {})
    f, note = None, "best_send"
    if bs and bs[0]["kind"] == "text":
        f = bs[0]["file"]
    else:
        pool = REL.sendable_text_reps(r["reps"])
        if pool:
            f = max(pool, key=lambda x: ((x.get("n_times") or 0), (x.get("n_chars") or 0)))["filename"]
            note = f"densest_text_fallback(best_send={bs[0]['kind'] if bs else 'none'})"
    if not f:
        return None, "no_text", False
    try:
        t = S7.resolve_content(r["ddir"], r["rec_key"], f, "text")
    except OSError:
        return None, "no_text(missing_file)", False
    trunc = len(t) > MAX_CHARS
    return f"URL: {r['url']}\n\n{t[:MAX_CHARS]}", note, trunc


def attach_payloads(rows):
    for r in rows:
        if "payload" not in r:
            r["payload"], r["pnote"], r["trunc"] = build_payload(r)


# ============================== cache + budget ==============================
_lock = threading.Lock()
_tls = threading.local()


def _sess():
    if not hasattr(_tls, "s"):
        _tls.s = requests.Session()
    return _tls.s


def _key():
    k = OR.resolve_key()
    if not k:
        raise SystemExit("no OpenRouter key available via the production loader")
    return k


def ledger_total():
    f = CACHE / "ledger.jsonl"
    if not f.exists():
        return 0.0
    return sum(json.loads(x)["cost"] for x in f.read_text().splitlines() if x.strip())


class Budget:
    def __init__(self, cap):
        self.cap, self.spent, self.reserved, self.refused = cap, ledger_total(), 0.0, 0

    def reserve(self, est):
        with _lock:
            if self.spent + self.reserved + est > self.cap:
                self.refused += 1
                return False
            self.reserved += est
            return True

    def settle(self, est, actual, entry):
        with _lock:
            self.reserved -= est
            self.spent += actual
            with open(CACHE / "ledger.jsonl", "a") as fh:
                fh.write(json.dumps({**entry, "cost": actual, "ts": time.time()}) + "\n")


def post(path, body, timeout=180, base=BASE, extra_headers=None):
    """POST with bounded retry on transient errors; 401/402 halts (every later call fails the same) —
    except the documented TRANSIENT 402 (`limit_source: openrouter_in_flight_budget`), which is retried."""
    last = None
    for attempt in range(4):
        try:
            resp = _sess().post(base + path, json=body, timeout=timeout,
                                headers={"Authorization": f"Bearer {_key()}",
                                         "Content-Type": "application/json", **(extra_headers or {})})
        except requests.RequestException as e:
            last = (None, type(e).__name__)
            time.sleep(2 * (attempt + 1))
            continue
        if resp.status_code == 402 and "openrouter_in_flight_budget" in resp.text:
            last = (402, "in-flight budget")
            time.sleep(float(resp.headers.get("Retry-After") or 3))
            continue
        if resp.status_code in (401, 402):
            raise SystemExit(f"HTTP {resp.status_code} from OpenRouter — halting (auth/balance)")
        if resp.status_code == 429 or resp.status_code >= 500:
            last = (resp.status_code, resp.text[:300])
            time.sleep(3 * (attempt + 1))
            continue
        return resp, None
    return None, last


def live_models():
    return {m["id"]: m for m in requests.get(BASE + "/models", timeout=60).json()["data"]}


def key_usage():
    r = requests.get(BASE + "/key", headers={"Authorization": f"Bearer {_key()}"}, timeout=30)
    return r.json().get("data", {}).get("usage")


# ============================== LLM calls ==============================
def llm_cache_path(model, payload, salt=""):
    return CACHE / "llm" / f"{sha(model, PROMPT_VERSION, salt, payload)}.json"


def build_body(model, payload, live):
    cfg = MODELS[model]
    sp = set((live.get(model) or {}).get("supported_parameters") or [])
    body = {"model": model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": "DOCUMENT START\n" + payload + "\nDOCUMENT END"}],
            "max_tokens": cfg["max_tokens"],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "bell_schedule_screen", "strict": True,
                                                "schema": SCHEMA}},
            "provider": {"require_parameters": True},
            "usage": {"include": True}}
    if cfg["temperature"] and "temperature" in sp:
        body["temperature"] = 0
    if cfg["seed"] and "seed" in sp:
        body["seed"] = SEED
    if cfg["logprobs"] and "logprobs" in sp and "top_logprobs" in sp:
        body["logprobs"], body["top_logprobs"] = True, 5
    for k, v in cfg["extra"].items():
        if k in sp:
            body[k] = v
    return body


def parse_content(content):
    if not content:
        return None
    try:
        return json.loads(content)
    except (ValueError, TypeError):
        a, b = content.find("{"), content.rfind("}")
        if a >= 0 and b > a:
            try:
                return json.loads(content[a:b + 1])
            except ValueError:
                return None
    return None


def p_yes_from_logprobs(lp):
    """P(true) at the contains_bell_schedule boolean token, renormalized over true/false alternatives."""
    toks = (lp or {}).get("content") or []
    acc = ""
    for t in toks:
        tok = (t.get("token") or "")
        if "contains_bell_schedule" in acc and tok.strip() in ("true", "false"):
            pt = sum(math.exp(a["logprob"]) for a in t.get("top_logprobs") or [] if a["token"].strip() == "true")
            pf = sum(math.exp(a["logprob"]) for a in t.get("top_logprobs") or [] if a["token"].strip() == "false")
            if pt + pf == 0:
                return 1.0 if tok.strip() == "true" else 0.0
            return pt / (pt + pf)
        acc += tok
    return None


def call_llm(model, payload, live, budget, salt=""):
    fp = llm_cache_path(model, payload, salt)
    if fp.exists():
        return json.loads(fp.read_text())
    price = (live.get(model) or {}).get("pricing") or {}
    pin, pout = float(price.get("prompt") or 0), float(price.get("completion") or 0)
    est = (len(payload) / 2.5 + 1500) * pin + MODELS[model]["max_tokens"] * pout
    if not budget.reserve(est):
        return {"error": "budget_refused"}
    body = build_body(model, payload, live)
    t0 = time.monotonic()
    resp, err = post("/chat/completions", body)
    ms = int((time.monotonic() - t0) * 1000)
    if resp is None or resp.status_code != 200:
        budget.settle(est, 0.0, {"kind": "llm-error", "model": model})
        return {"error": f"http {resp.status_code if resp is not None else err[0]}: "
                         f"{(resp.text[:300] if resp is not None else err[1])}"}
    d = resp.json()
    if "error" in d and not d.get("choices"):
        budget.settle(est, 0.0, {"kind": "llm-error", "model": model})
        return {"error": f"api error: {json.dumps(d['error'])[:300]}"}
    u = d.get("usage") or {}
    cost = u.get("cost")
    cost_est = cost is None
    if cost is None:
        cost = (u.get("prompt_tokens") or 0) * pin + (u.get("completion_tokens") or 0) * pout
    ch = (d.get("choices") or [{}])[0]
    content = (ch.get("message") or {}).get("content")
    obj = parse_content(content)
    ok = isinstance(obj, dict) and isinstance(obj.get("contains_bell_schedule"), bool)
    rec = {"model": model, "prompt_version": PROMPT_VERSION, "salt": salt,
           "provider": d.get("provider"), "served_model": d.get("model"),
           "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens"),
           "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
           "cost": cost, "cost_estimated": cost_est, "latency_ms": ms,
           "finish_reason": ch.get("finish_reason"), "parse_ok": ok,
           "verdict": obj["contains_bell_schedule"] if ok else None,
           "kind": obj.get("schedule_kind") if ok else None,
           "quote": (obj.get("evidence_quote") or "")[:200] if ok else None,
           "p_yes": p_yes_from_logprobs(ch.get("logprobs")) if MODELS[model]["logprobs"] else None,
           "raw": (content or "")[:2000], "sent_params": sorted(k for k in body if k not in ("messages",))}
    budget.settle(est, cost, {"kind": "llm", "model": model, "salt": salt})
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(rec))
    return rec


def cached_llm(model, payload, salt=""):
    fp = llm_cache_path(model, payload, salt)
    return json.loads(fp.read_text()) if fp.exists() else None


# ============================== embeddings ==============================
def emb_cache_path(payload):
    return CACHE / "emb" / f"{sha(EMB_MODEL, EMB_VERSION, payload)}.npy"


def call_emb(payload, budget):
    fp = emb_cache_path(payload)
    if fp.exists():
        return True
    chunks = [payload[i:i + EMB_CHUNK] for i in range(0, len(payload), EMB_CHUNK)] or [payload]
    est = sum(len(c) for c in chunks) / 1.5 * 1e-8 + 1e-5
    if not budget.reserve(est):
        return False
    resp, err = post("/embeddings", {"model": EMB_MODEL, "input": chunks, "usage": {"include": True}})
    if resp is None or resp.status_code != 200:
        budget.settle(est, 0.0, {"kind": "emb-error"})
        print("  emb error", resp.status_code if resp is not None else err, (resp.text[:200] if resp is not None else ""))
        return False
    d = resp.json()
    u = d.get("usage") or {}
    cost = u.get("cost")
    if cost is None:
        cost = (u.get("prompt_tokens") or u.get("total_tokens") or 0) * 1e-8
    vecs = np.array([x["embedding"] for x in d["data"]], dtype=np.float32)
    v = vecs.mean(axis=0)
    v = v / (np.linalg.norm(v) or 1.0)
    budget.settle(est, cost, {"kind": "emb"})
    fp.parent.mkdir(parents=True, exist_ok=True)
    np.save(fp, v)
    (fp.with_suffix(".meta.json")).write_text(json.dumps(
        {"n_chunks": len(chunks), "tokens": u.get("prompt_tokens") or u.get("total_tokens"),
         "cost": cost, "provider": d.get("provider")}))
    return True


# ============================== decision models (arm H) ==============================
# Decisions API (POST https://openrouter.ai/api/alpha/decisions; `state` + typed `questions`; a `noul`
# returns P(yes)). Read 2026-12-01: OpenRouter jev-tutorial / decisions API reference / jev-classification
# cookbook; TypeSafe confidence / model-jaggedness / models (context: 64k per-request, 32k per-question
# by default; the `TypeSafe-Danger-Zone-Long-Context: true` header lifts both to 262k). Our payloads are
# head-capped at 60,000 chars, so the per-question limit is not expected to bind; the header is NOT sent,
# and any context rejection is recorded as an error and reported.
DEC_BASE = "https://openrouter.ai/api/alpha"
DECISION_VERSION = "h-v1-2026-12-01"
DEC_MODELS = {"typesafe/jev-1.14": "jev", "liquid/d1.3-ultra": "lqd"}
DEC_PRICE = {"typesafe/jev-1.14": 0.042e-6, "liquid/d1.3-ultra": 0.042e-6}   # per input token; output free
Q_MAIN = {
    "type": "noul",
    "instructions": ("Does this school-district web document itself state the regular school day's start and "
                     "end times (or the total daily instructional minutes) for one or more K-12 schools?"),
    "criteria": {
        "true": ("The document text itself states regular-day start AND end times for at least one K-12 school "
                 "or grade band: a bell or period schedule table, a list of schools or grade levels with start "
                 "and end times, a sentence such as 'School hours are 8:00 a.m. to 3:10 p.m.', a district page "
                 "listing regular-day times by school or grade band, or an explicit statement of daily "
                 "instructional minutes. The school year of the schedule and any other content on the page do "
                 "not matter."),
        "false": ("The document does not itself state regular-day start and end times: academic or community "
                  "calendars, event listings, news feeds, athletics or activities schedules, board or public "
                  "meeting times, office or building hours, staff duty hours only, bus or transportation times, "
                  "pages that only link to or mention a bell schedule, pages whose only school-day times are for "
                  "early-release, late-start, half-day or exam days, login walls, error pages, or empty pages."),
    },
}
Q_DIAG = {
    "is_calendar": {"type": "noul", "instructions": "Is this document mainly an academic, school-year or event calendar?"},
    "is_athletics": {"type": "noul", "instructions": "Is this document mainly about athletics, sports or activity schedules?"},
    "is_news_feed": {"type": "noul", "instructions": "Is this document mainly a news feed, blog or list of announcements?"},
    "office_hours_only": {"type": "noul", "instructions": ("Are the only hours this document states office, "
                                                            "front-desk or building hours (not student school-day hours)?")},
}


def dec_cache_path(model, payload, variant, salt=""):
    return CACHE / "dec" / f"{sha(model, DECISION_VERSION, variant, salt, payload)}.json"


def call_dec(model, payload, budget, variant="main", salt=""):
    fp = dec_cache_path(model, payload, variant, salt)
    if fp.exists():
        return json.loads(fp.read_text())
    qs = {"bell_schedule": Q_MAIN}
    if variant == "diag":
        qs.update(Q_DIAG)
    est = (len(payload) / 2.0 + 2000) * DEC_PRICE[model]
    if not budget.reserve(est):
        return {"error": "budget_refused"}
    t0 = time.monotonic()
    resp, err = post("/decisions", {"model": model, "state": payload, "questions": qs}, base=DEC_BASE)
    ms = int((time.monotonic() - t0) * 1000)
    if resp is None or resp.status_code != 200:
        budget.settle(est, 0.0, {"kind": "dec-error", "model": model})
        return {"error": f"http {resp.status_code if resp is not None else err[0]}: "
                         f"{(resp.text[:300] if resp is not None else err[1])}"}
    d = resp.json()
    u = d.get("usage") or {}
    cost = u.get("cost")
    if cost is None:
        cost = (u.get("input_tokens") or 0) * DEC_PRICE[model]
    ans = d.get("answers") or {}
    pm = (ans.get("bell_schedule") or {}).get("noul")
    rec = {"model": model, "version": DECISION_VERSION, "variant": variant, "salt": salt,
           "provider": d.get("provider"), "served_model": d.get("model"),
           "input_tokens": u.get("input_tokens"), "cost": cost, "latency_ms": ms,
           "p": pm, "diag": {k: (ans.get(k) or {}).get("noul") for k in Q_DIAG} if variant == "diag" else None,
           "parse_ok": isinstance(pm, (int, float))}
    budget.settle(est, cost, {"kind": "dec", "model": model, "variant": variant, "salt": salt})
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(rec))
    return rec


def cached_dec(model, payload, variant="main", salt=""):
    fp = dec_cache_path(model, payload, variant, salt)
    return json.loads(fp.read_text()) if fp.exists() else None


# ============================== spend phases ==============================
def run_parallel(jobs, workers):
    out, done = [], 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fn) for fn in jobs]
        for f in as_completed(futs):
            out.append(f.result())
            done += 1
            if done % 200 == 0:
                print(f"    {done}/{len(jobs)}  ledger={ledger_total():.4f}", flush=True)
    return out


def spend(args, recs):
    budget = Budget(args.budget_usd)
    print(f"ledger before: ${budget.spent:.4f}  cap ${args.budget_usd}")
    print(f"OpenRouter key usage before: {key_usage()}")
    live = live_models()
    if args.phase.startswith("dec-"):
        return spend_dec(args, recs, budget)
    models = [m for m in MODELS if not args.models or SHORT[m] in args.models.split(",") or m in args.models.split(",")]
    for m in models:
        if m not in live:
            raise SystemExit(f"model id {m} not in the live OpenRouter catalog — substitute before spending")
    ev = lambda r: r["cls"] in ("pos", "neg", "unusable")
    if args.phase == "pilot":
        rows = [r for r in recs if r["pilot"] and ev(r)]
    elif args.phase in ("eval", "embed"):
        rows = [r for r in recs if (not r["pilot"] or args.phase == "embed") and ev(r)]
    elif args.phase == "repeat":
        rows = repeat_sample(recs)
    elif args.phase == "probe":
        rows = probe_rows(recs)
    else:
        raise SystemExit("unknown phase")
    attach_payloads(rows)
    rows = [r for r in rows if r.get("payload")]
    print(f"phase={args.phase}: {len(rows)} docs with text")
    if args.phase == "embed":
        res = run_parallel([(lambda r=r: call_emb(r["payload"], budget)) for r in rows], args.workers)
        print(f"  embedded ok: {sum(1 for x in res if x)}/{len(rows)}")
    else:
        if args.phase == "probe":
            models = [args.probe_model]
        salt = "repeat1" if args.phase == "repeat" else ""
        for m in models:
            jobs = [(lambda r=r, m=m: call_llm(m, r["payload"], live, budget, salt)) for r in rows]
            res = run_parallel(jobs, args.workers)
            errs = Counter((x.get("error") or "")[:80] for x in res if x.get("error"))
            print(f"  {m}: calls={len(res)} errors={dict(errs)}")
    print(f"ledger after: ${ledger_total():.4f}; refused for budget: {budget.refused}")
    print(f"OpenRouter key usage after: {key_usage()}")


def spend_dec(args, recs, budget):
    """Phases: dec-pilot (both models, main + diag variants), dec-eval (--models jev,lqd; --variant),
    dec-repeat (jev, main, salt repeat1)."""
    ev = lambda r: r["cls"] in ("pos", "neg", "unusable")
    ph = args.phase
    rows = ([r for r in recs if r["pilot"] and ev(r)] if ph == "dec-pilot" else
            [r for r in recs if not r["pilot"] and ev(r)] if ph == "dec-eval" else repeat_sample(recs))
    attach_payloads(rows)
    rows = [r for r in rows if r.get("payload")]
    want = [m for m, sh in DEC_MODELS.items() if not args.models or sh in args.models.split(",")]
    variants = ["main", "diag"] if ph == "dec-pilot" else [args.variant]
    salt = "repeat1" if ph == "dec-repeat" else ""
    print(f"phase={ph}: {len(rows)} docs; models={want} variants={variants}")
    for m in want:
        for v in variants:
            res = run_parallel([(lambda r=r, m=m, v=v: call_dec(m, r["payload"], budget, v, salt)) for r in rows],
                               args.workers)
            errs = Counter((x.get("error") or "")[:120] for x in res if x.get("error"))
            print(f"  {m} [{v}]: calls={len(res)} errors={dict(errs)}")
    print(f"ledger after: ${ledger_total():.4f}; refused for budget: {budget.refused}")
    print(f"OpenRouter key usage after: {key_usage()}")


def repeat_sample(recs):
    ev = sorted([r for r in recs if not r["pilot"] and r["cls"] in ("pos", "neg")], key=lambda r: r["rec_key"])
    return random.Random(SEED + 1).sample(ev, min(N_REPEAT, len(ev)))


def probe_rows(recs):
    un = sorted([r for r in recs if r["cls"] == "unlabeled"], key=lambda r: r["rec_key"])
    d = [r for r in un if r["tier"] == "D"]
    c = [r for r in un if r["tier"] == "C"]
    return random.Random(SEED + 2).sample(d, min(N_PROBE_D, len(d))) + c


# ============================== features (arm B) + CV ==============================
def feats(r):
    s, f = r["signals"] or {}, {}
    for k, v in s.items():
        if k in ("detectors", "decision"):         # decision == the tier, encoded below
            continue
        if isinstance(v, bool):
            f[k] = float(v)
        elif isinstance(v, (int, float)):
            f[k] = float(v)
        elif isinstance(v, list):
            f[k + "#len"] = float(len(v))
        elif isinstance(v, dict):
            for kk, vv in v.items():
                if isinstance(vv, (bool, int, float)):
                    f[f"{k}.{kk}"] = float(vv)
                elif isinstance(vv, list):
                    f[f"{k}.{kk}#len"] = float(len(vv))
    for d in s.get("detectors") or []:
        key = "det:" + d["name"]
        f[key] = max(f.get(key, 0.0), float(d.get("confidence") or 1.0))
    for t in TIERS:
        f["tier_" + t] = float(r["tier"] == t)
    return f


def feat_matrix(rows):
    fs = [feats(r) for r in rows]
    names = sorted({k for f in fs for k in f})
    X = np.array([[f.get(n, 0.0) for n in names] for f in fs])
    return np.sign(X) * np.log1p(np.abs(X)), names


def folds(rows):
    from sklearn.model_selection import StratifiedGroupKFold
    y3 = [r["cls"] for r in rows]
    g = [r["district_id"] for r in rows]
    return list(StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=0).split(np.zeros(len(rows)), y3, g))


def _lr():
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    return make_pipeline(StandardScaler(), LogisticRegression(max_iter=5000, C=1.0, random_state=0))


def _hgb():
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(random_state=0, max_iter=300, learning_rate=0.05)


def oof(X, y, train_mask, fl, make):
    """Out-of-fold P(pos). Trains on pos/neg rows of the training folds; predicts every held-out row."""
    p = np.full(len(y), np.nan)
    for tr, te in fl:
        tr = tr[train_mask[tr]]
        m = make().fit(X[tr], y[tr])
        p[te] = m.predict_proba(X[te])[:, 1]
    return p


def oof_stacked(E, F, y, train_mask, fl, rows):
    """C+B: nested — inside each outer fold, the embedding prob of TRAINING rows is itself inner-OOF."""
    from sklearn.model_selection import StratifiedGroupKFold
    p = np.full(len(y), np.nan)
    g = np.array([r["district_id"] for r in rows])
    y3 = np.array([r["cls"] for r in rows])
    for tr, te in fl:
        inner = np.full(len(tr), np.nan)
        for itr, ite in StratifiedGroupKFold(5, shuffle=True, random_state=1).split(tr, y3[tr], g[tr]):
            a = tr[itr][train_mask[tr[itr]]]
            inner[ite] = _lr().fit(E[a], y[a]).predict_proba(E[tr[ite]])[:, 1]
        a = tr[train_mask[tr]]
        ep_te = _lr().fit(E[a], y[a]).predict_proba(E[te])[:, 1]
        Xtr = np.column_stack([inner, F[tr]])
        Xte = np.column_stack([ep_te, F[te]])
        trm = train_mask[tr]
        p[te] = _hgb().fit(Xtr[trm], y[tr][trm]).predict_proba(Xte)[:, 1]
    return p


# ============================== decisions + metrics ==============================
def thr_at_recall(sp, target=BAR_RECALL):
    sp = sorted(sp, reverse=True)
    if not sp:
        return None
    return sp[max(0, math.ceil(target * len(sp)) - 1)]


def thr_at_spec(sn, target=BAR_SPEC):
    """Lowest send-threshold whose specificity (negatives strictly below it) is >= target."""
    sn = sorted(sn)
    if not sn:
        return None
    k = math.ceil(target * len(sn))            # need >= k negatives below the threshold
    return sn[k - 1] + 1e-12 if k <= len(sn) else sn[-1] + 1e-12


def calibration(sc, rows):
    out = []
    for lo in np.arange(0, 1.0, 0.1):
        idx = [i for i, r in enumerate(rows) if r["cls"] in ("pos", "neg") and not np.isnan(sc[i])
               and lo <= sc[i] < lo + 0.1 + (1e-9 if lo >= 0.9 else 0)]
        if idx:
            out.append(f"[{lo:.1f},{lo + 0.1:.1f}) n={len(idx)} mean_p={np.mean([sc[i] for i in idx]):.3f} "
                       f"pos_rate={np.mean([rows[i]['cls'] == 'pos' for i in idx]):.3f}")
    return out


def best_band(sp, sn, grid=None):
    """(lo, hi) minimizing the abstain fraction s.t. recall_auto >= .95 and spec_auto >= .997 (in-sample)."""
    sp, sn = np.sort(np.array(sp)), np.sort(np.array(sn))
    allv = np.concatenate([sp, sn])
    grid = np.unique(np.quantile(allv, np.linspace(0, 1, 301)))
    grid = np.concatenate([[-np.inf], grid, [np.inf]])
    n = len(allv)
    best = None
    for i, lo in enumerate(grid):
        fn = np.searchsorted(sp, lo, "left")              # positives < lo -> auto-reject
        tn = np.searchsorted(sn, lo, "left")
        for hi in grid[i:]:
            tp = len(sp) - np.searchsorted(sp, hi, "left")  # >= hi -> auto-send
            fp = len(sn) - np.searchsorted(sn, hi, "left")
            if hi <= lo and not (np.isinf(lo) and np.isinf(hi)):
                continue
            rec = tp / (tp + fn) if (tp + fn) else 1.0
            spc = tn / (tn + fp) if (tn + fp) else 1.0
            if rec >= BAR_RECALL and spc >= BAR_SPEC:
                band = n - (tp + fp + fn + tn)
                if best is None or band < best[0]:
                    best = (band, lo, hi)
    return (best[1], best[2]) if best else (-np.inf, np.inf)


def cv_threshold_decisions(rows, score, fl, mode):
    """Threshold(s) chosen on the OTHER folds' scores, applied to the held-out fold."""
    dec = {}
    for _tr, te in fl:
        tes = set(te.tolist())
        other = [i for i in range(len(rows)) if i not in tes and not np.isnan(score[i])]
        sp = [score[i] for i in other if rows[i]["cls"] == "pos"]
        sn = [score[i] for i in other if rows[i]["cls"] == "neg"]
        if mode in ("recall", "spec"):
            t = thr_at_recall(sp) if mode == "recall" else thr_at_spec(sn)
            for i in te:
                if not np.isnan(score[i]):
                    dec[rows[i]["rec_key"]] = "send" if score[i] >= t else "reject"
        else:
            lo, hi = best_band(sp, sn)
            for i in te:
                if not np.isnan(score[i]):
                    s = score[i]
                    dec[rows[i]["rec_key"]] = "send" if s >= hi else ("reject" if s < lo else "human")
    return dec


def metrics(dec, rows):
    c = Counter()
    for r in rows:
        if r["cls"] not in ("pos", "neg"):
            continue
        d = dec.get(r["rec_key"])
        c[(r["cls"], d or "excluded")] += 1
    ps, pr, ph = c[("pos", "send")], c[("pos", "reject")], c[("pos", "human")]
    ns, nr, nh = c[("neg", "send")], c[("neg", "reject")], c[("neg", "human")]
    P, N = ps + pr + ph, ns + nr + nh
    return {"P": P, "N": N, "excl": c[("pos", "excluded")] + c[("neg", "excluded")],
            "human": ph + nh, "fp": ns, "fn": pr,
            "rec_auto": ps / (ps + pr) if ps + pr else None, "spec_auto": nr / (nr + ns) if nr + ns else None,
            "rec": (ps + ph, P), "spec": (nr + nh, N)}


def fmt(x):
    return "  n/a " if x is None else f"{x:.4f}"


def print_arm(name, dec, ev, extra=""):
    for coh in ("PRIMARY", "BENCH", "ALL"):
        rows = ev if coh == "ALL" else [r for r in ev if r["cohort"] == coh]
        m = metrics(dec, rows)
        if not m["P"] or not m["N"]:
            print(f"  {name:34s} {coh:7s} {NOTHING}")
            continue
        (kr, nr_), (ks, ns_) = m["rec"], m["spec"]
        hum = m["human"] / (m["P"] + m["N"])
        print(f"  {name:34s} {coh:7s} P={m['P']:4d} N={m['N']:4d} excl={m['excl']:3d} human={hum:6.1%} "
              f"| R={kr / nr_:.4f} {wilson(kr, nr_)} S={ks / ns_:.4f} {wilson(ks, ns_)} "
              f"FN={m['fn']:3d} FP={m['fp']:3d} | autoR={fmt(m['rec_auto'])} autoS={fmt(m['spec_auto'])} "
              f"| recall:{cert(kr, nr_, BAR_RECALL)} spec:{cert(ks, ns_, BAR_SPEC)}")
    if extra:
        print("      " + extra)
    fn_t = Counter(r["tier"] for r in ev if r["cls"] == "pos" and dec.get(r["rec_key"]) == "reject")
    fp_t = Counter(r["tier"] for r in ev if r["cls"] == "neg" and dec.get(r["rec_key"]) == "send")
    hu_t = Counter(r["tier"] for r in ev if r["cls"] in ("pos", "neg") and dec.get(r["rec_key"]) == "human")
    un = Counter(dec.get(r["rec_key"]) or "excluded" for r in ev if r["cls"] == "unusable")
    tr = [r for r in ev if r["cls"] in ("pos", "neg") and r.get("trunc") and dec.get(r["rec_key"]) in ("send", "reject")]
    tr_err = sum(1 for r in tr if (dec[r["rec_key"]] == "send") != (r["cls"] == "pos"))
    print(f"      ALL per-tier FN={dict(sorted(fn_t.items()))} FP={dict(sorted(fp_t.items()))} "
          f"human={dict(sorted(hu_t.items()))} | unusable->{dict(un)} | truncated auto-decided err={tr_err}/{len(tr)}")


# ============================== report ==============================
def report(args, recs):
    pilot_mode = args.report == "pilot"
    sel = (lambda r: r["pilot"]) if pilot_mode else (lambda r: not r["pilot"])
    ev = [r for r in recs if sel(r) and r["cls"] in ("pos", "neg", "unusable")]
    attach_payloads(ev)
    print(f"\n######## REPORT: {'PILOT districts only' if pilot_mode else 'EVALUATION (pilot districts excluded)'} "
          f"— PROMPT_VERSION={PROMPT_VERSION}")
    # ---------------- C1
    print("\n== C1: population + payload ==")
    if not ev:
        print(f"  {NOTHING}")
        return
    allc = Counter((r["cohort"], r["cls"]) for r in recs)
    print(f"  canonical non-gt records: {len(recs)}; classes (all, incl pilot): {dict(sorted(allc.items()))}")
    print(f"  pilot districts ({len(set(r['district_id'] for r in recs if r['pilot']))}): "
          f"{sorted({r['district_id'] for r in recs if r['pilot']})}; pilot labeled docs: "
          f"{sum(1 for r in recs if r['pilot'] and r['cls'] in ('pos', 'neg', 'unusable'))}")
    print(f"  this report's population: {dict(Counter((r['cohort'], r['cls']) for r in ev))}")
    print(f"  payload notes: {dict(Counter(r['pnote'].split('(')[0] for r in ev))}; "
          f"fallback detail: {dict(Counter(r['pnote'] for r in ev if r['pnote'] != 'best_send'))}")
    print(f"  truncated at {MAX_CHARS} chars: {sum(1 for r in ev if r['trunc'])}; "
          f"no-text by class: {dict(Counter(r['cls'] for r in ev if not r['payload']))}")
    tx = [r for r in ev if r["payload"]]
    # ---------------- C2
    print("\n== C2: spend + per-model telemetry ==")
    print(f"  ledger total (all phases, all runs): ${ledger_total():.4f}")
    llm = {m: {r["rec_key"]: cached_llm(m, r["payload"]) for r in tx} for m in MODELS}
    for m in MODELS:
        got = [v for v in llm[m].values() if v]
        if not got:
            print(f"  {m}: {NOTHING} — no cached calls")
            continue
        cost = [v["cost"] for v in got]
        print(f"  {m}: cached {len(got)}/{len(tx)}  providers={dict(Counter(v['provider'] for v in got))}  "
              f"served={dict(Counter(v['served_model'] for v in got))}")
        print(f"     cost/1k docs=${1000 * sum(cost) / len(got):.3f} (sum ${sum(cost):.4f}; estimated-cost rows "
              f"{sum(1 for v in got if v['cost_estimated'])})  mean prompt tok={np.mean([v['prompt_tokens'] or 0 for v in got]):.0f} "
              f"completion tok={np.mean([v['completion_tokens'] or 0 for v in got]):.0f} "
              f"reasoning tok={np.mean([v['reasoning_tokens'] or 0 for v in got]):.0f}")
        print(f"     latency mean={np.mean([v['latency_ms'] for v in got]) / 1000:.2f}s p90="
              f"{np.percentile([v['latency_ms'] for v in got], 90) / 1000:.2f}s  finish={dict(Counter(v['finish_reason'] for v in got))}  "
              f"parse-fail={sum(1 for v in got if not v['parse_ok'])}  sent={got[0]['sent_params']}")
    HP = {}
    for m, sh in DEC_MODELS.items():
        got = {r["rec_key"]: cached_dec(m, r["payload"], args.variant) for r in tx}
        got = {k: v for k, v in got.items() if v}
        if not got:
            print(f"  {m} [{args.variant}]: {NOTHING} — no cached calls")
            continue
        g = list(got.values())
        print(f"  {m} [{args.variant}]: cached {len(g)}/{len(tx)} providers={dict(Counter(v['provider'] for v in g))} "
              f"served={dict(Counter(v['served_model'] for v in g))} cost/1k docs=${1000 * sum(v['cost'] for v in g) / len(g):.4f} "
              f"mean input tok={np.mean([v['input_tokens'] or 0 for v in g]):.0f} max={max(v['input_tokens'] or 0 for v in g)} "
              f"latency mean={np.mean([v['latency_ms'] for v in g]) / 1000:.2f}s parse-fail={sum(1 for v in g if not v['parse_ok'])}")
        HP[sh] = {k: v["p"] for k, v in got.items() if v["parse_ok"]}
        HP[sh + "_tok"] = {k: v["input_tokens"] for k, v in got.items()}
        other = "diag" if args.variant == "main" else "main"
        both = [(v, cached_dec(m, ext_r["payload"], other)) for ext_r in tx
                for v in [got.get(ext_r["rec_key"])] if v and cached_dec(m, ext_r["payload"], other)]
        if both:
            dc = [b["cost"] - a["cost"] for a, b in both]
            dp = [abs((b["p"] or 0) - (a["p"] or 0)) for a, b in both]
            print(f"     {args.variant} vs {other} variant on {len(both)} shared docs: mean cost delta ${np.mean(dc):.7f}/doc "
                  f"(tokens {np.mean([(b['input_tokens'] or 0) - (a['input_tokens'] or 0) for a, b in both]):+.0f}); "
                  f"mean |dP(main noul)|={np.mean(dp):.4f}")
    # decisions
    D = {}
    ext = {r["rec_key"]: r for r in ev}
    D["A: tier A send"] = {rk: ("send" if r["tier"] == "A" else "reject") for rk, r in ext.items()}
    D["A: tier A+B send"] = {rk: ("send" if r["tier"] in ("A", "B") else "reject") for rk, r in ext.items()}
    V = {}
    for m in MODELS:
        v = {}
        for r in tx:
            c = llm[m].get(r["rec_key"])
            if c:
                v[r["rec_key"]] = c["verdict"] if c["parse_ok"] else "fail"
        V[m] = v
        if v:
            # parse failure -> advance (fail-open), counted in C2
            D[f"D: {SHORT[m]} {m.split('/')[1]}"] = {rk: ("reject" if x is False else "send") for rk, x in v.items()}
    for sh, pm in HP.items():
        if sh.endswith("_tok") or not pm:
            continue
        D[f"H: {sh} @0.5"] = {rk: ("send" if x >= 0.5 else "reject") for rk, x in pm.items()}
        D[f"H: {sh} 0.3/0.7 band (TypeSafe)"] = {rk: ("send" if x >= 0.7 else "reject" if x < 0.3 else "human")
                                                for rk, x in pm.items()}
    # ---------------- C3 + C4 score arms
    print("\n== C3: single arms (send/reject; recall & specificity on labeled pos vs target_absent) ==")
    N_neg = sum(1 for r in ev if r["cls"] == "neg")
    print(f"  bar: recall >= {BAR_RECALL}, specificity >= {BAR_SPEC}.  With N={N_neg} negatives, the Wilson "
          f"lower bound clears {BAR_SPEC} only with <= {max_errors_certifiable(N_neg, BAR_SPEC)} false advances.")
    for name, dec in D.items():
        print_arm(name, dec, ev)
    scores = {}
    if not pilot_mode and len(ev) > 50:
        rows = ev
        fl = folds(rows)
        y = np.array([1 if r["cls"] == "pos" else 0 for r in rows])
        tm = np.array([r["cls"] in ("pos", "neg") for r in rows])
        F, _names = feat_matrix(rows)
        scores["B: LR on signals"] = oof(F, y, tm, fl, _lr)
        scores["B: GBT on signals"] = oof(F, y, tm, fl, _hgb)
        epaths = [emb_cache_path(r["payload"]) if r["payload"] else None for r in rows]
        have = np.array([bool(p and p.exists()) for p in epaths])
        print(f"  embeddings cached: {int(have.sum())}/{len(rows)}")
        if have.sum() > 0.9 * len(rows):
            E = np.stack([np.load(p) if h else np.zeros(1024, np.float32) for p, h in zip(epaths, have)])
            pe = oof(E, y, tm & have, fl, _lr)
            pe[~have] = np.nan
            scores["C: bge-m3 emb + LR"] = pe
            ps = oof_stacked(E, F, y, tm & have, fl, rows)
            ps[~have] = np.nan
            scores["C+B: stacked emb-prob + signals"] = ps
        else:
            print(f"  C / C+B: {NOTHING} — embeddings not cached")
        oss = "openai/gpt-oss-120b"
        py = np.array([((llm[oss].get(r["rec_key"]) or {}).get("p_yes")) if r["payload"] else None for r in rows],
                      dtype=float)
        if np.sum(~np.isnan(py)) > 0.9 * len(rows):
            scores["D': gpt-oss P(yes) logprob"] = py
        else:
            print(f"  D' logprob score: {NOTHING} — p_yes missing on {int(np.sum(np.isnan(py)))} rows")
        for sh in DEC_MODELS.values():
            if HP.get(sh):
                scores[f"H: {sh} P(yes) noul"] = np.array([HP[sh].get(r["rec_key"], np.nan) for r in rows], dtype=float)
        print("\n== C4: score arms — AUC; thresholds chosen by grouped CV (on other folds, applied held-out) ==")
        for name, sc in scores.items():
            pos = [sc[i] for i, r in enumerate(rows) if r["cls"] == "pos" and not np.isnan(sc[i])]
            neg = [sc[i] for i, r in enumerate(rows) if r["cls"] == "neg" and not np.isnan(sc[i])]
            print(f"  -- {name}: OOF AUC={auc(pos, neg)}")
            print_arm(f"{name} @R>=.95", cv_threshold_decisions(rows, sc, fl, "recall"), ev)
            print_arm(f"{name} band", cv_threshold_decisions(rows, sc, fl, "band"), ev)
            if name.startswith("H:") or name.startswith("D'"):
                print_arm(f"{name} @S>=.997", cv_threshold_decisions(rows, sc, fl, "spec"), ev)
                print("      reliability by probability decile (pos vs target_absent):")
                for line in calibration(sc, rows):
                    print("        " + line)
                if name.startswith("H:"):
                    sh = name.split()[1]
                    tok = HP.get(sh + "_tok", {})
                    for lab, f_ in (("<=8k tok", lambda t: t <= 8000), ("8k-16k", lambda t: 8000 < t <= 16000),
                                    (">16k tok", lambda t: t > 16000)):
                        sel = [i for i, r in enumerate(rows) if r["cls"] in ("pos", "neg") and not np.isnan(sc[i])
                               and tok.get(r["rec_key"]) is not None and f_(tok[r["rec_key"]])]
                        err = sum(1 for i in sel if (sc[i] >= 0.5) != (rows[i]["cls"] == "pos"))
                        pp = [sc[i] for i in sel if rows[i]["cls"] == "pos"]
                        nn = [sc[i] for i in sel if rows[i]["cls"] == "neg"]
                        print(f"      length {lab:9s}: n={len(sel)} error@0.5={err} ({(err / len(sel) if sel else 0):.3f}) AUC={auc(pp, nn)}")
            lo, hi = best_band(pos, neg)
            t = thr_at_recall(pos)
            print(f"      in-sample (optimistic) @R>=.95 thr={t:.4f} spec="
                  f"{sum(1 for x in neg if x < t) / len(neg):.4f}; band lo={lo:.4f} hi={hi:.4f} human="
                  f"{sum(1 for x in pos + neg if lo <= x < hi) / len(pos + neg):.1%}")
    # ---------------- C5 combinations
    print("\n== C5: combinations of cached LLM verdicts (zero spend) ==")
    ms = [m for m in MODELS if V[m]]
    if len(ms) < 2:
        print(f"  {NOTHING} — fewer than 2 models cached")
    else:
        today = sum(1 for r in ev if r["cls"] in ("pos", "neg") and r["tier"] in ("A", "B"))
        print(f"  today's human workload baseline (A+B review, labeled pos/neg eval docs): {today}")

        def vv(m, rk):
            x = V[m].get(rk)
            return None if x in (None, "fail") else x
        combos = {}
        for a, b in combinations(ms, 2):
            combos[f"pair {SHORT[a]}+{SHORT[b]} (human on split)"] = (a, b, None, False)
            for c in ms:
                if c not in (a, b):
                    combos[f"pair {SHORT[a]}+{SHORT[b]} tiebreak {SHORT[c]}"] = (a, b, c, False)
            combos[f"tierD-reject + pair {SHORT[a]}+{SHORT[b]}"] = (a, b, None, True)
        for m in ms:
            combos[f"tierD-reject + {SHORT[m]}"] = (m, m, None, True)
        if HP.get("jev"):
            V["jev"] = {rk: p_ >= 0.5 for rk, p_ in HP["jev"].items()}
            SHORT["jev"] = "jev"
            for m in ms:
                combos[f"pair jev@0.5+{SHORT[m]} (human on split)"] = ("jev", m, None, False)
            for m in ms:
                dec = {}
                for r in ev:
                    p_ = HP["jev"].get(r["rec_key"])
                    if p_ is None:
                        dec[r["rec_key"]] = "human"
                    elif p_ >= 0.7:
                        dec[r["rec_key"]] = "send"
                    elif p_ < 0.3:
                        dec[r["rec_key"]] = "reject"
                    else:
                        x = vv(m, r["rec_key"])
                        dec[r["rec_key"]] = "human" if x is None else ("send" if x else "reject")
                print_arm(f"jev 0.3/0.7 band, {SHORT[m]} decides band", dec, ev)
        for name, (a, b, c, dcut) in combos.items():
            dec = {}
            for r in ev:
                rk = r["rec_key"]
                if dcut and r["tier"] == "D":
                    dec[rk] = "reject"
                    continue
                x, y_ = vv(a, rk), vv(b, rk)
                if x is None or y_ is None:
                    dec[rk] = "human"
                elif x == y_:
                    dec[rk] = "send" if x else "reject"
                elif c is not None and vv(c, rk) is not None:
                    dec[rk] = "send" if vv(c, rk) else "reject"
                else:
                    dec[rk] = "human"
            hum = sum(1 for r in ev if r["cls"] in ("pos", "neg") and dec[r["rec_key"]] == "human")
            print_arm(name, dec, ev, extra=f"residual human docs {hum} vs today {today} ({hum / today:.1%})")
        if len(ms) == 4:
            dec = {}
            for r in ev:
                xs = [vv(m, r["rec_key"]) for m in ms]
                dec[r["rec_key"]] = ("send" if all(x is True for x in xs) else
                                     "reject" if all(x is False for x in xs) else "human")
            hum = sum(1 for r in ev if r["cls"] in ("pos", "neg") and dec[r["rec_key"]] == "human")
            print_arm("4-way unanimity (human otherwise)", dec, ev, extra=f"residual human docs {hum} vs today {today}")
            dec = {}
            for r in ev:
                xs = [vv(m, r["rec_key"]) for m in ms]
                k = sum(1 for x in xs if x is True)
                dec[r["rec_key"]] = ("send" if k >= 1 else "reject") if all(x is not None for x in xs) else "human"
            print_arm("any-of-4 yes -> send, else reject", dec, ev)
    if pilot_mode:
        return
    # ---------------- C6 repeatability
    print("\n== C6: repeatability (150 seeded eval docs, re-called with cache bypassed) ==")
    rs = repeat_sample(recs)
    attach_payloads(rs)
    for m in MODELS:
        pairs = []
        for r in rs:
            if not r.get("payload"):
                continue
            a, b = cached_llm(m, r["payload"]), cached_llm(m, r["payload"], "repeat1")
            if a and b and a["parse_ok"] and b["parse_ok"]:
                pairs.append((a, b))
        if not pairs:
            print(f"  {m}: {NOTHING}")
            continue
        vf = sum(1 for a, b in pairs if a["verdict"] != b["verdict"])
        kf = sum(1 for a, b in pairs if a["kind"] != b["kind"])
        pf = [abs(a["p_yes"] - b["p_yes"]) for a, b in pairs if a.get("p_yes") is not None and b.get("p_yes") is not None]
        print(f"  {m}: pairs={len(pairs)} verdict flips={vf} ({vf / len(pairs):.1%}) CI95={wilson(vf, len(pairs))} "
              f"kind flips={kf}" + (f" mean|dP(yes)|={np.mean(pf):.4f}" if pf else "")
              + f"  providers {Counter((a['provider'], b['provider']) for a, b in pairs).most_common(3)}")
    for m, sh in DEC_MODELS.items():
        pairs = []
        for r in rs:
            if r.get("payload"):
                a, b = cached_dec(m, r["payload"], args.variant), cached_dec(m, r["payload"], args.variant, "repeat1")
                if a and b and a["parse_ok"] and b["parse_ok"]:
                    pairs.append((a["p"], b["p"]))
        if not pairs:
            print(f"  {m}: {NOTHING}")
            continue
        sp_ = sorted(HP.get(sh, {}).get(r["rec_key"]) for r in ev if r["cls"] == "pos" and r["rec_key"] in HP.get(sh, {}))
        t95 = thr_at_recall(sp_) if sp_ else 0.5
        for t in (0.5, t95):
            fl_ = sum(1 for a, b in pairs if (a >= t) != (b >= t))
            print(f"  {m}: pairs={len(pairs)} flips@{t:.4f}={fl_} ({fl_ / len(pairs):.1%}) CI95={wilson(fl_, len(pairs))}")
        print(f"  {m}: mean|dP|={np.mean([abs(a - b) for a, b in pairs]):.4f} max|dP|={max(abs(a - b) for a, b in pairs):.4f}")
    # ---------------- C7 unlabeled probe
    print("\n== C7: unlabeled probe (candidates for human audit, NOT verdicts) ==")
    pm = args.probe_model
    pr = probe_rows(recs)
    attach_payloads(pr)
    got = [(r, cached_llm(pm, r["payload"])) for r in pr if r.get("payload")]
    got = [(r, c) for r, c in got if c]
    if not got:
        print(f"  {pm}: {NOTHING} — probe not run")
    else:
        flag = [(r, c) for r, c in got if c["parse_ok"] and c["verdict"]]
        print(f"  model={pm} probe docs={len(pr)} (D sample {sum(1 for r in pr if r['tier'] == 'D')}, "
              f"C all {sum(1 for r in pr if r['tier'] == 'C')}); with text+verdict={len(got)}; "
              f"flagged positive={len(flag)} by tier {dict(Counter(r['tier'] for r, _ in flag))} "
              f"kinds {dict(Counter(c['kind'] for _, c in flag))}")
        with open(PROBE_CSV, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["rec_key", "url", "tier", "cohort", "schedule_kind", "evidence_quote"])
            for r, c in sorted(flag, key=lambda x: x[0]["rec_key"]):
                w.writerow([r["rec_key"], r["url"], r["tier"], r["cohort"], c["kind"], c["quote"]])
        print(f"  wrote {PROBE_CSV.name}")
    # ---------------- C8 disagreements
    print("\n== C8: disagreements (>= 2 of the chat LLMs + jev@0.5 contradict the human label) ==")
    if len(ms) < 2:
        print(f"  {NOTHING}")
        return
    dis = []
    for r in ev:
        if r["cls"] not in ("pos", "neg"):
            continue
        h = r["cls"] == "pos"
        k = sum(1 for m in ms + (["jev"] if "jev" in V else [])
                if V[m].get(r["rec_key"]) in (True, False) and V[m][r["rec_key"]] != h)
        if k >= 2:
            dis.append((r, k))
    print(f"  {len(dis)} records; direction: {dict(Counter('human_pos/models_no' if r['cls'] == 'pos' else 'human_neg/models_yes' for r, _ in dis))}")
    with open(DISAGREE_CSV, "w", newline="") as fh:
        w = csv.writer(fh)
        hdr = ["rec_key", "url", "cohort", "tier", "human_label", "facets", "n_models_contra", "truncated",
               "jev_p", "lqd_p"]
        for m in MODELS:
            hdr += [f"{SHORT[m]}_verdict", f"{SHORT[m]}_kind", f"{SHORT[m]}_quote"]
        w.writerow(hdr)
        for r, k in sorted(dis, key=lambda x: x[0]["rec_key"]):
            row = [r["rec_key"], r["url"], r["cohort"], r["tier"], r["label"], json.dumps(r["facets"]), k, r["trunc"],
                   HP.get("jev", {}).get(r["rec_key"]), HP.get("lqd", {}).get(r["rec_key"])]
            for m in MODELS:
                c = llm[m].get(r["rec_key"]) or {}
                row += [c.get("verdict"), c.get("kind"), c.get("quote")]
            w.writerow(row)
    print(f"  wrote {DISAGREE_CSV.name}")
    if args.review_sample:
        smp = random.Random(SEED + 3)
        a = [r for r, _ in dis if r["cls"] == "pos"]
        b = [r for r, _ in dis if r["cls"] == "neg"]
        n = args.review_sample
        pick = smp.sample(a, min(len(a), n // 2)) + smp.sample(b, min(len(b), n - n // 2))
        print("  review sample (seeded):")
        for r in pick:
            print(f"   {r['rec_key']} {r['cls']} label={r['label']} tier={r['tier']} url={r['url']} note={r['pnote']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spend", action="store_true")
    ap.add_argument("--budget-usd", type=float, default=0.0)
    ap.add_argument("--phase", default=None)
    ap.add_argument("--models", default="")
    ap.add_argument("--probe-model", default="google/gemini-3.1-flash-lite")   # the only LLM with ALL-cohort recall >= .95 (C3)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--report", default="eval", choices=("eval", "pilot"))
    ap.add_argument("--review-sample", type=int, default=0)
    ap.add_argument("--variant", default="main", choices=("main", "diag"))
    args = ap.parse_args()
    if "openai" in sys.modules:
        raise SystemExit("the openai SDK must not be loaded by this script")
    recs, _pilot = load_population()
    if args.spend:
        if args.budget_usd <= 0 or not args.phase:
            raise SystemExit("--spend needs --budget-usd > 0 and --phase")
        CACHE.mkdir(parents=True, exist_ok=True)
        spend(args, recs)
        return
    report(args, recs)


if __name__ == "__main__":
    main()
