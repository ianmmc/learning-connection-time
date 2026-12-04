"""Council Lab task `screen`: does this document state a school's regular-day bell schedule (yes/no)?

Two cross-family voters read exactly the text `release.best_send` would send. The DEFAULT decision rule
is `hold_on_disagreement` (the owner's choice, 2026-12-04): both yes -> keep, both no -> reject, any
disagreement or unparseable answer -> HOLD for a person; no judge. Alternatives, measurable with
`--rules`: `judge` (the plan note's 2-of-3 council rule: a third-family judge only on non-agreement, a
silent judge = HOLD), `either_keeps`, `any_of_three` — see `decide_rule`.

The request is the 2026-12-01 bake-off's frozen `v1-2026-12-01` (system prompt, strict JSON schema, and
per-model request settings). Its ONE live definition is `stage5_filter/screen.py` (P2b #1134; it was this
module's, #1194), imported here and by the production runner `process_governance/stage5_screen.py`; the
dated bake-off script is historical evidence, pinned by tests to produce the identical request JSON per
model, so a response in its cache answers exactly the request this task would send — and a cached response is reused only when
its recorded parameter set equals the one this task sends now (#1185).

Reference set: human gate@5 labels over canonical, non-benchmark, tier A/B records (positive =
`release.TARGET_LABELS`; negative = any other human label; `unsure` dropped), split by district with a
seeded draw into DEV (composition choice) and TEST (the scorecard).
"""
from __future__ import annotations

import random
from collections import Counter, defaultdict
from itertools import combinations

from sqlalchemy import text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import model_families as MF
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.stage5_screen import call_voter, payload_for
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab.stats import percentile, rate
from infrastructure.acquisition.stage5_filter import harness as H
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage5_filter import screen as S5
from infrastructure.acquisition.stage5_filter.screen import (  # noqa: F401  (the ONE definition, P2b #1134)
    DEFAULT_RULE, DEFAULT_SETTINGS, LAB_MODEL_SETTINGS, MAX_CHARS, MODEL_SETTINGS, PROMPT_VERSION, RULES,
    SCHEMA, SCHEMA_KINDS, SEED_V1, SYSTEM_PROMPT, build_request, canonical_rule, decide, decide_rule,
    parse_content, request_json, sent_params, settings_for, third_needed)

TASK = "screen"
DEFAULT_MODELS = tuple(MODEL_SETTINGS)
TIERS = ("A", "B")
# The bake-off's 6 prompt-debugging districts (its run output, 2026-12-01): the v1 prompt was tuned on
# them, so they are forced into DEV and never scored on TEST.
PROMPT_TUNING_DISTRICTS = ("0601869", "0602057", "0602559", "0802070", "1000080", "1201440")
SPLIT_SEED = 20261203
DEV_FRACTION = 0.30

MIN_STRATUM_N = 20          # a tier / CMS / page-type cell is reported only at or above this n


def verdict_of(rec) -> "bool | None":
    """True/False from a cached or fresh screen record; None = no parseable yes/no (or no record)."""
    if not rec or rec.get("refused"):
        return None
    if rec.get("source", "").startswith("prior:"):
        return rec.get("verdict")
    if not rec.get("ok"):
        return None
    return S5.answer_of(rec.get("content"))


def normalize_bakeoff(r: dict) -> dict:
    """A 2026-12-01 bake-off cache record as a lab record (read-only prior; same request key)."""
    err = r.get("error")
    return {"source": "prior:stage5-bakeoff", "model": r.get("model"), "ok": not err and r.get("parse_ok") is not None,
            "error": err, "verdict": r.get("verdict") if r.get("parse_ok") else None,
            "content": r.get("raw"), "provider": r.get("provider"), "generation_id": None,
            "cost": r.get("cost") or 0.0, "cost_source": "prior:usage", "latency_ms": r.get("latency_ms"),
            "finish_reason": r.get("finish_reason"), "prompt_tokens": r.get("prompt_tokens"),
            "completion_tokens": r.get("completion_tokens"), "sent_params": r.get("sent_params")}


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
    _body, _extra, mt, _temp = build_request(model, payload, entry, pin)
    sent = sent_params(model, payload, entry, pin)
    prompt_tokens = CLI.estimate_prompt_tokens(payload)

    def accept(rec):
        if rec.get("sent_params") is None:
            lab.count("params_unrecorded")
            return True
        return sorted(rec["sent_params"]) == sent
    return lab.call(cache, key, model, CLI.estimate_cost(entry, prompt_tokens, mt),
                    lambda: call_voter(model, payload, entry, pin),
                    {"task": TASK, "pin": pin, "sent_params": sent},
                    attempt_est=CLI.estimate_attempt_cost(entry, prompt_tokens, mt), accept=accept)
