#!/usr/bin/env python3
"""Does the district-band gap have a hub-vs-school-level DISPATCH population to act on, and what can this data attribute?

The sibling script (`2026-12-04-unresolved-group-band-cost-measure.py`, imported here) found that of the
production district-bands NOT complete (REQ-149), most hold NO unresolved council group ("missing evidence"),
and most unresolved groups are one-voter-only. The owner's hypothesis: Stage 6 should construct dispatches
differently for HUB pages (one page listing many schools) and SCHOOL-LEVEL pages, which needs page scope to
be known at Stage 5 — today hub-ness is a HUMAN label only (`HUB_LABELS`), and human tagging is paused.
This script measures whether that hypothesis has a population to act on.

READ-ONLY, ZERO SPEND. SELECTs only, every connection/session rolled back; no network, no paid call, no
stage run, no file written. Data is resolved through `common/paths.py` (set `LCT_DATA_ROOT` to the main
checkout's `data/` when running from a worktree). Imports the LIVE production functions:

  * band status (complete / incomplete / empty) ... the sibling script's `assemble` + `band_status`
        (`closing_argument.load_closing_argument` -> REQ-149 `bands[b].satisfied.satisfied`), its
        `already_accepted` (C7 stale-key dups) and `groups_in_band` — so "no unresolved group" here is
        exactly the sibling's count
  * unresolved-group class ....................... the sibling's `classify` (one-voter / two-voter / ...)
  * release + dispatch reasons ................... `stage6_dispatch.district_release_input` (production,
        redo=False) — `release.decide`/`release_core`, #679 eligibility, `_prefer_recent_holds`,
        `_sibling_variant_holds`, `_hub_priority_holds`, the #717 delta; hold-reason spellings from its
        constants (`HUB_PRIORITY_REASON_PREFIX`, `ALREADY_EXTRACTED_REASON`, `INELIGIBLE_PRODUCTION_REASON`)
  * canonical records ............................ `release.load_district_records` (CANONICAL_RECORD_WHERE)
  * label taxonomy ............................... `build_signals.HUB_LABELS`, `SCHOOL_LEVEL_LABELS`,
        `TARGET_LABELS`, `NONTARGET_PRIMARIES`
  * roster-school hits ........................... stored `signals.roster_school_names_hit` (the count the
        ingest wrote). WHICH schools were hit is not stored; it is RE-DERIVED with the ingest's own pieces —
        `school_match.roster_match_keys` over the district's `discovery.json` schools, `build_signals.text_bases`
        (the roster basis `all_text`), `school_match.norm_document`, substring test as in `compute_signals` —
        and the re-derived count is checked against the stored one (agreement printed; disagreeing records
        are excluded from every band-attribution, never guessed). A hit's BANDS = the discovery school's
        `bands` (Stage-1 slot spine).
  * the page's own school ........................ `record.intended_schools` (the discovery query that found
        the URL); identity through `school_match.resolve_school_identity` over the live roster
        (`stage7_run.consensus_context_for_district`) — the production grouping resolver.
  * extraction outcomes .......................... the production run's central receipt (found by BASENAME
        under `paths.ACQUISITION/extractions`, as the replay-floor script does): per rep the voter calls,
        `accepted` (method) and `unresolved` (reason); unresolved totals are checked against `school_fact`.

Check-map  (each check states its own district population on its POPULATION line — they differ)
  D1  page scope without labels: stored `roster_school_names_hit`, its share of the district's roster keys,
      and the number of distinct bands among the re-derived hits, per human label class (canonical tier A/B,
      labeled; ~110 districts, NOT the 80 production districts); threshold sweep "is hub" -> precision / recall
      (Wilson 95%) on DEV, TEST and POOLED district halves (sha256 of district id); the production
      `guessed_topology` hub test applied per record is one row.
  D1b district level (every district with records, ~131): the ingest's `district.guessed_topology` vs the labeled
      topology recomputed live with `build_signals.derive_labeled_topology` (crosstab; hub recall / precision
      DEV, TEST, POOLED; precision both WITH and WITHOUT never-reviewed districts, which carry no label at all).
  D2  per production rep: distinct schools returned, outcomes (accepted by method; unresolved by class);
      unresolved rate and one-voter-only share by schools-returned, label class, roster hits, rep size.
      PRIMARY = LATEST run per rep (the merged state), bucketed by the PER-VOTER MAXIMUM of distinct schools. The
      first version's all-runs / union-of-voters view is kept as SECONDARY, plus the 2x2 single-vs-multi rates
      under each way of counting and the count of reps put in the '>=2' bucket only by spelling variants.
  D3  the not-complete district-bands: unsent canonical tier-A/B records by today's dispatch reason, those
      plausibly concerning the band, classed under BOTH priority orders (narrowing-first / never-dispatched-first);
      Stage-6 narrowing holds split by whether the blocking record was already dispatched or itself never sent;
      for the bands with NO unsent candidate (the residual), what was SENT for them (a sent record naming a
      school of the band; unresolved groups held). Nothing here assigns the residual to discovery/capture.
  D4  hub-priority districts: winner's accepted bands vs served bands; incomplete bands with a held sibling
      plausibly for that band. Districts whose winner was NEVER sent are UNTESTED, reported apart;
      tested-and-failed is over winners actually sent.
  D5  school-level reps: >1 school returned; a school other than the page's INTENDED (discovery-query) school.
      PRIMARY = human label school-level; the roster-hits<=1 PROXY and the union are separate blocks. Counted at
      rep-run, distinct-rep and distinct-record level; with the intended-school-named-on-the-page test and the
      concentration by district.
  VERDICT: functions of the measured counts; NOTHING MEASURED wherever a population is empty.

Caveats (read before acting on a number):
  * D3/D4 reasons are TODAY's rule over TODAY's labels. A frozen handoff records only SENDS, never the hold
    reason in force at dispatch, so "why was it not sent then" is not recoverable; a "sendable today but
    never dispatched" record was typically labeled (or captured) after its district's last dispatch.
  * "Plausibly concerns band b" = a roster school it names, or the school whose discovery query found it, is
    in band b. A page naming a school is not a page carrying that school's times — an UPPER bound on
    usefulness; an unsent candidate is not proof the band would complete.
  * D3's class of a band with BOTH a narrowing-held and a never-dispatched in-band candidate depends on the
    priority order — both are printed; neither is "the" answer. A prefer-recent hold's blocker is DERIVED
    (its reason names none): non-rejected canonical records sharing an intended school with a newer content year.
    "Behind an already-dispatched record" = every blocker was sent.
  * D2's all-runs counts a rep once per production run (a 7->6 or redo re-run counts again; 850 runs are 505
    reps); the merged state is the latest run. Label class is the LIVE label, not the dispatch-time one.
  * D5's "own school" is the single INTENDED discovery-query school, not shown to be the page's school.
    "other-unresolved" = the fact's name differs from the own school's key and does not resolve to a roster id.

Findings at the 2026-12-04 run (RE-RUN for current numbers; first-version figures that were mislabelled are
corrected on PR #1243): 79 not-complete district-bands (46 with no unresolved group) reproduce the sibling
script. 38 of the 79 have an unsent tier-A/B candidate naming a school of that band; 37 have NO unsent
candidate (23 only rejected, 14 none at all) — and 33 of those 37 have a SENT record naming a school of the
band, 10 hold unresolved groups, so the residual is not a discovery/capture measurement. The 19 'Stage-6
narrowing' bands are 7 under the opposite priority order; 10 of the 19 sit behind a record never sent. On
the latest run per rep, single-school reps leave 16.2% of groups unresolved, multi-school reps 40.8%.
Roster hits do not separate hubs from all other labeled pages (POOLED precision peaks at 33.9%, 21/62 at
hits>=10; on TEST alone 29%); hub vs school-level alone reaches ~66% precision at ~35% recall (hits>=4, pooled). District level, `guessed_topology == 'hub'` finds 29/44 hub-bearing
districts at 72.5% precision (76.3% over reviewed districts only).

Usage:  LCT_DATA_ROOT=<main checkout>/data PYTHONPATH=. python3 \
          docs/technical-notes/production-quality-control-research/2026-12-04-dispatch-page-scope-measure.py
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
from collections import Counter, defaultdict

from sqlalchemy import text
from sqlalchemy.orm import Session

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.process_governance import stage6_dispatch as S6
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

NOTHING = "NOTHING MEASURED"
HERE = pathlib.Path(__file__).resolve()
EXTRACTIONS_DIR = paths.ACQUISITION / "extractions"
OTHER_TARGET = BS.TARGET_LABELS - BS.HUB_LABELS - BS.SCHOOL_LEVEL_LABELS
LCLASSES = ("hub", "school_level", "other_target", "non_target", "unlabeled")
OUTC = ("council_agree", "judge", "band_referent", "roster_unique", "accepted:other",
        "disagree:one_voter", "disagree:two_voter", "disagree:no_voter_time", "degenerate_school_name",
        "band_disagreement", "other")


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.with_name(fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BC = _import("unresolved_group_band_cost_measure", "2026-12-04-unresolved-group-band-cost-measure.py")
wilson, pct = BC.wilson, BC.pct


def lclass(label):
    if label in BS.HUB_LABELS:
        return "hub"
    if label in BS.SCHOOL_LEVEL_LABELS:
        return "school_level"
    if label in OTHER_TARGET:
        return "other_target"
    if label:
        return "non_target"
    return "unlabeled"


def half(did):
    return "DEV" if hashlib.sha256(did.encode()).digest()[0] % 2 == 0 else "TEST"


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def reason_class(decision, reason):
    """Today's dispatch rule's reason for a record, bucketed by the production spellings."""
    reason = reason or ""
    if decision == "send":
        return "sendable today (never dispatched)"
    if reason.startswith(S6.HUB_PRIORITY_REASON_PREFIX):
        return "hub-priority hold"
    if reason.startswith("sibling-variant:"):
        return "sibling-variant hold"
    if reason.startswith("stale-sibling:"):
        return "prefer-recent hold"
    if reason == S6.ALREADY_EXTRACTED_REASON:
        return "already-extracted delta"
    if reason == S6.INELIGIBLE_PRODUCTION_REASON:
        return "benchmark-ineligible hold"
    if decision == "reject":
        return "reject:" + ("non-target label" if reason.startswith("non-target:") else reason.split(";")[0])
    if reason.startswith(("unlabeled", "stale:", "human:")):
        return "tier/label hold:" + reason.split(":")[0]
    return "hold:" + reason


# Which unsent-candidate reason names a band's gap, strongest first: a Stage-6 NARROWING pass held it; it is
# sendable under today's rule yet was never in a frozen handoff; the Stage-5 tier/label gate holds it.
GAP_KIND = (("Stage-6 narrowing hold (hub-priority / sibling-variant / prefer-recent)",
             ("hub-priority hold", "sibling-variant hold", "prefer-recent hold")),
            ("sendable under today's rule but never dispatched", ("sendable today (never dispatched)",)),
            ("Stage-5 tier/label gate hold (unlabeled tier-B, out-of-window, pre-floor)",
             ("tier/label hold:unlabeled-tier-B", "tier/label hold:human", "tier/label hold:stale")),
            ("other hold (benchmark-ineligible / already-extracted / other)", None))


GAP_KIND_B = (GAP_KIND[1], GAP_KIND[0]) + GAP_KIND[2:]     # the opposite priority order


def blockers(L, did, rec):
    """The record(s) a Stage-6 narrowing hold sits BEHIND: hub-priority's winner / sibling-variant's winner (both in
    the production reason string); prefer-recent's reason names none, so it is DERIVED — non-rejected canonical
    records sharing an intended school with a strictly newer content year (`_prefer_recent_holds`' own predicate)."""
    _, reason = L["rel"][did][rec["rec_key"]]
    reason = reason or ""
    if reason.startswith(S6.HUB_PRIORITY_REASON_PREFIX):
        return [reason[len(S6.HUB_PRIORITY_REASON_PREFIX):]]
    if reason.startswith("sibling-variant:"):
        return [reason.split(":", 2)[2]]
    if reason.startswith("stale-sibling:"):
        y = S6._content_start_year(rec["signals"] or {})
        mine = set(rec.get("intended_schools") or [])
        out = []
        for o in L["R"][did]:
            yo = S6._content_start_year(o["signals"] or {})
            if (o["rec_key"] != rec["rec_key"] and L["rel"][did].get(o["rec_key"], ("reject",))[0] != "reject"
                    and mine & set(o.get("intended_schools") or []) and y is not None and yo is not None and yo > y):
                out.append(o["rec_key"])
        return out
    return []


# ----------------------------- load -----------------------------
def roster_of(ddir):
    """(roster keys exactly as the ingest builds them, {key: set(bands)}) from the district's discovery.json."""
    dj = paths.RAW_CAPTURES / ddir / "discovery.json"
    if not dj.exists():
        return None, {}
    disc = json.loads(dj.read_text())
    schools = disc.get("schools", [])
    keys = SM.roster_match_keys([sc.get("school", "") for sc in schools], disc.get("name"))
    kb = defaultdict(set)
    for sc in schools:
        kb[SM.norm_school(sc.get("school", ""))].update(sc.get("bands") or [])
    return keys, {k: kb.get(k, set()) for k in keys}


def roster_qualifiers_of(ddir):
    """District-stem qualifiers for `ddir`'s discovery.json (#1426)."""
    dj = paths.RAW_CAPTURES / ddir / "discovery.json"
    if not dj.exists():
        return {}
    disc = json.loads(dj.read_text())
    return SM.roster_stem_qualifiers([sc.get("school", "") for sc in disc.get("schools", [])], disc.get("name"))


def school_bands(ddir):
    dj = paths.RAW_CAPTURES / ddir / "discovery.json"
    if not dj.exists():
        return {}
    out = defaultdict(set)
    for sc in json.loads(dj.read_text()).get("schools", []):
        out[sc.get("school", "")].update(sc.get("bands") or [])
    return out


def roster_bases(ddir, h, processed):
    """`BS.text_bases` for one record, or None when no processed row exists."""
    prec = processed.get(h)
    if prec is None:
        return None
    rdir = paths.RAW_CAPTURES / ddir / "captures" / h
    mp = rdir / "page.main.txt"
    main_text = mp.read_text(errors="replace") if mp.exists() else None
    return BS.text_bases(rdir, prec.get("texts", []), main_text)


def rederive_hits(ddir, h, keys, processed, qualifiers=None):
    """Which roster keys the record's roster basis contains — compute_signals' own construction."""
    tb = roster_bases(ddir, h, processed)
    if tb is None:
        return None
    return sorted(SM.roster_key_hits(tb["all_text"], keys, qualifiers, segments=tb["all_texts"]))


def roster_basis(ddir, h, processed):
    """The normalised roster basis text (`all_text`) of one record — ONE construction, shared by the hit
    re-derivation and by D5's 'is the intended school named on the page' test. None = no processed row."""
    tb = roster_bases(ddir, h, processed)
    return None if tb is None else SM.norm_document(tb["all_text"])


_PROCESSED, _BASIS = {}, {}


def page_basis(L, did, rec_key):
    """Cached `roster_basis` for a canonical record (None when its processed row is missing)."""
    if rec_key not in _BASIS:
        ddir = L["ddirs"].get(did)
        basis = None
        if ddir:
            if ddir not in _PROCESSED:
                pj = paths.RAW_CAPTURES / ddir / "processed.json"
                _PROCESSED[ddir] = {r["hash"]: r for r in json.loads(pj.read_text())} if pj.exists() else {}
            basis = roster_basis(ddir, rec_key.split(":", 1)[1], _PROCESSED[ddir])
        _BASIS[rec_key] = basis
    return _BASIS[rec_key]


def load():
    eng = gdb.get_engine()
    with eng.connect() as c:
        pdids = [r[0] for r in c.execute(text(
            "select distinct district_id from extraction where run_kind = 'production' and district_id is not null "
            "order by 1")).all()]
        ddirs = dict(c.execute(text("select district_id, district_dir from district order by 1")).all())
        dtopo = {r[0]: (r[1], r[2], r[3]) for r in c.execute(text(
            "select district_id, guessed_topology, labeled_topology, nces_school_count from district order by 1"))}
        rdids = [r[0] for r in c.execute(text("select distinct district_id from record order by 1")).all()]
        exts = [dict(r._mapping) for r in c.execute(text(
            "select extraction_id, district_id, handoff_hash, receipt_path from extraction "
            "where run_kind = 'production' order by extraction_id")).all()]
        hos = c.execute(text("select handoff_hash, path from handoff where dispatch_type = 'production' "
                             "order by created_at, handoff_hash")).all()
        sf_unres = c.execute(text(
            "select count(*) from school_fact f join extraction e on e.extraction_id = f.extraction_id "
            "where e.run_kind = 'production' and f.status = 'unresolved'")).scalar()
        acc_rec = defaultdict(set)
        for rk, b in c.execute(text(
                "select f.rec_key, f.band from school_fact f join extraction e on e.extraction_id = f.extraction_id "
                "where e.run_kind = 'production' and f.status = 'accepted' and f.rec_key is not null order by 1, 2")):
            acc_rec[rk].add(b)
        labels = dict(c.execute(text("select rec_key, primary_label from label order by 1")).all())
        rsig = {r[0]: (json.loads(r[1] or "{}"), json.loads(r[2] or "[]"), r[3])
                for r in c.execute(text("select rec_key, signals_json, intended_schools_json, district_id "
                                        "from record order by 1"))}
        nchars = {(r[0], r[1]): r[2] for r in c.execute(text(
            "select rec_key, filename, n_chars from representation order by 1, 2"))}
        c.rollback()
    # sent set: every rec_key / (rec_key, file) in a frozen PRODUCTION handoff
    sent, sent_rf, hmissing = set(), set(), 0
    for hh, p in hos:
        f = paths.resolve_handoff_file(p, hh)
        if f is None or not f.exists():
            hmissing += 1
            continue
        for d in json.loads(f.read_text()).get("districts", []):
            for r in d.get("records", []):
                if r.get("decision") == "send":
                    sent.add(r["rec_key"])
                    sent_rf.update((r["rec_key"], x.get("file")) for x in r.get("reps") or [])
    # band status for the production population (sibling script's base assembly)
    P = {}
    with BC.roster_cache(), eng.connect() as c:
        for did in pdids:
            ca, cap = BC.assemble(c, did)
            row = {"did": did, "st": BC.band_status(ca), "unres": cap.get("unresolved") or [],
                   "acc": cap.get("accepted") or []}
            row["dup"] = BC.already_accepted(did, row["acc"], row["unres"])
            P[did] = row
        # canonical records + today's dispatch decision for every district with records
        R, rel, hubinfo = {}, {}, {}
        orig_hub = S6._hub_priority_holds
        with Session(eng) as s:
            for did in rdids:
                cap = {}

                def w_hub(sendables, _cap=cap):
                    out = orig_hub(sendables)
                    _cap["hub"] = (out[0], set(out[1]))
                    return out
                S6._hub_priority_holds = w_hub
                try:
                    out = S6.district_release_input(s, did)
                finally:
                    S6._hub_priority_holds = orig_hub
                if out is None:
                    continue
                rel[did] = {r["rec_key"]: (r["decision"], r["reason"]) for r in out[1]}
                hubinfo[did] = cap.get("hub")
                R[did] = REL.load_district_records(s, did)
            s.rollback()
    # roster hits re-derived for canonical tier-A/B records
    RH = {}
    agree = Counter()
    for did in sorted(R):
        ddir = ddirs.get(did)
        keys, kb = roster_of(ddir) if ddir else (None, {})
        quals = roster_qualifiers_of(ddir) if ddir else {}
        pj = paths.RAW_CAPTURES / ddir / "processed.json" if ddir else None
        processed = {r["hash"]: r for r in json.loads(pj.read_text())} if pj and pj.exists() else {}
        for r in R[did]:
            if r["tier"] not in ("A", "B"):
                continue
            stored = (r["signals"] or {}).get("roster_school_names_hit")
            hits = rederive_hits(ddir, r["rec_key"].split(":", 1)[1], keys, processed, quals) if keys is not None else None
            ok = hits is not None and stored is not None and len(hits) == stored
            agree["agree" if ok else ("no basis" if hits is None else "disagree")] += 1
            RH[r["rec_key"]] = {"stored": stored, "roster_size": len(keys) if keys is not None else None,
                                "hits": hits if ok else None,
                                "bands": sorted({b for k in (hits or []) for b in kb.get(k, ())}) if ok else None}
    sb = {did: school_bands(ddirs[did]) for did in sorted(R) if ddirs.get(did)}
    return {"P": P, "R": R, "dtopo": dtopo, "rel": rel, "hub": hubinfo, "RH": RH, "agree": agree, "sent": sent,
            "sent_rf": sent_rf, "hmissing": hmissing, "nho": len(hos), "exts": exts, "sf_unres": sf_unres,
            "acc_rec": acc_rec, "labels": labels, "rsig": rsig, "nchars": nchars, "sb": sb, "ddirs": ddirs}


def record_bands(L, did, rec):
    """Bands a record plausibly concerns: bands of the roster schools it names (re-derived, agreeing records
    only) UNION bands of its intended (discovery-query) schools. Empty = unknown."""
    rh = L["RH"].get(rec["rec_key"]) or {}
    bs = set(rh.get("bands") or [])
    for sc in rec.get("intended_schools") or []:
        bs |= L["sb"].get(did, {}).get(sc, set())
    return bs


# ----------------------------- receipts (D2 / D5) -----------------------------
def load_reps(L):
    reps, missing = [], 0
    for e in L["exts"]:
        f = EXTRACTIONS_DIR / pathlib.Path(e["receipt_path"] or "").name
        if not e["receipt_path"] or not f.exists():
            missing += 1
            continue
        doc = json.loads(f.read_text())
        for r in (doc.get("district") or {}).get("reps") or []:
            voters = [cl for cl in r.get("calls") or [] if cl.get("role") == "voter"]
            per_voter = [{CA._norm(fa.get("school_name") or fa.get("school") or "") for fa in cl.get("facts") or []}
                         - {""} for cl in voters]
            names = set().union(*per_voter) if per_voter else set()
            out = Counter()
            for a in r.get("accepted") or []:
                m = a.get("method")
                out[m if m in OUTC else "accepted:other"] += 1
            for u in r.get("unresolved") or []:
                out[BC.classify({"method": u.get("reason"),
                                 "detail_json": json.dumps({"starts": u.get("starts") or {},
                                                            "ends": u.get("ends") or {}})})] += 1
            sig, intended, _ = L["rsig"].get(r["rec_key"], ({}, [], None))
            reps.append({"did": e["district_id"], "eid": e["extraction_id"], "rec_key": r["rec_key"],
                         "file": r.get("file"), "kind": r.get("kind"), "n_names": len(names),
                         "n_max": max((len(v) for v in per_voter), default=0), "out": out,
                         "facts": [(x.get("band"), x.get("school"), "acc") for x in r.get("accepted") or []]
                         + [(x.get("band"), x.get("school"), "unres") for x in r.get("unresolved") or []],
                         "lc": lclass(L["labels"].get(r["rec_key"])), "rsh": sig.get("roster_school_names_hit"),
                         "intended": intended,
                         "ptok": max((cl.get("prompt_tokens") or 0 for cl in voters), default=0),
                         "nchars": L["nchars"].get((r["rec_key"], r.get("file")))})
    last = {}
    for r in reps:
        last[(r["rec_key"], r["file"])] = max(last.get((r["rec_key"], r["file"]), r["eid"]), r["eid"])
    for r in reps:
        r["latest"] = last[(r["rec_key"], r["file"])] == r["eid"]
    return reps, missing


def n_unres(o):
    return sum(v for k, v in o.items() if k.startswith(("disagree", "degenerate", "band_dis", "other")))


def n_acc(o):
    return sum(o.values()) - n_unres(o)


# ----------------------------- checks -----------------------------
def d1(L):
    print("== D1: can page scope be told without labels? (canonical tier A/B, human-labeled) ==")
    rows = []
    for did in sorted(L["R"]):
        for r in L["R"][did]:
            if r["tier"] not in ("A", "B") or not r["label"]:
                continue
            rh = L["RH"].get(r["rec_key"]) or {}
            rows.append({"did": did, "lc": lclass(r["label"]), "label": r["label"], "rsh": rh.get("stored"),
                         "rs": rh.get("roster_size"), "nb": len(rh["bands"]) if rh.get("bands") is not None else None})
    if not rows:
        print(f"  {NOTHING}")
        return None
    print(f"  POPULATION: {len({x['did'] for x in rows})} districts holding >=1 human-labeled canonical tier-A/B record "
          f"({len(rows)} records; of {len(L['R'])} districts with records, {len(L['P'])} production districts) — "
          f"NOT the 80 production districts of D3/D4")
    voc = Counter((x["label"], x["lc"]) for x in rows)
    print("  label vocabulary found -> class: " + ", ".join(f"{lab}->{c} ({n})" for (lab, c), n in sorted(voc.items())))
    print(f"  re-derived roster hits agree with stored count: {dict(sorted(L['agree'].items()))} "
          f"(all canonical tier-A/B records; 'nbands' uses agreeing records only)")
    for c in ("hub", "school_level", "other_target", "non_target"):
        xs = [x for x in rows if x["lc"] == c]
        if not xs:
            print(f"    {c:<13}{NOTHING}")
            continue
        dist = Counter(min(x["rsh"] or 0, 10) for x in xs)
        nb = Counter(x["nb"] for x in xs if x["nb"] is not None)
        shares = sorted((x["rsh"] or 0) / x["rs"] for x in xs if x["rs"])
        med = shares[len(shares) // 2] if shares else None
        rsz = sorted(x["rs"] for x in xs if x["rs"] is not None)
        print(f"    {c:<13}n={len(xs):>4}  roster hits (10=10+): {dict(sorted(dist.items()))}")
        print(f"    {'':<13}         distinct bands named: {dict(sorted(nb.items()))}; median share of roster "
              f"keys: {med if med is None else round(med, 3)} (roster keys: median "
              f"{rsz[len(rsz) // 2] if rsz else None})")
    rules = [(f"hits>={k}", (lambda k: lambda x: (x["rsh"] or 0) >= k)(k)) for k in (1, 2, 3, 4, 5, 6, 8, 10)]
    rules += [(f"share>={s}", (lambda s: lambda x: bool(x["rs"]) and (x["rsh"] or 0) / x["rs"] >= s)(s))
              for s in (0.25, 0.5, 0.75)]
    rules += [(f"nbands>={k}", (lambda k: lambda x: (x["nb"] or 0) >= k)(k)) for k in (2, 3)]
    rules += [("guessed_topology hub test per record (hits>=max(2,0.5*roster))",
               lambda x: bool(x["rs"]) and (x["rsh"] or 0) >= max(2, x["rs"] * 0.5))]
    res = {}
    for pop_name, keep in (("hub vs all other labeled", lambda x: True),
                           ("hub vs school-level only", lambda x: x["lc"] in ("hub", "school_level"))):
        print(f"  -- sweep: {pop_name} --")
        for hv in ("DEV", "TEST", "POOLED"):
            xs = [x for x in rows if keep(x) and (hv == "POOLED" or half(x["did"]) == hv)]
            pos = sum(x["lc"] == "hub" for x in xs)
            print(f"    [{hv}] records={len(xs)} hubs={pos} districts={len({x['did'] for x in xs})}")
            if not xs or not pos:
                print(f"      {NOTHING}")
                continue
            for name, f in rules:
                tp = sum(1 for x in xs if f(x) and x["lc"] == "hub")
                fp = sum(1 for x in xs if f(x) and x["lc"] != "hub")
                print(f"      {name:<62} precision {wilson(tp, tp + fp):<46} recall {wilson(tp, pos)}")
                res[(pop_name, hv, name)] = (tp, fp, pos)
    return res


def d1b(L):
    """District-level: the ingest's `district.guessed_topology` vs the human-derived labeled topology —
    recomputed live with `build_signals.derive_labeled_topology` over the canonical records' labels (the
    stored `district.labeled_topology` is reported alongside; it is only refreshed on a label write)."""
    print("\n== D1b: district topology — guessed_topology (signals) vs labeled_topology (human labels) ==")
    print(f"  POPULATION: every district with canonical records ({len(L['R'])}), reviewed or not — a different "
          f"population from D1 (labeled records only) and D3/D4 (production districts only)")
    rows = []
    for did in sorted(L["R"]):
        g, stored, nces = L["dtopo"].get(did, (None, None, None))
        lab = BS.derive_labeled_topology([r["label"] for r in L["R"][did]], nces)
        rows.append((did, g, lab, stored))
    if not rows:
        print(f"  {NOTHING}")
        return None
    stale = sum(1 for _, _, lab, st in rows if st is not None and st != lab)
    print(f"  districts={len(rows)}; stored labeled_topology != live recompute: {stale} (stored NULL: "
          f"{sum(1 for *_, st in rows if st is None)})")
    gs = sorted({g or "None" for _, g, _, _ in rows})
    ls = sorted({lab for _, _, lab, _ in rows})
    print("    " + "labeled (rows) / guessed (cols)".ljust(34) + "".join(f"{g:>12}" for g in gs) + f"{'n':>6}")
    for lab in ls:
        cnt = Counter(g or "None" for _, g, lb, _ in rows if lb == lab)
        print(f"    {lab:<34}" + "".join(f"{cnt.get(g, 0):>12}" for g in gs) + f"{sum(cnt.values()):>6}")
    # agreement by class, over districts the labels actually classify as hub-bearing or per-school
    hubish, persch = ("district_hub", "mixed"), ("per_school", "incomplete_coverage")
    hl = [r for r in rows if r[2] in hubish]
    pl = [r for r in rows if r[2] in persch]
    unrev = {did for did in L["R"] if not any(r["label"] for r in L["R"][did])}   # never reviewed: no label at all
    tp = sum(1 for r in hl if r[1] == "hub")
    fp = sum(1 for r in rows if r[1] == "hub" and r[2] not in hubish)
    fp_rev = sum(1 for r in rows if r[1] == "hub" and r[2] not in hubish and r[0] not in unrev)
    print(f"  labeled hub-bearing (district_hub|mixed) guessed 'hub': recall {wilson(tp, len(hl))}")
    print(f"  guessed 'hub' that is hub-bearing: precision WITH never-reviewed districts counted as false "
          f"positives {wilson(tp, tp + fp)}; WITHOUT them (reviewed districts only; {len(unrev)} never-reviewed "
          f"districts, {fp - fp_rev} of them guessed 'hub') {wilson(tp, tp + fp_rev)}")
    print(f"  labeled per_school|incomplete_coverage guessed 'per_school': "
          f"{wilson(sum(1 for r in pl if r[1] == 'per_school'), len(pl))}")
    for hv in ("DEV", "TEST", "POOLED"):
        inh = (lambda d: True) if hv == "POOLED" else (lambda d, hv=hv: half(d) == hv)
        hh = [r for r in hl if inh(r[0])]
        t = sum(1 for r in hh if r[1] == "hub")
        f = sum(1 for r in rows if inh(r[0]) and r[1] == "hub" and r[2] not in hubish)
        fr = sum(1 for r in rows if inh(r[0]) and r[1] == "hub" and r[2] not in hubish and r[0] not in unrev)
        print(f"    [{hv}] hub recall {wilson(t, len(hh))}; hub precision with never-reviewed {wilson(t, t + f)}, "
              f"without {wilson(t, t + fr)}")
    return tp, len(hl), fp, fp_rev


def d2(L, reps):
    print("\n== D2: do collisions concentrate on multi-school representations? (production reps) ==")
    if not reps:
        print(f"  {NOTHING}")
        return None
    latest = [r for r in reps if r["latest"]]
    tot = Counter()
    for r in reps:
        tot.update(r["out"])
    ltot = Counter()
    for r in latest:
        ltot.update(r["out"])
    runs_per = Counter((r["rec_key"], r["file"]) for r in reps)
    print(f"  POPULATION: {len({r['did'] for r in reps})} production districts; {len(reps)} production rep-RUNS = "
          f"{len(latest)} distinct (record, file) reps; {sum(1 for v in runs_per.values() if v > 1)} reps were run "
          f"2-{max(runs_per.values())} times (7->6 / redo re-extractions).")
    print(f"  ALL RUNS (each re-run counted again): groups " + ", ".join(f"{k}={tot.get(k, 0)}" for k in OUTC))
    print(f"  receipt unresolved total over ALL runs={n_unres(tot)} vs school_fact production unresolved={L['sf_unres']} "
          f"({'MATCH' if n_unres(tot) == L['sf_unres'] else 'MISMATCH'}) — school_fact counts every run, so this total "
          f"overstates the unresolved groups a district-band actually holds")
    print(f"  LATEST RUN PER REP (PRIMARY below): groups {sum(ltot.values())}, unresolved {n_unres(ltot)} "
          f"({ltot['disagree:one_voter']} one-voter-only) — the merged state; all-runs figures are "
          f"{n_unres(tot) / n_unres(ltot):.2f}x as large" if n_unres(ltot) else f"  LATEST RUN PER REP: {NOTHING}")

    def bucket_rate(rs, key, buckets):
        g = sum(sum(r["out"].values()) for r in rs if key(r) in buckets)
        u = sum(n_unres(r["out"]) for r in rs if key(r) in buckets)
        return g, u

    def nb(n):
        return "0" if n == 0 else "1" if n == 1 else "2-5" if n <= 5 else "6-15" if n <= 15 else "16+"

    def table(title, rs, key, order):
        print(f"  by {title}:")
        print(f"    {'bucket':<14}{'reps':>5}{'w/unres':>8}{'groups':>7}{'unres':>6}{'2-voter':>8}   "
              f"{'unresolved rate (of groups)':<44}{'one-voter-only share (of unresolved)'}")
        out = {}
        for b in order:
            sub = [r for r in rs if key(r) == b]
            if not sub:
                print(f"    {str(b):<14}{NOTHING}")
                continue
            o = Counter()
            for r in sub:
                o.update(r["out"])
            g, u = sum(o.values()), n_unres(o)
            print(f"    {str(b):<14}{len(sub):>5}{sum(1 for r in sub if n_unres(r['out'])):>8}{g:>7}{u:>6}"
                  f"{o['disagree:two_voter']:>8}   {wilson(u, g):<44}{wilson(o['disagree:one_voter'], u)}")
            out[b] = (len(sub), g, u, o["disagree:one_voter"], o["disagree:two_voter"])
        return out

    def rb(n):
        return "?" if n is None else "0" if n == 0 else "1" if n == 1 else "2-5" if n <= 5 else "6+"

    def tb(n):
        return "<2k" if n < 2000 else "2k-8k" if n < 8000 else "8k-32k" if n < 32000 else "32k+"

    def cb(n):
        return "binary/none" if n is None else "<2k" if n < 2000 else "2k-10k" if n < 10000 else "10k-50k" \
            if n < 50000 else "50k+"
    print("  single-school (bucket 1) vs multi-school (>=2) unresolved rate under each way of counting "
          "(the direction holds in all four; the absolute counts do not):")
    for rn, rs in (("all runs", reps), ("latest run per rep", latest)):
        for kn, key in (("union of voters' names", "n_names"), ("per-voter maximum", "n_max")):
            g1, u1 = bucket_rate(rs, lambda r, key=key: nb(r[key]), ("1",))
            gm, um = bucket_rate(rs, lambda r, key=key: nb(r[key]), ("2-5", "6-15", "16+"))
            tag = "  <- PRIMARY" if rn.startswith("latest") and kn.startswith("per-voter") else ""
            print(f"    {rn:<20}{kn:<24} single {wilson(u1, g1)}   multi {wilson(um, gm)}{tag}")
    spur = [r for r in latest if r["n_names"] >= 2 and r["n_max"] <= 1]
    sg = sum(sum(r["out"].values()) for r in spur)
    print(f"  latest-run reps in the union '>=2 schools' bucket though NO single voter returned more than one school "
          f"(two voters spelling one school differently): {len(spur)} reps, {sum(n_unres(r['out']) for r in spur)} "
          f"unresolved of {sg} groups ({sum(r['out']['disagree:one_voter'] for r in spur)} one-voter-only) — this "
          f"is a naming artefact, not a multi-school page")
    print("  == PRIMARY tables: LATEST run per rep, bucketed by the PER-VOTER MAXIMUM of distinct schools ==")
    a = table("max distinct schools returned by any ONE voter (latest run per rep)", latest, lambda r: nb(r["n_max"]),
              ("0", "1", "2-5", "6-15", "16+"))
    table("rep label class (live label; latest run per rep)", latest, lambda r: r["lc"], LCLASSES)
    table("stored roster_school_names_hit (latest run per rep)", latest, lambda r: rb(r["rsh"]), ("0", "1", "2-5", "6+", "?"))
    table("max voter prompt tokens (latest run per rep)", latest, lambda r: tb(r["ptok"]), ("<2k", "2k-8k", "8k-32k", "32k+"))
    table("representation n_chars (latest run per rep)", latest, lambda r: cb(r["nchars"]),
          ("binary/none", "<2k", "2k-10k", "10k-50k", "50k+"))
    one = Counter()
    for r in latest:
        if r["out"]["disagree:one_voter"]:
            one[nb(r["n_max"])] += r["out"]["disagree:one_voter"]
    print(f"  one-voter-only groups by per-voter-max bucket (latest run): {dict(sorted(one.items()))} "
          f"(share in reps whose one voter returned >=6 schools: {pct(one['6-15'] + one['16+'], sum(one.values()))})")
    print("  == SECONDARY (the first version's view): ALL runs, UNION of voters' names — each re-run counted again ==")
    table("distinct schools returned, union over voters (all runs)", reps, lambda r: nb(r["n_names"]),
          ("0", "1", "2-5", "6-15", "16+"))
    return a


def d3(L):
    print("\n== D3: what is the 'missing evidence'? (not-complete district-bands) ==")
    P = L["P"]
    fails = [(did, b, s) for did in sorted(P) for b, s in sorted(P[did]["st"].items()) if s != "complete"]
    nog = [(did, b, s) for did, b, s in fails if not BC.groups_in_band(P[did], b)]
    print(f"  production districts={len(P)}; served district-bands={sum(len(r['st']) for r in P.values())}; "
          f"not complete={len(fails)} (incomplete={sum(s == 'incomplete' for *_, s in fails)}, "
          f"empty={sum(s == 'empty' for *_, s in fails)}); of which hold NO unresolved group={len(nog)}")
    print(f"  frozen production handoffs read={L['nho'] - L['hmissing']}/{L['nho']}; records ever sent={len(L['sent'])}")
    if not fails:
        print(f"  {NOTHING}")
        return None
    # (a) unsent canonical tier-A/B records per failing district, by today's reason
    unsent = {}
    for did in sorted({d for d, *_ in fails}):
        us = [r for r in L["R"].get(did, []) if r["tier"] in ("A", "B") and r["rec_key"] not in L["sent"]]
        unsent[did] = us
    print("  (a) unsent canonical tier-A/B records in districts with a not-complete band, by TODAY's dispatch reason "
          "(district_release_input, production, redo=False):")
    rc = Counter(reason_class(*L["rel"][did][r["rec_key"]]) for did in unsent for r in unsent[did])
    lc = defaultdict(Counter)
    for did in unsent:
        for r in unsent[did]:
            lc[reason_class(*L["rel"][did][r["rec_key"]])][lclass(r["label"])] += 1
    for k, n in sorted(rc.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"      {k:<52}{n:>5}   by label class: {dict(sorted(lc[k].items()))}")
    print(f"      total unsent tier-A/B={sum(rc.values())} across "
          f"{sum(1 for d in unsent if unsent[d])}/{len(unsent)} districts")

    def cand(did):
        return [r for r in unsent.get(did, []) if L["rel"][did][r["rec_key"]][0] != "reject"]

    NARROW = ("hub-priority hold", "sibling-variant hold", "prefer-recent hold")
    # (b)/(c) per band
    res = {}
    for pop_name, pop in (("all not-complete bands", fails), ("no-unresolved-group bands", nog)):
        cls = {"A": Counter(), "B": Counter()}     # A: narrowing > never-dispatched ; B: the reverse
        by_reason = Counter()
        det = []
        narrow_split = {"A": Counter(), "B": Counter()}
        both = Counter()
        resid = []
        for did, b, s in pop:
            cs = cand(did)
            inband = [r for r in cs if b in record_bands(L, did, r)]
            unknown = [r for r in cs if not record_bands(L, did, r)]
            rej = [r for r in unsent.get(did, []) if L["rel"][did][r["rec_key"]][0] == "reject"]
            ks = {}
            if inband:
                rcs = {reason_class(*L["rel"][did][r["rec_key"]]) for r in inband}
                for r in inband:
                    by_reason[reason_class(*L["rel"][did][r["rec_key"]])] += 1
                for o, kinds in (("A", GAP_KIND), ("B", GAP_KIND_B)):
                    ks[o] = next(f"dispatch-rule gap: {name}" for name, members in kinds
                                 if members is None or rcs & set(members))
                nh = [r for r in inband if reason_class(*L["rel"][did][r["rec_key"]]) in NARROW]
                bl = {r["rec_key"]: blockers(L, did, r) for r in nh}
                if nh:
                    if any(v and all(x in L["sent"] for x in v) for v in bl.values()):
                        where = "behind an ALREADY-DISPATCHED record (every blocker sent)"
                    elif any(bl.values()):
                        where = "behind a record that was ITSELF NEVER SENT (>=1 blocker unsent)"
                    else:
                        where = "blocker not derivable"
                    both[(where, "sendable-never-dispatched in-band record ALSO present"
                          if "sendable today (never dispatched)" in rcs else "no such record")] += 1
                    for o in ks:
                        if ks[o].startswith("dispatch-rule gap: Stage-6"):
                            narrow_split[o][where] += 1
            elif unknown:
                ks = dict.fromkeys("AB", "dispatch-rule gap?: unsent candidate, band unknown (no roster hit / intended school)")
            elif cs:
                ks = dict.fromkeys("AB", "unsent candidates exist, but all concern OTHER bands")
            elif rej:
                ks = dict.fromkeys("AB", "no unsent candidate: only human/auto-REJECTED unsent tier-A/B records")
                resid.append((did, b))
            else:
                ks = dict.fromkeys("AB", "no unsent candidate: no unsent tier-A/B record at all")
                resid.append((did, b))
            for o in "AB":
                cls[o][ks[o]] += 1
            det.append((did, b, s, len(inband), len(unknown), len(cs), len(rej)))
        print(f"  (b)/(c) [{pop_name}] n={len(pop)}")
        if not pop:
            print(f"      {NOTHING}")
            continue
        for o, title in (("A", "ORDER A — narrowing > never-dispatched > tier/label gate > other (the first version's)"),
                         ("B", "ORDER B — never-dispatched > narrowing > tier/label gate > other")):
            print(f"      {title}:")
            for k, n in sorted(cls[o].items(), key=lambda kv: (-kv[1], kv[0])):
                print(f"        {k:<100}{n:>4} ({pct(n, len(pop))})")
        print("      (the two orders differ ONLY in bands that hold both a narrowing-held and a never-dispatched in-band "
              "candidate; the order is a choice, not a measurement)")
        print(f"      in-band candidate (record, band) pairs by reason: {dict(sorted(by_reason.items()))}")
        for o in "AB":
            ns = narrow_split[o]
            print(f"      bands classed Stage-6 narrowing under ORDER {o}: {sum(ns.values())} — "
                  f"{', '.join(f'{k}: {v}' for k, v in sorted(ns.items())) or NOTHING}")
        print("      all bands holding a narrowing-held in-band candidate, by where the hold sits and whether a "
              f"sendable-never-dispatched in-band record is ALSO present: {sum(both.values())}")
        for (w, o2), v in sorted(both.items()):
            print(f"        {w:<44}{o2:<56}{v:>4}")
        print(f"      residual = bands with NO unsent candidate at all: {len(resid)}. What was SENT for them "
              "(canonical records in a frozen production handoff, band via the same record_bands proxy as above; "
              "a page naming a school is not a page carrying its times):")
        if resid:
            sent_in = {(d, b): [r for r in L["R"].get(d, []) if r["rec_key"] in L["sent"]
                                and b in record_bands(L, d, r)] for d, b in resid}
            ng = {(d, b): bool(BC.groups_in_band(P[d], b)) for d, b in resid}
            named = sum(1 for k in resid if sent_in[k])
            held = sum(1 for k in resid if ng[k])
            print(f"        a sent record names a school of the band: {named}/{len(resid)}; none does: "
                  f"{len(resid) - named}/{len(resid)}; hold >=1 unresolved council group: {held}/{len(resid)}; "
                  f"sent-record-naming AND holding unresolved: {sum(1 for k in resid if sent_in[k] and ng[k])}")
            print("        reading: " + (
                f"{named} of {len(resid)} bands DID have a page naming one of their schools sent, so the absence of an "
                "UNSENT candidate does not locate the gap in discovery/capture" if named else
                "no band had a sent page naming its schools") + (
                f"; the other {len(resid) - named} have neither an unsent candidate nor a sent page naming the band "
                "(by this proxy)" if named and named < len(resid) else ""))
        res[pop_name] = {"A": cls["A"], "B": cls["B"], "resid": (len(resid), sum(1 for k in resid if
                         [r for r in L["R"].get(k[0], []) if r["rec_key"] in L["sent"] and k[1] in record_bands(L, k[0], r)]))}
        if pop_name == "no-unresolved-group bands":
            print("      per band (district band status: in-band cands / band-unknown cands / all cands / unsent rejects):")
            for did, b, s, a, u, cc, rj in det:
                print(f"        {did} {b:<11}{s:<11}{a:>3} /{u:>3} /{cc:>3} /{rj:>3}")
    return res


def d4(L):
    print("\n== D4: hub-priority's presumption (production districts, today's rule) ==")
    P = L["P"]
    hd = [did for did in sorted(P) if (L["hub"].get(did) or (None, set()))[0] is not None]
    if not hd:
        print(f"  {NOTHING}")
        return None
    held_any = [did for did in hd if L["hub"][did][1]]
    print(f"  production districts with a labeled hub winner={len(hd)}; with >=1 sibling held behind it={len(held_any)}")
    print(f"  POPULATION: {len(hd)} of the {len(P)} production districts have a labeled hub winner today; "
          f"{len(held_any)} of them hold a sibling behind it (the D4 population)")
    n_bad, n_bad_ns, n_inc, n_inc_ns = 0, 0, 0, 0
    t_bad, t_bad_ns, t_inc_ns = 0, 0, 0     # the same, restricted to districts whose hub winner WAS sent
    print(f"    {'district':<9}{'winner sent':>12}{'held':>5}  {'winner accepted bands':<30}"
          f"band status / held siblings plausibly for a not-complete band (of which ever sent)")
    for did in held_any:
        w, holds = L["hub"][did]
        recs = {r["rec_key"]: r for r in L["R"][did]}
        wb = sorted(L["acc_rec"].get(w, set()))
        flags = []
        bad = bad_ns = False
        for b, s in sorted(P[did]["st"].items()):
            if s == "complete":
                flags.append(f"{b[:4]}:ok")
                continue
            hs = [rk for rk in sorted(holds) if rk in recs and b in record_bands(L, did, recs[rk])]
            ns = [rk for rk in hs if rk not in L["sent"]]
            flags.append(f"{b[:4]}:{s[:3]} held={len(hs)} (sent {len(hs) - len(ns)})")
            n_inc += 1
            bad |= bool(hs)
            bad_ns |= bool(ns)
            n_inc_ns += bool(ns)
        n_bad += bad
        n_bad_ns += bad_ns
        if w in L["sent"]:
            t_bad += bad
            t_bad_ns += bad_ns
            t_inc_ns += sum(1 for b, s in P[did]["st"].items() if s != "complete" and any(
                rk not in L["sent"] and b in record_bands(L, did, recs[rk]) for rk in holds if rk in recs))
        print(f"    {did:<9}{str(w in L['sent']):>12}{len(holds):>5}  {','.join(wb) or '-':<30}{' '.join(flags)}")
    served_cov = sum(1 for did in held_any if set(P[did]["st"]) <= L["acc_rec"].get(L["hub"][did][0], set()))
    wsent = sum(1 for did in held_any if L["hub"][did][0] in L["sent"])
    print(f"  today's hub winner was itself in a frozen production handoff: {wsent}/{len(held_any)} "
          f"(a 'False' row = the winner changed since dispatch, e.g. a later label)")
    print(f"  hub winner's own accepted facts cover EVERY served band: {wilson(served_cov, len(held_any))}")
    print(f"  districts with a not-complete band while a held sibling plausibly for that band exists: "
          f"{n_bad}/{len(held_any)} (not-complete bands in these districts={n_inc})")
    print(f"     ... where that held sibling was NEVER sent (not even by a 7->6 re-dispatch): {n_bad_ns}/{len(held_any)} "
          f"districts, {n_inc_ns} bands")
    print(f"  UNTESTED: hub winner was NEVER sent in {len(held_any) - wsent} of {len(held_any)} districts "
          f"({', '.join(did for did in held_any if L['hub'][did][0] not in L['sent']) or '-'}) — hub-priority's "
          f"presumption (the winner's facts serve the held siblings' bands) was not put to the test there")
    print(f"  TESTED-AND-FAILED = winner SENT and a not-complete band with a held sibling plausibly for it: "
          f"{t_bad}/{wsent} winners sent; of which the held sibling was NEVER sent: {wilson(t_bad_ns, wsent)} "
          f"({t_inc_ns} bands)  [first version counted /{len(held_any)}: {n_bad_ns} never-sent, {n_bad} any]")
    return n_bad, len(held_any), served_cov, n_bad_ns, n_inc_ns, wsent, t_bad, t_bad_ns, t_inc_ns


def d5(L, reps):
    print("\n== D5: school-level reps — more than one school / a school other than the INTENDED (query) school ==")
    pop = [r for r in reps if r["lc"] == "school_level" or (r["rsh"] is not None and r["rsh"] <= 1)]
    if not pop:
        print(f"  {NOTHING}")
        return None
    ctx = {}

    def rr(did):
        if did not in ctx:
            ctx[did] = quiet(S7R.consensus_context_for_district, did, {}).get("roster_recs") or {}
        return ctx[did]

    def ident(did, name, band):
        k, info = SM.resolve_school_identity(name, band, rr(did))
        sid = (info or {}).get("school_id") if (info or {}).get("rule") != "ambiguous" else None
        return k, sid

    print(f"  POPULATION: {len({r['did'] for r in pop})} production districts; {len(pop)} rep-RUNS = "
          f"{len({(r['rec_key'], r['file']) for r in pop})} distinct reps = {len({r['rec_key'] for r in pop})} records "
          f"(the union of 'label school-level' and 'roster hits <= 1'); by label class "
          f"{dict(sorted(Counter(r['lc'] for r in pop).items()))} — the roster-hit proxy admits human-labeled HUBS")
    print("  'the page's own school' below = the SINGLE intended discovery-query school (`record.intended_schools`): "
          "the school the SERP query was written for, NOT shown to be the school the page is about. A 'different "
          "school' fact therefore also fits 'the query surfaced another school's page'; see the text test.")
    out = {}
    for sub_name, sub in (("PRIMARY: human label = school-level", [r for r in pop if r["lc"] == "school_level"]),
                          ("PROXY: stored roster hits <= 1, any label (admits hub-labeled pages)",
                           [r for r in pop if r["rsh"] is not None and r["rsh"] <= 1]),
                          ("UNION of the two (the first version's D5 population)", pop)):
        out[sub_name.split(":")[0].split(" ")[0]] = d5_one(L, sub, sub_name, ident)
    return out


def d5_one(L, pop, name, ident):
    print(f"  -- {name}: rep-runs={len(pop)} --")
    if not pop:
        print(f"    {NOTHING}")
        return None
    rows = []
    multi = Counter()
    own = Counter()
    for r in pop:
        schools = {CA._norm(s) for _, s, _ in r["facts"] if s}
        multi["facts for >1 school" if len(schools) > 1 else ("1 school" if schools else "no fact")] += 1
        row = {"did": r["did"], "rep": (r["rec_key"], r["file"]), "rk": r["rec_key"], "lc": r["lc"],
               "latest": r["latest"], "der": False, "wrong": False, "txt": None, "txt_key": False}
        rows.append(row)
        if len(r["intended"]) != 1:
            own["own school not derivable (intended schools != 1)"] += 1
            continue
        if not schools:
            own["no fact"] += 1
            continue
        sc = r["intended"][0]
        bands = sorted(L["sb"].get(r["did"], {}).get(sc, set())) or [None]
        ok, osid = ident(r["did"], sc, bands[0])
        kinds = set()
        for b, s, _ in r["facts"]:
            fk, fsid = ident(r["did"], s, b)
            if (osid and fsid == osid) or fk == ok:
                kinds.add("own")
            elif osid and fsid and fsid != osid:
                kinds.add("other-resolved")
            else:
                kinds.add("other-unresolved")
        if kinds == {"own"}:
            own["own school only"] += 1
            k = "own school only"
        elif "own" in kinds:
            k = "own school + " + "/".join(sorted(kinds - {"own"}))
            own[k] += 1
        else:
            k = "NOT own school: " + "/".join(sorted(kinds))
            own[k] += 1
        row["der"] = True
        row["wrong"] = k.startswith(("NOT own", "own school +")) and "other-resolved" in k
        basis = page_basis(L, r["did"], r["rec_key"])
        nk = SM.norm_school(sc)
        row["txt"] = None if basis is None or not nk else nk in basis
        hits = (L["RH"].get(r["rec_key"]) or {}).get("hits")
        row["txt_key"] = bool(nk) and hits is not None and nk in hits
    for k, n in sorted(multi.items()):
        print(f"    {k:<40}{n:>5} ({pct(n, len(pop))})")
    k1 = multi["facts for >1 school"]
    print(f"    rep-runs returning facts for >1 school: {wilson(k1, len(pop))}")
    print("  vs the INTENDED (discovery-query) school; identity via resolve_school_identity:")
    for k, n in sorted(own.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"    {k:<64}{n:>5}")
    der = [x for x in rows if x["der"]]
    wr = [x for x in der if x["wrong"]]
    print(f"    RUN level: derivable={len(der)}; a fact for a DIFFERENT resolved roster school: {wilson(len(wr), len(der))}")
    for lvl, key in (("distinct REP (record, file), wrong in any run", "rep"), ("distinct RECORD, wrong in any run", "rk")):
        ds = {x[key] for x in der}
        ws = {x[key] for x in wr}
        print(f"    {lvl}: {wilson(len(ws), len(ds))}")
    lat = [x for x in der if x["latest"]]
    print(f"    latest run per rep only: {wilson(sum(x['wrong'] for x in lat), len(lat))}")
    ot = [x for x in der if not x["wrong"]]
    print(f"    is the INTENDED school's roster key among the record's re-derived roster hits (named on the page)?  "
          f"'wrong' runs: {sum(x['txt_key'] for x in wr)}/{len(wr)}; all other derivable runs: "
          f"{sum(x['txt_key'] for x in ot)}/{len(ot)}  (a markedly lower share for 'wrong' runs fits 'the query surfaced "
          f"another school's page'; it does not by itself show the page was that school's)")
    tw = [x for x in wr if x["txt"] is not None]
    to = [x for x in ot if x["txt"] is not None]
    print(f"      same test, looser (the normalised school name anywhere in the roster-basis text, roster key or not): "
          f"'wrong' {sum(x['txt'] for x in tw)}/{len(tw)}; other {sum(x['txt'] for x in to)}/{len(to)}")
    if wr:
        print(f"    'wrong' runs by label class: {dict(sorted(Counter(x['lc'] for x in wr).items()))}")
    byd = Counter(x["did"] for x in wr)
    dd = Counter(x["did"] for x in der)
    print(f"    concentration: 'wrong' runs come from {len(byd)} districts; top: "
          + ", ".join(f"{d} {n}/{dd[d]}" for d, n in byd.most_common(5))
          + f"; without the top 2: {sum(byd.values()) - sum(n for _, n in byd.most_common(2))}/"
          f"{len(der) - sum(dd[d] for d, _ in byd.most_common(2))}")
    return k1, len(pop), len(wr), len(der), len({x['rep'] for x in wr}), len({x['rk'] for x in wr})


def main():
    L = load()
    reps, rmiss = load_reps(L)
    print(f"DATA_ROOT={'default' if paths.data_root_is_default() else 'LCT_DATA_ROOT'}; districts with records={len(L['R'])}; "
          f"production districts={len(L['P'])}; production extraction runs={len(L['exts'])} (receipt missing: {rmiss}); "
          f"frozen production handoffs={L['nho']} (unreadable {L['hmissing']})\n")
    if not L["P"] and not L["R"]:
        print(NOTHING)
        return
    r1 = d1(L)
    r1b = d1b(L)
    r2 = d2(L, reps)
    r3 = d3(L)
    r4 = d4(L)
    r5 = d5(L, reps)
    print("\n== VERDICT ==")
    if r3:
        for pop_name, d in r3.items():
            n = sum(d["A"].values())
            for o in "AB":
                cls = d[o]
                disp = sum(v for k, v in cls.items() if k.startswith("dispatch-rule gap:"))
                narrow = sum(v for k, v in cls.items() if k.startswith("dispatch-rule gap: Stage-6"))
                never = sum(v for k, v in cls.items() if k.startswith("dispatch-rule gap: sendable"))
                gate = sum(v for k, v in cls.items() if k.startswith("dispatch-rule gap: Stage-5"))
                unk = sum(v for k, v in cls.items() if k.startswith("dispatch-rule gap?"))
                nrej = sum(v for k, v in cls.items() if k.startswith("no unsent candidate: only"))
                nnone = sum(v for k, v in cls.items() if k.startswith("no unsent candidate: no unsent"))
                rest = n - disp - unk - nrej - nnone
                print(f"  [{pop_name}] order {o} n={n}: an unsent candidate for THIS band exists in {disp} "
                      f"({pct(disp, n)}) — Stage-6 narrowing {narrow}, sendable-but-never-dispatched {never}, Stage-5 "
                      f"tier/label gate {gate}, other {disp - narrow - never - gate}; band unknown {unk}; NO unsent "
                      f"candidate {nrej + nnone} ({pct(nrej + nnone, n)}: only-rejected {nrej}, no unsent tier-A/B at "
                      f"all {nnone}); other-band only {rest}")
            nres, nsent = d["resid"]
            print(f"  [{pop_name}] of the {nres} no-unsent-candidate bands, {nsent} have a SENT record naming a school "
                  f"of the band (record_bands proxy) — the residual is not attributable to discovery/capture")
    else:
        print(f"  gap split: {NOTHING}")
    if r2:
        one = r2.get("1", (0, 0, 0, 0, 0))
        multi = [v for k, v in r2.items() if k in ("2-5", "6-15", "16+")]
        big = [v for k, v in r2.items() if k in ("6-15", "16+")]
        gm, um = sum(v[1] for v in multi), sum(v[2] for v in multi)
        gb, ub = sum(v[1] for v in big), sum(v[2] for v in big)
        tu, t1 = sum(v[2] for v in r2.values()), sum(v[3] for v in r2.values())
        print(f"  collisions (LATEST run per rep, per-voter-max bucket): unresolved rate single-school reps "
              f"{wilson(one[2], one[1])}; >=2 schools {wilson(um, gm)}; >=6 schools {wilson(ub, gb)}. Reps with a voter "
              f"returning >=2 schools carry {um}/{tu} unresolved groups and {sum(v[3] for v in multi)}/{t1} "
              f"one-voter-only groups; >=6 schools carry {ub}/{tu} and {sum(v[3] for v in big)}/{t1}")
    else:
        print(f"  collisions: {NOTHING}")
    if r1:
        for pop_name in ("hub vs all other labeled", "hub vs school-level only"):
            best = None
            for (p, hv, name), (tp, fp, pos) in sorted(r1.items()):
                if p != pop_name or hv != "DEV" or not tp:
                    continue
                f1 = 2 * tp / (2 * tp + fp + (pos - tp))
                if best is None or f1 > best[0]:
                    best = (f1, name)
            if best:
                parts = []
                for hv in ("DEV", "TEST", "POOLED"):
                    tp, fp, pos = r1.get((pop_name, hv, best[1]), (0, 0, 0))
                    parts.append(f"{hv} precision {wilson(tp, tp + fp)}, recall {wilson(tp, pos)}")
                print(f"  page scope [{pop_name}]: best DEV-F1 rule '{best[1]}' (DEV F1={best[0]:.2f}): "
                      + "; ".join(parts))
            else:
                print(f"  page scope [{pop_name}]: {NOTHING}")
    else:
        print(f"  page scope: {NOTHING}")
    if r1b and r1b[1]:
        print(f"  district topology (all {len(L['R'])} districts with records): guessed 'hub' recovers {r1b[0]}/{r1b[1]} "
              f"hub-bearing districts; precision {wilson(r1b[0], r1b[0] + r1b[2])} counting never-reviewed districts as "
              f"false positives, {wilson(r1b[0], r1b[0] + r1b[3])} over reviewed districts only")
    else:
        print(f"  district topology: {NOTHING}")
    if r4:
        print(f"  hub-priority: winner never sent in {r4[1] - r4[5]}/{r4[1]} held-sibling districts (untested). Of the "
              f"{r4[5]} winners sent, {r4[6]} have a not-complete band with a held sibling plausibly for it, {r4[7]} "
              f"with that sibling NEVER sent ({r4[8]} bands); all-district figures: {r4[0]}/{r4[1]}, {r4[3]} never "
              f"sent. The winner's own facts cover every served band in {r4[2]}/{r4[1]}")
    else:
        print(f"  hub-priority: {NOTHING}")
    if r5:
        for k, v in r5.items():
            if v:
                print(f"  school-level reps [{k}]: >1 school {v[0]}/{v[1]} runs; a different resolved roster school "
                      f"{v[2]}/{v[3]} runs = {v[4]} distinct reps = {v[5]} records")
            else:
                print(f"  school-level reps [{k}]: {NOTHING}")
    else:
        print(f"  school-level reps: {NOTHING}")


if __name__ == "__main__":
    main()
