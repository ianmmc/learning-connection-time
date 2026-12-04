"""Council Lab task `extract-image`: score image-council members against VERIFIED truth.

Verified truth = the gate@8-approved facts that Stage 9 wrote to `lct_db`: the latest `approved`
`stage8_approval` receipt per district whose approval Stage 9 stamped `incorporated` (the governance-side
ledger of the LCT write — written only AFTER the LCT commit, so it never claims a row that is not there;
this package may not import the LCT database layer). Facts a human excluded or added are not council
facts and are left out.

Unit = one record with approved facts, read as the IMAGE production would send for it
(`release._best_image` over the record's image representations — the rendered page screenshot first).
Only 4 approved records were ever actually dispatched as image reps, so the yardstick is the record's
approved facts read from its image: every candidate faces the same images, so the comparison is fair,
but an approved fact that is not visible in that image (a later PDF page, collapsed content) counts as a
miss for everyone — recall here is a RELATIVE measure, not the image council's absolute recall.

Per record: every candidate voter and the fixed voter (`mistralai/mistral-large-2512`) read the image
once through production `stage7_run._call` (the image council's prompt); each candidate is then scored
alone AND as the image council with the fixed voter — production consensus with production's per-rep
context, the configured judge consulted only when that pair leaves schools unresolved (the judge reads
the same image, so its one response is shared by every pairing). A truth fact is recovered when an
extracted fact matches its (start, end) within ±15 min (`aggregate.TOL`), one-to-one.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common.school_match import norm_school
from infrastructure.acquisition.common.timeutil import hhmm_to_min
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab.cache import extract_key
from infrastructure.acquisition.process_governance.council_lab.stats import percentile, rate
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage6_handoff import prompts as P6
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.acquisition.stage7_extract import parse as PARSE
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

TASK = "extract-image"
KIND = "image"
SEED = 20261203


# ------------------------------------------------------------------ the reference set
def _facts_by_record(receipts: dict, sf: dict) -> dict:
    """{rec_key: [truth fact]} — receipt schools that are council facts (not excluded, not human-added)."""
    out = defaultdict(list)
    for did, rc in receipts.items():
        for band, bd in (rc.get("bands") or {}).items():
            for s in bd.get("schools") or []:
                if s.get("excluded") or s.get("human_added"):
                    continue
                f = sf.get(s.get("fact_id"))
                if f is None:
                    continue
                out[f["rec_key"]].append({"district_id": did, "band": band, "school": f["school"],
                                          "start": f["start_time"], "end": f["end_time"],
                                          "source_file": f["source_file"], "fact_id": s.get("fact_id")})
    return out


def load_reference() -> list:
    """READ-ONLY. [{rec_key, district_id, ddir, file, truth}] — see the module docstring."""
    with gdb.get_engine().connect() as c:
        approvals = c.execute(text(
            "SELECT DISTINCT ON (district_id) district_id, approval_id, receipt_json FROM stage8_approval "
            "WHERE disposition = 'approved' ORDER BY district_id, created_at DESC")).all()
        incorporated = set()
        for did, fj in c.execute(text(
                "SELECT district_id, fingerprints_json FROM state_event "
                "WHERE stage = 9 AND checkpoint = 'incorporated'")):
            try:
                incorporated.add((did, (json.loads(fj or "{}") or {}).get("approval_id")))
            except (TypeError, ValueError):
                continue
        receipts = {d: (json.loads(rj) if isinstance(rj, str) else rj)
                    for d, a, rj in approvals if (d, a) in incorporated}
        sf = {r.fact_id: {"rec_key": r.rec_key, "source_file": r.source_file, "school": r.school,
                          "start_time": r.start_time, "end_time": r.end_time}
              for r in c.execute(text("SELECT fact_id, rec_key, source_file, school, start_time, end_time "
                                      "FROM school_fact WHERE district_id = ANY(:d)"), {"d": list(receipts)})}
        facts = _facts_by_record(receipts, sf)
        reps = defaultdict(list)
        for rk, fn, kind, src in c.execute(text(
                "SELECT rec_key, filename, file_kind, source FROM representation WHERE rec_key = ANY(:k)"),
                {"k": list(facts)}):
            if kind == KIND and fn:
                reps[rk].append({"filename": fn, "file_kind": kind, "source": src})
    ddirs = R7.district_dirs({rk.split(":", 1)[0] for rk in facts})
    out = []
    for rk, truth in sorted(facts.items()):
        if not reps.get(rk):
            continue
        did = rk.split(":", 1)[0]
        out.append({"rec_key": rk, "district_id": did, "ddir": ddirs.get(did),
                    "file": REL._best_image(reps[rk])["filename"], "truth": truth})
    return out


def reference_items(units) -> list:
    return [{"rec_key": u["rec_key"], "file": u["file"], "split": u.get("split"),
             "truth": sorted((f["band"], f["school"], f["start"], f["end"]) for f in u["truth"])}
            for u in units]


# ------------------------------------------------------------------ scoring
def _times(f: dict):
    return hhmm_to_min(f.get("start", f.get("start_time"))), hhmm_to_min(f.get("end", f.get("end_time")))


def _name(f: dict) -> str:
    return norm_school(f.get("school", f.get("school_name")) or "")


def match(truth: list, extracted: list, tol: int = AGG.TOL) -> dict:
    """One-to-one: each truth fact takes an unused extracted fact whose start AND end are within
    `tol` minutes — same-name pairings are made first (pass 1), then any remaining in-tolerance pair
    (pass 2). {'per_truth': ['named'|'pair'|None], 'unmatched_extracted': n}."""
    ext = [(i, _times(e), _name(e)) for i, e in enumerate(extracted or [])]
    per = [None] * len(truth)
    used = set()

    def close(t, e):
        (ts, te), (es, ee) = _times(t), e
        return None not in (ts, te, es, ee) and abs(es - ts) <= tol and abs(ee - te) <= tol

    for named in (True, False):
        for k, t in enumerate(truth):
            if per[k]:
                continue
            for i, et, nm in ext:
                if i in used or not close(t, et) or (named and not (nm and nm == _name(t))):
                    continue
                used.add(i)
                per[k] = "named" if named else "pair"
                break
    return {"per_truth": per, "unmatched_extracted": len(ext) - len(used)}


def call_extract(lab, cache, model: str, content: str, entry: dict, prompt_id: str, pin: dict = None):
    """One image extraction through the lab gate -> production `stage7_run._call` (the image council's
    prompt, production max_tokens sizing), with an optional provider pin and the lab seed."""
    mt = OR.size_max_tokens(R7._content_n_times(KIND, content))
    extra = CLI.routing(provider_order=(pin or {}).get("order"),
                        allow_fallbacks=(pin or {}).get("allow_fallbacks", True),
                        seed=SEED if CLI.supports(entry, "seed") else None)
    key = extract_key(model, prompt_id, KIND, mt, content, extra or None)
    est = CLI.estimate_cost(entry, CLI.estimate_prompt_tokens(content), mt, images=1)
    return lab.call(cache, key, model, est,
                    lambda: R7._call(model, prompt_id, KIND, content, extra_body=extra or None),
                    {"task": TASK, "pin": pin})


def rows_of(rec) -> "list | None":
    """Parsed schedule rows of a call record; None when the call failed / was refused / not made."""
    if not rec or rec.get("refused") or not rec.get("ok"):
        return None
    return PARSE.parse_schedules(rec.get("content") or "")


def council(cand: str, anchor: str, judge: str, recs: dict, rep_ctx, get_judge) -> dict:
    """Production consensus for the pair (cand, anchor); the judge only on unresolved schools."""
    rc, ra = rows_of(recs.get(cand)), rows_of(recs.get(anchor))
    if rc is None or ra is None:
        return {"measured": False}
    acc, unres = AGG.consensus_school_facts({cand: rc, anchor: ra}, context=rep_ctx)
    judged, jrec = False, None
    if unres and judge:
        jrec = get_judge()
        if jrec is None or jrec.get("refused"):
            return {"measured": False}
        judged = True
        acc, unres = AGG.consensus_school_facts({cand: rc, anchor: ra}, {judge: rows_of(jrec) or []},
                                                context=rep_ctx)
    return {"measured": True, "accepted": acc, "unresolved": unres, "judged": judged, "judge_rec": jrec}


def summarize(results: list, candidates: list, anchor: str, judge: str) -> dict:
    """Per-candidate solo and council scorecards from per-record results."""
    arms = {}
    for m in candidates + [anchor, judge]:
        solo = [r for r in results if r["solo"].get(m) is not None]
        if not solo:
            continue
        hits = [x for r in solo for x in r["solo"][m]["per_truth"]]
        calls = [r["calls"][m] for r in results if m in r["calls"]]     # every call made, failures included
        arms[m] = {
            "role": "candidate" if m in candidates else ("fixed_voter" if m == anchor else "judge"),
            "n_records": len(solo), "n_truth_facts": len(hits),
            "solo_fact_recall": rate(sum(1 for x in hits if x), len(hits)),
            "solo_fact_recall_named": rate(sum(1 for x in hits if x == "named"), len(hits)),
            "solo_records_all_recovered": rate(sum(1 for r in solo if all(r["solo"][m]["per_truth"])), len(solo)),
            "solo_unmatched_extracted": sum(r["solo"][m]["unmatched_extracted"] for r in solo),
            **_telemetry(calls)}
    for c in candidates:
        cs = [r for r in results if (r["council"].get(c) or {}).get("measured")]
        if not cs:
            continue
        hits = [x for r in cs for x in r["council"][c]["per_truth"]]
        arms.setdefault(c, {})["council"] = {
            "with": [anchor, judge], "n_records": len(cs), "n_truth_facts": len(hits),
            "fact_recall": rate(sum(1 for x in hits if x), len(hits)),
            "records_all_recovered": rate(sum(1 for r in cs if all(r["council"][c]["per_truth"])), len(cs)),
            "accepted_not_in_truth": sum(r["council"][c]["unmatched_extracted"] for r in cs),
            "unresolved_schools": sum(r["council"][c]["n_unresolved"] for r in cs),
            "judge_rate": rate(sum(1 for r in cs if r["council"][c]["judged"]), len(cs)),
            "cost_per_1000_records_usd": round(1000 * sum(r["council"][c]["cost"] for r in cs) / len(cs), 4)}
    return arms


def _telemetry(calls: list) -> dict:
    ok = [c for c in calls if c and c.get("ok")]
    parsed = [c for c in ok if _parses(c.get("content"))]
    return {"call_ok": rate(len(ok), len(calls)), "schema_valid": rate(len(parsed), len(calls)),
            "truncated": sum(1 for c in ok if c.get("finish_reason") == "length"),
            "providers": dict(Counter(str(c.get("provider")) for c in calls if c).most_common()),
            "cost_per_1000_docs_usd": round(1000 * sum((c or {}).get("cost") or 0 for c in calls) / len(calls), 4),
            "latency_ms": {"p50": percentile([(c or {}).get("latency_ms") for c in calls], 50),
                           "p90": percentile([(c or {}).get("latency_ms") for c in calls], 90)},
            # str keys: a refused call has no kind (None) and the receipt writer sorts keys
            "error_kinds": dict(Counter("refused(budget)" if c.get("refused") else str(c.get("error_kind"))
                                        for c in calls if c and not c.get("ok")))}


def _parses(content) -> bool:
    """The reply is a JSON schedules payload the production parser reads without salvage."""
    if not content:
        return False
    try:
        obj = json.loads(PARSE._strip_fences(content))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(obj, list) or (isinstance(obj, dict) and isinstance(obj.get("schedules"), list))


def prompt_id_for(cfg: dict, model: str) -> str:
    return P6.select_prompt_id(cfg, model)
