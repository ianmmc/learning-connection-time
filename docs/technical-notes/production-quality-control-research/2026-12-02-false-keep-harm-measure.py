#!/usr/bin/env python3
"""False-keep harm — when a record that is NOT a bell-schedule page reaches the Stage-7 council, how often
does it yield facts that look acceptable, and do such facts reach gate@8 / the written values?
(Question: would a much looser Stage 5 — "dispatch anything with times, let the cheap council sort it out" —
be safe? This measures only what the EXISTING data can say.)

READ-ONLY. Rerunnable. Deterministic (every ordering is sorted). No pipeline stage runs, no DB writes, no
network, no paid calls. Imports the LIVE production predicates / constants rather than re-spelling them:

  * positive label set ........ `release.TARGET_LABELS` (negatives = labeled, non-target: target_absent / unusable)
  * plausibility gate ......... `aggregate.is_plausible` / `aggregate.PLAUSIBLE` (REQ-055, 240-510 gross min)
  * gross from times .......... `aggregate.gross_from_times` (used only when a fact row lacks gross_minutes)
  * "accepted" ................ `school_fact.status = 'accepted'` — the row status `consensus_school_facts`
                                (stage8_aggregate/aggregate.py) writes for a per-school (start,end) pair that cleared
                                cross-family consensus (method council_agree / judge / band_referent / roster_unique);
                                everything else is 'unresolved' (disagree, implausible, degenerate_school_name, ...).
  * the written reference ..... the sibling's `load()` (importlib): exactly the `bell_schedules` council rows and the
                                frozen approval receipt Stage 9 wrote each from.
  * the injected-GT marker .... `gt://` URLs are excluded everywhere.

HOW "EXTRACTED" IS DECIDED (no single table says it; two independent sources, unioned):
  (a) Stage-7 run receipts `data/acquisition/extractions/*.json` (governance `extraction.receipt_path` rows point
      here by basename; the stored absolute paths predate the repo move so they are resolved under
      `paths.ACQUISITION`). Each receipt lists every REP SENT to the council with its per-voter calls
      (`calls[].n_facts`), `accepted[]` and `unresolved[]`. A rec_key in any rep = the council was called on it,
      even if it returned nothing (such records leave NO school_fact row).
  (b) governance `school_fact.rec_key` (a persisted consensus outcome row, accepted or unresolved).
  "Dispatched" (Stage 6) is reported separately from the immutable handoffs `data/acquisition/handoffs/*.json`
  (records with decision == 'send').

Check-map
  C1  population & denominators: labeled (status='labeled') non-gt records; how many dispatched / extracted by
      polarity (positive / target_absent / unusable) and tier; run_kind of the extraction; ordering of
      label.updated_at vs the first extraction time.
  C2  funnel for extracted NEGATIVE records: >=1 voter fact, >=1 school_fact, >=1 plausible, >=1 accepted,
      >=1 accepted+plausible, in ANY approval receipt, behind a current bell_schedules row; by facet and tier;
      up to 40 cases at the deepest level reached.
  C3  the same funnel for extracted POSITIVE records (baseline).
  C4  mixed pages: positives carrying office_building_hours / other_schedule vs not — facts per record and the
      share of their receipt schools excluded / overridden / human-determined at gate@8.
  C5  gate@8 burden: receipt schools excluded or overridden by the human; share tracing to negative labels or
      non-target facets.
  C6  (not in this script) the deterministic-screen arm table comes from the sibling
      `2026-12-01-stage5-classifier-bakeoff-measure.py` (default cache-only mode); run it separately.
  C7  caveats (printed).
  VERDICT  function of the measured numbers; INSUFFICIENT when fewer than MIN_NEG extracted negatives.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-02-false-keep-harm-measure.py
"""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import pathlib
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths as PATHS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

NOTHING = "NOTHING MEASURED"
MIN_NEG = 30
MAX_CASES = 40
NONTARGET_FACETS = ("news_feed", "community_calendar", "other_schedule", "office_building_hours",
                    "academic_calendar", "board", "sports", "transportation")
MIXED = ("office_building_hours", "other_schedule")
LEVELS = ("extracted", "voter_fact", "school_fact", "plausible", "accepted", "accepted_plausible",
          "in_receipt", "in_bell_schedules")

_spec = importlib.util.spec_from_file_location(
    "school_sampling_rule_measure",
    pathlib.Path(__file__).resolve().with_name("2026-12-02-school-sampling-rule-measure.py"))
SM = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SM)


def pct(a, b):
    return "n/a" if not b else f"{100.0 * a / b:.1f}%"


def jl(x):
    if x is None or x == "":
        return {}
    return x if isinstance(x, (dict, list)) else json.loads(x)


def polarity(label):
    return "positive" if label in REL.TARGET_LABELS else (label or "none")


# ----------------------------- load -----------------------------
def load():
    S = {}
    with gdb.get_engine().connect() as c:
        recs = c.execute(text(
            "select r.rec_key, r.district_id, r.url, r.tier, l.primary_label, l.facets_json, l.updated_at "
            "from record r join label l using (rec_key) "
            "where l.status = 'labeled' and r.url not like 'gt://%' order by r.rec_key")).mappings().all()
        S["recs"] = {r["rec_key"]: dict(r) for r in recs}
        for r in S["recs"].values():
            f = jl(r["facets_json"])
            r["facets"] = sorted(k for k, v in f.items() if v == "yes" and not k.startswith("_"))
        S["ext"] = {os.path.basename(r["receipt_path"] or ""): dict(r) for r in c.execute(text(
            "select extraction_id, created_at, run_kind, receipt_path from extraction")).mappings()}
        S["ext_by_id"] = {v["extraction_id"]: v for v in S["ext"].values()}
        S["facts"] = defaultdict(list)
        for r in c.execute(text(
                "select fact_id, extraction_id, district_id, band, school, status, method, start_time, end_time, "
                "gross_minutes, human_determination, rec_key from school_fact where rec_key is not null "
                "order by fact_id")).mappings():
            S["facts"][r["rec_key"]].append(dict(r))
        S["approvals"] = [dict(r) for r in c.execute(text(
            "select approval_id, district_id, disposition, receipt_json from stage8_approval "
            "order by approval_id")).mappings()]
        S["n_band_exclusion"] = c.execute(text("select count(*) from band_exclusion")).scalar()
        S["n_slot_assignment"] = c.execute(text("select count(*) from slot_assignment")).scalar()
        S["n_human_added"] = c.execute(text("select count(*) from human_added_fact")).scalar()

    # (a) Stage-7 run receipts: rec_key -> per-rep outcome + first extraction time
    reps = defaultdict(lambda: {"n_reps": 0, "voter_facts": 0, "accepted": 0, "unresolved": 0, "times": [],
                                "run_kinds": Counter(), "files": set()})
    files = sorted(glob.glob(str(PATHS.ACQUISITION / "extractions" / "*.json")))
    for f in files:
        j = json.load(open(f))
        if "district" in j:
            ds = [j["district"]]
        else:
            dd = j.get("districts") or []
            ds = [dd[k] for k in sorted(dd)] if isinstance(dd, dict) else list(dd)
        meta = S["ext"].get(os.path.basename(f), {})
        for d in ds:
            for rep in d.get("reps", []):
                a = reps[rep["rec_key"]]
                a["n_reps"] += 1
                a["voter_facts"] += sum(int(cl.get("n_facts") or 0) for cl in rep.get("calls", []))
                a["accepted"] += len(rep.get("accepted") or [])
                a["unresolved"] += len(rep.get("unresolved") or [])
                if meta.get("created_at"):
                    a["times"].append(meta["created_at"])
                a["run_kinds"][meta.get("run_kind") or "unknown"] += 1
                a["files"].add(os.path.basename(f))
    S["reps"] = reps
    S["n_receipt_files"] = len(files)

    # Stage-6 handoffs: dispatched rec_keys (decision == 'send')
    disp = defaultdict(list)
    for f in sorted(glob.glob(str(PATHS.HANDOFFS_DIR / "*.json"))):
        j = json.load(open(f))
        for d in j.get("districts", []):
            for r in d.get("records", []):
                if r.get("decision") == "send":
                    disp[r["rec_key"]].append(j.get("created_at"))
    S["dispatched"] = disp

    # approval receipts: rec_key -> list of school entries (any disposition)
    rcp = defaultdict(list)
    n_entries = 0
    for a in S["approvals"]:
        if not a["receipt_json"]:
            continue
        rec = jl(a["receipt_json"])
        for band, b in sorted((rec.get("bands") or {}).items()):
            for s in b.get("schools") or []:
                n_entries += 1
                e = {"approval_id": a["approval_id"], "disposition": a["disposition"], "district": a["district_id"],
                     "band": band, "school": s.get("school"), "gross": s.get("gross"),
                     "start": s.get("start_time"), "end": s.get("end_time"),
                     "excluded": bool(s.get("excluded")), "override": bool(s.get("human_override")),
                     "override_applied": bool(s.get("override_applied")),
                     "human_added": bool(s.get("human_added")), "hd": bool(s.get("human_determination")),
                     "rec_key": s.get("rec_key")}
                rcp[s.get("rec_key")].append(e)
    S["receipt_by_rec"] = rcp
    S["receipt_entries"] = n_entries

    # current bell_schedules: rec_keys behind written bands (sibling's load(); band receipt schools, non-excluded)
    units, issues = SM.load()
    S["units"], S["load_issues"] = units, issues
    written = defaultdict(list)
    for u in units:
        for x in u["rband"].get("schools") or []:
            if x.get("gross") is not None and not x.get("excluded") and x.get("rec_key"):
                written[x["rec_key"]].append((u["did"], u["band"], u["written"], x.get("gross")))
    S["written"] = written
    return S


def profile(S, rk):
    """Deepest-level facts about one record."""
    rp = S["reps"].get(rk)
    fs = S["facts"].get(rk, [])
    out = {"extracted": bool(rp) or bool(fs)}
    out["voter_fact"] = bool(fs) or bool(rp and rp["voter_facts"] > 0)
    out["school_fact"] = bool(fs)
    pl = []
    for f in fs:
        g = f["gross_minutes"]
        if g is None:
            g, _ = AGG.gross_from_times(f["start_time"], f["end_time"])
        pl.append(AGG.is_plausible(g))
    out["plausible"] = any(pl)
    out["accepted"] = any(f["status"] == "accepted" for f in fs)
    out["accepted_plausible"] = any(f["status"] == "accepted" and p for f, p in zip(fs, pl))
    out["in_receipt"] = rk in S["receipt_by_rec"]
    out["in_bell_schedules"] = rk in S["written"]
    out["n_fact"] = len(fs)
    out["n_acc"] = sum(f["status"] == "accepted" for f in fs)
    return out


def first_ext_time(S, rk):
    ts = list(S["reps"][rk]["times"]) if rk in S["reps"] else []
    for f in S["facts"].get(rk, []):
        e = S["ext_by_id"].get(f["extraction_id"])
        if e and e.get("created_at"):
            ts.append(e["created_at"])
    return min(ts) if ts else None


def deepest(p):
    d = "none"
    for lv in LEVELS:
        if p[lv]:
            d = lv
    return d


def funnel_table(title, rows, key):
    """rows: [(rec, profile)]; key(rec)->group label."""
    g = defaultdict(list)
    for r, p in rows:
        g[key(r)].append(p)
    print(f"  {title}")
    print(f"    {'group':<26}{'n':>5}" + "".join(f"{lv[:11]:>13}" for lv in LEVELS[1:]))
    for k in sorted(g):
        ps = g[k]
        print(f"    {str(k):<26}{len(ps):>5}" + "".join(f"{sum(p[lv] for p in ps):>13}" for lv in LEVELS[1:]))


# ----------------------------- checks -----------------------------
def c1(S):
    print("== C1: population & denominators ==")
    recs = S["recs"]
    if not recs:
        print(f"  {NOTHING}")
        return None
    print(f"  labeled (status='labeled') non-gt records = {len(recs)}; receipt files read = {S['n_receipt_files']}; "
          f"records appearing in any Stage-7 receipt rep = {len(S['reps'])}; "
          f"records with a school_fact row = {len(S['facts'])}; dispatched rec_keys (handoffs) = {len(S['dispatched'])}")
    P = {rk: profile(S, rk) for rk in recs}
    for rk in recs:
        P[rk]["dispatched"] = rk in S["dispatched"]
    print(f"  {'polarity':<16}{'labeled':>9}{'dispatched':>12}{'extracted':>11}{'(receipt)':>11}{'(sch_fact)':>12}")
    pol = defaultdict(list)
    for rk, r in recs.items():
        pol[polarity(r["primary_label"])].append(rk)
    for k in sorted(pol):
        ks = pol[k]
        print(f"  {k:<16}{len(ks):>9}{sum(P[x]['dispatched'] for x in ks):>12}{sum(P[x]['extracted'] for x in ks):>11}"
              f"{sum(x in S['reps'] for x in ks):>11}{sum(x in S['facts'] for x in ks):>12}")
    print("  by tier (labeled / dispatched / extracted), by polarity:")
    tb = defaultdict(lambda: [0, 0, 0])
    for rk, r in recs.items():
        t = tb[(polarity(r["primary_label"]), r["tier"])]
        t[0] += 1
        t[1] += P[rk]["dispatched"]
        t[2] += P[rk]["extracted"]
    for k in sorted(tb):
        print(f"    {k[0]:<14} tier {k[1]}: labeled={tb[k][0]:<5} dispatched={tb[k][1]:<5} extracted={tb[k][2]}")
    print("  extraction run_kind of the extracted labeled records (a record may be in several runs):")
    rkc = defaultdict(Counter)
    for rk in recs:
        if rk in S["reps"]:
            for kind in S["reps"][rk]["run_kinds"]:
                rkc[polarity(recs[rk]["primary_label"])][kind] += 1
    for k in sorted(rkc):
        print(f"    {k:<14} {dict(sorted(rkc[k].items()))}")
    print("  ORDERING (label.updated_at is the LATEST label write; label history is not stored, so this cannot show"
          " whether the label differed at dispatch):")
    od = defaultdict(Counter)
    for rk, r in recs.items():
        if not P[rk]["extracted"]:
            continue
        t = first_ext_time(S, rk)
        if t is None or not r["updated_at"]:
            od[polarity(r["primary_label"])]["unknown"] += 1
        else:
            od[polarity(r["primary_label"])]["label_last_written_BEFORE_first_extraction" if r["updated_at"] <= t
                                              else "label_last_written_AFTER_first_extraction"] += 1
    for k in sorted(od):
        print(f"    {k:<14} {dict(sorted(od[k].items()))}")
    nonpos_disp = [rk for rk in recs if polarity(recs[rk]["primary_label"]) != "positive" and P[rk]["dispatched"]]
    print(f"  negatives that appear in a handoff as decision=='send': {len(nonpos_disp)}")
    return P


def c2c3(S, P):
    recs = S["recs"]
    ext = [(recs[rk], P[rk]) for rk in sorted(recs) if P[rk]["extracted"]]
    neg = [(r, p) for r, p in ext if polarity(r["primary_label"]) != "positive"]
    pos = [(r, p) for r, p in ext if polarity(r["primary_label"]) == "positive"]
    print("\n== C2: funnel — extracted NEGATIVE records (human label target_absent / unusable) ==")
    print(f"  extracted negatives = {len(neg)} (of {sum(polarity(r['primary_label']) != 'positive' for r in recs.values())} "
          f"labeled negatives); threshold for any conclusion = {MIN_NEG}")
    if not neg:
        print(f"  {NOTHING}: no labeled-negative record has ever been sent to the council "
              f"(no Stage-7 receipt rep, no school_fact row).")
    else:
        funnel_table("by polarity", neg, lambda r: polarity(r["primary_label"]))
        funnel_table("by tier", neg, lambda r: r["tier"])
        fk = defaultdict(list)
        for r, p in neg:
            for f in (r["facets"] or ["(no facet)"]):
                fk[f].append((r, p))
        print("  by facet (a record counts under each facet it carries):")
        g = {f: [p for _, p in v] for f, v in fk.items()}
        print(f"    {'facet':<26}{'n':>5}" + "".join(f"{lv[:11]:>13}" for lv in LEVELS[1:]))
        for f in sorted(g):
            print(f"    {f:<26}{len(g[f]):>5}" + "".join(f"{sum(p[lv] for p in g[f]):>13}" for lv in LEVELS[1:]))
        order = {lv: i for i, lv in enumerate(("none",) + LEVELS)}
        cases = sorted(neg, key=lambda rp: (-order[deepest(rp[1])], rp[0]["rec_key"]))[:MAX_CASES]
        print(f"  cases (deepest level first; up to {MAX_CASES}):")
        for r, p in cases:
            fs = S["facts"].get(r["rec_key"], [])
            times = "; ".join(f"{f['status'][:3]}:{f['start_time']}-{f['end_time']}({f['gross_minutes']})" for f in fs[:4]) or "-"
            end = []
            for e in S["receipt_by_rec"].get(r["rec_key"], []):
                end.append(f"receipt a{e['approval_id']}/{e['band']}")
            for w in S["written"].get(r["rec_key"], []):
                end.append(f"bell_schedules {w[0]}/{w[1]}={w[2]}")
            print(f"    {r['rec_key']} d={r['district_id']} {polarity(r['primary_label'])} tier={r['tier']} "
                  f"facets={','.join(r['facets']) or '-'} deepest={deepest(p)} times=[{times}] end=[{', '.join(end) or '-'}] {r['url']}")
    print("\n== C3: funnel — extracted POSITIVE records (baseline) ==")
    if not pos:
        print(f"  {NOTHING}")
    else:
        print(f"  extracted positives = {len(pos)}")
        funnel_table("all positives", pos, lambda r: "positive")
        funnel_table("by tier", pos, lambda r: r["tier"])
        if neg:
            print("  rate comparison (share of extracted records reaching each level): negatives vs positives")
            for lv in LEVELS[1:]:
                print(f"    {lv:<20} neg {sum(p[lv] for _, p in neg)}/{len(neg)} = {pct(sum(p[lv] for _, p in neg), len(neg))}"
                      f"   pos {sum(p[lv] for _, p in pos)}/{len(pos)} = {pct(sum(p[lv] for _, p in pos), len(pos))}")
    return neg, pos


def touched(e):
    return e["excluded"] or e["override"] or e["hd"]


def c4(S, P, pos):
    print("\n== C4: mixed pages — positives with office_building_hours / other_schedule vs without ==")
    if not pos:
        print(f"  {NOTHING}")
        return
    groups = {"mixed (office_building_hours or other_schedule)": [(r, p) for r, p in pos if set(r["facets"]) & set(MIXED)],
              "no mixed facet": [(r, p) for r, p in pos if not set(r["facets"]) & set(MIXED)]}
    for name, g in groups.items():
        if not g:
            print(f"  {name}: {NOTHING}")
            continue
        n = len(g)
        fx = sum(p["n_fact"] for _, p in g)
        ac = sum(p["n_acc"] for _, p in g)
        es = [e for r, _ in g for e in S["receipt_by_rec"].get(r["rec_key"], []) if e["disposition"] == "approved"]
        tc = [e for e in es if touched(e)]
        hd = sum(1 for r, _ in g for f in S["facts"].get(r["rec_key"], []) if f["human_determination"])
        print(f"  {name}: extracted positive records={n}; school_fact rows={fx} ({fx / n:.2f}/record); accepted={ac} "
              f"({ac / n:.2f}/record); accepted share of rows={pct(ac, fx)}; records with an accepted+plausible fact="
              f"{sum(p['accepted_plausible'] for _, p in g)} ({pct(sum(p['accepted_plausible'] for _, p in g), n)})")
        print(f"      approved-receipt schools traced to these records={len(es)}; excluded={sum(e['excluded'] for e in es)}; "
              f"human_override={sum(e['override'] for e in es)}; human_determination set={sum(e['hd'] for e in es)}; "
              f"any of the three={len(tc)} ({pct(len(tc), len(es))}); school_fact rows with human_determination={hd}")
    print(f"  gate@8 tables: band_exclusion rows={S['n_band_exclusion']}, slot_assignment rows={S['n_slot_assignment']}, "
          f"human_added_fact rows={S['n_human_added']} (band_exclusion/slot_assignment/human_added carry no rec_key; "
          f"the receipt-level `excluded`/`human_override`/`human_determination` flags are the only record-traceable signal)")


def c5(S, P):
    print("\n== C5: gate@8 burden across ALL approval receipts ==")
    ents = [e for v in S["receipt_by_rec"].values() for e in v]
    if not ents:
        print(f"  {NOTHING}")
        return
    ap = [e for e in ents if e["disposition"] == "approved"]
    print(f"  receipt school entries: all dispositions={len(ents)} (approved={len(ap)}, sent_back={len(ents) - len(ap)}); "
          f"human_added entries={sum(e['human_added'] for e in ap)} (no source record)")
    for nm, f in (("excluded", lambda e: e["excluded"]), ("human_override", lambda e: e["override"]),
                  ("override_applied", lambda e: e["override_applied"]), ("human_determination set", lambda e: e["hd"]),
                  ("any of excluded/override/human_determination", touched)):
        print(f"  approved entries {nm}: {sum(f(e) for e in ap)}")
    tc = [e for e in ap if touched(e) and not e["human_added"]]
    recs = S["recs"]
    n_neg = n_nt = n_unlab = n_norec = 0
    for e in tc:
        r = recs.get(e["rec_key"])
        if r is None:
            if e["rec_key"] is None:
                n_norec += 1
            else:
                n_unlab += 1
            continue
        if polarity(r["primary_label"]) != "positive":
            n_neg += 1
        if set(r["facets"]) & set(NONTARGET_FACETS):
            n_nt += 1
    print(f"  touched approved entries with a source rec_key={len(tc)}: traced to a labeled-NEGATIVE record={n_neg}; "
          f"to a record carrying >=1 non-target facet ({', '.join(NONTARGET_FACETS)})={n_nt}; "
          f"rec_key not among labeled non-gt records={n_unlab}; no rec_key={n_norec}")
    allp = [e for e in ap if not e["human_added"] and e["rec_key"] in recs]
    nt_all = sum(1 for e in allp if set(recs[e["rec_key"]]["facets"]) & set(NONTARGET_FACETS))
    print(f"  BASE RATE: of all {len(allp)} approved receipt entries with a labeled source record, {nt_all} "
          f"({pct(nt_all, len(allp))}) trace to a record with a non-target facet "
          f"(compare with the touched share: {pct(n_nt, len(tc))})")


def verdict(S, P, neg, pos):
    print("\n== VERDICT (functions of the measured numbers) ==")
    if P is None:
        print(f"  {NOTHING}")
        return
    if len(neg) < MIN_NEG:
        print(f"  INSUFFICIENT / {NOTHING}: only {len(neg)} extracted labeled-negative records (< {MIN_NEG}). "
              f"Nothing here measures how a negative page behaves once it reaches the council; false-keep harm is "
              f"UNMEASURED by existing data, not shown to be low. (The release rule rejects non-target labels at "
              f"Stage 6, so the council has not seen them: those rates need a spend-bearing experiment.)")
        return
    acc = sum(p["accepted"] for _, p in neg)
    accp = sum(p["accepted_plausible"] for _, p in neg)
    rc = sum(p["in_receipt"] for _, p in neg)
    bs = sum(p["in_bell_schedules"] for _, p in neg)
    print(f"  extracted negatives n={len(neg)}: accepted {acc} ({pct(acc, len(neg))}), accepted+plausible {accp} "
          f"({pct(accp, len(neg))}), in an approval receipt {rc}, behind bell_schedules {bs}; "
          f"positives n={len(pos)} accepted+plausible {pct(sum(p['accepted_plausible'] for _, p in pos), len(pos))}.")
    if bs or rc:
        print("  FALSE-KEEP FACTS REACHED gate@8/written values — see the cases list.")
    else:
        print("  no extracted negative reached a receipt or bell_schedules (within the selection caveat).")


def c7(neg):
    print("\n== C7: caveats ==")
    for t in (
        "SELECTION: Stage 6 releases only records whose human label is in TARGET_LABELS (release rule: "
        "'non-target:<label>' -> reject), so labeled negatives reach the council only by (i) being labeled negative "
        "AFTER dispatch (a label changed or was added post-hoc), (ii) benchmark/probe/council-lab runs that bypass "
        "the release rule, or (iii) alternate-rep re-dispatch. They are NOT a random sample of negatives.",
        "label.updated_at is the latest write only; label history is not stored, so 'labeled before/after "
        "extraction' cannot establish what the label was at dispatch.",
        "A record with zero council output leaves no school_fact row; 'extracted' therefore also reads the "
        "Stage-7 receipt files. If a receipt file were missing from disk that record would be undercounted.",
        "Labels and facets are human judgments recorded per resource, not per time token; a 'positive' page can "
        "still hold wrong times (see C4) and a 'negative' one a correct time.",
        "Receipt entries only list facts that cleared consensus; an unresolved fact never appears in a receipt, "
        "so 'in receipt' is a subset of 'accepted'.",
        "Small n: every rate above carries its own denominator; do not read percentages on n<30.",
    ):
        print(f"  - {t}")
    print(f"  extracted-negative n for this run = {len(neg) if neg is not None else 'n/a'}")


def main():
    S = load()
    P = c1(S)
    if P is None:
        verdict(S, None, None, None)
        c7(None)
        return
    neg, pos = c2c3(S, P)
    c4(S, P, pos)
    c5(S, P)
    verdict(S, P, neg, pos)
    c7(neg)


if __name__ == "__main__":
    main()
