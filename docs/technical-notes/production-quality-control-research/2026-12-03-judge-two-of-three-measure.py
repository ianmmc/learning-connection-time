#!/usr/bin/env python3
"""Judge 2-of-3 rule — what would "a result stands only on 2-of-3 agreement; anything else escalates" change
on everything already extracted?  (Owner decision 2026-12-03; plan note `2026-12-03-stage5-refactor-plan.md`,
section "Council rule".  Sizes the Stage-7 half; the Stage-5 screen half is not measured here.)

READ-ONLY. Rerunnable. Deterministic (every ordering is sorted). No pipeline stage runs, no DB writes, no
network, no paid calls. Imports the LIVE production functions / constants rather than re-spelling them:

  * consensus ................. `aggregate.consensus_school_facts` (re-run VOTERS-ONLY per rep to recover each group's
                                voter values; the judge outcome itself is read from the stored receipt)
  * tolerance ................. `aggregate.TOL` (+/-15) — a "match" is |a-b| <= TOL, the production predicate
  * time parsing / 12h->24h ... `aggregate._to_min`, `aggregate._normalize_ambiguous_end` (applied to voter rows
                                exactly as consensus does, before comparing)
  * plausibility .............. `aggregate.is_plausible`
  * band value ................ `aggregate.aggregate_band` (exact mode; tie -> round(mean))
  * rep consensus context ..... `stage7_run.consensus_context_for_district`, `reaggregate._labels_for_recs`
                                (the SAME context the #716 replay builds: live roster + live labels)
  * escalation ................ `requests.rank_alternates`, `requests.ROUTE_*`, `release.NON_SWAPPABLE_SOURCES`,
                                `stage7_run.sent_files_by_target` (the production alternates logic, same SQL shape as
                                `stage7_run._district_request_inputs`)
  * written reference ......... the sibling `2026-12-02-school-sampling-rule-measure.py::load()` (importlib): exactly
                                the `bell_schedules` council rows + the frozen approval receipt Stage 9 wrote each from.

WHERE PER-MODEL ROWS COME FROM. Each per-district Stage-7 receipt `data/acquisition/extractions/*.json` carries, per
rep, `calls[]` = one record per model call: `{model, role: voter|judge, ok, error, error_kind, finish_reason,
n_facts, facts: [parsed rows], cost_usd, ...}`. `facts` are the PARSED rows `consensus_school_facts` consumed (the
same rows `reaggregate._rebuild_rep` replays). Receipt -> extraction row by basename of `extraction.receipt_path`
(run_kind). Receipts superseded by a #716 replay (`district.reaggregated_from`) are dropped from the population
(the replay holds the live facts) but still used to resolve fact -> group lookups.

HOW CONSENSUS IS RE-RUN. Per rep: `consensus_school_facts(voters_only, None, ctx)` -> unresolved entries WITH a
`starts`/`ends` dict and no `reason` are exactly the groups the judge is consulted on (voters not cross-family agreed
on start AND end, incl. one-voter groups). Their per-model first-row (start,end) are the voter values. The judge's
outcome for that (band, school) is read from the STORED rep: accepted with method `judge` (judge value accepted),
unresolved with a reason (judge row present but refused downstream: `implausible` 240-510,
`excluded_school_type`, ...; each reason its own state, #1218), unresolved with no reason on a rep with
judged=True (judge returned no row for that school), or rep judged=False (judge never called). The stored result is
cross-checked against a full re-run (fidelity line) so drift of the live roster/labels is visible.

THE NEW RULE, IN THIS SCRIPT ONLY (production untouched): after consensus, a `method="judge"` fact whose (start,end)
pair is within TOL of NO voter's (start,end) pair is demoted to unresolved (`no_two_of_three`). A judge matching the
ONLY voter that answered is a 2-of-3 and stands. Pair match = start AND end within TOL (start-only / end-only
matches are reported as diagnostics, they do NOT satisfy the rule).

Check-map
  C1  population by run_kind: districts, receipts, reps, records, school groups; groups by consensus method and
      unresolved by reason; judge calls, judge-eligible groups, groups for which the judge returned a row; fidelity of
      the voters-only re-run vs the stored receipt.
  C2  every judge-accepted group: judge pair vs voter A / voter B / both / NEITHER (+ start-only / end-only),
      split text vs image council and by one-voter-only vs two-voter groups.
  C3  judge-eligible groups the judge did not resolve: judge row absent (silent), judge row refused downstream (per reason), judge not
      called, judge call errored/truncated; what became of them (unresolved at the end of the run; later accepted
      for the same (district, band, school) by another rep/run).
  C4  gate@8 fate of accepted facts by class (council_agree / judge-matches-a-voter / judge-matches-neither):
      present in the district's latest approved receipt, human-touched (excluded / human_override / human_determination),
      behind a current bell_schedules row; Wilson 95% intervals; n < MIN_N flagged.
  C5  effect on written values: demote judge-matches-neither facts from each written unit's frozen receipt,
      recompute `aggregate_band`, compare with `bell_schedules`. Two variants: HUMAN-PROTECTED (a human-touched
      entry keeps its value) and STRICT (demote regardless).
  C6  escalation load (production, current population): records with >=1 no_two_of_three school that today have >=1
      accepted fact (so do not escalate); alternates available (production alternates logic); direction text->image /
      image->text / other; none -> 7->3/7->2; added-cost ESTIMATE from stored per-call cost_usd means.
  C7  caveats (printed).  VERDICT: a function of the measured numbers; NOTHING MEASURED on an empty sweep.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-03-judge-two-of-three-measure.py
"""
from __future__ import annotations

import glob
import importlib.util
import json
import math
import os
import pathlib
from collections import Counter, defaultdict

from sqlalchemy import bindparam, text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths as PATHS
from infrastructure.acquisition.process_governance import reaggregate as RE
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage7_extract import requests as RQ
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

NOTHING = "NOTHING MEASURED"
MIN_N = 30
TOL = AGG.TOL

_spec = importlib.util.spec_from_file_location(
    "school_sampling_rule_measure",
    pathlib.Path(__file__).resolve().with_name("2026-12-02-school-sampling-rule-measure.py"))
SM = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SM)


def pct(a, b):
    return "n/a" if not b else f"{100.0 * a / b:.1f}%"


def wilson(k, n, z=1.96):
    if not n:
        return "n/a"
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return f"{100 * k / n:.1f}% [{100 * max(0, c - h):.1f},{100 * min(1, c + h):.1f}] n={n}{' (n<%d: too small)' % MIN_N if n < MIN_N else ''}"


def mins(t):
    return AGG._to_min(t)


def vpair(start, end):
    s, e = mins(start), mins(end)
    e = AGG._normalize_ambiguous_end(s, e)
    return None if s is None or e is None else (s, e)


def within(a, b):
    return abs(a - b) <= TOL


# ----------------------------- load -----------------------------
def load():
    S = {}
    with gdb.get_engine().connect() as c:
        S["ext"] = {os.path.basename(r["receipt_path"] or ""): dict(r) for r in c.execute(text(
            "select extraction_id, created_at, run_kind, created_by, receipt_path from extraction "
            "order by extraction_id")).mappings()}
        S["facts"] = {r["fact_id"]: dict(r) for r in c.execute(text(
            "select fact_id, extraction_id, district_id, band, school, status, method, rec_key, source_file, "
            "human_determination from school_fact order by fact_id")).mappings()}
        S["approved"] = [dict(r) for r in c.execute(text(
            "select approval_id, district_id, receipt_json from stage8_approval where disposition='approved' "
            "order by approval_id")).mappings()]
    S["units"], S["load_issues"] = SM.load()
    # receipts
    docs = []
    for f in sorted(glob.glob(str(PATHS.ACQUISITION / "extractions" / "*.json"))):
        j = json.load(open(f))
        dd = [j["district"]] if "district" in j else (j.get("districts") or [])
        if isinstance(dd, dict):
            dd = [dd[k] for k in sorted(dd)]
        meta = S["ext"].get(os.path.basename(f))
        for d in dd:
            docs.append({"file": os.path.basename(f), "doc": d, "meta": meta,
                         "run_kind": (meta or {}).get("run_kind") or "NO_EXTRACTION_ROW"})
    S["docs"] = docs
    S["replayed_sources"] = {d["doc"].get("reaggregated_from") for d in docs if d["doc"].get("reaggregated_from")}
    return S


# ----------------------------- per-rep analysis -----------------------------
def nk(school):
    """Stored `school` strings predate later norm_school changes; re-normalize through the CURRENT
    production normaliser (as `merge_fact_runs` does) before joining stored groups to the re-run."""
    return AGG._norm_school(school)


def analyze_rep(rep, ctx):
    """-> list of group dicts for the rep + rep-level facts. Pure given (rep, ctx)."""
    calls = rep.get("calls") or []
    voters = {c["model"]: (c.get("facts") or []) for c in calls if c.get("role") == "voter"}
    judge_calls = [c for c in calls if c.get("role") == "judge"]
    rctx = S7R._rep_consensus_context(ctx, rep.get("rec_key"))
    vo_acc, vo_unres = AGG.consensus_school_facts(voters, None, context=rctx)
    stored_acc = rep.get("accepted") or []
    stored_unres = rep.get("unresolved") or []
    acc_by = {(f["band"], f["school"]): f for f in stored_acc}
    un_by = {(u["band"], u["school"]): u for u in stored_unres}
    judged = bool(rep.get("judged"))
    jbad = [c for c in judge_calls if (not c.get("ok")) or c.get("finish_reason") == "length" or c.get("error_kind")]
    groups = []
    # every stored accepted fact is a group
    for k, f in sorted(acc_by.items()):
        groups.append({"key": k, "outcome": f.get("method") or "accepted", "fact": f})
    for k, u in sorted(un_by.items()):
        groups.append({"key": k, "outcome": "unresolved:" + (u.get("reason") or "disagree"), "fact": None})
    # judge-eligible groups (voters-only unresolved WITH voter values and no reason)
    elig = {}
    for u in vo_unres:
        if u.get("reason") is None and u.get("starts") is not None:
            vals = {}
            for m in sorted(u["starts"]):
                p = vpair(u["starts"].get(m), (u.get("ends") or {}).get(m))
                if p is not None:
                    vals[m] = p
            elig[(u["band"], nk(u["school"]))] = vals
    for g in groups:
        g["nkey"] = (g["key"][0], nk(g["key"][1]))
        g["eligible"] = g["nkey"] in elig
        g["voters"] = elig.get(g["nkey"], {})
        g["judge_rows"] = sum(int(c.get("n_facts") or 0) for c in judge_calls)
        g["kind"] = rep.get("kind")
        g["judged"] = judged
        g["judge_err"] = bool(jbad)
        if g["outcome"] == "judge":
            f = g["fact"]
            jp = (mins(f["start"]), mins(f["end"]))
            g["jpair"] = jp
            vs = g["voters"]
            if not vs:
                g["cls"] = "unclassifiable"
            else:
                pm = [m for m, (s, e) in sorted(vs.items()) if within(jp[0], s) and within(jp[1], e)]
                sm = [m for m, (s, e) in sorted(vs.items()) if within(jp[0], s)]
                em = [m for m, (s, e) in sorted(vs.items()) if within(jp[1], e)]
                g["pair_match"], g["start_match"], g["end_match"] = pm, sm, em
                g["cls"] = "both_voters" if len(pm) >= 2 else ("one_voter" if pm else "neither")
        elif g["eligible"]:
            if g["outcome"].startswith("unresolved:") and g["outcome"] != "unresolved:disagree":
                # #1218: a reasoned unresolved outcome on an eligible group means the judge's row was
                # FOUND and then refused downstream (implausible, excluded_school_type, ...) — never
                # silence. Each reason is its own state.
                g["jstate"] = "judge_row_" + g["outcome"].split(":", 1)[1]
            elif not judged:
                g["jstate"] = "judge_not_called"
            else:
                g["jstate"] = "judge_silent"
    # eligible groups absent from final stored result (drift)
    present = {g["nkey"] for g in groups}
    drift = sorted(k for k in elig if k not in present)
    # fidelity: full re-run vs stored
    f_acc, f_un = AGG.consensus_school_facts(
        voters, {c["model"]: (c.get("facts") or []) for c in judge_calls} or None, context=rctx)
    fid = (sorted((f["band"], f["school"], f["method"], f["start"], f["end"]) for f in f_acc)
           == sorted((f["band"], f["school"], f["method"], f["start"], f["end"]) for f in stored_acc)
           and sorted((u["band"], u["school"]) for u in f_un) == sorted((u["band"], u["school"]) for u in stored_unres))
    return groups, {"judge_calls": len(judge_calls), "judge_bad": len(jbad), "drift": len(drift), "fid": fid,
                    "n_voters": len(voters), "voters_ok": sum(1 for c in calls if c.get("role") == "voter" and c.get("ok"))}


def build(S):
    """Analyse every rep of every receipt. Returns list of rep rows."""
    rows = []
    ctx_cache = {}
    for d in sorted(S["docs"], key=lambda x: (x["file"], x["doc"].get("district_id"))):
        doc = d["doc"]
        did = doc.get("district_id")
        reps = doc.get("reps") or []
        if d["file"] not in ctx_cache:
            pass
        labels = RE._labels_for_recs([r.get("rec_key") for r in reps])
        ctx = S7R.consensus_context_for_district(did, labels)
        eid = (d["meta"] or {}).get("extraction_id")
        for i, rep in enumerate(reps):
            groups, info = analyze_rep(rep, ctx)
            rows.append({"file": d["file"], "district": did, "eid": eid, "run_kind": d["run_kind"],
                         "superseded": d["file"] in S["replayed_sources"], "rep": rep, "idx": i,
                         "groups": groups, "info": info})
    return rows


# ----------------------------- checks -----------------------------
def c1(R):
    print("== C1: population ==")
    if not R:
        print(f"  {NOTHING}")
        return
    for kind in sorted({r["run_kind"] for r in R}):
        rr = [r for r in R if r["run_kind"] == kind]
        cur = [r for r in rr if not r["superseded"]]
        print(f"  run_kind={kind}: receipts={len({r['file'] for r in rr})} (superseded by replay: "
              f"{len({r['file'] for r in rr if r['superseded']})}); CURRENT (non-superseded) population:")
        print(f"    districts={len({r['district'] for r in cur})} reps={len(cur)} "
              f"records={len({r['rep'].get('rec_key') for r in cur})} groups={sum(len(r['groups']) for r in cur)}")
        meth = Counter(g["outcome"] for r in cur for g in r["groups"])
        print(f"    groups by outcome: {dict(sorted(meth.items()))}")
        print(f"    reps by council kind: {dict(sorted(Counter(r['rep'].get('kind') for r in cur).items()))}; "
              f"reps judged={sum(bool(r['rep'].get('judged')) for r in cur)}; judge calls={sum(r['info']['judge_calls'] for r in cur)}; "
              f"judge calls errored/truncated={sum(r['info']['judge_bad'] for r in cur)}")
        el = [g for r in cur for g in r["groups"] if g["eligible"]]
        jacc = sum(g["outcome"] == "judge" for g in el)
        refused = Counter(g["jstate"] for g in el if str(g.get("jstate")).startswith("judge_row_"))
        print(f"    judge-eligible groups (voters not cross-family agreed, no reason)={len(el)}: judge row returned "
              f"(accepted {jacc} + refused downstream {dict(sorted(refused.items()))})={jacc + sum(refused.values())}; "
              f"judge silent={sum(g.get('jstate') == 'judge_silent' for g in el)}; "
              f"judge not called={sum(g.get('jstate') == 'judge_not_called' for g in el)}; "
              f"judge-eligible groups absent from stored result (drift)={sum(r['info']['drift'] for r in cur)}")
        nfid = sum(r["info"]["fid"] for r in cur)
        print(f"    fidelity (full re-run with live roster/labels == stored receipt): {nfid}/{len(cur)} reps = {pct(nfid, len(cur))}")


def judge_groups(R, kind="production", current=True):
    return [(r, g) for r in R if r["run_kind"] == kind and (not current or not r["superseded"])
            for g in r["groups"] if g["outcome"] == "judge"]


def c2(R):
    print("\n== C2: judge-accepted groups vs voters ==")
    for kind in sorted({r["run_kind"] for r in R}):
        jg = judge_groups(R, kind)
        print(f"  run_kind={kind}: judge-accepted groups (current population) = {len(jg)}")
        if not jg:
            print(f"    {NOTHING}")
            continue
        n = len(jg)
        cl = Counter(g["cls"] for _, g in jg)
        print(f"    class: {dict(sorted(cl.items()))}")
        for name in ("both_voters", "one_voter", "neither", "unclassifiable"):
            print(f"      {name:<16}{cl.get(name, 0):>5}  {pct(cl.get(name, 0), n)}")
        nv = [g for _, g in jg if g["cls"] != "unclassifiable"]
        # which voter: with 2 voters, A/B = sorted model id
        ab = Counter()
        for g in nv:
            if g["cls"] == "one_voter":
                ab["matches only voter " + ("A/B (2 voters answered)" if len(g["voters"]) == 2 else "(the single answering voter)")] += 1
        print(f"      one_voter detail: {dict(sorted(ab.items()))}")
        neither = [g for g in nv if g["cls"] == "neither"]
        print(f"      neither-class diagnostics: start-only match={sum(bool(g['start_match']) and not g['end_match'] for g in neither)}, "
              f"end-only match={sum(bool(g['end_match']) and not g['start_match'] for g in neither)}, "
              f"start AND end each match (different voters)={sum(bool(g['start_match']) and bool(g['end_match']) for g in neither)}, "
              f"no start or end match={sum(not g['start_match'] and not g['end_match'] for g in neither)}")
        print("    split by council kind x voters answering (rows: kind/n_voters_in_group; cols: class)")
        sp = defaultdict(Counter)
        for r, g in jg:
            sp[(g["kind"], len(g["voters"]))][g["cls"]] += 1
        for k in sorted(sp, key=str):
            tot = sum(sp[k].values())
            print(f"      kind={k[0]} voters_in_group={k[1]}: n={tot} " + " ".join(f"{c}={sp[k].get(c, 0)}" for c in
                  ("both_voters", "one_voter", "neither", "unclassifiable")) +
                  f"  neither-share={pct(sp[k].get('neither', 0), tot)}")


def c3(R):
    print("\n== C3: judge-eligible groups the judge did not resolve ==")
    P = [r for r in R if r["run_kind"] == "production" and not r["superseded"]]
    if not P:
        print(f"  {NOTHING}")
        return
    # later acceptance of the same (district, band, school) anywhere in production (any rep, current)
    acc_keys = defaultdict(set)
    for r in P:
        for g in r["groups"]:
            if g["fact"] is not None:
                acc_keys[(r["district"], g["nkey"][0], g["nkey"][1])].add((r["file"], r["rep"].get("rec_key"), r["rep"].get("file")))
    un = [(r, g) for r in P for g in r["groups"] if g["eligible"] and g["outcome"] != "judge"]
    print(f"  eligible groups not judge-accepted = {len(un)}")
    if not un:
        print(f"    {NOTHING}")
        return
    by = Counter((g.get("jstate"), "one_voter_only" if len(g["voters"]) < 2 else "two_voters") for _, g in un)
    for k in sorted(by, key=str):
        print(f"    {k[0]:<24}{k[1]:<16}{by[k]:>5}")
    sil = [g for _, g in un if g.get("jstate") == "judge_silent"]
    print(f"    judge_silent groups on reps where the judge returned ZERO rows in total={sum(g['judge_rows'] == 0 for g in sil)}; "
          f"on reps where the judge returned rows but none keyed to this school={sum(g['judge_rows'] > 0 for g in sil)}")
    print(f"    judge-call errored/truncated on the rep (any eligible group): "
          f"{sum(1 for _, g in un if g['judge_err'])} groups on {len({(r['file'], r['idx']) for r, g in un if g['judge_err']})} reps")
    filled = 0
    for r, g in un:
        others = acc_keys.get((r["district"], g["nkey"][0], g["nkey"][1]), set()) - {(r["file"], r["rep"].get("rec_key"), r["rep"].get("file"))}
        if others:
            filled += 1
    print(f"    ... of which the same (district, band, school) is accepted by ANOTHER rep/run = {filled} ({pct(filled, len(un))}); "
          f"remain unresolved everywhere = {len(un) - filled}")
    # all one-voter-only groups for context
    allv = [g for r in P for g in r["groups"] if g["eligible"]]
    print(f"    context: of {len(allv)} judge-eligible groups, one-voter-only = {sum(len(g['voters']) < 2 for g in allv)}")


def approved_latest(S):
    last = {}
    for a in S["approved"]:
        last[a["district_id"]] = a
    return last


def c4(S, R):
    print("\n== C4: gate@8 fate of accepted facts by class (production) ==")
    # fact -> class via (extraction_id, rec_key, source_file, band, school)
    cls_of = {}
    for r in R:
        if r["run_kind"] != "production":
            continue
        for g in r["groups"]:
            if g["fact"] is None:
                continue
            k = (r["eid"], r["rep"].get("rec_key"), r["rep"].get("file"), g["key"][0], g["key"][1])
            cls_of[k] = ("judge:" + g["cls"]) if g["outcome"] == "judge" else g["outcome"]
    fact_cls, nojoin = {}, Counter()
    for fid, f in S["facts"].items():
        if f["status"] != "accepted":
            continue
        k = (f["extraction_id"], f["rec_key"], f["source_file"], f["band"], f["school"])
        if k in cls_of:
            fact_cls[fid] = cls_of[k]
        elif f["method"] == "judge":
            nojoin["judge fact not joined to a classified group"] += 1
    prod_eids = {m["extraction_id"] for m in S["ext"].values() if m["run_kind"] == "production"}
    unj = sum(1 for fid, f in S["facts"].items() if f["status"] == "accepted" and f["method"] == "judge"
              and f["extraction_id"] in prod_eids and fid not in fact_cls)
    print(f"  accepted production school_fact rows joined to a classified group = {len(fact_cls)} "
          f"(fact rows from ALL production extractions incl. #716 replays, so a replayed fact counts twice in `facts`); "
          f"production judge facts NOT joined = {unj}")
    latest = approved_latest(S)
    written = defaultdict(set)   # fact_id -> {(did, band)} behind a current bell_schedules row
    for u in S["units"]:
        for x in u["rband"].get("schools") or []:
            if x.get("fact_id") and x.get("gross") is not None and not x.get("excluded"):
                written[x["fact_id"]].add((u["did"], u["band"]))
    ent = defaultdict(list)   # class -> [entry dict] (entries in LATEST approved receipt per district)
    for did, a in sorted(latest.items()):
        rec = json.loads(a["receipt_json"]) if isinstance(a["receipt_json"], str) else a["receipt_json"]
        for band, b in sorted((rec.get("bands") or {}).items()):
            for s in b.get("schools") or []:
                fid = s.get("fact_id")
                if fid in fact_cls:
                    ent[fact_cls[fid]].append({"fid": fid, "excl": bool(s.get("excluded")),
                                               "ovr": bool(s.get("human_override")) or bool(s.get("override_applied")),
                                               "hd": bool(s.get("human_determination"))})
    tot_fact = Counter(fact_cls.values())
    if not ent:
        print(f"  {NOTHING}: no classified fact appears in a latest approved receipt")
        return
    order = ["council_agree", "judge:both_voters", "judge:one_voter", "judge:neither", "judge:unclassifiable"]
    order += sorted(k for k in ent if k not in order)
    print(f"  {'class':<22}{'facts':>7}{'in latest approved receipt':>28}{'excluded':>10}{'override':>10}{'hum.det':>9}{'any touch':>11}{'in bell_sched':>15}")
    for k in order:
        es = ent.get(k, [])
        if not tot_fact.get(k):
            continue
        any_t = sum(e["excl"] or e["ovr"] or e["hd"] for e in es)
        ws = sum(1 for e in es if e["fid"] in written)
        print(f"  {k:<22}{tot_fact[k]:>7}{len(es):>28}{sum(e['excl'] for e in es):>10}{sum(e['ovr'] for e in es):>10}"
              f"{sum(e['hd'] for e in es):>9}{any_t:>11}{ws:>15}")
    print("  rate of ANY human touch (excluded / override / human_determination) among receipt entries, Wilson 95%:")
    for k in order:
        es = ent.get(k, [])
        if es:
            print(f"    {k:<22}{wilson(sum(e['excl'] or e['ovr'] or e['hd'] for e in es), len(es))}")
    jm = [e for k in ("judge:both_voters", "judge:one_voter") for e in ent.get(k, [])]
    jn = ent.get("judge:neither", [])
    ca = ent.get("council_agree", [])
    for nm, es in (("judge matches a voter (pooled)", jm), ("judge matches NEITHER", jn), ("council_agree", ca)):
        print(f"    {nm:<32}{wilson(sum(e['excl'] or e['ovr'] or e['hd'] for e in es), len(es))}")
    if len(jn) < MIN_N or len(jm) < MIN_N:
        print(f"  NOTE: a judge-class denominator is < {MIN_N}; the neither-vs-voter comparison cannot be called either way.")


def c5(S, R):
    print("\n== C5: effect of demoting judge-matches-neither facts on WRITTEN band values ==")
    units = S["units"]
    if not units:
        print(f"  {NOTHING}: no written units")
        return
    neither = set()
    cls_of = {}
    for r in R:
        if r["run_kind"] != "production":
            continue
        for g in r["groups"]:
            if g["outcome"] == "judge" and g.get("cls") == "neither":
                cls_of[(r["eid"], r["rep"].get("rec_key"), r["rep"].get("file"), g["key"][0], g["key"][1])] = True
    for fid, f in S["facts"].items():
        if f["status"] == "accepted" and f["method"] == "judge" and \
                (f["extraction_id"], f["rec_key"], f["source_file"], f["band"], f["school"]) in cls_of:
            neither.add(fid)
    print(f"  written units (district x band) = {len(units)}; judge-neither facts in the fact table = {len(neither)}")
    for variant in ("human-protected", "strict"):
        n_aff_units = 0
        dist = Counter()
        lost = 0
        affected_d = set()
        n_demoted = 0
        repro_bad = 0
        deltas = []
        for u in sorted(units, key=lambda u: (u["did"], u["band"])):
            sch = [x for x in (u["rband"].get("schools") or []) if x.get("gross") is not None and not x.get("excluded")]
            base = AGG.aggregate_band([x["gross"] for x in sch])[0]
            if base != u["written"]:
                repro_bad += 1
            keep = []
            for x in sch:
                dem = x.get("fact_id") in neither
                touched = bool(x.get("human_override")) or bool(x.get("override_applied")) or bool(x.get("human_determination"))
                if dem and (variant == "strict" or not touched):
                    n_demoted += 1
                    continue
                keep.append(x["gross"])
            new = AGG.aggregate_band(keep)[0]
            if new != base:
                n_aff_units += 1
                affected_d.add(u["did"])
                if new is None:
                    lost += 1
                else:
                    d = abs(new - base)
                    deltas.append(d)
        for t in (0, 5, 10, 15):
            dist[t] = sum(1 for d in deltas if d > t)
        print(f"  [{variant}] demoted entries={n_demoted}; bands whose value changed={n_aff_units + 0} "
              f"(of which LOST entirely={lost}); districts affected={len(affected_d)}; "
              f"baseline reproduction mismatches vs bell_schedules={repro_bad}/{len(units)}")
        if deltas:
            print(f"    among changed-but-kept bands (n={len(deltas)}): |delta| > 0 (any change)={len(deltas)}, > 5={dist[5]}, > 10={dist[10]}, > 15={dist[15]};"
                  f" |delta| <= 5={sum(d <= 5 for d in deltas)}, <=10={sum(d <= 10 for d in deltas)}, <=15={sum(d <= 15 for d in deltas)}; "
                  f"max={max(deltas)}")
        else:
            print("    no band value changed other than by loss" if lost else "    no band value changes")


def c6(S, R):
    print("\n== C6: escalation load under the new trigger (production, current population) ==")
    P = [r for r in R if r["run_kind"] == "production" and not r["superseded"]]
    if not P:
        print(f"  {NOTHING}")
        return
    # per (file, rec_key): groups across the dispatch's reps of the record
    per_rec = defaultdict(list)
    for r in P:
        per_rec[(r["file"], r["district"], r["rep"].get("rec_key"))].append(r)
    new_rule_dem = lambda g: g["outcome"] == "judge" and g.get("cls") == "neither"      # noqa: E731
    base, ext = {}, {}
    for key, rs in sorted(per_rec.items(), key=lambda kv: tuple(map(str, kv[0]))):
        n_acc = sum(len(r["rep"].get("accepted") or []) for r in rs)
        nt = sum(1 for r in rs for g in r["groups"]
                 if new_rule_dem(g) or (g["eligible"] and g.get("jstate") == "judge_silent"))
        nt_ext = nt + sum(1 for r in rs for g in r["groups"]
                          if g["eligible"] and (g.get("jstate") == "judge_not_called"
                                                or str(g.get("jstate")).startswith("judge_row_")))
        surv = n_acc - sum(1 for r in rs for g in r["groups"] if new_rule_dem(g))
        if n_acc > 0 and nt > 0:
            base[key] = {"n_acc": n_acc, "nt": nt, "zero_after": surv == 0, "reps": rs}
        if n_acc > 0 and nt_ext > 0:
            ext[key] = {"n_acc": n_acc, "nt": nt_ext, "zero_after": surv == 0, "reps": rs}
    zero_now = sum(1 for key, rs in per_rec.items() if sum(len(r["rep"].get("accepted") or []) for r in rs) == 0)
    print(f"  records (per dispatch) = {len(per_rec)}; already escalate today (0 accepted facts; before the coverage gate) = {zero_now}")
    print(f"  NEW escalations, base trigger (judge-matches-neither accepted + judge-silent groups): {len(base)} records "
          f"({sum(v['zero_after'] for v in base.values())} of them would drop to 0 accepted after demotion)")
    print(f"  NEW escalations, extended trigger (+ judge row refused downstream (implausible / excluded type / ...) + judge-not-called groups): {len(ext)} records")
    # alternates
    alts, sent_hist = {}, defaultdict(set)
    for r in P:
        sent_hist[r["rep"].get("rec_key")].add(r["rep"].get("file"))
    dids = sorted({k[1] for k in ext})
    with gdb.get_engine().connect() as c:
        for did in dids:
            for tgt, fs in S7R.sent_files_by_target(c, did).items():
                sent_hist[tgt].update(fs)
        for key in sorted(ext, key=lambda k: tuple(map(str, k))):
            rk = key[2]
            if rk in alts:
                continue
            got = []
            for fn, kind, nt_ in c.execute(text(
                    "SELECT filename, file_kind, n_times FROM representation WHERE rec_key = :k AND usable = 1 "
                    "AND file_kind IN ('text','image') AND (source IS NULL OR source NOT IN :nonswap)"
                    ).bindparams(bindparam("nonswap", expanding=True)),
                    {"k": rk, "nonswap": sorted(REL.NON_SWAPPABLE_SOURCES)}).all():
                if fn not in sent_hist[rk]:
                    got.append({"file": fn, "kind": kind, "n_times": nt_})
            alts[rk] = RQ.rank_alternates(got)
    # mean per-rep cost by kind (production, current)
    cost = defaultdict(list)
    for r in P:
        cost[r["rep"].get("kind")].append(sum(float(c.get("cost_usd") or 0) for c in r["rep"].get("calls") or []))
    mean_cost = {k: sum(v) / len(v) for k, v in sorted(cost.items(), key=lambda kv: str(kv[0])) if v}
    print(f"  mean stored per-rep council cost by kind (voters+judge): " +
          ", ".join(f"{k}=${v:.5f} (n={len(cost[k])})" for k, v in mean_cost.items()))
    for nm, S_ in (("base", base), ("extended", ext)):
        if nm == "base":
            # alternates were computed for the extended superset (base is a subset by construction)
            pass
        dirs, none_ = Counter(), 0
        est = 0.0
        for key in sorted(S_, key=lambda k: tuple(map(str, k))):
            rs = S_[key]["reps"]
            sent_kind = sorted({r["rep"].get("kind") for r in rs}, key=str)[0]
            a = alts.get(key[2]) or []
            if not a:
                none_ += 1
                continue
            top = a[0]
            ak = top["kind"]
            d = f"{sent_kind}->{ak}"
            dirs[d] += 1
            est += mean_cost.get(ak, 0.0)
        print(f"  [{nm}] records={len(S_)}: with an alternate rep (7->6)={sum(dirs.values())} {dict(sorted(dirs.items()))}; "
              f"none (7->3 / 7->2 / existing ladder)={none_}; ESTIMATED added model cost for the 7->6 dispatches = ${est:.4f} "
              f"(mean stored per-rep cost of the alternate's kind; an estimate, ignores the 7->3 recaptures, depth guard "
              f"and the coverage gate `no_fillable_gap`)")


def c7():
    print("\n== C7: caveats ==")
    for s in (
        "Voter values come from the stored per-call `facts` (first row per model per (band, school) group — the row "
        "production uses); a voter that emitted several rows for the school is represented by its first.",
        "The voters-only re-run uses the LIVE roster (CCD files) and LIVE labels, like the #716 replay; the fidelity line "
        "in C1 says how many reps it reproduces exactly. Groups the re-run cannot place are `unclassifiable`, never guessed.",
        "Population = production receipts not superseded by a #716 replay; a record re-dispatched in a later round "
        "appears once per dispatch. Counts are group/dispatch counts, not distinct physical schools.",
        "C4 uses the LATEST approved receipt per district for the human-touch flags; `in bell_schedules` is the frozen "
        "receipt Stage 9 wrote each current row from. Human touches are not caused-by-class: a school can be touched "
        "for reasons unrelated to how its council fact was formed.",
        "C5 removes demoted facts from the frozen receipt and re-takes the exact mode; it does NOT model the school "
        "being re-filled by the escalation (the whole point of the rule), so it is an UPPER bound on value change.",
        "C6 counts the trigger only; the real detector also applies `no_fillable_gap`, the depth guard and the nameless "
        "ladder-stop, so the dispatch count is an upper bound. Alternates = usable text/image reps not yet sent "
        "(receipts + persisted request lineage), ranked by `rank_alternates`; the added cost is an estimate from stored means.",
        "Benchmark / probe runs are reported separately (C1/C2) and excluded from C3-C6.",
    ):
        print("  - " + s)


def main():
    S = load()
    R = build(S)
    print(f"receipt docs read={len(S['docs'])}; reps analysed={len(R)}; written units={len(S['units'])} "
          f"(load issues: {dict(S['load_issues'])}); TOL=+/-{TOL}")
    c1(R)
    c2(R)
    c3(R)
    c4(S, R)
    c5(S, R)
    c6(S, R)
    c7()
    jg = judge_groups(R)
    print("\n== VERDICT ==")
    if not jg:
        print(f"  {NOTHING}: no production judge-accepted group")
    else:
        n = sum(g.get("cls") == "neither" for _, g in jg)
        print(f"  production judge-accepted groups={len(jg)}; judge matches NEITHER voter={n} ({pct(n, len(jg))}); "
              f"see C4 for gate@8 fate, C5 for written-value change, C6 for added dispatches.")


if __name__ == "__main__":
    main()
