#!/usr/bin/env python3
"""Does the FREE per-record roster coverage (the set of roster schools a record's text names) predict what
Stage 7 actually extracted from it? If yes, Stage 6 can dispatch on coverage with no paid "list the schools" step.

READ-ONLY, ZERO SPEND. SELECTs only (connections rolled back); no network, no model call, no file written.
Data is resolved through `common/paths.py` (set `LCT_DATA_ROOT` to the main checkout's `data/` from a worktree).

Population: every representation (rec_key, file) that a PRODUCTION Stage 7 run received and whose receipt
carries voter calls, accepted facts or unresolved groups. A representation re-extracted by several runs is ONE
unit: EXTRACTED / RETURNED are the UNION over its runs (so no unit is counted twice in a Wilson interval).
ONE MATCHED POPULATION serves all six variants (a unit derivable under every variant); units outside it are
counted by reason, and the zero-roster-key districts (stratum A) and the productive units whose only accepted
facts are off-roster (stratum B) are reported as their own strata, never counted as blind.

Definitions
  NAMED      roster schools whose normalised name occurs in a text, by the same primitives as
             `build_signals.compute_signals` (#826): `school_match.roster_match_keys`, `school_match.norm_document`,
             substring test. Six variants = two rosters x three texts:
               rosters: DISC (the district's `discovery.json` schools — the Stage-1 SAMPLE, the stored signal's own
                        roster) and SPINE (the Stage-1 slot spine the council resolves against);
               texts:   SENT  the file Stage 7 was actually sent for THAT representation, read with
                              `stage7_run.resolve_content` (imported, not re-spelled) — the PRIMARY comparison;
                        all_text  the RECORD-level de-chromed text Stage 5 scored (the stored signal's basis);
                        FULL      the RECORD-level `full_all` union including header/nav/footer chrome.
             The record-level texts are NOT upper bounds on the sent text: for a de-chromed record `all_text` is
             `page.main.txt`, which is not a superset of what Stage 7 was sent, and `full_all` unions files the
             council never saw for that unit. Image units have no sent text (the council saw an image).
  EXTRACTED  roster schools with an ACCEPTED fact from the representation. Identity = the roster `school_id`
             via `school_match.resolve_school_identity` over `stage7_run.consensus_context_for_district`
             roster_recs (the resolver `consensus_school_facts` groups with). An accepted fact whose
             (name, band) does not resolve to exactly one roster school is OFF-ROSTER (reported apart, never a
             miss: it cannot be in NAMED by construction).
  RETURNED   roster schools any VOTER returned a row for (accepted or not), same identity function, over the rows
             production's per-row gate keeps (`aggregate.normalize_row` where the checkout has it, else the same
             three steps from `consensus_school_facts`' own helpers).
  NAMED id   a NAMED key maps to the roster school_ids whose `norm_school(name)` equals it (roster_recs);
             a key with no roster_recs match keeps its own key as identity.
  Bands      NAMED bands = union of the discovery `bands` of the NAMED keys (the Stage-1 slot spine, as the
             sibling scripts); EXTRACTED bands = the `band` of each accepted fact.
  LEVELS     every S1 count says its level: unit x school_id INCIDENCES (a school counts once per unit; one key
             expands to every spine school sharing its name), unit x ROSTER-KEY incidences, and DISTINCT
             (district, school_id). Wilson intervals ignore clustering by record and district at every level.

Check-map (each: what it measures -> what result FALSIFIES the "free names predict extraction" hypothesis)
  S0  SELF-CHECK (not skippable): len(re-derived NAMED) == stored `roster_school_names_hit`, per record, over
      the records of the population; the informative agreements (both > 0) are counted apart from 0 == 0.
      ANY systematic mismatch (> 2% of records with a derivable basis, or a one-directional skew) fails it and
      every NAMED-based number below is void.
  POPULATION  the matched set, the exclusions by their real reason, strata A and B, the sent-text read.
  S1  school level (three levels): P(extracted school in NAMED); P(named school in EXTRACTED); P(named school
      in RETURNED). Falsified if the first is well below ~1 or the second is so low that dispatching on names
      would mostly send pages with no times for the named schools.
  S2  band level: share NAMED bands ⊇ EXTRACTED bands; share equal; pooled bands NAMED-not-EXTRACTED and
      EXTRACTED-not-NAMED.
  S3  blind population: matched productive units WITH an accepted fact on a roster school and NAMED empty;
      <= 15 examples (verbose variants). Strata A and B are not in this rate; the first-version population's
      blind rate is printed beside it for comparison.
  COMPARISON  all six variants side by side on the matched population.
  ROSTER SIZE per district: how many districts have identical spine/discovery rosters, the median ratio, and
      which districts carry the pooled gap (discovery.json is the Stage-1 sample, so a smaller roster is by design).
  S4  accepted facts that resolve to no roster school: UNION over runs (the first version's count), LATEST run
      per representation (primary), and respellings collapsed; why (unmatched / degenerate / empty / ambiguous);
      the name-collision-district split.
  VERDICT is a function of the measured counts; NOTHING MEASURED when the population is empty.

Caveats (printed again in the output)
  * Naming a school is NOT carrying its times: S1's "named -> extracted" is a rate over named schools, not a
    promise that the times are present.
  * EXTRACTED depends on the council that ran (model composition, judge use, band-grain context) and on the
    consensus rule; a school the council missed is not proof the page lacks it: a LOWER bound on what the text
    carries. The sent text is read BEFORE prompt framing, so it is the file Stage 7 got, not the prompt string.
  * The SENT variants read each file as it is on disk NOW, not as it was at the send: files rewritten after
    their last send (slices re-cut, captures reprocessed) are not detected here (#1281; the gate-signals
    measure 2026-12-05 prints the changed-after-send count).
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
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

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


def row_kept(fa):
    """Would production's per-row gate keep this voter row (known band, both times parse, ambiguous 12h end
    normalised)? `aggregate.normalize_row` where the checkout has it (the council-lab export); otherwise the
    SAME three steps `consensus_school_facts` applies, composed from its own helpers."""
    nr = getattr(AGG, "normalize_row", None)
    if nr:
        return nr(fa) is not None
    if fa.get("grade_level") not in AGG.BANDS:
        return False
    st, en = AGG._to_min(fa.get("start_time")), AGG._to_min(fa.get("end_time"))
    en = AGG._normalize_ambiguous_end(st, en)
    return st is not None and en is not None


def load_units():
    """Receipt reps merged per (did, rec_key, file) + the record-level NAMED re-derivation + the SENT text."""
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
            "did": r["did"], "rec_key": r["rec_key"], "file": r["file"], "kinds": set(), "acc": [], "acc_latest": [],
            "unres": [], "voter": [], "runs": 0, "lc": r["lc"], "nchars": r["nchars"]})
        u["runs"] += 1
        u["kinds"].add(r["kind"])
    # voter rows + accepted/unresolved come from the same receipts; DS.load_reps drops the voter facts, so
    # re-read them (same file, same traversal) rather than widening the sibling's structure. `exts` is ordered by
    # extraction_id, so the LAST write to `acc_latest` is the latest run of that representation.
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
                    u["voter"] += [fa for fa in cl.get("facts") or []]
            u["acc"] += [(a.get("school"), a.get("band")) for a in r.get("accepted") or []]
            u["acc_latest"] = [(a.get("school"), a.get("band")) for a in r.get("accepted") or []]
            u["unres"] += [(a.get("school"), a.get("band")) for a in r.get("unresolved") or []]
    nunits_all = len(units)
    for u in units.values():
        u["acc"] = sorted(set(u["acc"]), key=str)
        u["acc_latest"] = sorted(set(u["acc_latest"]), key=str)
    units = {k: u for k, u in units.items() if u["voter"] or u["acc"] or u["unres"]}
    # record-level NAMED
    rec_hits, selfchk, selfinfo = {}, Counter(), Counter()
    by_did = defaultdict(set)
    for (did, rk, _), u in units.items():
        by_did[did].add(rk)
    kb_cache, spine_cache, disc_keys, disc_quals, spine_quals, collide, processed_of = {}, {}, {}, {}, {}, {}, {}
    for did in sorted(by_did):
        ddir = ddirs.get(did)
        keys, kb = DS.roster_of(ddir) if ddir else (None, {})
        kb_cache[did] = kb
        disc_keys[did] = keys
        disc_quals[did] = DS.roster_qualifiers_of(ddir) if ddir else {}
        spine = DS.quiet(S7R.consensus_context_for_district, did, {}).get("roster_recs") or {}
        dname, dnames = None, []
        if ddir and (paths.RAW_CAPTURES / ddir / "discovery.json").exists():
            dj = json.loads((paths.RAW_CAPTURES / ddir / "discovery.json").read_text())
            dname = dj.get("name")
            dnames = [sc.get("school", "") for sc in dj.get("schools", [])]
        snames = [r.get("name") or "" for recs in spine.values() for r in recs]
        skeys = SM.roster_match_keys(snames, dname)
        spine_quals[did] = SM.roster_stem_qualifiers(snames, dname)
        # name-collision district: the slot spine HAS schools but `roster_match_keys` keeps no key (the school key
        # equals the district's own name) — single-school districts and their kin
        collide[did] = not skeys and any(r.get("name") for recs in spine.values() for r in recs)
        skb = defaultdict(set)
        for b, recs in spine.items():
            for r in recs:
                skb[SM.norm_school(r.get("name"))].add(b)
        spine_cache[did] = (skeys, {k: skb.get(k, set()) for k in skeys}, len(keys or []))
        pj = paths.RAW_CAPTURES / ddir / "processed.json" if ddir else None
        processed = {r["hash"]: r for r in json.loads(pj.read_text())} if pj and pj.exists() else {}
        processed_of[did] = processed
        for rk in sorted(by_did[did]):
            stored = (rsig.get(rk, ({}, [], None))[0] or {}).get("roster_school_names_hit")
            hits = DS.rederive_hits(ddir, rk.split(":", 1)[1], keys, processed, disc_quals[did]) if keys is not None else None
            if hits is None:
                selfchk["no basis (discovery/processed missing)"] += 1
            elif stored is None:
                selfchk["no stored signal (not checkable)"] += 1
            elif len(hits) == stored:
                selfchk["agree"] += 1
                selfinfo["agree, both 0 (uninformative)" if stored == 0 else "agree, both > 0 (informative)"] += 1
                if stored == 0 and not keys:
                    selfinfo["  of the 0 == 0: district has ZERO roster keys (cannot disagree)"] += 1
            else:
                selfchk["mismatch: derived > stored" if len(hits) > stored else "mismatch: derived < stored"] += 1
            shits = DS.rederive_hits(ddir, rk.split(":", 1)[1], spine_cache[did][0], processed, spine_quals[did]) \
                if ddir and spine_cache[did][0] else None
            fhits = rederive_full(ddir, rk.split(":", 1)[1], keys, processed, disc_quals[did]) if keys is not None else None
            sfhits = rederive_full(ddir, rk.split(":", 1)[1], spine_cache[did][0], processed, spine_quals[did]) \
                if ddir and spine_cache[did][0] else None
            rec_hits[rk] = {"fhits": fhits, "sfhits": sfhits, "shits": shits, "hits": hits, "stored": stored,
                            "ok": hits is not None and (stored is None or len(hits) == stored),
                            "checked": hits is not None and stored is not None,
                            "handbook": bool((rsig.get(rk, ({}, [], None))[0] or {}).get("is_handbook"))}
    # the text Stage 7 was actually SENT for each representation: `stage7_run.resolve_content` (imported, not
    # re-spelled), scanned with each roster. An image unit's council saw no text.
    sent_stat = Counter()
    for u in units.values():
        did, ddir = u["did"], ddirs.get(u["did"])
        u["sent_hits"] = {}
        if "image" in u["kinds"]:
            u["sent_status"] = "image unit (council saw no text)"
        elif not ddir or not u["file"]:
            u["sent_status"] = "no district dir / file"
        else:
            try:
                sent_text = S7R.resolve_content(ddir, u["rec_key"], u["file"], "text")
            except OSError:
                u["sent_status"] = "sent file missing on disk"
                sent_text = None
            if sent_text is not None:
                u["sent_status"] = "ok"
                u["sent_hits"]["disc"] = sorted(SM.roster_key_hits(sent_text, disc_keys[did] or [], disc_quals[did]))
                u["sent_hits"]["spine"] = sorted(SM.roster_key_hits(sent_text, spine_cache[did][0], spine_quals[did]))
                usable = {t.get("text_file") for t in processed_of[did].get(u["rec_key"].split(":", 1)[1], {})
                          .get("texts", []) if t.get("usable")}
                u["sent_not_usable"] = u["file"] not in usable
                sent_stat["sent file NOT among the record's usable texts"] += u["sent_not_usable"]
        sent_stat[u["sent_status"]] += 1
    return units, rec_hits, selfchk, selfinfo, kb_cache, spine_cache, collide, sent_stat, rmiss, (nruns, nunits_all)


def rederive_full(ddir, h, keys, processed, qualifiers=None):
    """Same matching test, but over `text_bases(...)["full_all"]` — the union of EVERY usable representation's
    text INCLUDING header/nav/footer chrome — instead of the de-chromed `all_text` Stage 5 scores. Not the
    stored signal's basis: a variant that asks whether the school names the council saw live in the chrome."""
    tb = DS.roster_bases(ddir, h, processed)
    if tb is None:
        return None
    return sorted(SM.roster_key_hits(tb["full_all"], keys, qualifiers, segments=tb["full_texts"]))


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

    def why_off(did, name, band):
        """Why a fact is off-roster: empty / degenerate (strict key empty) / ambiguous / unmatched."""
        if not name or not SM.norm_school(name):
            return "empty"
        if not SM.norm_school_strict(name):
            return "degenerate"
        if not rr(did):
            return "no roster"
        _, info = SM.resolve_school_identity(name, band, rr(did))
        if info and info.get("rule") == "ambiguous":
            return "ambiguous"
        return "unmatched" if info is None else "resolved without id"

    def named_ids(did, key):
        ids = {r["school_id"] for recs in rr(did).values() for r in recs
               if r.get("school_id") and SM.norm_school(r.get("name")) == key}
        return ids or {"key:" + key}
    return ident, named_ids, why_off


def row(label, k, n):
    return f"    {label:<64}{k:>6}/{n:<6} {wilson(k, n)}"


# name, roster, text basis, record-level key in rec_hits (None = the text Stage 7 was sent)
VARIANTS = (
    ("DISC-SENT", "disc", "SENT text (stage7_run.resolve_content)", None),
    ("SPINE-SENT", "spine", "SENT text (stage7_run.resolve_content)", None),
    ("DISC", "disc", "record-level de-chromed all_text (the stored signal's own basis; SELF-CHECKED)", "hits"),
    ("SPINE", "spine", "record-level de-chromed all_text", "shits"),
    ("DISC-FULL", "disc", "record-level full_all incl. header/nav/footer chrome", "fhits"),
    ("SPINE-FULL", "spine", "record-level full_all incl. header/nav/footer chrome", "sfhits"),
)
VERBOSE = ("DISC-SENT", "DISC", "SPINE-FULL")


def variant_keys(u, rec_hits, v):
    _, roster, _, hk = v
    return u["sent_hits"].get(roster) if hk is None else rec_hits[u["rec_key"]][hk]


def main():
    (units, rec_hits, selfchk, selfinfo, kb_cache, spine_cache, collide, sent_stat, rmiss,
     (nruns, nall)) = load_units()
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
    info_n = selfinfo["agree, both > 0 (informative)"]
    print(f"  of the {selfchk['agree']} agreements only {info_n} are INFORMATIVE (both counts > 0); "
          + "; ".join(f"{k.strip()}: {v}" for k, v in sorted(selfinfo.items()) if k != "agree, both > 0 (informative)")
          + " — a 0 == 0 cannot fail")
    if not passed:
        return

    ident, named_ids, why_off = make_ident({})
    P = build_units(units, rec_hits, ident, named_ids)
    popn = population(P, units, rec_hits, spine_cache, sent_stat)
    comparison(popn, P)
    res = {}
    for v in VARIANTS:
        res[v[0]] = analyse(v, popn, P, kb_cache, spine_cache, rec_hits, named_ids, verbose=v[0] in VERBOSE)
    compare_table(res)
    roster_sizes(spine_cache)
    s4(P, units, collide, ident, why_off)
    verdict(popn, P, res)


def build_units(units, rec_hits, ident, named_ids):
    """Variant-independent per-unit facts: EXTRACTED ids/bands, RETURNED ids (production's per-row gate applied),
    off-roster facts."""
    P = []
    for u in units.values():
        did = u["did"]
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
        kept = [fa for fa in u["voter"] if row_kept(fa)]
        dropped_res = sum(1 for fa in u["voter"] if not row_kept(fa) and ident(
            did, fa.get("school_name") or fa.get("school") or "", fa.get("grade_level")))
        r_ids = {sid for sid in (ident(did, fa.get("school_name") or fa.get("school") or "", fa.get("grade_level"))
                                 for fa in kept) if sid}
        P.append({**u, "e_ids": e_ids, "e_bands": e_bands, "off": off, "off_empty": off_empty, "r_ids": r_ids,
                  "n_acc": len(u["acc"]), "acc_names": sorted({x for x in acc_names if x}),
                  "voter_dropped": len(u["voter"]) - len(kept), "voter_dropped_res": dropped_res,
                  "kind": "image" if "image" in u["kinds"] else ("text" if u["kinds"] else "?"),
                  "kinds": "/".join(sorted(u["kinds"])), "handbook": rec_hits[u["rec_key"]]["handbook"],
                  "stored": rec_hits[u["rec_key"]]["stored"]})
    return P


def population(P, units, rec_hits, spine_cache, sent_stat):
    """ONE matched population for all six variants, with the excluded units in their OWN strata."""
    strata = {}
    why = Counter()
    for p in P:
        rh = rec_hits[p["rec_key"]]
        did = p["did"]
        if not rh["ok"] or rh["hits"] is None:
            r = "record basis missing or re-derivation disagreed with the stored count"
        elif p["sent_status"] != "ok":
            r = "no SENT text: " + p["sent_status"]
        elif not spine_cache[did][0] or spine_cache[did][2] == 0:
            r = ("ZERO-ROSTER-KEY district (the discovery roster and/or the slot spine keeps no key: the school's key "
                 "equals the district name; blind by construction)")
        elif rh["shits"] is None or rh["fhits"] is None or rh["sfhits"] is None:
            r = "a record-level variant is not derivable"
        else:
            r = None
        why[r or "MATCHED"] += 1
        strata[p["rec_key"], p["file"]] = r
    M = [p for p in P if strata[p["rec_key"], p["file"]] is None]
    return {"M": M, "why": why, "strata": strata,
            "A": [p for p in P if (strata[p["rec_key"], p["file"]] or "").startswith("ZERO")],
            "nzero": sum(1 for d in {p["did"] for p in P} if spine_cache[d][2] == 0), "sent_stat": sent_stat}


def comparison(popn, P):
    M = popn["M"]
    print("\n\n########## POPULATION (ONE matched set for every variant) ##########")
    print(f"  units={len(P)} in {len({p['did'] for p in P})} districts; {popn['nzero']} districts have ZERO discovery "
          f"roster keys (single-school or district-name-collision districts: `roster_match_keys` drops the only key "
          f"because it equals the district name — production does the same)")
    print(f"  the discovery.json roster is the Stage-1 SAMPLE of schools, not the full roster; the slot spine is what "
          f"the council resolves against")
    for k, n in sorted(popn["why"].items(), key=lambda kv: (kv[0] != "MATCHED", -kv[1])):
        print(f"    {k:<92}{n:>5}")
    print(f"  sent-text read: {dict(sorted(popn['sent_stat'].items()))}")
    prodM = [p for p in M if p["n_acc"]]
    B = [p for p in prodM if not p["e_ids"]]
    A = popn["A"]
    print(f"  MATCHED population: {len(M)} units ({len(prodM)} productive = >= 1 accepted fact). STRATA kept OUT of every "
          f"blind rate below:")
    print(f"    stratum A (zero-roster-key district: the roster has no key to name): {len(A)} units, "
          f"{sum(1 for p in A if p['n_acc'])} productive — a deterministic one-school/name-collision case, not "
          f"evidence about a model step")
    print(f"    stratum B (productive, but NO accepted fact resolves to a roster school — only off-roster facts): "
          f"{len(B)} of {len(prodM)} matched productive units; such a unit cannot be 'missed' by naming roster schools")
    print(f"  first-version populations (each variant on its own derivable units, zero-key districts and off-roster-only "
          f"units INCLUDED) are shown beside the matched blind rate below.")


def compare_table(res):
    print("\n\n########## COMPARISON: all six variants on the ONE matched population (incidence level) ##########")
    print(f"  {'variant':<12}{'extracted in NAMED':<40}{'named in EXTRACTED':<40}{'blind (roster-productive)':<40}"
          f"blind, first-version population")
    for name, r in res.items():
        if not r:
            print(f"  {name:<12}{NOTHING}")
            continue
        s1 = r["s1"]
        a = f"{s1[2]}/{s1[1]} {pct(s1[2], s1[1])}" if s1 and s1[1] else NOTHING
        b = f"{s1[4]}/{s1[3]} {pct(s1[4], s1[3])}" if s1 and s1[3] else NOTHING
        bl = r["blind"]
        c = f"{bl[0]}/{bl[1]} {pct(bl[0], bl[1])}" if bl[1] else NOTHING
        o = r["old_blind"]
        d = f"{o[0]}/{o[1]} {pct(o[0], o[1])}" if o[1] else NOTHING
        print(f"  {name:<12}{a:<40}{b:<40}{c:<40}{d}")
    print("  PRIMARY comparison = the SENT rows (the text Stage 7 actually received). The record-level rows are kept "
          "for continuity; they are not an upper bound on the sent text.")


def blind_stats(xs, key_of):
    prod = [p for p in xs if p["n_acc"]]
    roster_prod = [p for p in prod if p["e_ids"]]
    blind = [p for p in roster_prod if not key_of(p)]
    return prod, roster_prod, blind


def analyse(v, popn, P, kb_cache, spine_cache, rec_hits, named_ids, verbose=True):
    name, roster, basis, hk = v
    print(f"\n\n########## NAMED VARIANT: {name} = {'discovery.json' if roster == 'disc' else 'slot-spine'} roster over "
          f"{basis} ##########")
    kb_of = (lambda d: kb_cache[d]) if roster == "disc" else (lambda d: spine_cache[d][1])
    # first-version population for this variant: every unit with a derivable NAMED set (no strata removed)
    old = []
    for p in P:
        rh = rec_hits[p["rec_key"]]
        ks = variant_keys(p, rec_hits, v) if rh["ok"] else None
        if rh["ok"] and ks is not None:
            old.append((p, ks))
    om = [p for p, ks in old if p["n_acc"]]
    ob = [p for p, ks in old if p["n_acc"] and not ks]
    X = []
    for p in popn["M"]:
        ks = variant_keys(p, rec_hits, v)
        kb = kb_of(p["did"])
        X.append({**p, "keys": ks, "n_ids": set().union(*(named_ids(p["did"], k) for k in ks)) if ks else set(),
                  "n_bands": {b for k in ks for b in kb.get(k, ())}})
    print(f"  matched units={len(X)} (first-version population for this variant: {len(old)} units, of which "
          f"{len(om)} productive with {len(ob)} blind = {wilson(len(ob), len(om))} — that figure counts zero-key "
          f"districts and off-roster-only units as blind)")
    if not X:
        print(f"  {NOTHING}")
        return
    if hk is not None:
        print("  NOTE: the text basis is the RECORD-level union Stage 5 scored; it is neither a subset nor a superset "
              "of what Stage 7 was sent for one file (de-chromed `page.main.txt` is not part of the sent text). Read "
              "the SENT variants as the primary comparison.")
    else:
        print("  the text scanned is the file Stage 7 received for that representation (before prompt framing).")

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

    print(f"\n== S1 school level [{name}] ==")
    s1 = {}
    for sname, f in strata():
        xs = [p for p in X if f(p)]
        if not xs:
            print(f"  [{sname}] {NOTHING}")
            continue
        e = sum(len(p["e_ids"]) for p in xs)
        e_in = sum(len(p["e_ids"] & p["n_ids"]) for p in xs)
        n = sum(len(p["n_ids"]) for p in xs)
        n_e = sum(len(p["n_ids"] & p["e_ids"]) for p in xs)
        n_r = sum(len(p["n_ids"] & (p["r_ids"] | p["e_ids"])) for p in xs)
        s1[sname] = (len(xs), e, e_in, n, n_e, n_r)
        print(f"  [{sname}] units={len(xs)}   LEVEL: unit x school_id INCIDENCES (a school counts once per unit; one key "
              f"expands to every spine school with that name)")
        print(row("EXTRACTED schools that are in NAMED", e_in, e) if e else f"    EXTRACTED in NAMED: {NOTHING}")
        print(row("NAMED schools that are in EXTRACTED", n_e, n) if n else f"    NAMED in EXTRACTED: {NOTHING}")
        print(row("NAMED schools that are in RETURNED (voter row, production row gate)", n_r, n)
              if n else f"    NAMED in RETURNED: {NOTHING}")
        if sname == "ALL":
            # roster-key level + distinct district-school level
            nk = sum(len(p["keys"]) for p in xs)
            nk_e = sum(1 for p in xs for k in p["keys"] if named_ids(p["did"], k) & p["e_ids"])
            print(f"    LEVEL: unit x ROSTER-KEY incidences (one key = one named name):")
            print(row("named roster keys with an accepted fact", nk_e, nk) if nk else f"    {NOTHING}")
            ed = {(p["did"], s) for p in xs for s in p["e_ids"]}
            ed_n = {(p["did"], s) for p in xs for s in p["e_ids"] & p["n_ids"]}
            nd = {(p["did"], s) for p in xs for s in p["n_ids"]}
            nd_e = {(p["did"], s) for p in xs for s in p["n_ids"] & p["e_ids"]}
            print(f"    LEVEL: DISTINCT (district, school_id) — each school once; named/extracted in the SAME unit:")
            print(row("EXTRACTED schools that are in NAMED", len(ed_n), len(ed)) if ed else f"    {NOTHING}")
            print(row("NAMED schools that are in EXTRACTED", len(nd_e), len(nd)) if nd else f"    {NOTHING}")
            print(f"    (incidences {e} extracted / {n} named over {len(xs)} units, vs {len(ed)} / {len(nd)} distinct "
                  f"schools; every interval above ignores clustering by record and district)")

    print(f"\n== S2 band level [{name}] (matched units with >= 1 accepted fact) ==")
    s2 = {}
    for sname, f in strata():
        xs = [p for p in X if f(p) and p["e_bands"]]
        if not xs:
            print(f"  [{sname}] {NOTHING}")
            continue
        sup = sum(p["e_bands"] <= p["n_bands"] for p in xs)
        eq = sum(p["e_bands"] == p["n_bands"] for p in xs)
        n_not_e = sum(len(p["n_bands"] - p["e_bands"]) for p in xs)
        e_not_n = sum(len(p["e_bands"] - p["n_bands"]) for p in xs)
        s2[sname] = (len(xs), sup, eq, n_not_e, e_not_n)
        print(f"  [{sname}] units={len(xs)}")
        print(row("NAMED bands ⊇ EXTRACTED bands", sup, len(xs)))
        print(row("NAMED bands == EXTRACTED bands", eq, len(xs)))
        print(f"    bands NAMED but not EXTRACTED: {n_not_e}; EXTRACTED but not NAMED: {e_not_n} "
              f"(over {sum(len(p['e_bands']) for p in xs)} extracted band-slots, "
              f"{sum(len(p['n_bands']) for p in xs)} named band-slots)")

    prod, rprod, blind = blind_stats(X, lambda p: p["keys"])
    print(f"\n== S3 blind population [{name}]: matched units with an accepted fact on a ROSTER school and NAMED empty ==")
    if not rprod:
        print(f"  {NOTHING}")
    else:
        print(row("blind / productive-on-roster matched units", len(blind), len(rprod)))
        print(f"    (zero-key-district units and off-roster-only units are strata A / B above, not in this rate; "
              f"{len(prod) - len(rprod)} matched productive units are off-roster-only)")
        print(f"    split by kind: {dict(sorted(Counter(p['kind'] for p in blind).items()))}  "
              f"(productive: {dict(sorted(Counter(p['kind'] for p in rprod).items()))})")
        print(f"    split by label class: {dict(sorted(Counter(p['lc'] for p in blind).items()))}  "
              f"(productive: {dict(sorted(Counter(p['lc'] for p in rprod).items()))})")
        print(f"    handbook: {sum(p['handbook'] for p in blind)} blind of {sum(p['handbook'] for p in rprod)} productive")
        if verbose:
            print("    examples (district, rec_key, label, kind, chars, accepted schools):")
            for p in sorted(blind, key=lambda p: (p["did"], p["rec_key"], p["file"] or ""))[:15]:
                print(f"      {p['did']} {p['rec_key']} [{p['lc']}] {p['kind']} chars={p['nchars']} "
                      f"file={p['file']} extracted={p['acc_names'][:6]}")
    return {"s1": s1.get("ALL"), "s2": s2.get("ALL"), "blind": (len(blind), len(rprod)),
            "old_blind": (len(ob), len(om))}


def roster_sizes(spine_cache):
    ds = sorted(spine_cache)
    a = {d: len(spine_cache[d][0]) for d in ds}
    b = {d: spine_cache[d][2] for d in ds}
    same = sum(1 for d in ds if a[d] == b[d])
    more = [d for d in ds if a[d] > b[d]]
    ratios = sorted(a[d] / b[d] for d in ds if b[d])
    gap = sorted(((a[d] - b[d], d) for d in more), reverse=True)
    tg = sum(g for g, _ in gap)
    print("\n\n== ROSTER SIZE: slot-spine keys vs discovery.json keys, PER DISTRICT ==")
    print(f"  pooled: spine total {sum(a.values())} vs discovery total {sum(b.values())}. Per district "
          f"({len(ds)}): identical {same}; spine larger in {len(more)}; discovery larger in "
          f"{sum(1 for d in ds if a[d] < b[d])}; discovery has ZERO keys in {sum(1 for d in ds if not b[d])} "
          f"(spine nonzero in {sum(1 for d in ds if not b[d] and a[d])}). Median spine/discovery ratio over districts "
          f"with a discovery roster: {ratios[len(ratios) // 2] if ratios else NOTHING} "
          f"(max {max(ratios) if ratios else NOTHING:.1f})" if ratios else f"  {NOTHING}")
    if gap:
        top = gap[:5]
        print(f"  the pooled gap ({tg} keys) sits in the {len(more)} larger-spine districts; top 5 carry "
              f"{sum(g for g, _ in top)} ({pct(sum(g for g, _ in top), tg)}): "
              + ", ".join(f"{d} +{g} ({b[d]}->{a[d]})" for g, d in top))
    print("  NOTE: `discovery.json` schools are the Stage-1 SAMPLE of a district's schools (per-band slot sample), "
          "not its full roster, so a smaller discovery roster is by design; the council resolves against the spine.")


def s4(P, units, collide, ident, why_off):
    print("\n\n== S4 accepted facts that resolve to no roster school (off-roster / degenerate / ambiguous) ==")
    if not any(p["n_acc"] for p in P):
        print(f"  {NOTHING}")
        return
    print(f"  POPULATION: all {len(P)} representation units in {len({p['did'] for p in P})} districts "
          f"(variant-independent). A name-collision district = the slot spine has schools but `roster_match_keys` keeps no "
          f"key (the school's key equals the district's name): {sum(1 for d in {p['did'] for p in P} if collide.get(d))} districts.")

    def off_kind(p, s, b):
        return None if ident(p["did"], s, b) else why_off(p["did"], s, b)

    def tally(key, dedupe):
        tot, off, kinds, byc = 0, 0, Counter(), {True: [0, 0], False: [0, 0]}
        units_off, units_only = 0, 0
        for p in P:
            seen = set()
            offs = 0
            n = 0
            for s, b in p[key]:
                sid = ident(p["did"], s, b)
                ident_key = ("id", sid, b) if sid else ("nm", SM.norm_school(s), b)
                if dedupe and ident_key in seen:
                    continue
                seen.add(ident_key)
                n += 1
                if not sid:
                    offs += 1
                    kinds[why_off(p["did"], s, b)] += 1
            tot += n
            off += offs
            c = collide.get(p["did"], False)
            byc[c][0] += offs
            byc[c][1] += n
            units_off += bool(offs)
            units_only += bool(n and offs == n)
        return tot, off, kinds, byc, units_off, units_only

    for title, key, dedupe in (
            ("UNION over every run, raw (school, band) strings (the first version's count)", "acc", False),
            ("UNION over every run, respellings of one (school, band) counted once", "acc", True),
            ("LATEST run per representation, raw strings (PRIMARY)", "acc_latest", False),
            ("LATEST run per representation, respellings of one (school, band) counted once", "acc_latest", True)):
        tot, off, kinds, byc, uo, uonly = tally(key, dedupe)
        print(f"  [{title}]")
        print(row("accepted (school, band) facts off-roster", off, tot))
        print(f"    why: {dict(sorted(kinds.items()))}")
        print(row("  in name-collision districts", byc[True][0], byc[True][1]) if byc[True][1] else f"    {NOTHING}")
        print(row("  in all other districts", byc[False][0], byc[False][1]) if byc[False][1] else f"    {NOTHING}")
        print(f"    units with >= 1 off-roster fact: {uo}; units whose ONLY accepted facts are off-roster: {uonly}")
    print(f"  EMPTY school name in the union: {sum(p['off_empty'] for p in P)} (band-level / district-wide facts)")
    print(f"  voter rows production's per-row gate would drop (unknown band / unparseable time), excluded from RETURNED: "
          f"{sum(p['voter_dropped'] for p in P)} of {sum(len(p['voter']) for p in P)} (of which {sum(p['voter_dropped_res'] for p in P)} "
          f"resolve to a roster school and WOULD have counted as RETURNED without the gate)")


def verdict(popn, P, res):
    print("\n\n== VERDICT (functions of the counts above; ceilings, not guarantees) ==")
    M = popn["M"]
    if not M:
        print(f"  {NOTHING}")
        return
    print(f"  matched population: {len(M)} units; kept apart: stratum A (zero-roster-key districts) {len(popn['A'])} units, "
          f"stratum B (productive, off-roster facts only) {sum(1 for p in M if p['n_acc'] and not p['e_ids'])} units")
    for name in ("DISC-SENT", "SPINE-SENT"):
        r = res.get(name)
        if not r or not r["s1"]:
            print(f"  {name}: {NOTHING}")
            continue
        s1, s2, bl = r["s1"], r["s2"], r["blind"]
        print(f"  {name} (SENT text, incidence level): extracted schools named {s1[2]}/{s1[1]} ({pct(s1[2], s1[1])}); named "
              f"schools with an accepted fact {s1[4]}/{s1[3]} ({pct(s1[4], s1[3])}); with any voter row {s1[5]}/{s1[3]} "
              f"({pct(s1[5], s1[3])}); " + (f"bands NAMED ⊇ EXTRACTED {s2[1]}/{s2[0]} ({pct(s2[1], s2[0])}); " if s2 else "")
              + (f"blind {bl[0]}/{bl[1]} ({pct(bl[0], bl[1])}) of productive-on-roster units" if bl[1] else f"blind: {NOTHING}"))
    print("  the record-level variants (DISC, SPINE, *-FULL) are NOT upper bounds on the SENT text: see the COMPARISON table")


if __name__ == "__main__":
    main()
