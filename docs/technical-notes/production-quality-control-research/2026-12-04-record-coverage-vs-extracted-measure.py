#!/usr/bin/env python3
"""Does the FREE per-record roster coverage (the set of roster schools a record's text names) predict what
Stage 7 actually extracted from it? If yes, Stage 6 can dispatch on coverage with no paid "list the schools" step.

READ-ONLY, ZERO SPEND. SELECTs only (connections rolled back); no network, no model call, no file written.
Data is resolved through `common/paths.py` (set `LCT_DATA_ROOT` to the main checkout's `data/` from a worktree).

Population: every representation (rec_key, file) that a PRODUCTION Stage 7 run received and whose receipt
carries voter calls, accepted facts or unresolved groups. A representation re-extracted by several runs is ONE
unit: EXTRACTED / RETURNED are the UNION over its runs (so no unit is counted twice in a Wilson interval).

Definitions
  NAMED      roster schools whose normalised name occurs in the text Stage 5 scored for the RECORD. Same
             primitives as `build_signals.compute_signals` (#826): `school_match.roster_match_keys` over the
             district's `discovery.json` schools + district name, `build_signals.text_bases(...)["all_text"]`,
             `school_match.norm_document`, substring test. TEXT USED: the RECORD-level `all_text` (all of the
             record's representations together), because that is what the stored count scored — a per-file
             variant would be an approximation with no stored signal to check against. A representation's own
             text is a SUBSET of it, so NAMED here is an UPPER bound on what that one file names.
  EXTRACTED  roster schools with an ACCEPTED fact from the representation. Identity = the roster `school_id`
             via `school_match.resolve_school_identity` over `stage7_run.consensus_context_for_district`
             roster_recs (the resolver `consensus_school_facts` groups with). An accepted fact whose
             (name, band) does not resolve to exactly one roster school is OFF-ROSTER (reported apart, never a
             miss: it cannot be in NAMED by construction).
  RETURNED   roster schools any VOTER returned a row for (accepted or not), same identity function.
  NAMED id   a NAMED key maps to the roster school_ids whose `norm_school(name)` equals it (roster_recs);
             a key with no roster_recs match keeps its own key as identity.
  Bands      NAMED bands = union of the discovery `bands` of the NAMED keys (the Stage-1 slot spine, as the
             sibling scripts); EXTRACTED bands = the `band` of each accepted fact.

Check-map (each: what it measures -> what result FALSIFIES the "free names predict extraction" hypothesis)
  S0  SELF-CHECK (not skippable): len(re-derived NAMED) == stored `roster_school_names_hit`, per record, over
      the records of the population. ANY systematic mismatch (> 2% of records with a derivable basis, or a
      one-directional skew) fails the self-check and every NAMED-based number below is void.
  S1  school level: P(extracted school in NAMED); P(named school in EXTRACTED); P(named school in RETURNED).
      Falsified if the first is well below ~1 (council extracts schools the text never names) or the second is
      so low that dispatching on names would mostly send pages with no times for the named schools.
  S2  band level: share NAMED bands ⊇ EXTRACTED bands; share equal; pooled bands NAMED-not-EXTRACTED and
      EXTRACTED-not-NAMED. Falsified if the superset share is low (names miss bands that were extracted).
  S3  blind population: reps with >= 1 accepted fact and NAMED empty — count, share, split, <= 15 examples.
      Falsified if it is a large share of the productive reps.
  S4  extracted facts that resolve to no roster school (degenerate / off-roster): counted, not a miss.
  VERDICT is a function of the measured counts; NOTHING MEASURED when the population is empty.

Caveats (printed again in the output)
  * Naming a school is NOT carrying its times: S1's "named -> extracted" is a rate over named schools and
    the upper bound on usefulness of a coverage-only dispatch, not a promise that the times are present.
  * EXTRACTED depends on the council that ran (model composition, judge use, band-grain context) and on the
    consensus rule; a school the council missed is not proof the page lacks it. Treat EXTRACTED as a LOWER
    bound on what the text carries and NAMED as an upper bound on what a page can be said to cover.
  * Representations are clustered inside records and districts; pooled Wilson intervals treat the units as
    independent and are therefore narrower than the truth. Label class is the LIVE label.
  * The hit rule is a normalised SUBSTRING test: 'Lincoln Elementary' inside 'Lincoln Elementary-Middle'
    counts, and so does any key that is a substring of another school's name (over-naming).

Usage:  LCT_DATA_ROOT=<main checkout>/data PYTHONPATH=. python3 \
          docs/technical-notes/production-quality-control-research/2026-12-04-record-coverage-vs-extracted-measure.py
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

NOTHING = "NOTHING MEASURED"
HERE = pathlib.Path(__file__).resolve()


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.with_name(fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DS = _import("dispatch_page_scope_measure", "2026-12-04-dispatch-page-scope-measure.py")
wilson, pct = DS.wilson, DS.pct
SELF_CHECK_MAX_MISMATCH = 0.02


def load_units():
    """Receipt reps merged per (did, rec_key, file) + the record-level NAMED re-derivation."""
    eng = gdb.get_engine()
    with eng.connect() as c:
        exts = [dict(r._mapping) for r in c.execute(text(
            "select extraction_id, district_id, handoff_hash, receipt_path from extraction "
            "where run_kind = 'production' order by extraction_id")).all()]
        ddirs = dict(c.execute(text("select district_id, district_dir from district order by 1")).all())
        labels = dict(c.execute(text("select rec_key, primary_label from label order by 1")).all())
        rsig = {r[0]: (json.loads(r[1] or "{}"), json.loads(r[2] or "[]"), r[3])
                for r in c.execute(text("select rec_key, signals_json, intended_schools_json, district_id "
                                        "from record order by 1"))}
        nchars = {(r[0], r[1]): r[2] for r in c.execute(text(
            "select rec_key, filename, n_chars from representation order by 1, 2"))}
        c.rollback()
    L = {"exts": exts, "labels": labels, "rsig": rsig, "nchars": nchars}
    runs, rmiss = DS.load_reps(L)
    nruns = len(runs)
    units = {}
    for r in runs:
        u = units.setdefault((r["did"], r["rec_key"], r["file"]), {
            "did": r["did"], "rec_key": r["rec_key"], "file": r["file"], "kinds": set(), "acc": [], "unres": [],
            "voter": [], "runs": 0, "lc": r["lc"], "nchars": r["nchars"]})
        u["runs"] += 1
        u["kinds"].add(r["kind"])
    # voter rows + accepted/unresolved come from the same receipts; DS.load_reps drops the voter facts, so
    # re-read them (same file, same traversal) rather than widening the sibling's structure.
    for e in exts:
        f = DS.EXTRACTIONS_DIR / pathlib.Path(e["receipt_path"] or "").name
        if not e["receipt_path"] or not f.exists():
            continue
        for r in (json.loads(f.read_text()).get("district") or {}).get("reps") or []:
            u = units.get((e["district_id"], r["rec_key"], r.get("file")))
            if u is None:
                continue
            for cl in r.get("calls") or []:
                if cl.get("role") == "voter":
                    u["voter"] += [(fa.get("school_name") or fa.get("school") or "", fa.get("grade_level"))
                                   for fa in cl.get("facts") or []]
            u["acc"] += [(a.get("school"), a.get("band")) for a in r.get("accepted") or []]
            u["unres"] += [(a.get("school"), a.get("band")) for a in r.get("unresolved") or []]
    nunits_all = len(units)
    for u in units.values():
        u["acc"] = sorted(set(u["acc"]), key=str)
    units = {k: u for k, u in units.items() if u["voter"] or u["acc"] or u["unres"]}
    # record-level NAMED
    rec_hits, selfchk = {}, Counter()
    by_did = defaultdict(set)
    for (did, rk, _), u in units.items():
        by_did[did].add(rk)
    kb_cache, spine_cache = {}, {}
    for did in sorted(by_did):
        ddir = ddirs.get(did)
        keys, kb = DS.roster_of(ddir) if ddir else (None, {})
        kb_cache[did] = kb
        spine = DS.quiet(S7R.consensus_context_for_district, did, {}).get("roster_recs") or {}
        dname = None
        if ddir and (paths.RAW_CAPTURES / ddir / "discovery.json").exists():
            dname = json.loads((paths.RAW_CAPTURES / ddir / "discovery.json").read_text()).get("name")
        skeys = SM.roster_match_keys([r.get("name") or "" for recs in spine.values() for r in recs], dname)
        skb = defaultdict(set)
        for b, recs in spine.items():
            for r in recs:
                skb[SM.norm_school(r.get("name"))].add(b)
        spine_cache[did] = (skeys, {k: skb.get(k, set()) for k in skeys}, len(keys or []))
        pj = paths.RAW_CAPTURES / ddir / "processed.json" if ddir else None
        processed = {r["hash"]: r for r in json.loads(pj.read_text())} if pj and pj.exists() else {}
        for rk in sorted(by_did[did]):
            stored = (rsig.get(rk, ({}, [], None))[0] or {}).get("roster_school_names_hit")
            hits = DS.rederive_hits(ddir, rk.split(":", 1)[1], keys, processed) if keys is not None else None
            if hits is None:
                selfchk["no basis (discovery/processed missing)"] += 1
            elif stored is None:
                selfchk["no stored signal (not checkable)"] += 1
            elif len(hits) == stored:
                selfchk["agree"] += 1
            else:
                selfchk["mismatch: derived > stored" if len(hits) > stored else "mismatch: derived < stored"] += 1
            shits = DS.rederive_hits(ddir, rk.split(":", 1)[1], spine_cache[did][0], processed) \
                if ddir and spine_cache[did][0] else None
            fhits = rederive_full(ddir, rk.split(":", 1)[1], keys, processed) if keys is not None else None
            sfhits = rederive_full(ddir, rk.split(":", 1)[1], spine_cache[did][0], processed) \
                if ddir and spine_cache[did][0] else None
            rec_hits[rk] = {"fhits": fhits, "sfhits": sfhits, "shits": shits, "hits": hits, "stored": stored,
                            "ok": hits is not None and (stored is None or len(hits) == stored),
                            "checked": hits is not None and stored is not None,
                            "handbook": bool((rsig.get(rk, ({}, [], None))[0] or {}).get("is_handbook"))}
    return units, rec_hits, selfchk, kb_cache, spine_cache, rmiss, (nruns, nunits_all)


def rederive_full(ddir, h, keys, processed):
    """Same substring test, but over `text_bases(...)["full_all"]` — the union of EVERY usable representation's
    text INCLUDING header/nav/footer chrome — instead of the de-chromed `all_text` Stage 5 scores. Not the
    stored signal's basis: a variant that asks whether the school names the council saw live in the chrome."""
    prec = processed.get(h)
    if prec is None:
        return None
    rdir = paths.RAW_CAPTURES / ddir / "captures" / h
    mp = rdir / "page.main.txt"
    main_text = mp.read_text(errors="replace") if mp.exists() else None
    basis = SM.norm_document(DS.BS.text_bases(rdir, prec.get("texts", []), main_text)["full_all"])
    return sorted(rn for rn in keys if rn and rn in basis)


def make_ident(rr_cache):
    def rr(did):
        if did not in rr_cache:
            rr_cache[did] = DS.quiet(S7R.consensus_context_for_district, did, {}).get("roster_recs") or {}
        return rr_cache[did]

    def ident(did, name, band):
        """roster school_id the production resolver gives (name, band), else None (off-roster / ambiguous)."""
        if not name or not rr(did):
            return None
        _, info = SM.resolve_school_identity(name, band, rr(did))
        if info and info.get("rule") != "ambiguous" and info.get("school_id"):
            return info["school_id"]
        return None

    def named_ids(did, key):
        ids = {r["school_id"] for recs in rr(did).values() for r in recs
               if r.get("school_id") and SM.norm_school(r.get("name")) == key}
        return ids or {"key:" + key}
    return ident, named_ids


def row(label, k, n):
    return f"    {label:<58}{k:>6}/{n:<6} {wilson(k, n)}"


def main():
    units, rec_hits, selfchk, kb_cache, spine_cache, rmiss, (nruns, nall) = load_units()
    print(f"DATA_ROOT={'default' if paths.data_root_is_default() else 'LCT_DATA_ROOT'}; representation units="
          f"{len(units)}; districts={len({u['did'] for u in units.values()})}; records={len(rec_hits)}; "
          f"(rep-runs in receipts={nruns}, distinct reps={nall}, dropped for having no voter/accepted/unresolved rows={nall - len(units)}); "
          f"production receipts missing={rmiss}")
    if not units:
        print(NOTHING)
        return
    print("\n== S0 SELF-CHECK: re-derived len(NAMED) vs stored roster_school_names_hit (per record) ==")
    for k, n in sorted(selfchk.items()):
        print(f"    {k:<58}{n:>6}")
    chk = selfchk["agree"] + selfchk["mismatch: derived > stored"] + selfchk["mismatch: derived < stored"]
    bad = chk - selfchk["agree"]
    if not chk:
        print(f"  {NOTHING} for the self-check: no record had both a derivable basis and a stored signal -> "
              f"every NAMED number is VOID")
        return
    skew = abs(selfchk["mismatch: derived > stored"] - selfchk["mismatch: derived < stored"])
    passed = bad / chk <= SELF_CHECK_MAX_MISMATCH and skew <= max(1, bad // 2) if bad else True
    print(f"  mismatches {wilson(bad, chk)}; verdict: {'PASS' if passed else 'FAIL (systematic) - NAMED numbers void'}")
    if not passed:
        return

    ident, named_ids = make_ident({})
    analyse("DISC = production roster (discovery.json schools; the stored signal's own roster; SELF-CHECKED)",
            units, rec_hits, lambda d: kb_cache[d], "hits", ident, named_ids)
    sp_sizes = [(len(v[0]), v[2]) for v in spine_cache.values()]
    print(f"\n  roster sizes per district: slot-spine keys vs discovery.json keys: spine total "
          f"{sum(a for a, _ in sp_sizes)}, discovery total {sum(b for _, b in sp_sizes)}; districts where the spine "
          f"has MORE keys: {sum(1 for a, b in sp_sizes if a > b)} of {len(sp_sizes)}")
    analyse("SPINE = same primitives, keys from the Stage-1 slot spine the council resolves against "
            "(NO stored signal exists for this roster, so it is NOT self-checkable)",
            units, rec_hits, lambda d: spine_cache[d][1], "shits", ident, named_ids, verbose=False)
    analyse("DISC-FULL = discovery.json roster, but over full_all (every usable rep INCLUDING header/nav/footer "
            "chrome) instead of Stage 5's de-chromed all_text; not the stored signal's basis",
            units, rec_hits, lambda d: kb_cache[d], "fhits", ident, named_ids, verbose=False)
    analyse("SPINE-FULL = slot-spine roster AND full_all text: the most generous names-only coverage this "
            "script can build (a recall CEILING for a free names rule; over-naming risk highest)",
            units, rec_hits, lambda d: spine_cache[d][1], "sfhits", ident, named_ids, verbose=True)


def analyse(tag, units, rec_hits, kb_of, hitkey, ident, named_ids, verbose=True):
    print(f"\n\n########## NAMED VARIANT: {tag} ##########")
    P = []
    for u in units.values():
        rh = rec_hits.get(u["rec_key"])
        if not rh or not rh["ok"] or rh[hitkey] is None:
            continue
        did = u["did"]
        kb = kb_of(did)
        named_keys = rh[hitkey]
        n_ids = set().union(*(named_ids(did, k) for k in named_keys)) if named_keys else set()
        n_bands = {b for k in named_keys for b in kb.get(k, ())}
        e_ids, e_bands, off, off_empty = set(), set(), 0, 0
        acc_names = []
        for s, b in u["acc"]:
            if b:
                e_bands.add(b)
            sid = ident(did, s, b)
            acc_names.append(s)
            if sid:
                e_ids.add(sid)
            else:
                off += 1
                off_empty += 0 if s else 1
        r_ids = {sid for sid in (ident(did, n, b) for n, b in u["voter"]) if sid}
        lc = u["lc"]
        P.append({**u, "n_ids": n_ids, "n_bands": n_bands, "e_ids": e_ids, "e_bands": e_bands, "off": off, "off_empty": off_empty,
                  "r_ids": r_ids, "n_acc": len(u["acc"]), "acc_names": sorted({x for x in acc_names if x}),
                  "kind": "image" if "image" in u["kinds"] else ("text" if u["kinds"] else "?"),
                  "kinds": "/".join(sorted(u["kinds"])), "handbook": rh["handbook"], "stored": rh["stored"]})
    skipped = len(units) - len(P)
    print(f"\n  [{tag}] units with a NAMED set: {len(P)} of {len(units)} (excluded: record basis missing or "
          f"re-derivation disagreed: {skipped}); kinds seen: "
          f"{dict(sorted(Counter(u['kinds'] for u in P).items()))}")
    if not P:
        print(NOTHING)
        return
    print("  CAVEATS: naming a school is not carrying its times (S1 'named->extracted' is the ceiling on a "
          "names-only dispatch's yield); EXTRACTED depends on the council that ran, so it is a LOWER bound on "
          "what the text carries; NAMED is the record-level text (an UPPER bound for any one file); Wilson "
          "intervals ignore clustering and are optimistic.")

    def strata():
        yield "ALL", lambda p: True
        if not verbose:
            return
        yield "kind=text", lambda p: p["kind"] == "text"
        yield "kind=image", lambda p: p["kind"] == "image"
        for c in DS.LCLASSES:
            yield f"label={c}", (lambda c: lambda p: p["lc"] == c)(c)
        yield "handbook (signals.is_handbook)", lambda p: p["handbook"]
        yield "extracted schools = 1", lambda p: len(p["e_ids"]) == 1
        yield "extracted schools >= 2", lambda p: len(p["e_ids"]) >= 2

    print("\n== S1 school level (pooled over units; school identity = roster school_id) ==")
    s1 = {}
    for name, f in strata():
        xs = [p for p in P if f(p)]
        if not xs:
            print(f"  [{name}] {NOTHING}")
            continue
        e = sum(len(p["e_ids"]) for p in xs)
        e_in = sum(len(p["e_ids"] & p["n_ids"]) for p in xs)
        n = sum(len(p["n_ids"]) for p in xs)
        n_e = sum(len(p["n_ids"] & p["e_ids"]) for p in xs)
        n_r = sum(len(p["n_ids"] & (p["r_ids"] | p["e_ids"])) for p in xs)
        s1[name] = (len(xs), e, e_in, n, n_e, n_r)
        print(f"  [{name}] units={len(xs)}")
        print(row("EXTRACTED schools that are in NAMED", e_in, e) if e else f"    EXTRACTED in NAMED: {NOTHING}")
        print(row("NAMED schools that are in EXTRACTED", n_e, n) if n else f"    NAMED in EXTRACTED: {NOTHING}")
        print(row("NAMED schools that are in RETURNED (voter row)", n_r, n) if n else f"    NAMED in RETURNED: {NOTHING}")

    print("\n== S2 band level (units with >= 1 accepted fact) ==")
    s2 = {}
    for name, f in strata():
        xs = [p for p in P if f(p) and p["e_bands"]]
        if not xs:
            print(f"  [{name}] {NOTHING}")
            continue
        sup = sum(p["e_bands"] <= p["n_bands"] for p in xs)
        eq = sum(p["e_bands"] == p["n_bands"] for p in xs)
        n_not_e = sum(len(p["n_bands"] - p["e_bands"]) for p in xs)
        e_not_n = sum(len(p["e_bands"] - p["n_bands"]) for p in xs)
        s2[name] = (len(xs), sup, eq, n_not_e, e_not_n)
        print(f"  [{name}] units={len(xs)}")
        print(row("NAMED bands ⊇ EXTRACTED bands", sup, len(xs)))
        print(row("NAMED bands == EXTRACTED bands", eq, len(xs)))
        print(f"    bands NAMED but not EXTRACTED: {n_not_e}; EXTRACTED but not NAMED: {e_not_n} "
              f"(over {sum(len(p['e_bands']) for p in xs)} extracted band-slots, "
              f"{sum(len(p['n_bands']) for p in xs)} named band-slots)")

    prod = [p for p in P if p["n_acc"]]
    blind = [p for p in prod if not p["n_ids"]]
    print("\n== S3 blind population: >= 1 accepted fact and NAMED empty ==")
    if not prod:
        print(f"  {NOTHING}")
    else:
        print(row("blind / productive units", len(blind), len(prod)))
        print(f"    split by kind: {dict(sorted(Counter(p['kind'] for p in blind).items()))}  "
              f"(productive: {dict(sorted(Counter(p['kind'] for p in prod).items()))})")
        print(f"    split by label class: {dict(sorted(Counter(p['lc'] for p in blind).items()))}  "
              f"(productive: {dict(sorted(Counter(p['lc'] for p in prod).items()))})")
        print(f"    handbook: {sum(p['handbook'] for p in blind)} blind of {sum(p['handbook'] for p in prod)} productive")
        print("    examples (district, rec_key, label, kind, chars, accepted schools):")
        for p in ([] if not verbose else sorted(blind, key=lambda p: (p["did"], p["rec_key"], p["file"] or ""))[:15]):
            lab = DS.lclass(None) if False else None
            print(f"      {p['did']} {p['rec_key']} [{p['lc']}] {p['kind']} chars={p['nchars']} "
                  f"file={p['file']} extracted={p['acc_names'][:6]}")

    print("\n== S4 accepted facts that resolve to no roster school (off-roster / degenerate / ambiguous) ==")
    acc_all = sum(p["n_acc"] for p in P)
    off_all = sum(p["off"] for p in P)
    if not acc_all:
        print(f"  {NOTHING}")
    else:
        print(row("accepted (school, band) facts off-roster", off_all, acc_all))
        print(f"    of those, EMPTY school name (band-level / district-wide fact): "
              f"{sum(p['off_empty'] for p in P)}; named but not resolving to a roster school "
              f"(district name, off-roster, degenerate, ambiguous): {off_all - sum(p['off_empty'] for p in P)}")
        print(f"    units with >= 1 off-roster accepted fact: {sum(1 for p in P if p['off'])} of {len(prod)} productive; "
              f"units whose ONLY accepted facts are off-roster: {sum(1 for p in prod if p['off'] == p['n_acc'])}")

    print("\n== VERDICT (functions of the counts above; ceilings, not guarantees) ==")
    a = s1.get("ALL")
    if a and a[1]:
        print(f"  extracted schools that were NAMED: {a[2]}/{a[1]} ({pct(a[2], a[1])}); named schools with an accepted "
              f"fact: {a[4]}/{a[3]} ({pct(a[4], a[3])}); with any voter row: {a[5]}/{a[3]} ({pct(a[5], a[3])})")
    else:
        print(f"  school level: {NOTHING}")
    b = s2.get("ALL")
    if b:
        print(f"  bands: NAMED ⊇ EXTRACTED in {b[1]}/{b[0]} ({pct(b[1], b[0])}), equal in {b[2]}/{b[0]} "
              f"({pct(b[2], b[0])}); NAMED-not-EXTRACTED {b[3]}, EXTRACTED-not-NAMED {b[4]}")
    else:
        print(f"  band level: {NOTHING}")
    if prod:
        print(f"  blind: {len(blind)}/{len(prod)} productive units have an empty NAMED set ({pct(len(blind), len(prod))}); "
              f"off-roster accepted facts {off_all}/{acc_all}")


if __name__ == "__main__":
    main()
