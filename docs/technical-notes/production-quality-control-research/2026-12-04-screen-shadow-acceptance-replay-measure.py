#!/usr/bin/env python3
"""Stage 5 refactor P2b (#1134) — acceptance replay of the SHADOW screening council.

What would the screen's keep / reject / hold have done to dispatch, measured from the verdicts the shadow
runner (`process_governance/stage5_screen.py`) has STORED in `screen_verdict`? The screen is not wired
into release yet (P3); this script is how its verdicts are judged before it is.

READ-ONLY, ZERO SPEND, rerunnable, deterministic (every ordering sorted). No paid call, no network, no DB
write (SELECTs only; every connection rolled back), no pipeline stage run, no file written. It reads the
capture files each record's `best_send` resolves to, to recompute the record's CURRENT `send_hash` (set
LCT_DATA_ROOT when running from a checkout without `data/`).

Imports the LIVE production functions (no re-spelling, #879):
  * the active composition ......... `stage5_screen.load_config` (screen_config_id, prompt_version)
  * what the screen reads .......... `stage5_screen.payload_for` + `stage5_screen.send_hash` — a stored
                                     verdict counts only when its send_hash equals the record's CURRENT one
                                     (the runner's own reuse rule); others are reported as stale
  * the records + today's rule ..... `release.load_districts_records`, `release.decide`, `release.TARGET_LABELS`,
                                     `stage7_run.district_dirs`
  * the baseline + band status ..... the sibling `2026-12-04-unresolved-group-band-cost-measure.py`: its
                                     `load()` (written population, the live gate@8 assembly
                                     `closing_argument.load_closing_argument`, REQ-149 `satisfied` = complete),
                                     `assemble`, `band_status`, `all_complete`, `roster_cache` (imported, not
                                     copied). Baseline at 2026-12-04: 35 of 57 written districts have every
                                     served band complete.

THE COUNTERFACTUAL (R2/R3), in this script only: `aggregate.merge_fact_runs` is wrapped for one
`load_closing_argument` call so that stored `school_fact` rows whose `rec_key` the screen would not dispatch
are removed BEFORE the real merge; everything downstream is the production builder. Policy REJECT drops the
records the screen rejects; policy REJECT+HOLD also drops held records (a hold waits for a person, so until
reviewed it is not sent). Facts with no rec_key (human-added) are never dropped. It sees LOSS only: pages the
screen would newly admit (keeps on records today's rule does not send) have no stored facts, and what they
would add is unknown without extraction — they are counted (R1d), not valued.

Check-map
  R0  population: active composition; stored verdict rows; districts with verdicts; current vs stale.
  R1  record level over every district with a current verdict:
      a. keep / reject / hold (+ hold causes); tier A/B records not screenable, by reason
      b. human-labelled records: target-labelled the screen REJECTS (false rejects), non-target-labelled the
         screen KEEPS (false keeps), and labelled records it HOLDS, with Wilson 95%
      c. dispatch transition: today's `decide()` (labels in force) vs the P3 rule with labels hidden
         (keep -> send, reject -> reject, hold -> hold) on records with a current verdict
      d. newly admitted: screen keep on a record today's rule does not send
  R2  written districts (the baseline population): coverage of the records that supplied accepted facts
      (current verdict / out of the screen's scope / NO current verdict). A district is judged only when
      every supplying in-scope record has a current verdict AND at least one supplying record carries one
      (#1272); a district none of whose supplying records the screen decided is reported, separately, as
      NOT MEASURABLE — never as keeping its bands.
  R3  on the judged districts, per policy: bands complete before -> not complete after; districts with
      every served band complete before vs after; every district that loses a band, listed with the bands
      and the rejected/held records that carried them.
  VERDICT: a function of the counts; NOTHING MEASURED when no current verdict exists (the state until the
  owner runs the shadow screen).

Usage:  LCT_DATA_ROOT=<repo>/data PYTHONPATH=. python3 \\
          docs/technical-notes/production-quality-control-research/2026-12-04-screen-shadow-acceptance-replay-measure.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.process_governance import stage5_screen as S5S
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

NOTHING = "NOTHING MEASURED"
HERE = Path(__file__).resolve().parent
POLICIES = (("REJECT", ("reject",)), ("REJECT+HOLD", ("reject", "hold")))


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE / fname)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


UNR = _import("unresolved_group_band_cost_measure", "2026-12-04-unresolved-group-band-cost-measure.py")
wilson = UNR.wilson


# ----------------------------- verdicts -----------------------------
def stored_verdicts(cfg):
    """{rec_key: {send_hash: row}} for the active composition + prompt; None when the table is absent."""
    with gdb.get_engine().connect() as c:
        if c.execute(text("SELECT to_regclass('screen_verdict')")).scalar() is None:
            c.rollback()
            return None
        rows = c.execute(text(
            "SELECT rec_key, send_hash, district_id, final, hold_cause FROM screen_verdict "
            "WHERE screen_config_id = :c AND prompt_version = :p ORDER BY rec_key, send_hash"),
            {"c": cfg["screen_config_id"], "p": cfg["prompt_version"]}).mappings().all()
        c.rollback()
    out = defaultdict(dict)
    for r in rows:
        out[r["rec_key"]][r["send_hash"]] = dict(r)
    return out


def classify_records(dids, verdicts):
    """{rec_key: info} over the canonical records of `dids`: tier, label, today's decision and, for tier
    A/B, the screen status — 'keep'|'reject'|'hold' (current verdict), 'stale' (verdicts exist, none for
    the current text), 'unscreened' (none at all) or 'not_screenable:<reason>'."""
    with gdb.session_scope() as s:
        recs = REL.load_districts_records(s, sorted(dids))
        s.rollback()
    ddirs = R7.district_dirs(sorted(recs))
    info = {}
    for did, rs in sorted(recs.items()):
        for r in rs:
            i = {"did": did, "tier": r.get("tier"), "label": r.get("label"),
                 "today": REL.decide(r)["decision"], "screen": None, "cause": None}
            if r.get("tier") in S5S.TIERS:
                payload, note = S5S.payload_for({**r, "ddir": ddirs.get(did)})
                if payload is None:
                    i["screen"] = f"not_screenable:{note}"
                else:
                    have = verdicts.get(r["rec_key"]) or {}
                    v = have.get(S5S.send_hash(payload))
                    i["screen"] = v["final"] if v else ("stale" if have else "unscreened")
                    i["cause"] = v["hold_cause"] if v else None
            info[r["rec_key"]] = i
    return info


# ----------------------------- the counterfactual -----------------------------
@contextlib.contextmanager
def drop_records(drop):
    """Remove stored facts of `drop` rec_keys before the REAL merge, for one assembly."""
    real = AGG.merge_fact_runs

    def wrapped(facts, *, with_superseded=False):
        return real([f for f in facts if f.get("rec_key") not in drop], with_superseded=with_superseded)

    AGG.merge_fact_runs = wrapped
    try:
        yield
    finally:
        AGG.merge_fact_runs = real


# ----------------------------- checks -----------------------------
def r1(info):
    cur = {rk: i for rk, i in info.items() if i["screen"] in ("keep", "reject", "hold")}
    print("== R1: record level (current verdicts) ==")
    if not cur:
        print(f"  {NOTHING}")
        return cur
    fin = Counter(i["screen"] for i in cur.values())
    print(f"  records with a current verdict={len(cur)}: " + ", ".join(
        f"{k}={fin.get(k, 0)} ({wilson(fin.get(k, 0), len(cur))})" for k in ("keep", "reject", "hold")))
    print(f"  hold causes: {dict(sorted(Counter(i['cause'] for i in cur.values() if i['screen'] == 'hold').items()))}")
    other = Counter(i["screen"] for i in info.values() if i["screen"] and i["screen"] not in fin)
    print(f"  tier A/B without a current verdict: {dict(sorted(other.items()))}")
    lab = {rk: i for rk, i in cur.items() if i["label"]}
    pos = [i for i in lab.values() if i["label"] in REL.TARGET_LABELS]
    neg = [i for i in lab.values() if i["label"] not in REL.TARGET_LABELS]
    print(f"  b. human-labelled with a current verdict={len(lab)} (target {len(pos)}, non-target {len(neg)})")
    if pos:
        print(f"     target-labelled the screen REJECTS (false rejects): "
              f"{wilson(sum(i['screen'] == 'reject' for i in pos), len(pos))}; held: "
              f"{sum(i['screen'] == 'hold' for i in pos)}")
    if neg:
        print(f"     non-target-labelled the screen KEEPS (false keeps): "
              f"{wilson(sum(i['screen'] == 'keep' for i in neg), len(neg))}; held: "
              f"{sum(i['screen'] == 'hold' for i in neg)}")
    p3 = {"keep": "send", "reject": "reject", "hold": "hold"}
    tr = Counter((i["today"], p3[i["screen"]]) for i in cur.values())
    print("  c. dispatch transition today (labels in force) -> P3 rule (labels hidden):")
    for (a, b), n in sorted(tr.items()):
        print(f"     {a:>6} -> {b:<6} {n}")
    new = sorted(rk for rk, i in cur.items() if i["screen"] == "keep" and i["today"] != "send")
    print(f"  d. newly admitted (screen keep, today not sent)={len(new)} — their facts are unknown without "
          f"extraction{': ' + ', '.join(new[:15]) + (' ...' if len(new) > 15 else '') if new else ''}")
    return cur


def judge_districts(written, info):
    """(judged [(row, supplying rec_keys)], partial [did], unmeasurable [did], status Counter). A district
    is judged only when no in-scope supplying record lacks a current verdict AND at least one supplying
    record carries one (#1272) — otherwise nothing measured it and it must not read as keeping its bands."""
    judged, partial, unmeasurable, cov = [], [], [], Counter()
    for r in written:
        sup = sorted({f["rec_key"] for f in r["acc"] if f.get("rec_key")})
        st = [info.get(rk, {}).get("screen") or ("not_canonical" if rk not in info else "out_of_scope(tier C/D)")
              for rk in sup]
        cov.update(x.split(":")[0] for x in st)
        if any(x in ("stale", "unscreened") for x in st):
            partial.append(r["did"])
        elif not any(x in ("keep", "reject", "hold") for x in st):
            unmeasurable.append(r["did"])
        else:
            judged.append((r, sup))
    return judged, partial, unmeasurable, cov


def r2_r3(D, info):
    written = [r for _, r in sorted(D.items()) if r["written"]]
    print("\n== R2: written districts — coverage of the records that supplied accepted facts ==")
    if not written:
        print(f"  {NOTHING}")
        return None
    base_all = sum(UNR.all_complete(r["v"]["base"]["st"]) for r in written)
    print(f"  baseline: written districts={len(written)}; every served band complete={base_all} "
          f"({wilson(base_all, len(written))})")
    judged, partial, unmeasurable, cov = judge_districts(written, info)
    print(f"  supplying records by screen status: {dict(sorted(cov.items()))}")
    print(f"  districts judged (every in-scope supplying record has a current verdict, at least one does)="
          f"{len(judged)}/{len(written)}; partial (a supplying record still lacks one)={len(partial)}; "
          f"NOT MEASURABLE (no supplying record carries a verdict: all out of scope, unscreenable, "
          f"non-canonical or without a rec_key)={len(unmeasurable)}{' ' + str(unmeasurable) if unmeasurable else ''}")
    print("\n== R3: band completeness with the screen's non-dispatched records removed (stored facts) ==")
    if not judged:
        print(f"  {NOTHING}")
        return None
    out = {}
    with UNR.roster_cache(), gdb.get_engine().connect() as c:
        for name, finals in POLICIES:
            before = sum(UNR.all_complete(r["v"]["base"]["st"]) for r, _ in judged)
            after, lost_bands, lost = 0, 0, []
            for r, sup in judged:
                drop = frozenset(rk for rk in sup if info.get(rk, {}).get("screen") in finals)
                if drop:
                    with drop_records(drop):
                        ca, _ = UNR.assemble(c, r["did"])
                    st = UNR.band_status(ca)
                else:
                    st = r["v"]["base"]["st"]
                after += UNR.all_complete(st)
                gone = sorted(b for b, s in r["v"]["base"]["st"].items() if s == "complete" and st.get(b) != "complete")
                lost_bands += len(gone)
                if gone:
                    lost.append((r["did"], gone, sorted(drop)))
            n = len(judged)
            print(f"  [{name}] districts judged={n}; every served band complete: before={before} ({wilson(before, n)}) "
                  f"after={after} ({wilson(after, n)}); complete bands lost={lost_bands}; districts losing a band={len(lost)}")
            for did, gone, drop in lost:
                print(f"     {did}: lost {gone}; records not dispatched: {', '.join(drop)}")
            out[name] = (n, before, after, lost_bands, len(lost))
    return out


def main():
    cfg = S5S.load_config()
    verdicts = stored_verdicts(cfg)
    n_rows = sum(len(v) for v in (verdicts or {}).values())
    print(f"== R0: composition {cfg['screen_config_id']} prompt {cfg['prompt_version']}; voters {cfg['voters']}; "
          f"stored verdict rows={'(table absent)' if verdicts is None else n_rows}")
    with contextlib.redirect_stdout(sys.stderr):
        D, written, _no_fact = UNR.load()
    print(f"   baseline population: written to lct_db={len(written)}; written with production facts="
          f"{sum(r['written'] for r in D.values())}; all-served-bands-complete="
          f"{sum(UNR.all_complete(r['v']['base']['st']) for r in D.values() if r['written'])}")
    if not n_rows:
        print(f"\n== VERDICT ==\n  {NOTHING}: no screen_verdict rows for this composition and prompt — run the "
              f"shadow screen (python3 -m infrastructure.acquisition.process_governance.stage5_screen --spend) first")
        return
    vdids = {row["district_id"] for hs in verdicts.values() for row in hs.values()}
    info = classify_records(vdids | {r["did"] for r in D.values() if r["written"]}, verdicts)
    print(f"   districts with verdicts={len(vdids)}\n")
    cur = r1(info)
    res = r2_r3(D, info)
    print("\n== VERDICT ==")
    if not cur:
        print(f"  {NOTHING}: verdicts are stored but none matches a record's current text (all stale)")
        return
    if not res:
        print(f"  MEASURED at record level only ({len(cur)} records); band level {NOTHING} — no written district "
              f"has a current verdict on every supplying record")
        return
    for name, (n, before, after, lost_bands, lost_d) in res.items():
        print(f"  [{name}] {after}/{n} judged written districts keep every served band complete (before: {before}); "
              f"{lost_d} district(s) lose {lost_bands} complete band(s). The bar is the owner's (plan: OPEN until this "
              f"replay); a lost band is listed above, never silent.")


if __name__ == "__main__":
    main()
