#!/usr/bin/env python3
"""School-name matching inside a council rep (#1142) — when the judge returns rows but none under a school
group's key, did it RENAME that school, or answer for other schools? And the same question voter vs voter.

READ-ONLY. Rerunnable. Deterministic (every ordering is sorted). No pipeline stage runs, no DB writes, no
network, no paid calls. Imports the LIVE production functions rather than re-spelling them (#1213):

  * name relation ............. `name_relation` below — production has NO cross-name judge matching (a
                                fallback was measured at 3 facts and withdrawn, #1142), so this script is
                                the predicate's one home: same / superset / subset / overlap / unrelated
                                token-set relation of two grouping keys, read from the group's side
  * which judge rows answer ... `aggregate.consensus_school_facts` itself (C3): a judge row answers a group iff
    a group                     supplying that ONE row changes the group's outcome — so the own-key lookup AND
                                the #781 alias lookup are the production ones, never re-spelled (#1218)
  * grouping key of a row ..... `school_match.resolve_school_identity` (the resolver `consensus_school_facts`
                                groups with; with an empty roster it returns `norm_school`)
  * consensus ................. `aggregate.consensus_school_facts` (voters-only per rep -> the judge-eligible
                                groups; full re-run -> what the CURRENT code accepts)
  * tolerance / time parsing .. `aggregate.TOL`, `aggregate._to_min`, `aggregate._normalize_ambiguous_end`
  * consensus context ......... `stage7_run.consensus_context_for_district` + `_rep_consensus_context`, with
                                live labels (`reaggregate._labels_for_recs`) — the #716 replay's own context
  * population ................ the sibling `2026-12-03-judge-two-of-three-measure.py::load()` (importlib):
                                production receipts not superseded by a #716 replay
  * written reference ......... the sibling `2026-12-03-stage5-replay-floor-measure.py` (importlib): its C1
                                replay of every written band (`_rebuild_rep` -> `merge_fact_runs` ->
                                `build_closing_argument`, dispatch-time labels), exactly as gate@8 saw it

Check-map
  C1  JUDGE: every judge-eligible group (voters not cross-family agreed, no reason) whose STORED outcome is
      "judge silent" on a rep where the judge returned rows. Every judge row on the rep is a candidate and is
      classified by NAME first (#1208): `name_relation(group key, judge key)` in the group's band, or
      `same_key_other_band`. A group is counted under EVERY shape it has a candidate for; time match (the row is
      within TOL of a voter's pair, in any band — so `same_key_other_band` can time-match) and orphan (no voter
      row has the judge's key) are second axes. Then the headline: groups with a real rename candidate
      (superset/subset, orphan judge key), with and without a time match; and superset-only.
  C2  VOTER vs VOTER: one-voter-only judge-eligible groups; every row of the OTHER voter(s) in the same band
      whose key is that model's own one-voter group (orphan), classified the same way (name first, time second).
  C3  the CURRENT code (`consensus_school_facts`): full re-run per rep vs the stored receipt — the outcome of
      every judge-eligible group (judge silent / judge / reasons), new / lost / changed facts; and every group
      the judge answered with MORE THAN ONE row (own key or #781 alias, found by the production lookup as
      above), listed with its rows in stored order, the voters' pairs, the start/end spread and the row
      production takes (the first). Multi-schedule handling is deferred to the Stage-7 2-of-3 rule (#1217).
  C4  written values: the replay-floor C1 replay with the CURRENT code — per written band, rebuilt vs written,
      printed in full so two runs diff line-for-line; with the replay's own `notes` (receipt/handoff missing),
      districts whose roster lookup failed (`ctx_note`: identity/N=1 resolution disabled), and how many units
      sit in a district where some run replays from STORED rows a code change cannot move (#1212).
  VERDICT: a function of the measured counts per check; NOTHING MEASURED only when every check is empty.

Before/after a code change: run once on each version and `diff` the outputs (C1/C2 read stored outcomes and do
not move; C3/C4 do).

Findings at the 2026-12-04 run (RE-RUN for current numbers): see the PR / issue #1142 for the numbers this run
printed; the docstring does not carry them, so it cannot go stale.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-04-school-name-matching-measure.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import pathlib
from collections import Counter, defaultdict

from infrastructure.acquisition.common.school_match import norm_school, resolve_school_identity
from infrastructure.acquisition.process_governance import reaggregate as RE
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

NOTHING = "NOTHING MEASURED"
TOL = AGG.TOL
HERE = pathlib.Path(__file__).resolve()
SHAPES = ("superset", "subset", "same_key_other_band", "overlap", "unrelated")
RENAME = ("superset", "subset")


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.with_name(fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


J23 = _import("judge_two_of_three_measure", "2026-12-03-judge-two-of-three-measure.py")


def pair(row):
    s, e = AGG._to_min(row.get("start_time")), AGG._to_min(row.get("end_time"))
    e = AGG._normalize_ambiguous_end(s, e)
    return None if s is None or e is None else (s, e)


def pmatch(a, b):
    return a is not None and b is not None and abs(a[0] - b[0]) <= TOL and abs(a[1] - b[1]) <= TOL


def rep_rows(rep, ctx):
    calls = rep.get("calls") or []
    voters = {c["model"]: (c.get("facts") or []) for c in calls if c.get("role") == "voter"}
    judge = {c["model"]: (c.get("facts") or []) for c in calls if c.get("role") == "judge"}
    return voters, judge, S7R._rep_consensus_context(ctx, rep.get("rec_key"))


def keyed(rows, rctx):
    """[(band, key, raw name, pair)] for every row consensus would group (band in BANDS, times parse)."""
    rr = (rctx or {}).get("roster_recs") or {}
    out = []
    for r in rows:
        b, p = r.get("grade_level"), pair(r)
        if b in AGG.BANDS and p is not None:
            out.append((b, resolve_school_identity(r.get("school_name"), b, rr)[0], r.get("school_name"), p))
    return out


def population():
    S = J23.load()
    docs = [d for d in S["docs"] if d["run_kind"] == "production" and d["file"] not in S["replayed_sources"]]
    out = []
    for d in sorted(docs, key=lambda x: (x["file"], x["doc"].get("district_id"))):
        doc = d["doc"]
        reps = doc.get("reps") or []
        ctx = S7R.consensus_context_for_district(doc.get("district_id"),
                                                 RE._labels_for_recs([r.get("rec_key") for r in reps]))
        for i, rep in enumerate(reps):
            out.append({"file": d["file"], "district": doc.get("district_id"), "idx": i, "rep": rep, "ctx": ctx})
    return out


def eligible(voters, rctx):
    _, unres = AGG.consensus_school_facts(voters, None, context=rctx)
    return [u for u in unres if u.get("reason") is None and u.get("starts") is not None]


def voter_pairs(u):
    return [pair({"start_time": u["starts"][m], "end_time": (u.get("ends") or {}).get(m)}) for m in sorted(u["starts"])]


def name_relation(group_key, other_key):
    a, b = set((group_key or "").split()), set((other_key or "").split())
    if not a or not b:
        return "unrelated"
    if a == b:
        return "same"
    if a < b:
        return "superset"
    if b < a:
        return "subset"
    return "overlap" if a & b else "unrelated"


def shape_of(gband, gkey, cband, ckey):
    if cband != gband:
        return "same_key_other_band" if ckey == gkey else None
    rel = name_relation(gkey, ckey)
    return None if rel == "same" else rel


def print_shapes(title, groups):
    """groups: [{shape: [(time_match, orphan, example)]}] — a group counts once per shape it has."""
    print(f"  {title}: a group counts under EVERY shape it has a candidate for")
    print(f"    {'shape':<22}{'groups':>8}{'+time':>8}{'orphan':>8}{'orphan+time':>13}")
    for sh in SHAPES:
        gs = [g[sh] for g in groups if sh in g]
        print(f"    {sh:<22}{len(gs):>8}{sum(any(c[0] for c in cs) for cs in gs):>8}"
              f"{sum(any(c[1] for c in cs) for cs in gs):>8}{sum(any(c[0] and c[1] for c in cs) for cs in gs):>13}")


def c1(P):
    print("== C1: judge-silent groups on reps where the judge returned rows — every judge row, by NAME first ==")
    groups, ex = [], defaultdict(list)
    for p in P:
        rep = p["rep"]
        voters, judge, rctx = rep_rows(rep, p["ctx"])
        if not judge or not any(judge.values()):
            continue
        acc_keys = {(f["band"], norm_school(f["school"])) for f in rep.get("accepted") or []}
        un_keys = {(u["band"], norm_school(u["school"])) for u in rep.get("unresolved") or [] if not u.get("reason")}
        vkeys = {(b, k) for rows in voters.values() for b, k, _, _ in keyed(rows, rctx)}
        jrows = [x for rows in judge.values() for x in keyed(rows, rctx)]
        for u in eligible(voters, rctx):
            g = (u["band"], norm_school(u["school"]))
            if g in acc_keys or g not in un_keys:
                continue
            vp = voter_pairs(u)
            cand = defaultdict(list)
            for b, k, raw, jp in jrows:
                sh = shape_of(g[0], g[1], b, k)
                if sh is None:
                    continue
                tm, orphan = any(pmatch(jp, v) for v in vp), (b, k) not in vkeys
                cand[sh].append((tm, orphan))
                if sh != "unrelated" or len(ex[sh]) < 8:
                    ex[sh].append(f"{p['district']} {g[0]}: group '{g[1]}' <- judge '{raw}' [{k}] {jp} voters={vp}"
                                  f"{' TIME' if tm else ''}{' ORPHAN' if orphan else ''}")
            groups.append(dict(cand))
    print(f"  judge-silent groups on reps with judge rows = {len(groups)}; with any non-identical judge row = "
          f"{sum(bool(g) for g in groups)}; with none = {sum(not g for g in groups)}")
    if not groups:
        print(f"  {NOTHING}")
        return {}
    print_shapes("shape x axes", groups)
    ren = [g for g in groups if any(sh in g for sh in RENAME)]
    ren_o = [g for g in groups if any(c[1] for sh in RENAME for c in g.get(sh, []))]
    ren_ot = [g for g in groups if any(c[0] and c[1] for sh in RENAME for c in g.get(sh, []))]
    sup_o = [g for g in groups if any(c[1] for c in g.get("superset", []))]
    sup_ot = [g for g in groups if any(c[0] and c[1] for c in g.get("superset", []))]
    only_unrel = [g for g in groups if g and set(g) == {"unrelated"}]
    print(f"  HEADLINE: groups with a rename candidate (superset/subset) = {len(ren)}; with an ORPHAN one = "
          f"{len(ren_o)} (of which time-matching = {len(ren_ot)}); superset-only orphan = {len(sup_o)} "
          f"(time-matching = {len(sup_ot)}); groups whose only candidates are unrelated names = {len(only_unrel)}")
    print("  examples (every superset/subset/overlap/same_key_other_band candidate row; first 8 unrelated):")
    for sh in SHAPES:
        print(f"   [{sh}] rows={len(ex[sh])}")
        for s in ex[sh]:
            print(f"      {s}")
    return {"n": len(groups), "rename": len(ren), "rename_orphan": len(ren_o), "rename_orphan_time": len(ren_ot),
            "superset_orphan": len(sup_o), "superset_orphan_time": len(sup_ot), "only_unrelated": len(only_unrel)}


def c2(P):
    print("\n== C2: voter vs voter — one-voter groups vs the other voter's own one-voter groups, by NAME first ==")
    groups, ex = [], defaultdict(list)
    for p in P:
        voters, _, rctx = rep_rows(p["rep"], p["ctx"])
        if len(voters) < 2:
            continue
        per = {m: keyed(rows, rctx) for m, rows in voters.items()}
        owners = defaultdict(set)
        for m, rows in per.items():
            for b, k, _, _ in rows:
                owners[(b, k)].add(m)
        for u in eligible(voters, rctx):
            if len(u["starts"]) != 1:
                continue
            m = next(iter(u["starts"]))
            g = (u["band"], norm_school(u["school"]))
            v = voter_pairs(u)[0]
            cand = defaultdict(list)
            for om, rows in sorted(per.items()):
                if om == m:
                    continue
                for b, k, raw, op in rows:
                    sh = shape_of(g[0], g[1], b, k)
                    if sh is None or owners[(b, k)] != {om}:
                        continue
                    tm = pmatch(op, v)
                    cand[sh].append((tm, True))
                    if sh != "unrelated" or len(ex[sh]) < 8:
                        ex[sh].append(f"{p['district']} {g[0]}: '{g[1]}' ({m.split('/')[-1]}) ~ '{raw}' [{k}] {op} "
                                      f"vs {v}{' TIME' if tm else ''}")
            groups.append(dict(cand))
    print(f"  one-voter-only judge-eligible groups = {len(groups)}")
    if not groups:
        print(f"  {NOTHING}")
        return {}
    print_shapes("shape x axes (every candidate is an orphan by construction)", groups)
    ren_t = sum(any(c[0] for sh in RENAME for c in g.get(sh, [])) for g in groups)
    sup_t = sum(any(c[0] for c in g.get("superset", [])) for g in groups)
    print(f"  groups with a time-matching rename candidate = {ren_t}; superset-only = {sup_t}")
    for sh in SHAPES:
        print(f"   [{sh}] rows={len(ex[sh])}")
        for s in ex[sh]:
            print(f"      {s}")
    return {"n": len(groups), "rename_time": ren_t, "superset_time": sup_t}


def c3(P):
    print("\n== C3: the CURRENT code's full re-run vs the stored receipt (production, current population) ==")
    if not P:
        print(f"  {NOTHING}")
        return {}
    st, listed = Counter(), []
    for p in P:
        rep = p["rep"]
        voters, judge, rctx = rep_rows(rep, p["ctx"])
        acc, un = AGG.consensus_school_facts(voters, judge or None, context=rctx)
        if judge:
            out = {(f["band"], f["school"]): f for f in acc}
            out.update({(u["band"], u["school"]): u for u in un})
            elig = eligible(voters, rctx)
            for u in elig:
                o = out.get((u["band"], u["school"]))
                state = "other" if o is None else o["method"] if "method" in o else (o.get("reason") or "judge silent")
                st["eligible -> " + state] += 1
            answers = judge_answers(voters, judge, rctx, elig)
            for u in elig:
                ps = answers.get((u["band"], u["school"])) or []
                if len(ps) < 2:
                    continue
                st["groups the judge answered with >1 row"] += 1
                spread = (max(q[0] for q in ps) - min(q[0] for q in ps), max(q[1] for q in ps) - min(q[1] for q in ps))
                st["  of which spread > TOL on start or end"] += max(spread) > TOL
                o = out.get((u["band"], u["school"])) or {}
                took = f"{o['method']} {o['start']}-{o['end']}" if "method" in o else f"unresolved {o.get('reason')}"
                listed.append((p["district"], u["band"], u["school"], ps, sorted(voter_pairs(u)), spread, took))
        sacc = {(f["band"], norm_school(f["school"])): f for f in rep.get("accepted") or []}
        racc = {(f["band"], norm_school(f["school"])): f for f in acc}
        for k in sorted(set(sacc) | set(racc)):
            a, b = sacc.get(k), racc.get(k)
            if a and not b:
                st["facts LOST vs stored"] += 1
            elif b and not a:
                st["facts NEW vs stored"] += 1
            elif (a["start"], a["end"]) != (b["start"], b["end"]):
                st["facts whose value changed vs stored"] += 1
    print("  judge-eligible groups on reps where the judge was called, outcome under the current code:")
    for k in sorted(k for k in st if k.startswith("eligible -> ")):
        print(f"    {k[12:]:<38}{st[k]:>6}")
    for k in ("groups the judge answered with >1 row", "  of which spread > TOL on start or end",
              "facts NEW vs stored", "facts LOST vs stored", "facts whose value changed vs stored"):
        print(f"  {k:<40}{st[k]:>6}")
    print("  (NEW/LOST/changed include the live-roster drift of #1141 — diff a pre-change run to separate it)")
    print(f"  groups the judge answered with >1 row (own key or #781 alias), for inspection by eye: {len(listed)}")
    for x in sorted(listed, key=lambda x: tuple(map(str, x))):
        print(f"    {x[0]} {x[1]}: '{x[2]}' judge rows (stored order) {x[3]} voters {x[4]}; "
              f"spread start/end {x[5]}; production: {x[6]}")
    return st


def judge_answers(voters, judge, rctx, elig):
    """{(band, school): [judge pairs that answer it]} via the PRODUCTION lookup: a judge row answers an
    eligible group iff re-running `consensus_school_facts` with that ONE judge row changes the group's
    outcome (own key or #781 alias — whatever production does; nothing re-spelled)."""
    def outcome(jr):
        acc, un = AGG.consensus_school_facts(voters, jr, context=rctx)
        o = {(f["band"], f["school"]): (f["method"], f["start"], f["end"]) for f in acc}
        o.update({(u["band"], u["school"]): ("unresolved", u.get("reason")) for u in un})
        return o
    base = outcome(None)
    keys = [(u["band"], u["school"]) for u in elig]
    out = defaultdict(list)
    for model, rows in sorted(judge.items()):
        for r in rows:
            p = pair(r)
            if p is None or r.get("grade_level") not in AGG.BANDS:
                continue
            o = outcome({model: [r]})
            for k in keys:
                if o.get(k) != base.get(k):
                    out[k].append(p)
    return out


def c4():
    print("\n== C4: written bands replayed with the CURRENT code (replay-floor C1 path) ==")
    RF = _import("stage5_replay_floor_measure", "2026-12-03-stage5-replay-floor-measure.py")
    notes, frozen = Counter(), set()
    with contextlib.redirect_stdout(io.StringIO()):
        units, by_d, issues = RF.load_reference()
        with RF.gdb.get_engine().connect() as c:
            DS = {did: RF.District(c, did, us[0]["T"]) for did, us in sorted(by_d.items())}
        vals = {}
        for did, D in DS.items():
            rows, n = RF.rebuilt_rows(D, "dispatch")
            notes.update(n)
            if n.get("receipt_missing(stored rows used)"):
                frozen.add(did)
            bv = RF.band_values(RF.assemble(D, rows))
            vals.update({(did, b): bv.get(b) for b in AGG.BANDS})
    if not units:
        print(f"  {NOTHING}: no written units ({dict(issues)})")
        return None
    exact = 0
    for u in sorted(units, key=lambda u: (u["did"], u["band"])):
        got = vals.get((u["did"], u["band"]))
        exact += got == u["written"]
        mark = "" if got == u["written"] else "  <-- differs"
        print(f"  {u['did']} {u['band']:<11} written={u['written']} rebuilt={got}{mark}")
    nf = sum(u["did"] in frozen for u in units)
    noroster = sorted(did for did, D in DS.items() if D.ctx_note.strip())
    print(f"  rebuilt == written: {exact}/{len(units)}; replay notes: {dict(notes) or 'none'}; reference-set issues: "
          f"{dict(issues) or 'none'}; units in a district with a run replayed from STORED rows (a code change "
          f"cannot move that run): {nf}/{len(units)}; districts whose roster lookup failed (identity/N=1 "
          f"resolution disabled): {len(noroster)} {noroster or ''}")
    return exact, len(units), nf


def main():
    P = population()
    print(f"production reps (not superseded by a replay) = {len(P)}; TOL=+/-{TOL}\n")
    t1, t2, st, w = c1(P), c2(P), c3(P), c4()
    print("\n== VERDICT ==")
    if not (t1 or t2 or st or w):
        print(f"  {NOTHING}")
        return
    if t1:
        print(f"  judge-silent groups {t1['n']}: rename candidate (superset/subset) {t1['rename']}, orphan "
              f"{t1['rename_orphan']}, orphan+time {t1['rename_orphan_time']}; superset orphan {t1['superset_orphan']}, "
              f"superset orphan+time {t1['superset_orphan_time']}; only unrelated-name candidates {t1['only_unrelated']}")
    else:
        print(f"  C1 {NOTHING}")
    if t2:
        print(f"  voter-voter one-voter groups {t2['n']}: time-matching rename candidate {t2['rename_time']} "
              f"(superset {t2['superset_time']})")
    if st:
        print("  current code: " + ", ".join(f"{k[12:]} {st[k]}" for k in sorted(st) if k.startswith("eligible -> ")))
    if w:
        print(f"  written bands reproduced: {w[0]}/{w[1]} (units that could not move: {w[2]})")


if __name__ == "__main__":
    main()
