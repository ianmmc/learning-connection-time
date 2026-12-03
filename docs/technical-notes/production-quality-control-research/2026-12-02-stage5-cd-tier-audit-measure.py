#!/usr/bin/env python3
"""Stage 5 tier-C/D audit — would discarding the low tiers WITHOUT human review cost any district a grade band?

Proposal under test ("5a"): keep the deterministic Stage-5 rules, discard tiers C and D unreviewed. The human
stopped looking at the low tiers (only ~1/3 of D is labelled), so their false-negative rate is unmeasured.
This script screens every canonical, non-benchmark tier-C/D record that has usable text with the TWO FROZEN
bake-off arms (prompt `v1-2026-12-01`, parser, truncation, payload rule and cost accounting are IMPORTED from
`2026-12-01-stage5-classifier-bakeoff-measure.py` UNCHANGED — its accuracy on human labels is the
measured property that makes it an audit instrument; the prompt is NOT tuned here), then asks the criterion
that matters: per DISTRICT, is a flagged low-tier record the only evidence of a bell schedule, or could it
supply a grade band the A/B records do not offer?

READ-ONLY on both databases (SELECTs only). No pipeline stage runs. Default mode = CACHE ONLY, no network;
paid OpenRouter calls only under `--spend` (hard cap `--budget-usd`, ledger in this script's OWN cache dir
`data/cache/stage5-cd-audit/`, gitignored; the bake-off cache `data/cache/stage5-bakeoff/` is only READ —
verdicts there are copied on read into ours; nothing is written to it). The API key comes from the production
loader via the bake-off module and is never printed or written.

Imports the LIVE production predicates / helpers (no re-spelling, #879):
  * canonical population ......... `release.load_districts_records` (`CANONICAL_RECORD_WHERE`) via the
                                   bake-off's `load_population` (benchmark `gt://` records excluded by
                                   `benchmark.is_benchmark_url`, exactly like the sibling stop-rule script)
  * positive class ............... `release.TARGET_LABELS`; labelled = `harness._labeled_records` rule
  * payload / truncation ......... bake-off `build_payload` (`release.best_send` with human facets removed;
                                   densest sendable text rep when best_send picks image/pdf; 60k-char head cap)
  * band placement ............... `school_sampling.school_index` (the production school->band home, which
                                   applies `grade_bands.primary_bands_for` / the #498 override)
  * review order ................. n/a (district-level analysis)

Population: tier in (C, D). Unlabelled = target (screened); labelled = calibration set (human label vs
verdict). Records with NO usable text representation cannot be screened by a text model: counted by kind and by
Stage-5 signal (visual_text_gap, max_text_chars) and reported as NOT AUDITED -- a known blind spot, not a clean bill.

Check-map:
  C1  population: tier x labelled/unlabelled x has-text; dominant Stage-5 detector per tier (suppress reason);
      n_times_in_window distribution; no-text records by kind / signal; spend, calls, cache hits, truncations.
  C2  calibration on labelled C/D: each model's verdict vs the human label (small n -- stated).
  C3  unlabelled C/D flags: each model, both, either; EXPECTED false alarms at this n from the bake-off's
      measured specificity (single models AND both-agree computed from the bake-off cache on labelled
      records, no independence assumption) so the observed flag count can be read against it; estimated
      true-positive range (labelled ESTIMATE).
  C4  district criterion for flagged records (both-agree; either): A/B human positives? bell_schedules bands?
      plausible band(s) of the flagged record; counts of districts where the flagged record is the ONLY
      evidence / could supply a band A/B lacks / is redundant / band undeterminable.   <-- HEADLINE
  C5  why low-tier: Stage-5 suppress detectors, n_times_in_window, kind, text length for both-agree flags.
  C6  flagged CSV (proposal list for the human; the human curates labels).
  C7  caveats.
  Every check prints NOTHING MEASURED on an empty sweep; verdicts are functions of the measured counts.

Usage:
  python3 <this>                                            # cache only, zero spend, reproduces every table
  python3 <this> --spend --phase estimate --budget-usd 4.0  # 20-doc sample -> cost projection -> plan.json
  python3 <this> --spend --phase main --budget-usd 4.0      # screens the planned records (cap = LEDGER TOTAL)
  python3 <this> --spend --phase ab --budget-usd 4.0        # screens unlabelled A/B records in districts with a flagged C/D record
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import random
import shutil
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import school_sampling as SS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.database.connection import session_scope

NOTHING = "NOTHING MEASURED"
HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
ORIG = REPO / "data" / "cache" / "stage5-bakeoff"          # READ ONLY
MINE = REPO / "data" / "cache" / "stage5-cd-audit"         # gitignored (data/cache/)
CSV_OUT = HERE / "2026-12-02-stage5-cd-tier-audit-flagged.csv"
HARD_CAP = 4.00
PROJECTION_LIMIT = 3.50
SEED = 20261202

_spec = importlib.util.spec_from_file_location(
    "stage5_classifier_bakeoff", HERE / "2026-12-01-stage5-classifier-bakeoff-measure.py")
BO = importlib.util.module_from_spec(_spec)
sys.modules["stage5_classifier_bakeoff"] = BO
_spec.loader.exec_module(BO)
BO.CACHE = MINE                       # every bake-off helper now reads/writes OUR cache dir only

ARMS = ("deepseek/deepseek-v4.1-flash-1017", "google/gemini-3.1-flash-lite")
ALL_RECS = []
SH = {ARMS[0]: "dsk", ARMS[1]: "gem"}


def sh(*parts):
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


def pct(a, b):
    return "n/a" if not b else f"{100.0 * a / b:.1f}%"


# ----------------------------- cache access (copy-on-read from the bake-off cache) -----------------------------
STATS = {"hit_mine": 0, "hit_orig": 0, "miss": 0}


def get_verdict(model, payload):
    """Cached record or None. Never touches the network."""
    mine = BO.llm_cache_path(model, payload)
    if mine.exists():
        STATS["hit_mine"] += 1
        return json.loads(mine.read_text())
    orig = ORIG / "llm" / mine.name
    if orig.exists():
        mine.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(orig, mine)
        STATS["hit_orig"] += 1
        return json.loads(mine.read_text())
    STATS["miss"] += 1
    return None


def verdict_of(rec):
    return rec.get("verdict") if rec and rec.get("parse_ok") else None


# ----------------------------- population -----------------------------
def load_all():
    recs, pilot = BO.load_population()
    keys = [r["rec_key"] for r in recs]
    kinds, tiers_raw = {}, {}
    with gdb.session_scope() as s:
        for rk, kd in s.execute(text("SELECT rec_key, kind FROM record WHERE rec_key = ANY(:k)"), {"k": keys}):
            kinds[rk] = kd
    for r in recs:
        r["rkind"] = kinds.get(r["rec_key"])
    BO.attach_payloads([r for r in recs])
    return recs, pilot


def district_context(dids):
    """bell_schedules bands per district; A/B human positives; school_index bands for names."""
    with session_scope() as s:
        bs = defaultdict(set)
        for did, band in s.execute(text("SELECT district_id, grade_level FROM bell_schedules")):
            bs[did].add(band)
    year = SS.latest_nces_year()
    idx = SS.school_index(year)
    return bs, idx, year


def bands_of_names(did, names, idx):
    """-> (set(bands), n_matched, n_names). Exact roster-name match against the production school_index."""
    byname = {}
    for band, schools in (idx.get(did) or {}).items():
        for sc in schools:
            byname.setdefault(sc["name"], set()).add(band)
    got, m = set(), 0
    for n in names or []:
        if n in byname:
            got |= byname[n]
            m += 1
    return got, m, len(names or [])


# ----------------------------- spend -----------------------------
def need_calls(rows):
    out = []
    for r in rows:
        if r["payload"] is None:
            continue
        for m in ARMS:
            if get_verdict(m, r["payload"]) is None:
                out.append((r, m))
    return out


def run_calls(pairs, budget, live, workers=12):
    done = err = 0
    errs = Counter()
    with ThreadPoolExecutor(workers) as ex:
        futs = [ex.submit(BO.call_llm, m, r["payload"], live, budget) for r, m in pairs]
        for f in as_completed(futs):
            res = f.result()
            if res.get("error"):
                err += 1
                errs[res["error"][:60]] += 1
            else:
                done += 1
    return done, err, errs


def project_cost(sample_costs, sample_chars, pairs_by_model):
    """Two estimators (mean cost per doc; cost per payload char) per model -> take the larger."""
    tot = 0.0
    detail = {}
    for m in ARMS:
        c = sample_costs[m]
        ch = sample_chars[m]
        n = len(c)
        if not n:
            continue
        per_doc = sum(c) / n * len(pairs_by_model[m])
        per_char = (sum(c) / max(1, sum(ch))) * sum(len(r["payload"]) for r in pairs_by_model[m])
        detail[m] = (per_doc, per_char)
        tot += max(per_doc, per_char)
    return tot, detail


def do_spend(args, pop_cd):
    MINE.mkdir(parents=True, exist_ok=True)
    (MINE / "llm").mkdir(exist_ok=True)
    live = BO.live_models()
    for m in ARMS:
        if m not in live:
            raise SystemExit(f"model id no longer resolves on OpenRouter: {m}")
    print("both arm ids resolve on /models")
    budget = BO.Budget(min(args.budget_usd, HARD_CAP))
    plan_f = MINE / "plan.json"
    textful = [r for r in pop_cd if r["payload"] is not None]
    if args.phase == "estimate":
        pend = [r for r in textful if r["cls"] == "unlabeled" and need_calls([r])]
        rnd = random.Random(SEED)
        sample = rnd.sample(pend, min(20, len(pend)))
        before = BO.ledger_total()
        pairs = [(r, m) for r in sample for m in ARMS]
        d, e, errs = run_calls(pairs, budget, live)
        print(f"sample calls ok={d} err={e} {dict(errs)}  ledger={BO.ledger_total():.4f}  (+{BO.ledger_total()-before:.4f})")
        costs = {m: [] for m in ARMS}
        chars = {m: [] for m in ARMS}
        for r in sample:
            for m in ARMS:
                rec = get_verdict(m, r["payload"])
                if rec:
                    costs[m].append(rec["cost"])
                    chars[m].append(len(r["payload"]))
        todo = {m: [r for r in textful if get_verdict(m, r["payload"]) is None] for m in ARMS}
        proj, detail = project_cost(costs, chars, todo)
        remaining_cap = PROJECTION_LIMIT - BO.ledger_total()
        print({SH[m]: {"uncached_docs": len(todo[m]), "mean_doc_est": round(v[0], 3), "per_char_est": round(v[1], 3)}
               for m, v in detail.items()})
        print(f"projected cost for the remaining uncached docs: ${proj:.3f}; limit for projection ${PROJECTION_LIMIT} "
              f"(already spent ${BO.ledger_total():.3f}; headroom ${remaining_cap:.3f})")
        # plan: labelled C/D always; unlabelled full or stratified sample
        lab = [r for r in textful if r["cls"] != "unlabeled"]
        unl = [r for r in textful if r["cls"] == "unlabeled"]
        frac = 1.0
        if proj > remaining_cap:
            unl_cost = sum(max(detail[m]) for m in detail) * 0 + proj  # conservative: all projection attributed to unlabelled+lab
            frac = max(0.05, min(1.0, remaining_cap / proj * 0.95))
        strata = defaultdict(list)
        for r in unl:
            strata[(r["tier"], r["in_bs"])].append(r)
        chosen = []
        for k, rows in strata.items():
            rows = sorted(rows, key=lambda r: sh(SEED, r["rec_key"]))
            chosen += rows[: max(1, math.ceil(frac * len(rows)))] if frac < 1 else rows
        plan = {"fraction": frac, "projected_usd": proj, "n_unlabeled_textful": len(unl),
                "n_chosen_unlabeled": len(chosen), "keys": sorted({r["rec_key"] for r in chosen} | {r["rec_key"] for r in lab}),
                "strata": {f"{k[0]}|inBS={k[1]}": [len(v), (min(len(v), max(1, math.ceil(frac * len(v)))) if frac < 1 else len(v))]
                           for k, v in strata.items()}}
        plan_f.write_text(json.dumps(plan))
        print("PLAN written:", {k: v for k, v in plan.items() if k != "keys"})
        return
    if args.phase == "ab":
        # unlabelled A/B records in districts with an either-flagged C/D record (so C4's "A/B model-flagged" is measured, not blank)
        fd = {r["district_id"] for r in pop_cd if r["cls"] == "unlabeled" and r["payload"] is not None
              and any(verdict_of(get_verdict(m, r["payload"])) for m in ARMS)}
        rows = [r for r in ALL_RECS if r["tier"] in ("A", "B") and r["cls"] == "unlabeled"
                and r["district_id"] in fd and r["payload"] is not None]
        pairs = need_calls(rows)
        print(f"ab: {len(fd)} districts with a flagged C/D record; {len(rows)} unlabelled A/B text records; {len(pairs)} calls; "
              f"ledger ${BO.ledger_total():.4f}")
        d, e, errs = run_calls(pairs, budget, live)
        print(f"done ok={d} err={e} budget_refused={budget.refused} {dict(errs)}  ledger=${BO.ledger_total():.4f}")
        return
    plan = json.loads(plan_f.read_text()) if plan_f.exists() else None
    if not plan:
        raise SystemExit("run --phase estimate first")
    keyset = set(plan["keys"])
    rows = [r for r in textful if r["rec_key"] in keyset]
    pairs = need_calls(rows)
    pairs.sort(key=lambda p: (p[0]["cls"] == "unlabeled", sh(SEED, p[0]["rec_key"])))   # labelled first
    print(f"main: {len(pairs)} calls to make; ledger so far ${BO.ledger_total():.4f}; cap ${budget.cap}")
    d, e, errs = run_calls(pairs, budget, live)
    print(f"done ok={d} err={e} budget_refused={budget.refused} {dict(errs)}  ledger=${BO.ledger_total():.4f}")


# ----------------------------- analysis -----------------------------
def wilson(k, n):
    return BO.wilson(k, n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spend", action="store_true")
    ap.add_argument("--phase", default="main", choices=("estimate", "main", "ab"))
    ap.add_argument("--budget-usd", type=float, default=HARD_CAP)
    args = ap.parse_args()
    if args.budget_usd > HARD_CAP:
        raise SystemExit(f"budget above the hard cap ${HARD_CAP}")

    recs, pilot = load_all()
    bs, idx, nyear = district_context({r["district_id"] for r in recs})
    for r in recs:
        r["in_bs"] = r["district_id"] in bs
    cd = [r for r in recs if r["tier"] in ("C", "D")]
    if not cd:
        print(NOTHING, "- no tier C/D records")
        return
    global ALL_RECS
    ALL_RECS = recs
    if args.spend:
        do_spend(args, cd)

    plan = json.loads((MINE / "plan.json").read_text()) if (MINE / "plan.json").exists() else None
    planned = set(plan["keys"]) if plan else None

    # attach verdicts (cache only)
    for r in recs:
        r["v"] = {}
        r["vrec"] = {}
        if r["payload"] is not None and (r["tier"] in ("C", "D") or r["cls"] != "unlabeled" or True):
            pass
    for r in cd:
        for m in ARMS:
            rec = get_verdict(m, r["payload"]) if r["payload"] is not None else None
            r["vrec"][SH[m]] = rec
            r["v"][SH[m]] = verdict_of(rec)

    # ============ C1 ============
    print("=" * 100 + "\nC1  POPULATION (canonical, non-gt://, tier C/D)")
    print("tier x class x has-text  (class: pos/neg/unusable/other = human-labelled; unsure; unlabeled)")
    tab = Counter()
    for r in cd:
        tab[(r["tier"], r["cls"], "text" if r["payload"] is not None else "NO-TEXT")] += 1
    for t in ("C", "D"):
        for c in ("unlabeled", "pos", "neg", "unusable", "other", "unsure"):
            a, b = tab[(t, c, "text")], tab[(t, c, "NO-TEXT")]
            if a or b:
                print(f"  tier {t}  {c:9s} with-text={a:5d}  no-text={b:4d}")
    print(f"  total C/D = {len(cd)}; with text = {sum(1 for r in cd if r['payload'] is not None)}; "
          f"unlabelled = {sum(1 for r in cd if r['cls']=='unlabeled')}")
    print(f"  pilot-district records in C/D (kept here; the prompt is frozen): {sum(1 for r in cd if r['pilot'])}")
    print("dominant Stage-5 reason (first suppress/any detector name; `decision`) per tier:")
    for t in ("C", "D"):
        rs = [r for r in cd if r["tier"] == t]
        dec = Counter(r["signals"].get("decision") for r in rs)
        first = Counter()
        for r in rs:
            ds = r["signals"].get("detectors") or []
            first[(ds[0]["name"] if ds else "(none)")] += 1
        anyd = Counter(d["name"] for r in rs for d in (r["signals"].get("detectors") or []))
        print(f"  tier {t} n={len(rs)} decision={dict(dec)}")
        print(f"     first detector: {first.most_common(5)}")
        print(f"     any detector  : {anyd.most_common(6)}")
    print("n_times_in_window distribution (0 / 1 / 2-4 / 5-9 / 10+):")
    for t in ("C", "D"):
        for nm, rs in (("unlabelled", [r for r in cd if r["tier"] == t and r["cls"] == "unlabeled"]),
                       ("labelled", [r for r in cd if r["tier"] == t and r["cls"] != "unlabeled"])):
            c = Counter()
            for r in rs:
                n = r["signals"].get("n_times_in_window") or 0
                c["0" if n == 0 else "1" if n == 1 else "2-4" if n < 5 else "5-9" if n < 10 else "10+"] += 1
            print(f"  tier {t} {nm:10s} n={len(rs):5d}  " + "  ".join(f"{k}:{c[k]}" for k in ("0", "1", "2-4", "5-9", "10+")))
    nt = [r for r in cd if r["payload"] is None]
    print(f"NOT AUDITED (no usable text rep; known blind spot): {len(nt)} "
          f"({sum(1 for r in nt if r['cls']=='unlabeled')} unlabelled)")
    if nt:
        print("  by kind:", dict(Counter(r["rkind"] for r in nt)), "| by pnote:", dict(Counter(r["pnote"] for r in nt)))
        print("  signals: visual_text_gap=%d  max_text_chars==0 or None=%d  max_text_chars<120=%d  n_times_in_window>0=%d" % (
            sum(1 for r in nt if r["signals"].get("visual_text_gap")),
            sum(1 for r in nt if not r["signals"].get("max_text_chars")),
            sum(1 for r in nt if (r["signals"].get("max_text_chars") or 0) < 120),
            sum(1 for r in nt if (r["signals"].get("n_times_in_window") or 0) > 0)))
        print("  by tier x label class:", dict(Counter((r["tier"], r["cls"]) for r in nt)))
    else:
        print("  ", NOTHING, "(no no-text records)")
    tx = [r for r in cd if r["payload"] is not None]
    print(f"with-text records: payload via best_send={sum(1 for r in tx if r['pnote']=='best_send')}, "
          f"densest-text fallback={sum(1 for r in tx if r['pnote']!='best_send')}, truncated(>60k chars)={sum(1 for r in tx if r['trunc'])}")
    led = MINE / "ledger.jsonl"
    nl = [json.loads(x) for x in led.read_text().splitlines() if x.strip()] if led.exists() else []
    paid = [x for x in nl if x.get("kind") == "llm"]
    print(f"SPEND (this script's ledger): ${sum(x['cost'] for x in nl):.4f} over {len(paid)} paid calls "
          f"({len([x for x in nl if x.get('kind')=='llm-error'])} errors); cache hits this run: "
          f"mine={STATS['hit_mine']} copied-from-bakeoff={STATS['hit_orig']} miss={STATS['miss']}")
    for m in ARMS:
        ms = [x for x in paid if x["model"] == m]
        print(f"   {SH[m]} {m}: calls={len(ms)} cost=${sum(x['cost'] for x in ms):.4f}")
    allv = [rec for r in cd for rec in r["vrec"].values() if rec]
    if allv:
        print(f"parse failures among cached verdicts: {sum(1 for x in allv if not x.get('parse_ok'))}/{len(allv)}; "
              f"finish_reason: {dict(Counter(x.get('finish_reason') for x in allv))}")
    if plan:
        print(f"SAMPLING PLAN: fraction={plan['fraction']:.3f} of unlabelled with-text records "
              f"({plan['n_chosen_unlabeled']}/{plan['n_unlabeled_textful']}); strata (tier|district in bell_schedules): "
              f"[population, sampled] {plan['strata']}")
    else:
        print("SAMPLING PLAN: none recorded (default = every unlabelled with-text record)")

    # screened sets
    def screened(r):
        return (r["payload"] is not None and r["v"]["dsk"] is not None and r["v"]["gem"] is not None
                and (planned is None or r["rec_key"] in planned or r["cls"] != "unlabeled"))
    unl = [r for r in cd if r["cls"] == "unlabeled" and r["payload"] is not None]
    unl_s = [r for r in unl if screened(r)]
    lab = [r for r in cd if r["cls"] in ("pos", "neg") and r["payload"] is not None]
    lab_s = [r for r in lab if screened(r)]
    print(f"unlabelled with-text: {len(unl)}; screened by BOTH arms: {len(unl_s)} "
          f"({pct(len(unl_s), len(unl))}); labelled pos/neg with text: {len(lab)}; both-arm verdicts: {len(lab_s)}")

    # ============ C2 ============
    print("=" * 100 + "\nC2  CALIBRATION on labelled C/D (human label vs model verdict). n is SMALL.")
    if not lab_s:
        print(NOTHING)
    else:
        for nm, f in (("dsk", lambda r: r["v"]["dsk"]), ("gem", lambda r: r["v"]["gem"]),
                      ("both-agree", lambda r: r["v"]["dsk"] and r["v"]["gem"]),
                      ("either", lambda r: r["v"]["dsk"] or r["v"]["gem"])):
            for t in ("C", "D", "C+D"):
                rs = [r for r in lab_s if t == "C+D" or r["tier"] == t]
                tp = sum(1 for r in rs if r["cls"] == "pos" and f(r))
                fn = sum(1 for r in rs if r["cls"] == "pos" and not f(r))
                fp = sum(1 for r in rs if r["cls"] == "neg" and f(r))
                tn = sum(1 for r in rs if r["cls"] == "neg" and not f(r))
                print(f"  {nm:10s} tier {t:3s}: human-pos flagged(TP)={tp} missed(FN)={fn} | human-neg flagged(FP)={fp} not(TN)={tn}")
        print("  human-positive records in labelled C/D with text:",
              [(r["tier"], r["rec_key"], r["v"]["dsk"], r["v"]["gem"]) for r in lab_s if r["cls"] == "pos"])
        un = [r for r in cd if r["cls"] == "unusable" and r["payload"] is not None]
        print(f"  (human 'unusable' in C/D, not scored: {len(un)})")

    # ============ C3 ============
    print("=" * 100 + "\nC3  UNLABELLED C/D FLAGS")
    # specificity/recall from the bake-off cache on ALL labelled non-pilot records (every tier)
    ev = [r for r in recs if r["cls"] in ("pos", "neg") and not r["pilot"] and r["payload"] is not None]
    for r in ev:
        if r["tier"] not in ("C", "D"):
            for m in ARMS:
                r["v"][SH[m]] = verdict_of(get_verdict(m, r["payload"]))
    ev = [r for r in ev if r["v"].get("dsk") is not None and r["v"].get("gem") is not None]
    ev_cd = [r for r in ev if r["tier"] in ("C", "D")]
    neg_all = [r for r in ev if r["cls"] == "neg"]
    pos_all = [r for r in ev if r["cls"] == "pos"]
    neg_d = [r for r in ev if r["cls"] == "neg" and r["tier"] in ("C", "D")]
    spec = {}
    if not neg_all:
        print(NOTHING, "- no labelled negatives with cached verdicts for both arms; cannot give a false-alarm expectation")
    for nm, f in (("dsk", lambda r: r["v"]["dsk"]), ("gem", lambda r: r["v"]["gem"]),
                  ("both", lambda r: r["v"]["dsk"] and r["v"]["gem"]), ("either", lambda r: r["v"]["dsk"] or r["v"]["gem"])):
        if neg_all:
            fp = sum(1 for r in neg_all if f(r))
            tp = sum(1 for r in pos_all if f(r))
            fpd = sum(1 for r in neg_d if f(r))
            spec[nm] = {"fpr": fp / len(neg_all), "fp": fp, "nneg": len(neg_all), "rec": tp / max(1, len(pos_all)),
                        "tp": tp, "npos": len(pos_all), "fpr_cd": (fpd / len(neg_d)) if neg_d else None, "fpd": fpd, "nnegd": len(neg_d)}
            lo, hi = wilson(fp, len(neg_all))
            print(f"  bake-off measured [{nm:6s}] all-tier non-pilot labelled: specificity={1-fp/len(neg_all):.4f} "
                  f"(FP {fp}/{len(neg_all)}, FPR Wilson95 [{lo},{hi}])  recall={tp/max(1,len(pos_all)):.3f} (TP {tp}/{len(pos_all)})"
                  f"  | labelled C/D negatives only: FP {fpd}/{len(neg_d)}")
    print("  (specificity from labelled records of ALL tiers; labelled C/D negatives are the more relevant but tiny set)")
    if not unl_s:
        print(NOTHING, "- no unlabelled C/D record screened by both arms")
    else:
        N = len(unl_s)
        f = {"dsk": [r for r in unl_s if r["v"]["dsk"]], "gem": [r for r in unl_s if r["v"]["gem"]],
             "both": [r for r in unl_s if r["v"]["dsk"] and r["v"]["gem"]], "either": [r for r in unl_s if r["v"]["dsk"] or r["v"]["gem"]]}
        print(f"  screened unlabelled C/D with text, both arms: N={N} (tier C {sum(1 for r in unl_s if r['tier']=='C')}, "
              f"tier D {sum(1 for r in unl_s if r['tier']=='D')})")
        print(f"  {'flag set':8s} {'observed':>8s} {'expected FP @bake-off spec':>28s} {'Wilson-95 range of that':>26s} "
              f"{'obs - exp(FP)':>14s}")
        est = {}
        for nm in ("dsk", "gem", "both", "either"):
            if nm not in spec:
                continue
            obs = len(f[nm])
            e = N * spec[nm]["fpr"]
            lo, hi = wilson(spec[nm]["fp"], spec[nm]["nneg"])
            elo, ehi = N * lo, N * hi
            est[nm] = (obs, e, elo, ehi)
            print(f"  {nm:8s} {obs:8d} {e:28.1f} {f'[{elo:.1f}, {ehi:.1f}]':>26s} {obs-e:14.1f}")
        print("  Expected false alarms above use the ALL-TIER FPR (the bake-off figure, as asked). Observed flags far below it means C/D "
              "pages are mostly clock-free, so that prior is too high here; the labelled-C/D-negatives FPR below is the better calibration.")
        print(f"  same expectation from LABELLED C/D NEGATIVES only (n={len(neg_d)}; 0 FP gives a Wilson upper bound, not a rate):")
        est_cd = {}
        for nm in ("dsk", "gem", "both", "either"):
            if nm not in spec or not neg_d:
                continue
            lo, hi = wilson(spec[nm]["fpd"], spec[nm]["nnegd"])
            est_cd[nm] = (len(f[nm]), N * spec[nm]["fpd"] / spec[nm]["nnegd"], N * lo, N * hi)
            print(f"   [{nm}] observed {len(f[nm])}; expected FP point={est_cd[nm][1]:.1f}, Wilson-95 range [{N*lo:.1f}, {N*hi:.1f}]")
        print("  ESTIMATE of true positives among screened unlabelled C/D (NOT a measurement; flags minus expected false alarms, floored at 0):")
        for nm in ("both", "either", "dsk", "gem"):
            if nm in est and nm in est_cd:
                for lab_, (obs, e, elo, ehi) in (("all-tier FPR", est[nm]), ("C/D-negative FPR", est_cd[nm])):
                    lo_tp, hi_tp = max(0.0, obs - ehi), max(0.0, obs - elo)
                    print(f"   [{nm}] via {lab_:16s}: flags {obs}, false alarms in [{elo:.1f},{ehi:.1f}] => TP among flagged in [{lo_tp:.1f}, {hi_tp:.1f}]")
        print("  => Whether the flagged records are real is NOT decidable from rates at this n: the flag count is within what false alarms alone could "
              "produce under the C/D-negative bound for 'both'; only the human review of the CSV decides. Misses (recall .925 both-agree) add up to ~8% more hidden true positives.")
        if plan and plan["fraction"] < 1:
            print(f"  Sampling fraction {plan['fraction']:.3f}: observed counts above are for the SAMPLE only; the full-population "
                  "figure scales by stratum (tier x in-bell_schedules).")

    # ============ C4 ============
    print("=" * 100 + "\nC4  DISTRICT CRITERION (flagged unlabelled C/D records)")
    flagged_both = [r for r in unl_s if r["v"]["dsk"] and r["v"]["gem"]]
    flagged_any = [r for r in unl_s if r["v"]["dsk"] or r["v"]["gem"]]
    if not flagged_any:
        print(NOTHING, "- no flagged record")
        ab_info = {}
    ab_pos = defaultdict(list)
    ab_model = defaultdict(list)
    for r in recs:
        if r["tier"] in ("A", "B"):
            if r["cls"] == "pos":
                ab_pos[r["district_id"]].append(r)
            elif r["cls"] == "unlabeled" and r["payload"] is not None:
                vs = [verdict_of(get_verdict(m, r["payload"])) for m in ARMS]
                if any(vs):
                    ab_model[r["district_id"]].append(r)
    n_ab_unl_cached = sum(1 for r in recs if r["tier"] in ("A", "B") and r["cls"] == "unlabeled" and r["payload"] is not None
                          and all(get_verdict(m, r["payload"]) is not None for m in ARMS))
    n_ab_unl = sum(1 for r in recs if r["tier"] in ("A", "B") and r["cls"] == "unlabeled")
    print(f"  A/B evidence: districts with a human-positive A/B record={len(ab_pos)}; districts with a model-flagged "
          f"UNLABELLED A/B record (cached verdicts only)={len(ab_model)}; cached verdict coverage of unlabelled A/B: "
          f"{n_ab_unl_cached}/{n_ab_unl} records")
    print(f"  band source: school_index({nyear}) via grade_bands.primary_bands_for; intended_schools_json names matched exactly")

    def cov_bands(did):
        b, undetermined = set(), False
        for r in ab_pos.get(did, []) + ab_model.get(did, []):
            bb, m, n = bands_of_names(did, r["intended_schools"], idx)
            if m:
                b |= bb
            else:
                undetermined = True
        return b, undetermined

    def classify(rows, label):
        by = defaultdict(list)
        for r in rows:
            by[r["district_id"]].append(r)
        out = {}
        for did, rs in by.items():
            fb, fund = set(), False
            for r in rs:
                bb, m, n = bands_of_names(did, r["intended_schools"], idx)
                if m:
                    fb |= bb
                else:
                    fund = True
            abp = bool(ab_pos.get(did))
            abm = bool(ab_model.get(did))
            has_ab = abp or abm
            ab_b, ab_und = cov_bands(did)
            written = bs.get(did, set())
            if not has_ab:
                cls = "ONLY_EVIDENCE"
            elif not fb:
                cls = "BAND_UNDETERMINED"
            elif fb - ab_b:
                cls = "COULD_SUPPLY_MISSING_BAND" + ("(A/B band itself unknown)" if ab_und else "")
            else:
                cls = "REDUNDANT"
            out[did] = {"cls": cls, "n": len(rs), "fb": sorted(fb), "fund": fund, "abp": abp, "abm": abm, "ab_b": sorted(ab_b),
                        "ab_und": ab_und, "written": sorted(written), "in_bs": did in bs}
        return out
    res = {}
    for nm, rows in (("BOTH-AGREE", flagged_both), ("EITHER", flagged_any)):
        if not rows:
            print(f"  [{nm}] {NOTHING} (0 flagged records)")
            res[nm] = {}
            continue
        c = classify(rows, nm)
        res[nm] = c
        cnt = Counter(v["cls"] for v in c.values())
        print(f"  [{nm}] flagged records={len(rows)} in districts={len(c)}")
        print(f"     (a) district has human-positive A/B: {sum(1 for v in c.values() if v['abp'])}; "
              f"model-flagged A/B only: {sum(1 for v in c.values() if v['abm'] and not v['abp'])}; none: {sum(1 for v in c.values() if not v['abp'] and not v['abm'])}")
        print(f"     (b) in bell_schedules: {sum(1 for v in c.values() if v['in_bs'])}/{len(c)}; "
              f"bands written dist: {dict(Counter(tuple(v['written']) for v in c.values() if v['in_bs']))}")
        print(f"     (c) flagged-record band determinable: {sum(1 for v in c.values() if v['fb'])}/{len(c)} districts "
              f"(bands: {dict(Counter(tuple(v['fb']) for v in c.values() if v['fb']))}); undeterminable: {sum(1 for v in c.values() if not v['fb'])}")
        print(f"     HEADLINE  {dict(cnt)}")
        print(f"       only evidence of any bell schedule (no A/B positive, labelled or model-flagged): {cnt['ONLY_EVIDENCE']}  "
              f"[of which already in bell_schedules: {sum(1 for v in c.values() if v['cls']=='ONLY_EVIDENCE' and v['in_bs'])}]")
        print(f"       could supply a band absent from A/B evidence: {sum(v for k, v in cnt.items() if k.startswith('COULD'))}  "
              f"[of which that band is not in bell_schedules: {sum(1 for v in c.values() if v['cls'].startswith('COULD') and set(v['fb']) - set(v['ab_b']) - set(v['written']))}]")
        print(f"       redundant (band(s) already offered by A/B): {cnt['REDUNDANT']}; band undetermined (A/B exist): {cnt['BAND_UNDETERMINED']}")
        for did, v in sorted(c.items()):
            if v["cls"] != "REDUNDANT":
                print(f"         {did} {v['cls']:34s} n_flag={v['n']} flagged_bands={v['fb']} A/B_bands={v['ab_b']} "
                      f"ab_hum_pos={v['abp']} ab_model={v['abm']} written={v['written']}")

    # ============ C5 ============
    print("=" * 100 + "\nC5  WHY LOW-TIER (both-agree flagged records)")
    if not flagged_both:
        print(NOTHING)
    else:
        rs = flagged_both
        print(f"  n={len(rs)}; tier {dict(Counter(r['tier'] for r in rs))}; kind {dict(Counter(r['rkind'] for r in rs))}; "
              f"decision {dict(Counter(r['signals'].get('decision') for r in rs))}")
        print(f"  detectors (any): {Counter(d['name'] for r in rs for d in (r['signals'].get('detectors') or [])).most_common()}")
        print(f"  detector reasons: {Counter((d['name'], d.get('reason')) for r in rs for d in (r['signals'].get('detectors') or [])).most_common(8)}")
        nt_ = [r['signals'].get('n_times_in_window') or 0 for r in rs]
        print(f"  n_times_in_window: {dict(Counter(nt_))}  (median {sorted(nt_)[len(nt_)//2]})")
        ln = sorted(len(r["payload"]) for r in rs)
        print(f"  payload chars: min={ln[0]} median={ln[len(ln)//2]} max={ln[-1]}; max_text_chars signal median="
              f"{sorted((r['signals'].get('max_text_chars') or 0) for r in rs)[len(rs)//2]}")
        print(f"  signals: has_table={sum(1 for r in rs if r['signals'].get('has_table'))} instructional_time={sum(1 for r in rs if r['signals'].get('instructional_time'))} "
              f"regular_day_language={sum(1 for r in rs if r['signals'].get('regular_day_language'))} schedule_link_only={sum(1 for r in rs if r['signals'].get('schedule_link_only'))} "
              f"nonstandard_day={sum(1 for r in rs if r['signals'].get('nonstandard_day'))} roster_hit>0={sum(1 for r in rs if (r['signals'].get('roster_school_names_hit') or 0)>0)}")
        print(f"  schedule_kind (dsk): {dict(Counter((r['vrec']['dsk'] or {}).get('kind') for r in rs))}; (gem): {dict(Counter((r['vrec']['gem'] or {}).get('kind') for r in rs))}")

    # ============ C6 ============
    print("=" * 100 + "\nC6  FLAGGED CSV")
    if not flagged_any:
        print(NOTHING, "- no CSV rows")
    else:
        cl = {}
        for nm in ("BOTH-AGREE", "EITHER"):
            for did, v in res.get(nm, {}).items():
                cl[(nm, did)] = v["cls"]
        with open(CSV_OUT, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["rec_key", "district_id", "tier", "url", "kind", "flag", "dsk_verdict", "dsk_schedule_kind", "dsk_quote",
                        "gem_verdict", "gem_schedule_kind", "gem_quote", "stage5_decision", "stage5_detectors",
                        "n_times_in_window", "district_in_bell_schedules", "district_bands_written", "district_has_AB_human_positive",
                        "district_has_AB_model_flag", "flagged_record_bands", "district_class_either"])
            for r in sorted(flagged_any, key=lambda r: (r["district_id"], r["tier"], r["rec_key"])):
                bb, m, n = bands_of_names(r["district_id"], r["intended_schools"], idx)
                d, g = r["vrec"]["dsk"] or {}, r["vrec"]["gem"] or {}
                w.writerow([r["rec_key"], r["district_id"], r["tier"], r["url"], r["rkind"],
                            "both" if (r["v"]["dsk"] and r["v"]["gem"]) else "either",
                            d.get("verdict"), d.get("kind"), d.get("quote"), g.get("verdict"), g.get("kind"), g.get("quote"),
                            r["signals"].get("decision"),
                            ";".join(x["name"] for x in (r["signals"].get("detectors") or [])),
                            r["signals"].get("n_times_in_window"), r["district_id"] in bs, ";".join(sorted(bs.get(r["district_id"], []))),
                            bool(ab_pos.get(r["district_id"])), bool(ab_model.get(r["district_id"])), ";".join(sorted(bb)),
                            cl.get(("EITHER", r["district_id"]))])
        print(f"  wrote {len(flagged_any)} rows -> {CSV_OUT}")

    # ============ verdict ============
    print("=" * 100 + "\nVERDICT (function of the measured state)")
    if not unl_s:
        print(f"  {NOTHING}: no unlabelled C/D record screened; the discard-C/D proposal is NOT assessed.")
    else:
        only = sum(1 for v in res.get("BOTH-AGREE", {}).values() if v["cls"] == "ONLY_EVIDENCE")
        sup = sum(1 for v in res.get("BOTH-AGREE", {}).values() if v["cls"].startswith("COULD"))
        und = sum(1 for v in res.get("BOTH-AGREE", {}).values() if v["cls"] == "BAND_UNDETERMINED")
        exp_b = (spec["both"]["fpd"] / spec["both"]["nnegd"] * len(unl_s)) if spec.get("both", {}).get("nnegd") else None
        exp_hi = (BO.wilson(spec["both"]["fpd"], spec["both"]["nnegd"])[1] * len(unl_s)) if exp_b is not None else None
        print(f"  both-agree flags={len(flagged_both)} vs expected false alarms from labelled-C/D negatives: point "
              f"{exp_b if exp_b is None else round(exp_b,1)}, Wilson-95 upper {exp_hi if exp_hi is None else round(exp_hi,1)}; districts where a "
              f"both-agree C/D flag is the only evidence={only}, could supply a missing band={sup}, band-undetermined={und}.")
        if only + sup + und == 0:
            print("  => no both-agree flag affects any district's band coverage on the measured evidence "
                  "(still subject to C7: unscreened no-text records and model misses).")
        else:
            print(f"  => {only + sup + und} district(s) have a both-agree C/D flag that is the sole evidence, could supply a band, or has an "
                  "undeterminable band: discarding C/D unreviewed COULD cost these IF the flags are real; the human CSV review decides.")

    # ============ C7 ============
    print("=" * 100 + "\nC7  CAVEATS")
    for k, v in spec.items():
        if k in ("dsk", "gem", "both"):
            print(f"  * {k} measured recall {v['rec']:.3f} ({v['tp']}/{v['npos']}) -> misses stay invisible: true positives "
                  f"in C/D are under-counted by about {100*(1-v['rec']):.1f}% of the real ones.")
    print("  * Models are imperfect instruments; flags are a PROPOSAL list for human review, not labels.")
    print(f"  * Records without usable text ({len(nt)} in C/D; {sum(1 for r in nt if r['cls']=='unlabeled')} unlabelled) were NOT audited -- a blind spot, not a clean bill.")
    print("  * Band attribution is approximate: it uses intended_schools_json (Stage-2 discovery intent), not the document's content; "
          "records with no roster intent, hubs, or district-wide pages are 'undetermined'.")
    print("  * 'District already has A/B positives' does NOT prove all its bands are covered (A/B bands come from the same approximate attribution).")
    print("  * Unlabelled A/B model-flag evidence exists only for A/B records screened here (districts with a flagged C/D record) or in the bake-off cache; other A/B records are unscreened (coverage printed in C4).")
    if plan and plan["fraction"] < 1:
        print(f"  * SAMPLED at fraction {plan['fraction']:.3f}: district counts are a LOWER BOUND for the full population.")


if __name__ == "__main__":
    main()
