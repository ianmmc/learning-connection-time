"""Council Lab task `screen`: does this document state a school's regular-day bell schedule (yes/no)?

Two cross-family voters read exactly the text `release.best_send` would send. The DEFAULT decision rule
is `hold_on_disagreement` (the owner's choice, 2026-12-04): both yes -> keep, both no -> reject, any
disagreement or unparseable answer -> HOLD for a person; no judge. Alternatives, measurable with
`--rules`: `judge` (the plan note's 2-of-3 council rule: a third-family judge only on non-agreement, a
silent judge = HOLD), `either_keeps`, `any_of_three` — see `decide_rule`.

The request is the 2026-12-01 bake-off's frozen `v1-2026-12-01` (system prompt, strict JSON schema, and
per-model request settings). This module is its ONE live definition (#1194); the dated bake-off script is
historical evidence, pinned by tests to produce the identical request JSON per model, so a response in
its cache answers exactly the request this task would send — and a cached response is reused only when
its recorded parameter set equals the one this task sends now (#1185).

Reference set: human gate@5 labels over canonical, non-benchmark, tier A/B records (positive =
`release.TARGET_LABELS`; negative = any other human label; `unsure` dropped), split by district with a
seeded draw into DEV (composition choice) and TEST (the scorecard).
"""
from __future__ import annotations

import json
import random
from collections import Counter, defaultdict
from itertools import combinations

from sqlalchemy import text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import model_families as MF
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab.stats import percentile, rate
from infrastructure.acquisition.stage5_filter import harness as H
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage7_extract import openrouter as OR

TASK = "screen"
PROMPT_VERSION = "v1-2026-12-01"
SEED_V1 = 20261201
MAX_CHARS = 60_000
TIERS = ("A", "B")
# The bake-off's 6 prompt-debugging districts (its run output, 2026-12-01): the v1 prompt was tuned on
# them, so they are forced into DEV and never scored on TEST.
PROMPT_TUNING_DISTRICTS = ("0601869", "0602057", "0602559", "0802070", "1000080", "1201440")
SPLIT_SEED = 20261203
DEV_FRACTION = 0.30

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
# The bake-off's per-model request settings (its MODELS), carried over unchanged — every field, so the
# request is the same request (#1185): `temperature`/`seed`/`logprobs` are sent only when the setting is
# on AND the model supports the parameter. A model not listed gets DEFAULT_SETTINGS.
MODEL_SETTINGS = {
    "deepseek/deepseek-v4.1-flash-1017": {"temperature": True, "seed": True, "max_tokens": 3000,
                                          "logprobs": False, "extra": {"reasoning": {"effort": "low"}}},
    "openai/gpt-oss-120b": {"temperature": True, "seed": True, "max_tokens": 3000, "logprobs": True,
                            "extra": {"reasoning": {"effort": "low"}}},
    "anthropic/claude-haiku-5.5": {"temperature": False, "seed": False, "max_tokens": 600, "logprobs": False,
                                   "extra": {}},
    "google/gemini-3.1-flash-lite": {"temperature": True, "seed": True, "max_tokens": 600, "logprobs": False,
                                     "extra": {}},
}
DEFAULT_SETTINGS = {"temperature": True, "seed": True, "max_tokens": 3000, "logprobs": False, "extra": {}}
DEFAULT_MODELS = tuple(MODEL_SETTINGS)
# Lab candidates beyond the bake-off's four (same prompt; settings chosen like the bake-off's for a
# reasoning model: low effort + 3000-token headroom). Kept apart so MODEL_SETTINGS stays the v1 copy.
# qwen3.7-flash, measured 2026-12-03: every call 404'd "No endpoints found that can handle the requested
# parameters" (no provider serves the strict-schema + require_parameters v1 request) at $0.
LAB_MODEL_SETTINGS = {
    "qwen/qwen3.7-flash": {"temperature": True, "seed": True, "max_tokens": 3000, "logprobs": False,
                           "extra": {"reasoning": {"effort": "low"}}},
}
MIN_STRATUM_N = 20          # a tier / CMS / page-type cell is reported only at or above this n


def settings_for(model: str) -> dict:
    return MODEL_SETTINGS.get(model) or LAB_MODEL_SETTINGS.get(model) or DEFAULT_SETTINGS


# ------------------------------------------------------------------ the request
def build_request(model: str, payload: str, entry: dict, pin: dict = None):
    """(request_body, extra_body, max_tokens, temperature|None) for one screen call through
    `openrouter.call` — the frozen v1 request: strict JSON schema, `require_parameters`, and each
    optional parameter (temperature 0, seed 20261201, logprobs, the model's extra fields) only when the
    model's frozen setting asks for it AND the catalog says the model supports it. temperature None =
    not sent (#1185). `pin` = {'order': [...], 'allow_fallbacks': bool} adds a provider pin (a lab variant).
    THE live definition of the screen request (#1194); the dated 2026-12-01 bake-off script is historical
    evidence, pinned to this by tests/test_council_lab_review.py (identical request JSON per model)."""
    cfg = settings_for(model)
    body = {"model": model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": "DOCUMENT START\n" + payload + "\nDOCUMENT END"}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "bell_schedule_screen", "strict": True,
                                                "schema": SCHEMA}}}
    if cfg.get("logprobs") and CLI.supports(entry, "logprobs") and CLI.supports(entry, "top_logprobs"):
        body["logprobs"], body["top_logprobs"] = True, 5
    extra = CLI.routing(provider_order=(pin or {}).get("order"),
                        allow_fallbacks=(pin or {}).get("allow_fallbacks", True),
                        require_parameters=True,
                        seed=SEED_V1 if cfg["seed"] and CLI.supports(entry, "seed") else None)
    for k, v in cfg["extra"].items():
        if CLI.supports(entry, k):
            extra[k] = v
    temp = 0 if cfg["temperature"] and CLI.supports(entry, "temperature") else None
    return body, extra, cfg["max_tokens"], temp


def request_json(model: str, payload: str, entry: dict, pin: dict = None) -> dict:
    """The JSON body `openrouter.call` sends for this request, minus `stream` (how the client layers
    temperature, max_tokens, the body and `extra_body` + usage telemetry)."""
    body, extra, mt, temp = build_request(model, payload, entry, pin)
    return {**({"temperature": temp} if temp is not None else {}), "max_tokens": mt, **body,
            **extra, "usage": {"include": True}}


def sent_params(model: str, payload: str, entry: dict, pin: dict = None) -> list:
    """The request's parameter NAMES (everything but the messages) — the bake-off cache recorded the
    same list as `sent_params`, so a cached response is reused only for the same parameter set."""
    return sorted(k for k in request_json(model, payload, entry, pin) if k != "messages")


def parse_content(content):
    """The bake-off's JSON reader: whole reply, else the outermost {...}."""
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


def verdict_of(rec) -> "bool | None":
    """True/False from a cached or fresh screen record; None = no parseable yes/no (or no record)."""
    if not rec or rec.get("refused"):
        return None
    if rec.get("source", "").startswith("prior:"):
        return rec.get("verdict")
    if not rec.get("ok"):
        return None
    obj = parse_content(rec.get("content"))
    v = obj.get("contains_bell_schedule") if isinstance(obj, dict) else None
    return v if isinstance(v, bool) else None


def normalize_bakeoff(r: dict) -> dict:
    """A 2026-12-01 bake-off cache record as a lab record (read-only prior; same request key)."""
    err = r.get("error")
    return {"source": "prior:stage5-bakeoff", "model": r.get("model"), "ok": not err and r.get("parse_ok") is not None,
            "error": err, "verdict": r.get("verdict") if r.get("parse_ok") else None,
            "content": r.get("raw"), "provider": r.get("provider"), "generation_id": None,
            "cost": r.get("cost") or 0.0, "cost_source": "prior:usage", "latency_ms": r.get("latency_ms"),
            "finish_reason": r.get("finish_reason"), "prompt_tokens": r.get("prompt_tokens"),
            "completion_tokens": r.get("completion_tokens"), "sent_params": r.get("sent_params")}


# ------------------------------------------------------------------ the council rule
def decide(v1, v2, judge=None) -> dict:
    """Pair + judge with the 2-of-3 rule. `judge` is a zero-arg callable returning True/False/None,
    called ONLY when the voters do not agree (a voter with no parseable answer is non-agreement)."""
    if v1 is not None and v1 == v2:
        return {"final": "keep" if v1 else "reject", "path": "voters_agree", "judge": None,
                "judge_called": False}
    j = judge() if judge is not None else None
    votes = [v for v in (v1, v2, j) if v is not None]
    for val in (True, False):
        if votes.count(val) >= 2:
            return {"final": "keep" if val else "reject", "path": "judge_decided", "judge": j,
                    "judge_called": judge is not None}
    return {"final": "hold", "path": "no_two_of_three", "judge": j, "judge_called": judge is not None}


RULES = ("hold_on_disagreement", "judge", "either_keeps", "any_of_three")
# The owner's choice for the screen (2026-12-04): agreement stands, ANY non-agreement (including an
# unparseable voter) is a HOLD for a person; no judge. It is exactly the earlier "disagreement to human".
DEFAULT_RULE = "hold_on_disagreement"
_RULE_ALIASES = {"disagreement_to_human": "hold_on_disagreement"}


def canonical_rule(rule: str) -> str:
    r = _RULE_ALIASES.get(rule, rule)
    if r not in RULES:
        raise ValueError(f"unknown rule {rule!r}; one of {RULES}")
    return r


def third_needed(rule: str, v1, v2) -> bool:
    """Does `rule` consult the third model for these two voter answers? (what to fetch, #1186)"""
    asked = []
    decide_rule(rule, v1, v2, lambda: asked.append(1))
    return bool(asked)


def decide_rule(rule: str, v1, v2, third=None) -> dict:
    """The candidate decision rules over two voters and an optional third model (`third` is a zero-arg
    callable, called only where the rule needs it). final in keep | reject | hold | human.
      judge                  the 2-of-3 council rule (`decide`): third consulted on non-agreement
      either_keeps           keep if either voter says yes, reject only on two no's; no third model;
                             an unparseable voter holds
      any_of_three           as either_keeps, but a double no consults the third model; reject only on
                             three no's; an unparseable answer anywhere it is needed holds
      hold_on_disagreement   both yes -> keep, both no -> reject, anything else -> HOLD; no third model
                             (alias: disagreement_to_human)"""
    rule = canonical_rule(rule)
    if rule == "judge":
        return decide(v1, v2, third)
    if rule == "hold_on_disagreement":
        if v1 is not None and v1 == v2:
            return {"final": "keep" if v1 else "reject", "path": "voters_agree", "judge_called": False}
        return {"final": "hold", "path": "disagreement", "judge_called": False}
    if v1 is None or v2 is None:
        return {"final": "hold", "path": "unparseable_voter", "judge_called": False}
    if v1 or v2:
        return {"final": "keep", "path": "a_voter_keeps", "judge_called": False}
    if rule == "either_keeps":
        return {"final": "reject", "path": "two_no", "judge_called": False}
    j = third() if third is not None else None
    if j is None:
        return {"final": "hold", "path": "third_silent", "judge_called": third is not None}
    return {"final": "keep" if j else "reject", "path": "third_decides", "judge_called": True}


def rule_outcomes(rows, comp, verdicts, rule: str) -> list:
    """Per-record outcome of `rule` for comp=(voter_a, voter_b, third); a record whose needed responses
    are not all cached is unmeasured (never a hold — nothing was asked)."""
    a, b, j = comp
    out = []
    for r in rows:
        rk = r["rec_key"]
        ra, rb = verdicts[a].get(rk), verdicts[b].get(rk)
        if ra is None or rb is None or ra.get("refused") or rb.get("refused"):
            out.append({"rec": r, "unmeasured": True})
            continue
        rj = verdicts[j].get(rk) if j else None
        d = decide_rule(rule, verdict_of(ra), verdict_of(rb), lambda: verdict_of(rj))
        if d["judge_called"] and (rj is None or rj.get("refused")):
            out.append({"rec": r, "unmeasured": True})
            continue
        calls = [ra, rb] + ([rj] if d["judge_called"] else [])
        lat = max(ra.get("latency_ms") or 0, rb.get("latency_ms") or 0) + \
            ((rj.get("latency_ms") or 0) if d["judge_called"] else 0)
        out.append({"rec": r, "unmeasured": False, **d, "cost": sum(c.get("cost") or 0.0 for c in calls),
                    "latency_ms": lat})
    return out


def rule_metrics(outs, with_residuals: bool = True) -> dict:
    """Recall / specificity END TO END with every hold and human-routed record resolved correctly by the
    reviewer (both go to a person), plus the auto-only figures; the auto-kept / auto-rejected / review
    shares; errors; cost per 1,000 records from the cached call costs (a third call counted only where
    the rule made it); and where the remaining false rejects sit."""
    m = [o for o in outs if not o["unmeasured"]]
    pos = [o for o in m if o["rec"]["cls"] == "pos"]
    neg = [o for o in m if o["rec"]["cls"] == "neg"]
    review = ("hold", "human")
    fr = [o for o in pos if o["final"] == "reject"]
    fk = [o for o in neg if o["final"] == "keep"]
    out = {
        "n": len(m), "n_pos": len(pos), "n_neg": len(neg), "n_unmeasured": len(outs) - len(m),
        # a rule row is COMPLETE only when every record was measured (#1186): an unmeasured record is one
        # whose needed response was never requested, and dropping it biases the rates
        "incomplete": len(outs) != len(m),
        "recall": rate(len(pos) - len(fr), len(pos)), "specificity": rate(len(neg) - len(fk), len(neg)),
        "recall_auto": rate(sum(1 for o in pos if o["final"] == "keep"),
                            sum(1 for o in pos if o["final"] not in review)),
        "specificity_auto": rate(sum(1 for o in neg if o["final"] == "reject"),
                                 sum(1 for o in neg if o["final"] not in review)),
        "auto_kept": rate(sum(1 for o in m if o["final"] == "keep"), len(m)),
        "auto_rejected": rate(sum(1 for o in m if o["final"] == "reject"), len(m)),
        "to_review": rate(sum(1 for o in m if o["final"] in review), len(m)),
        "third_model_calls": sum(1 for o in m if o["judge_called"]),
        "third_model_rate": rate(sum(1 for o in m if o["judge_called"]), len(m)),
        "latency_ms": {"p50": percentile([o["latency_ms"] for o in m], 50),
                       "p90": percentile([o["latency_ms"] for o in m], 90)},
        "false_rejects": len(fr), "false_keeps": len(fk),
        "cost_per_1000_records_usd": round(1000 * sum(o["cost"] for o in m) / len(m), 4) if m else None,
    }
    if with_residuals:
        out["residual_false_rejects"] = {
            "by_tier": dict(Counter(str(o["rec"].get("tier")) for o in fr)),
            "by_page_type": dict(Counter(str(o["rec"].get("page_type")) for o in fr))}
    return out


def compositions(models, judges=None) -> list:
    """Every (voter_a, voter_b, judge) with three distinct families (REQ-056 / councils.validate)."""
    judges = list(judges or models)
    out = []
    for a, b in combinations(sorted(models), 2):
        fa, fb = MF.family_of(a), MF.family_of(b)
        if fa == fb:
            continue
        for j in judges:
            if j not in (a, b) and MF.family_of(j) not in (fa, fb):
                out.append((a, b, j))
    return out


# ------------------------------------------------------------------ the reference set
def split_districts(district_ids, *, seed: int = SPLIT_SEED, dev_fraction: float = DEV_FRACTION,
                    force_dev=PROMPT_TUNING_DISTRICTS) -> dict:
    """{district_id: 'dev'|'test'} — a seeded draw over the sorted ids (district-grouped: a district's
    records are never split), with `force_dev` always in DEV."""
    ids = sorted(set(district_ids))
    rng = random.Random(seed)
    shuffled = ids[:]
    rng.shuffle(shuffled)
    n_dev = int(round(dev_fraction * len(ids)))
    dev = set(shuffled[:n_dev]) | (set(force_dev) & set(ids))
    return {d: ("dev" if d in dev else "test") for d in ids}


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
    return f"URL: {rec['url']}\n\n{t[:MAX_CHARS]}", ("truncated" if len(t) > MAX_CHARS else "ok")


def load_reference(tiers=TIERS) -> list:
    """READ-ONLY. Labelled canonical non-benchmark records in `tiers`, each with cls ('pos'|'neg'),
    split, strata keys, and the payload. Unscreenable records are returned with payload None."""
    with gdb.session_scope() as s:
        dids = sorted(r[0] for r in s.execute(text("SELECT DISTINCT district_id FROM record")))
        rbd = REL.load_districts_records(s, dids)
        labeled = {rk: lab for _t, _c, lab, _sj, _fj, rk in H._labeled_records(s)}
        status = dict(s.execute(text("SELECT rec_key, status FROM label")).fetchall())
    ddirs = R7.district_dirs(list(rbd))
    out = []
    for did, rows in rbd.items():
        for r in rows:
            rk = r["rec_key"]
            if BM.is_benchmark_url(r["url"]) or r.get("tier") not in tiers:
                continue
            if rk not in labeled or status.get(rk) == "unsure":
                continue
            r.update(district_id=did, ddir=ddirs.get(did), label=labeled[rk],
                     cls="pos" if labeled[rk] in REL.TARGET_LABELS else "neg",
                     cms=(r.get("signals") or {}).get("cms_hint") or "none",
                     page_type=r.get("category") or "none")
            out.append(r)
    split = split_districts([r["district_id"] for r in out])
    for r in out:
        r["split"] = split[r["district_id"]]
        r["payload"], r["pnote"] = payload_for(r)
    return out


def reference_items(rows) -> list:
    """What the reference fingerprint covers: record, class, split, and the exact payload sent."""
    from infrastructure.acquisition.process_governance.council_lab.stats import sha
    return [{"rec_key": r["rec_key"], "cls": r["cls"], "split": r["split"],
             "payload": sha(r["payload"]) if r.get("payload") else None} for r in rows]


# ------------------------------------------------------------------ scoring
def strata(outs, key: str) -> dict:
    """rule_metrics() per value of rec[key], cells with n >= MIN_STRATUM_N only (smaller cells counted)."""
    by = defaultdict(list)
    for o in outs:
        by[str(o["rec"].get(key))].append(o)
    cells, small = {}, Counter()
    for v, os_ in sorted(by.items()):
        n = sum(1 for o in os_ if not o["unmeasured"])
        if n >= MIN_STRATUM_N:
            mm = rule_metrics(os_, with_residuals=False)
            cells[v] = {k: mm[k] for k in ("n", "n_pos", "n_neg", "recall", "specificity", "recall_auto",
                                           "specificity_auto", "to_review", "false_rejects", "false_keeps")}
        else:
            small[v] = n
    return {"cells": cells, "below_min_n": dict(small), "min_n": MIN_STRATUM_N}


def model_telemetry(rows, model, verdicts) -> dict:
    """Per-model solo accuracy, parse validity, providers served, cost and latency."""
    recs = [(r, verdicts[model].get(r["rec_key"])) for r in rows]
    have = [(r, v) for r, v in recs if v is not None and not v.get("refused")]
    vs = [(r, verdict_of(v)) for r, v in have]
    pos = [x for r, x in vs if r["cls"] == "pos"]
    neg = [x for r, x in vs if r["cls"] == "neg"]
    return {"model": model, "family": MF.family_of(model), "n": len(have),
            "parse_valid": rate(sum(1 for _r, x in vs if x is not None), len(have)),
            "recall_solo": rate(sum(1 for x in pos if x is True), sum(1 for x in pos if x is not None)),
            "specificity_solo": rate(sum(1 for x in neg if x is False), sum(1 for x in neg if x is not None)),
            "providers": dict(Counter(str(v.get("provider")) for _r, v in have).most_common()),
            "sources": dict(Counter(v.get("source", "?").split(":")[0] for _r, v in have)),
            "cost_per_1000_docs_usd": round(1000 * sum(v.get("cost") or 0 for _r, v in have) / len(have), 4)
            if have else None,
            "latency_ms": {"p50": percentile([v.get("latency_ms") for _r, v in have], 50),
                           "p90": percentile([v.get("latency_ms") for _r, v in have], 90)}}


def rank_key(mm: dict, bar_recall: float, bar_spec: float):
    """DEV selection order: complete rows only (an incomplete row's rates are biased), meeting both bars
    end to end (review resolved correctly) first, then the smallest share sent to review, then fewest
    false keeps + rejects, then cost."""
    r, sp = mm["recall"]["p"] or 0, mm["specificity"]["p"] or 0
    return (mm["incomplete"], not (r >= bar_recall and sp >= bar_spec), mm["to_review"]["p"] or 0,
            mm["false_rejects"] + mm["false_keeps"], mm["cost_per_1000_records_usd"] or 0)


def call_screen(lab, cache, model: str, payload: str, entry: dict, pin: dict = None):
    """One screen call through the lab gate (cache -> governor -> production `openrouter.call`). A cached
    response is reused only when it was produced by the same parameter set (#1185): every record carries
    `sent_params` (the bake-off recorded the same list); a lab record from before that field existed is
    reused and counted as `params_unrecorded`."""
    from infrastructure.acquisition.process_governance.council_lab.cache import screen_key
    variant = {"pin": pin} if pin else None
    key = screen_key(model, PROMPT_VERSION, payload, variant)
    body, extra, mt, temp = build_request(model, payload, entry, pin)
    sent = sent_params(model, payload, entry, pin)
    prompt_tokens = CLI.estimate_prompt_tokens(payload)

    def accept(rec):
        if rec.get("sent_params") is None:
            lab.count("params_unrecorded")
            return True
        return sorted(rec["sent_params"]) == sent
    return lab.call(cache, key, model, CLI.estimate_cost(entry, prompt_tokens, mt),
                    lambda: OR.call(body, max_tokens=mt, temperature=temp, extra_body=extra),
                    {"task": TASK, "pin": pin, "sent_params": sent},
                    attempt_est=CLI.estimate_attempt_cost(entry, prompt_tokens, mt), accept=accept)
