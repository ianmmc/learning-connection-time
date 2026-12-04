#!/usr/bin/env python3
"""School-name matching inside a council rep (#1142) — what shapes of name mismatch keep a judge answer,
or a second voter's answer, from reaching the school group it belongs to?

READ-ONLY. Rerunnable. Deterministic (every ordering is sorted). No pipeline stage runs, no DB writes, no
network, no paid calls. Imports the LIVE production functions rather than re-spelling them:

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
                                replay of every written band through `_rebuild_rep` -> `merge_fact_runs` ->
                                `build_closing_argument` with dispatch-time labels, exactly as gate@8 saw it

Check-map
  C1  JUDGE: every judge-eligible group (voters not cross-family agreed, no reason) whose stored outcome is
      "judge silent" on a rep where the judge returned rows. For each, the judge's rows on the rep are
      classified against the group: a row in the SAME band whose (start,end) is within TOL of a voter's pair
      ("time match") and/or whose name relates to the group's name. Name-relation shapes (first that applies):
        same_key_other_band   identical grouping key, judge put it under a different band
        token_subset          one key's token set is a strict subset of the other's (extra words listed)
        acronym               one key is the initials of the other's words
        token_overlap         share >= 1 token, neither a subset
        district_prefix       judge key = district-name key + group key (or reverse)
        unrelated             no shared token
      Reported: counts by shape x time-match, the extra words of token_subset, whether the judge key is an
      ORPHAN (claimed by no voter group on the rep) or belongs to another voter group (then a time match is
      a different school sharing a bell schedule), and examples.
  C2  VOTER vs VOTER: one-voter-only judge-eligible groups where another voter on the same rep has an ORPHAN
      key (a one-voter group of that other model) in the same band with a time-matching pair. Same shapes.
  C3  the CURRENT code's matching (`consensus_school_facts` -> `aggregate.judge_rows_for_group`): full re-run per
      rep vs the stored receipt — judge-accepted groups, the outcome of every judge-eligible group (judge silent /
      judge-accepted / judge_disagrees / other reasons), newly accepted facts, facts lost, facts whose value changed;
      every newly accepted judge fact listed with the judge's own name (`judge_school`) for inspection by eye.
  C4  written values: the replay-floor C1 replay with the CURRENT code — per written band, rebuilt value vs
      written, printed in full so two runs (before / after a code change) diff line-for-line.
  VERDICT: a function of the measured counts; NOTHING MEASURED on an empty sweep.

Before/after a code change: run once on each version and `diff` the two outputs (C1/C2 read stored outcomes and do
not move; C3/C4 do).

Findings at the 2026-12-04 run (RE-RUN for current numbers):
  * #1142's premise is mostly overturned. Of 389 judge-silent groups on reps where the judge returned rows, 245
    have a judge row with matching times under an UNRELATED name — a different school sharing the district's bell
    schedule (Orange 1201440: 'Killarney' for 'Aloma', 'Andover', 'Apopka', ...) — and 60 have no counterpart at
    all. The judge re-extracts the whole document and simply named other schools. True renames are few: token
    subset with an orphan judge key ~11, token overlap ~11 (mostly different schools: 'Windy Ridge' vs 'Arbor
    Ridge'), same key under another band 25 (a band disagreement, not a naming one).
  * Equal times are not identity: any time-based matching would merge hundreds of different schools.
  * Voter vs voter: 137 time-matched cross-name orphan pairs; 77 unrelated names (shared schedules again), 36
    token subsets — ~29 of them COMBINED rows naming many schools ('Gentry, Jefferson, John Warner, ... Middle
    Schools') and 2 district names ('Lunenburg Public Schools'); ~4 clean renames. Not changed: merging voter
    groups would mint council_agree facts from a name guess, and the clean gain is ~4 groups.
  * The judge fallback (`judge_rows_for_group`): judge-accepted 189 -> 195, silent 436 -> 426, judge_disagrees
    0 -> 3 (Lakeside, Stapley, Mat-Su Career & Tech: the judge read two schedules), 1 -> excluded_school_type
    (Marshall Early Learning Center). Written bands: 143/160 rebuilt == written before and after, no band moves.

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


def key_of(band, name, roster_recs):
    return resolve_school_identity(name, band, roster_recs or {})[0]


def shape(gk, jk, dkey):
    """Name relation between a group key and a candidate's key (both already grouping keys)."""
    a, b = set(gk.split()), set(jk.split())
    if gk == jk:
        return "same_key", ()
    if dkey and (jk == f"{dkey} {gk}" or gk == f"{dkey} {jk}"):
        return "district_prefix", tuple(sorted(set(dkey.split())))
    if a and b and (a < b or b < a):
        return "token_subset", tuple(sorted(a ^ b))
    if len(gk.split()) > 1 and "".join(t[0] for t in gk.split()) == jk.replace(" ", "") or \
            len(jk.split()) > 1 and "".join(t[0] for t in jk.split()) == gk.replace(" ", ""):
        return "acronym", ()
    if a & b:
        return "token_overlap", tuple(sorted(a ^ b))
    return "unrelated", ()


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
        b = r.get("grade_level")
        p = pair(r)
        if b not in AGG.BANDS or p is None:
            continue
        out.append((b, key_of(b, r.get("school_name"), rr), r.get("school_name"), p))
    return out


def population():
    S = J23.load()
    docs = [d for d in S["docs"] if d["run_kind"] == "production" and d["file"] not in S["replayed_sources"]]
    out = []
    for d in sorted(docs, key=lambda x: (x["file"], x["doc"].get("district_id"))):
        doc = d["doc"]
        reps = doc.get("reps") or []
        ctx = S7R.consensus_context_for_district(doc.get("district_id"), RE._labels_for_recs([r.get("rec_key") for r in reps]))
        for i, rep in enumerate(reps):
            out.append({"file": d["file"], "district": doc.get("district_id"), "dname": doc.get("name") or "",
                        "idx": i, "rep": rep, "ctx": ctx})
    return out


def eligible(voters, rctx):
    _, unres = AGG.consensus_school_facts(voters, None, context=rctx)
    return [u for u in unres if u.get("reason") is None and u.get("starts") is not None]


def c1(P):
    print("== C1: judge-silent groups on reps where the judge returned rows — the judge's rows vs the group ==")
    tab, extra, orphan_tab, ex = Counter(), Counter(), Counter(), defaultdict(list)
    n_groups = n_any = 0
    for p in P:
        rep = p["rep"]
        voters, judge, rctx = rep_rows(rep, p["ctx"])
        if not judge or not any(judge.values()):
            continue
        acc_keys = {(f["band"], norm_school(f["school"])) for f in rep.get("accepted") or []}
        un_keys = {(u["band"], norm_school(u["school"])) for u in rep.get("unresolved") or [] if not u.get("reason")}
        vk = defaultdict(set)
        for m, rows in voters.items():
            for b, k, _, _ in keyed(rows, rctx):
                vk[(b, k)].add(m)
        jrows = [x for rows in judge.values() for x in keyed(rows, rctx)]
        dkey = norm_school(p["dname"]) if p["dname"] else ""
        for u in eligible(voters, rctx):
            g = (u["band"], norm_school(u["school"]))
            if g in acc_keys or g not in un_keys:
                continue          # judge accepted it (or implausible / moved): not silent
            n_groups += 1
            vpairs = [pair({"start_time": u["starts"][m], "end_time": (u.get("ends") or {}).get(m)})
                      for m in sorted(u["starts"])]
            found = []
            for b, k, raw, jp in jrows:
                tm = b == g[0] and any(pmatch(jp, v) for v in vpairs)
                sh, ext = shape(g[1], k, dkey)
                if sh == "same_key":
                    sh = "same_key_other_band" if b != g[0] else "same_key_same_band?!"
                if not tm and sh in ("unrelated",):
                    continue
                if b != g[0] and sh != "same_key_other_band":
                    continue
                orphan = (b, k) not in vk
                found.append((sh, tm, orphan, ext, raw, k, jp))
            if not found:
                tab[("no_counterpart", "-", "-")] += 1
                continue
            n_any += 1
            # one classification per group: prefer a time-matching orphan, then any time match, then name only
            found.sort(key=lambda f: (not (f[1] and f[2]), not f[1], f[0]))
            sh, tm, orphan, ext, raw, k, jp = found[0]
            tab[(sh, "time_match" if tm else "times_differ", "orphan" if orphan else "other_group")] += 1
            if sh == "token_subset":
                extra[ext] += 1
            orphan_tab[(sh, len(found))] += 1
            ex[(sh, tm, orphan)].append(f"{p['district']} {g[0]}: group '{g[1]}' <- judge '{raw}' [{k}] {jp} voters={vpairs}")
    print(f"  judge-silent groups on reps with judge rows = {n_groups}; with a candidate judge row = {n_any}")
    if not n_groups:
        print(f"  {NOTHING}")
        return {}
    print(f"  {'shape':<22}{'times':<14}{'judge key':<13}{'groups':>7}")
    for k in sorted(tab, key=lambda k: (-tab[k], k)):
        print(f"  {k[0]:<22}{k[1]:<14}{k[2]:<13}{tab[k]:>7}")
    print("  token_subset extra words (symmetric difference):")
    for k, n in extra.most_common(25):
        print(f"    {n:>4}  {' '.join(k)}")
    print("  examples (up to 6 per shape x time x orphan):")
    for k in sorted(ex, key=str):
        tm, og = "time_match" if k[1] else "times_differ", "orphan" if k[2] else "other_group"
        print(f"   [{k[0]} / {tm} / {og}] n={len(ex[k])}")
        for s in (ex[k] if k[0] != "unrelated" else ex[k][:6]):
            print(f"      {s}")
    return tab


def c2(P):
    print("\n== C2: voter vs voter — one-voter groups whose partner voter answered under another name ==")
    tab, ex, extra = Counter(), defaultdict(list), Counter()
    n1 = 0
    for p in P:
        voters, _, rctx = rep_rows(p["rep"], p["ctx"])
        if len(voters) < 2:
            continue
        per = {m: keyed(rows, rctx) for m, rows in voters.items()}
        owners = defaultdict(set)
        for m, rows in per.items():
            for b, k, _, _ in rows:
                owners[(b, k)].add(m)
        dkey = norm_school(p["dname"]) if p["dname"] else ""
        seen = set()
        for u in eligible(voters, rctx):
            if len(u["starts"]) != 1:
                continue
            n1 += 1
            m = next(iter(u["starts"]))
            g = (u["band"], norm_school(u["school"]))
            v = pair({"start_time": u["starts"][m], "end_time": (u.get("ends") or {}).get(m)})
            cands = []
            for om, rows in sorted(per.items()):
                if om == m:
                    continue
                for b, k, raw, op in rows:
                    if b != g[0] or owners[(b, k)] != {om} or not pmatch(op, v):
                        continue
                    sh, ext = shape(g[1], k, dkey)
                    cands.append((sh, ext, raw, k, op))
            if not cands:
                continue
            cands.sort(key=lambda c: (c[0] == "unrelated", c[0]))
            sh, ext, raw, k, op = cands[0]
            pk = tuple(sorted([g[1], k]))
            if (p["file"], p["idx"], g[0], pk) in seen:
                continue           # the pair is counted once (it appears from both sides)
            seen.add((p["file"], p["idx"], g[0], pk))
            tab[(sh, len({c[3] for c in cands}) > 1)] += 1
            if sh == "token_subset":
                extra[ext] += 1
            ex[sh].append(f"{p['district']} {g[0]}: '{g[1]}' ({m.split('/')[-1]}) ~ '{raw}' [{k}] {op} vs {v}"
                          + (f"  (+{len(cands) - 1} more candidates)" if len(cands) > 1 else ""))
    print(f"  one-voter-only judge-eligible groups = {n1}; "
          f"time-matched cross-name PAIRS (orphan vs orphan) = {sum(tab.values())}")
    if not n1:
        print(f"  {NOTHING}")
        return tab
    for k in sorted(tab, key=lambda k: (-tab[k], k)):
        print(f"    {k[0]:<22}{'several candidates' if k[1] else 'one candidate':<20}{tab[k]:>6}")
    print("  token_subset extra words:")
    for k, n in extra.most_common(20):
        print(f"    {n:>4}  {' '.join(k)}")
    for k in sorted(ex):
        print(f"   [{k}] n={len(ex[k])}")
        for s in (ex[k] if k != "unrelated" else ex[k][:8]):
            print(f"      {s}")
    return tab


def c3(P):
    print("\n== C3: the CURRENT code's full re-run vs the stored receipt (production, current population) ==")
    if not P:
        print(f"  {NOTHING}")
        return {}
    st = Counter()
    pairs_new = []
    for p in P:
        rep = p["rep"]
        voters, judge, rctx = rep_rows(p["rep"], p["ctx"])
        acc, un = AGG.consensus_school_facts(voters, judge or None, context=rctx)
        if judge:
            out = {(f["band"], f["school"]): "judge-accepted" for f in acc if f["method"] == "judge"}
            out.update({(u["band"], u["school"]): (u.get("reason") or "judge silent") for u in un})
            for u in eligible(voters, rctx):
                st["eligible -> " + out.get((u["band"], u["school"]), "other")] += 1
        sacc = {(f["band"], norm_school(f["school"])): f for f in rep.get("accepted") or []}
        racc = {(f["band"], norm_school(f["school"])): f for f in acc}
        st["stored judge-accepted"] += sum(f.get("method") == "judge" for f in sacc.values())
        st["re-run judge-accepted"] += sum(f.get("method") == "judge" for f in racc.values())
        st["stored unresolved (no reason)"] += sum(not u.get("reason") for u in rep.get("unresolved") or [])
        st["re-run unresolved (no reason)"] += sum(not u.get("reason") for u in un)
        for u in un:
            if u.get("reason") == "judge_disagrees":
                st["re-run unresolved judge_disagrees"] += 1
                pairs_new.append((p["district"], u["band"], u["school"], "JUDGE_DISAGREES", "-", "-"))
        for k in sorted(set(sacc) | set(racc)):
            a, b = sacc.get(k), racc.get(k)
            if a and not b:
                st["facts LOST vs stored"] += 1
            elif b and not a:
                st["facts NEW vs stored"] += 1
                if b.get("method") == "judge":
                    st["  of which method=judge"] += 1
                    pairs_new.append((p["district"], k[0], k[1], b.get("judge_school"), b["start"], b["end"]))
            elif (a["start"], a["end"]) != (b["start"], b["end"]):
                st["facts whose value changed vs stored"] += 1
    for k in ("stored judge-accepted", "re-run judge-accepted", "stored unresolved (no reason)",
              "re-run unresolved (no reason)", "re-run unresolved judge_disagrees", "facts NEW vs stored",
              "  of which method=judge", "facts LOST vs stored", "facts whose value changed vs stored"):
        print(f"  {k:<40}{st[k]:>6}")
    print("  judge-eligible groups on reps where the judge was called, outcome under the current code:")
    for k in sorted(k for k in st if k.startswith("eligible -> ")):
        print(f"    {k[12:]:<38}{st[k]:>6}")
    print("  (NEW/LOST/changed include the live-roster drift of #1141 — compare a pre-fix run to separate it)")
    if pairs_new:
        print("  newly accepted judge facts (group key <- judge's own name), for inspection by eye:")
        for x in sorted(pairs_new, key=lambda x: tuple(map(str, x))):
            print(f"    {x[0]} {x[1]}: '{x[2]}' <- {x[3]!r} {x[4]}-{x[5]}")
    return st


def c4():
    print("\n== C4: written bands replayed with the CURRENT code (replay-floor C1 path) ==")
    RF = _import("stage5_replay_floor_measure", "2026-12-03-stage5-replay-floor-measure.py")
    with contextlib.redirect_stdout(io.StringIO()):
        units, by_d, _ = RF.load_reference()
        with RF.gdb.get_engine().connect() as c:
            DS = {did: RF.District(c, did, us[0]["T"]) for did, us in sorted(by_d.items())}
        vals = {}
        for did, D in DS.items():
            bv = RF.band_values(RF.assemble(D, RF.rebuilt_rows(D, "dispatch")[0]))
            vals.update({(did, b): bv.get(b) for b in AGG.BANDS})
    if not units:
        print(f"  {NOTHING}: no written units")
        return None
    exact = 0
    for u in sorted(units, key=lambda u: (u["did"], u["band"])):
        got = vals.get((u["did"], u["band"]))
        exact += got == u["written"]
        mark = "" if got == u["written"] else "  <-- differs"
        print(f"  {u['did']} {u['band']:<11} written={u['written']} rebuilt={got}{mark}")
    print(f"  rebuilt == written: {exact}/{len(units)}")
    return exact, len(units)


def main():
    P = population()
    print(f"production reps (not superseded by a replay) = {len(P)}; TOL=+/-{TOL}\n")
    t1 = c1(P)
    t2 = c2(P)
    st = c3(P)
    w = c4()
    print("\n== VERDICT ==")
    if not P or not (t1 or t2):
        print(f"  {NOTHING}")
        return
    subset_tm = sum(n for k, n in t1.items() if k[0] == "token_subset" and k[1] == "time_match" and k[2] == "orphan")
    unrel_tm = sum(n for k, n in t1.items() if k[0] == "unrelated" and k[1] == "time_match")
    print(f"  judge: token_subset + time match + orphan judge key = {subset_tm}; unrelated-name time matches = {unrel_tm}; "
          f"voter-voter time-matched orphan pairs = {sum(t2.values())} "
          f"(token_subset {sum(n for k, n in t2.items() if k[0] == 'token_subset')}, unrelated "
          f"{sum(n for k, n in t2.items() if k[0] == 'unrelated')})")
    if st:
        print(f"  current code: judge-accepted {st['re-run judge-accepted']} (stored {st['stored judge-accepted']}); "
              f"new facts {st['facts NEW vs stored']}, lost {st['facts LOST vs stored']}, "
              f"changed {st['facts whose value changed vs stored']}")
    if w:
        print(f"  written bands reproduced by the current code: {w[0]}/{w[1]}")


if __name__ == "__main__":
    main()
