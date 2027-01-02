#!/usr/bin/env python3
"""Stage 5 (gate@5) baseline — the live tier/decision vs the human label, against an automation bar.

READ-ONLY. Rerunnable. No pipeline stage runs, no DB writes, no paid calls. Imports the LIVE
production predicates rather than re-spelling them (#879's rule):

  * the CANONICAL population ............ `release.CANONICAL_RECORD_WHERE` (what `decide()` runs over)
  * the record loader + shaping ......... `release.load_districts_records`
  * the auto operating point ............ `release.decide` (called with the human label/facets REMOVED —
                                          the counterfactual "what would the machine do to this record")
  * "contains bell-schedule info" ....... `release.TARGET_LABELS` (a target label → `decide` sends; any
                                          other primary label → `decide` rejects)
  * "labeled" ........................... `harness._labeled_records` (the scorecard's own predicate:
                                          status != 'unlabeled' AND primary_label IS NOT NULL)
  * tier precision/recall ............... `harness.tier_target_metrics`
  * confounder facets ................... `harness.confounder_facets` / `harness.parse_facets`
  * benchmark attribution ............... `benchmark.is_benchmark_url` (record grain, gt://) +
                                          `benchmark.all_benchmark_district_ids` (district membership) +
                                          `benchmark.IS_BENCHMARK_PROVENANCE_SQL` (fact provenance)
  * random tier-D audit ................. `exploration_live.coverage` (the live #211 draw)
  * handoff files ....................... `paths.resolve_handoff_file` (#1113/#1114)

The automation bar under test (Ian, 2026-12-01): advance >= 95% of documents that DO contain
bell-schedule / instructional-minute info (recall); do NOT advance >= 99.7% of documents without it
(specificity); and >= 95% of districts dispatched to Stage 7 yield bell-schedule info.

Benchmark handling. `gt://` records are injected curation artifacts, not web documents — they are
excluded from every document metric and counted on their own. The 27 benchmark-MEMBER districts
(batch_00000) hold real web captures labeled by the same human; their records are reported as a
separate cohort (BENCH), and the headline cohort (PRIMARY) is non-benchmark districts only. ALL =
PRIMARY + BENCH (gt:// still excluded).

Check-map:
  C1  corpus: records (all / canonical / gt://), labeled vs unlabeled by tier, districts, label counts,
      label orphans (#923: label rows with no record).
  C2  tier x human label confusion (canonical, labeled): per-tier positive/negative/unusable; precision
      of A and A+B; recall of A+B; per-tier labeled fraction (the selection-bias denominator); a
      tier-stratified (MAR-within-tier) extrapolation that is an ASSUMPTION, not a measurement.
  C3  the auto operating point (`decide` with no label): advance=send, recall & specificity vs the
      95% / 99.7% bar, Wilson 95% intervals; plus the looser "not rejected" (send|hold) point.
  C4  separability on `record.sort_score`: deciles of positives vs negatives + rank AUC; and the
      AUC of the tier ordering itself.
  C5  human workload per district: canonical records, labeled records, positives (median/mean/max).
  C6  what the A/B false positives are: confounder facets, primary label, fired target detectors.
  C7  district yield at Stage 7: production-extracted districts with >=1 accepted fact (benchmark
      provenance excluded), plus a REP-level read of every production handoff record: did the
      dispatched record yield an accepted fact — split by decision reason (human target label vs
      auto tier-A).
  C8  the live random tier-D audit (#211): the only unbiased estimate of the tier-D miss rate.

Every check prints an explicit `NOTHING MEASURED` verdict on an empty sweep.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-01-stage5-tier-vs-label-baseline-measure.py
"""
from __future__ import annotations

import json
import math
import statistics as st
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.stage5_filter import exploration_live as XL
from infrastructure.acquisition.stage5_filter import harness as H
from infrastructure.acquisition.stage5_filter import release as REL

NOTHING = "NOTHING MEASURED"
BAR_RECALL, BAR_SPEC, BAR_DISTRICT = 0.95, 0.997, 0.95
TIERS = ("A", "B", "C", "D")


# ----------------------------- small, non-production helpers -----------------------------
def wilson(k: int, n: int, z: float = 1.96):
    """95% Wilson score interval for k/n (statistics, not a pipeline predicate)."""
    if n == 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(c - h, 4), round(c + h, 4))


def pct(k, n):
    return f"{k}/{n} = {k / n:.4f}" if n else f"{k}/0 = n/a"


def auc(pos, neg):
    """Mann-Whitney rank AUC, ties counted 1/2. P(score(pos) > score(neg))."""
    if not pos or not neg:
        return None
    allv = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg])
    ranks, i = {}, 0
    rank_sum_pos = 0.0
    while i < len(allv):
        j = i
        while j < len(allv) and allv[j][0] == allv[i][0]:
            j += 1
        r = (i + 1 + j) / 2.0
        rank_sum_pos += r * sum(1 for x in allv[i:j] if x[1] == 1)
        i = j
    n1, n0 = len(pos), len(neg)
    return round((rank_sum_pos - n1 * (n1 + 1) / 2) / (n1 * n0), 4)


def deciles(vals):
    if len(vals) < 2:
        return vals
    q = st.quantiles(vals, n=10, method="inclusive")
    return [round(x, 2) for x in q]


def dist_stats(vals):
    if not vals:
        return "n=0"
    return (f"n={len(vals)} median={st.median(vals)} mean={st.mean(vals):.1f} "
            f"p90={sorted(vals)[int(0.9 * (len(vals) - 1))]} max={max(vals)}")


# ----------------------------- data load (one pass, live functions) -----------------------------
def load():
    with gdb.session_scope() as s:
        n_all = s.execute(text("SELECT COUNT(*) FROM record")).scalar()
        dids = [r[0] for r in s.execute(text("SELECT DISTINCT district_id FROM record ORDER BY 1"))]
        recs_by_d = REL.load_districts_records(s, dids)       # canonical, shaped, with reps
        labeled = {rk: (tier, lab) for tier, _c, lab, _sj, _fj, rk in H._labeled_records(s)}
        status = dict(s.execute(text("SELECT rec_key, status FROM label")).fetchall())
        bench_dids = BM.all_benchmark_district_ids(s)
        orphans = s.execute(text(
            """SELECT l.status, COUNT(*) FROM label l
               WHERE NOT EXISTS (SELECT 1 FROM record r WHERE r.rec_key = l.rec_key)
               GROUP BY 1 ORDER BY 1""")).fetchall()
        orphan_d = s.execute(text(
            """SELECT split_part(l.rec_key, ':', 1), COUNT(*) FROM label l
               WHERE l.status != 'unlabeled'
                 AND NOT EXISTS (SELECT 1 FROM record r WHERE r.rec_key = l.rec_key)
               GROUP BY 1 ORDER BY 2 DESC""")).fetchall()
        audit = XL.coverage(s)
    recs = []
    for did, rows in recs_by_d.items():
        for r in rows:
            r["district_id"] = did
            r["status"] = status.get(r["rec_key"], "unlabeled")
            r["is_labeled"] = r["rec_key"] in labeled
            r["gt"] = BM.is_benchmark_url(r["url"])
            r["cohort"] = "BENCH" if did in bench_dids else "PRIMARY"
            # the machine's own decision: the live decide() with the human removed
            r["auto"] = REL.decide({**r, "label": None, "label_status": None, "facets": {}})["decision"]
            recs.append(r)
    return {"n_all": n_all, "recs": recs, "orphans": orphans, "orphan_d": orphan_d,
            "bench_dids": bench_dids, "audit": audit}


def is_pos(r):
    return r["label"] in REL.TARGET_LABELS


# ----------------------------- checks -----------------------------
def c1(D):
    print("== C1: corpus ==")
    recs = D["recs"]
    if not recs:
        print(f"  {NOTHING} — no canonical records (Docker up? governance DB empty?)")
        return False
    gt = [r for r in recs if r["gt"]]
    print(f"  record rows total (incl. dup/cluster members): {D['n_all']}")
    print(f"  canonical records (release population):         {len(recs)}")
    print(f"  of which gt:// benchmark curation artifacts:    {len(gt)} (excluded from all doc metrics; "
          f"{sum(1 for r in gt if r['is_labeled'])} labeled)")
    print(f"  benchmark-member districts (batch_00000): {len(D['bench_dids'])}; "
          f"with records: {len({r['district_id'] for r in recs if r['cohort'] == 'BENCH'})}")
    for coh in ("PRIMARY", "BENCH"):
        rs = [r for r in recs if not r["gt"] and r["cohort"] == coh]
        print(f"  [{coh}] canonical non-gt records: {len(rs)}  districts: {len({r['district_id'] for r in rs})}")
        print(f"     tier   total  labeled  unsure  unlabeled  labeled%")
        for t in TIERS:
            tr = [r for r in rs if r["tier"] == t]
            nl = sum(1 for r in tr if r["is_labeled"])
            nu = sum(1 for r in tr if r["status"] == "unsure")
            print(f"     {t}     {len(tr):6d}  {nl:7d}  {nu:6d}  {len(tr) - nl:9d}  "
                  f"{(nl / len(tr) if tr else 0):.3f}")
    ng = [r for r in recs if not r["gt"] and r["is_labeled"]]
    print("  label counts by primary_label (canonical, non-gt, labeled):")
    for lab, n in Counter(r["label"] for r in ng).most_common():
        print(f"     {lab:30s} {n:5d}  {'POSITIVE' if lab in REL.TARGET_LABELS else 'negative'}")
    print(f"  label orphans (label row, no record — #923): {dict(D['orphans'])}")
    print(f"     carrying human work, by district: {D['orphan_d'][:8]}")
    return True


def cohort_rows(D, coh):
    rs = [r for r in D["recs"] if not r["gt"]]
    return rs if coh == "ALL" else [r for r in rs if r["cohort"] == coh]


def c2(D):
    print("\n== C2: tier x human label (canonical, labeled, non-gt) ==")
    for coh in ("PRIMARY", "BENCH", "ALL"):
        rs = cohort_rows(D, coh)
        lab = [r for r in rs if r["is_labeled"]]
        if not lab:
            print(f"  [{coh}] {NOTHING} — no labeled records")
            continue
        m = H.tier_target_metrics([(r["tier"], is_pos(r)) for r in lab])
        print(f"  [{coh}] labeled={len(lab)} positives={sum(1 for r in lab if is_pos(r))}")
        print(f"     tier  pos   neg(target_absent)  neg(unusable)  labeled/total  pos-rate-among-labeled")
        for t in TIERS:
            tl = [r for r in lab if r["tier"] == t]
            tot = sum(1 for r in rs if r["tier"] == t)
            p = sum(1 for r in tl if is_pos(r))
            ta = sum(1 for r in tl if r["label"] == "target_absent")
            un = sum(1 for r in tl if r["label"] == "unusable")
            print(f"     {t}    {p:4d}  {ta:18d}  {un:13d}  {len(tl):5d}/{tot:<6d}  "
                  f"{(p / len(tl) if tl else float('nan')):.3f}")
        for name in ("A", "A+B"):
            th = m["thresholds"][name]
            print(f"     tier {name:3s} as 'positive': precision={th['precision']} recall={th['recall']} "
                  f"(tp={th['tp']} fp={th['fp']} fn={th['fn']})")
        if coh == "PRIMARY":
            # precision with 'unusable' set aside (it is 'can't read', not 'no schedule')
            for name, pos_t in (("A", {"A"}), ("A+B", {"A", "B"})):
                sel = [r for r in lab if r["tier"] in pos_t and r["label"] != "unusable"]
                print(f"     tier {name} precision excluding 'unusable': "
                      f"{pct(sum(1 for r in sel if is_pos(r)), len(sel))}")
            # MAR-within-tier extrapolation — an ASSUMPTION (labeling within a tier is not random:
            # the human works attention-sorted queues), printed so its gap to C3 is visible.
            est_pos = {}
            for t in TIERS:
                tl = [r for r in lab if r["tier"] == t]
                tot = sum(1 for r in rs if r["tier"] == t)
                est_pos[t] = (sum(1 for r in tl if is_pos(r)) / len(tl) * tot) if tl else 0.0
            tot_pos = sum(est_pos.values())
            print("     MAR-within-tier extrapolated positives (ASSUMPTION, not measured): "
                  + ", ".join(f"{t}={est_pos[t]:.0f}" for t in TIERS) + f"  total={tot_pos:.0f}")
            if tot_pos:
                print(f"     -> extrapolated recall of A = {est_pos['A'] / tot_pos:.3f}, "
                      f"of A+B = {(est_pos['A'] + est_pos['B']) / tot_pos:.3f}")
    print("  SELECTION BIAS: recall above is over LABELED positives only. Tiers C/D are largely "
          "unreviewed, so every recall here is an UPPER BOUND on true recall; see C8 for the only "
          "random tier-D sample.")


def c3(D):
    print("\n== C3: the auto operating point — live decide() with the human label removed ==")
    for coh in ("PRIMARY", "ALL"):
        lab = [r for r in cohort_rows(D, coh) if r["is_labeled"]]
        if not lab:
            print(f"  [{coh}] {NOTHING}")
            continue
        P = [r for r in lab if is_pos(r)]
        N = [r for r in lab if not is_pos(r)]
        print(f"  [{coh}] auto decision mix over labeled: {dict(Counter(r['auto'] for r in lab))}")
        for name, adv in (("advance = send (auto-dispatch, today's no-human point)", {"send"}),
                          ("advance = send|hold (everything not auto-rejected)", {"send", "hold"})):
            tp = sum(1 for r in P if r["auto"] in adv)
            fp = sum(1 for r in N if r["auto"] in adv)
            tn = len(N) - fp
            print(f"   {name}")
            print(f"     recall      {pct(tp, len(P))}  CI95={wilson(tp, len(P))}  bar {BAR_RECALL}  "
                  f"{'MEETS' if P and tp / len(P) >= BAR_RECALL else 'FAILS'}")
            print(f"     specificity {pct(tn, len(N))}  CI95={wilson(tn, len(N))}  bar {BAR_SPEC}  "
                  f"{'MEETS' if N and tn / len(N) >= BAR_SPEC else 'FAILS'}")
            print(f"     precision   {pct(tp, tp + fp)}   (false advances: {fp})")
        print("     reasons for auto 'hold' on labeled positives: "
              f"{dict(Counter(REL.decide({**r, 'label': None, 'label_status': None, 'facets': {}})['reason'] for r in P if r['auto'] == 'hold'))}")
    allrs = cohort_rows(D, "ALL")
    print(f"  auto decision mix over ALL canonical non-gt (labeled+unlabeled): "
          f"{dict(Counter(r['auto'] for r in allrs))}")
    # Population-level extrapolation (ASSUMPTION: labels are missing-at-random within each
    # (tier, auto-decision) cell). Labeled negatives over-represent A/B, so labeled-set specificity
    # understates population specificity; this shows by how much. Not a measurement.
    rs = cohort_rows(D, "PRIMARY")
    cells = defaultdict(list)
    for r in rs:
        cells[(r["tier"], r["auto"])].append(r)
    est_pos = est_neg = pos_send = neg_send = 0.0
    for (t, a), cr in cells.items():
        lab = [r for r in cr if r["is_labeled"]]
        if not lab:
            lab = [r for r in rs if r["tier"] == t and r["is_labeled"]]
        rate = sum(1 for r in lab if is_pos(r)) / len(lab) if lab else 0.0
        p_, n_ = rate * len(cr), (1 - rate) * len(cr)
        est_pos += p_
        est_neg += n_
        if a == "send":
            pos_send += p_
            neg_send += n_
    if est_pos and est_neg:
        print(f"  [PRIMARY] MAR-within-(tier,decision) POPULATION extrapolation at advance=send "
              f"(ASSUMPTION): est positives={est_pos:.0f} negatives={est_neg:.0f}; "
              f"recall~{pos_send / est_pos:.3f} specificity~{1 - neg_send / est_neg:.4f}; "
              f"false sends~{neg_send:.0f} vs the {BAR_SPEC} bar's allowance of "
              f"{(1 - BAR_SPEC) * est_neg:.1f}")


def c4(D):
    print("\n== C4: separability on record.sort_score (PRIMARY, labeled) ==")
    lab = [r for r in cohort_rows(D, "PRIMARY") if r["is_labeled"] and r["sort_score"] is not None]
    pos = [r["sort_score"] for r in lab if is_pos(r)]
    neg = [r["sort_score"] for r in lab if not is_pos(r)]
    if not pos or not neg:
        print(f"  {NOTHING} — need both classes (pos={len(pos)} neg={len(neg)})")
        return
    print(f"  positives deciles (10..90%): {deciles(pos)}")
    print(f"  negatives deciles (10..90%): {deciles(neg)}")
    print(f"  distinct sort_score values over labeled: {len({r['sort_score'] for r in lab})}")
    print(f"  rank AUC(sort_score): {auc(pos, neg)}")
    trank = {"A": 3, "B": 2, "C": 1, "D": 0}
    print(f"  rank AUC(tier order A>B>C>D): "
          f"{auc([trank[r['tier']] for r in lab if is_pos(r)], [trank[r['tier']] for r in lab if not is_pos(r)])}")
    for t in TIERS:
        tp = [r["sort_score"] for r in lab if r["tier"] == t and is_pos(r)]
        tn = [r["sort_score"] for r in lab if r["tier"] == t and not is_pos(r)]
        print(f"   within tier {t}: AUC={auc(tp, tn)} (pos={len(tp)} neg={len(tn)})")
    print("  NB sort_score is documented as an INTRA-tier ordering only (combiner.py:121); AUC on it "
          "is across the whole labeled set, which is labeling-biased toward A/B.")


def c5(D):
    print("\n== C5: human workload per district (PRIMARY, canonical non-gt) ==")
    rs = cohort_rows(D, "PRIMARY")
    by = defaultdict(list)
    for r in rs:
        by[r["district_id"]].append(r)
    if not by:
        print(f"  {NOTHING}")
        return
    tot = [len(v) for v in by.values()]
    nl = [sum(1 for r in v if r["is_labeled"]) for v in by.values()]
    touched = {d: v for d, v in by.items() if any(r["is_labeled"] for r in v)}
    npos = [sum(1 for r in v if is_pos(r)) for v in touched.values()]
    print(f"  districts: {len(by)}; with >=1 label: {len(touched)}")
    print(f"  canonical records per district:   {dist_stats(tot)}")
    print(f"  labeled records per district:     {dist_stats(nl)}")
    print(f"  positives per labeled district:   {dist_stats(npos)}")
    print(f"  labeled districts with 0 positives: {sum(1 for x in npos if x == 0)}")
    ab = [sum(1 for r in v if r["tier"] in ("A", "B")) for v in by.values()]
    print(f"  A+B records per district (the review queue if C/D are skipped): {dist_stats(ab)}")


def c6(D):
    print("\n== C6: what the A/B false positives are (PRIMARY, labeled negatives in A/B) ==")
    lab = [r for r in cohort_rows(D, "PRIMARY") if r["is_labeled"]]
    for tiers in (("A",), ("B",)):
        fp = [r for r in lab if r["tier"] in tiers and not is_pos(r)]
        if not fp:
            print(f"  tier {tiers}: {NOTHING} — no labeled negatives")
            continue
        with gdb.session_scope() as s:
            fj = dict(s.execute(text("SELECT rec_key, facets_json FROM label WHERE rec_key = ANY(:k)"),
                                {"k": [r["rec_key"] for r in fp]}).fetchall())
        facets = Counter()
        untagged = 0
        for r in fp:
            cf = H.confounder_facets(fj.get(r["rec_key"]))
            if not cf:
                untagged += 1
            facets.update(cf)
        tgt_det = Counter(v["name"] for r in fp for v in (r["signals"].get("detectors") or [])
                          if v["polarity"] == "target")
        print(f"  tier {'/'.join(tiers)}: {len(fp)} false positives; primary: "
              f"{dict(Counter(r['label'] for r in fp))}")
        print(f"     with NO confounder facet tagged: {untagged} ({untagged / len(fp):.2%})")
        print(f"     confounder facets (multi-valued): {facets.most_common()}")
        print(f"     target detectors fired on them: {tgt_det.most_common()}")
        print(f"     auto decision: {dict(Counter(r['auto'] for r in fp))}")


def c7(D):
    print("\n== C7: Stage-7 yield (production extractions; benchmark provenance excluded) ==")
    prov = BM.IS_BENCHMARK_PROVENANCE_SQL.format(alias="x")
    with gdb.session_scope() as s:
        rows = s.execute(text(
            f"""SELECT x.district_id,
                       COUNT(*) FILTER (WHERE sf.status = 'accepted') AS acc,
                       COUNT(*) FILTER (WHERE sf.status = 'unresolved') AS unr
                FROM (SELECT DISTINCT district_id FROM extraction WHERE run_kind = 'production') x
                LEFT JOIN extraction e ON e.district_id = x.district_id AND e.run_kind = 'production'
                LEFT JOIN school_fact sf ON sf.extraction_id = e.extraction_id
                WHERE NOT {prov}
                GROUP BY x.district_id""")).fetchall()
        n_prov = s.execute(text(
            f"""SELECT COUNT(*) FROM (SELECT DISTINCT district_id FROM extraction
                WHERE run_kind = 'production') x WHERE {prov}""")).scalar()
        handoffs = s.execute(text(
            "SELECT handoff_hash, path, district_ids FROM handoff WHERE dispatch_type = 'production'")).fetchall()
        ext = s.execute(text(
            "SELECT extraction_id, handoff_hash, district_id, n_reps_skipped FROM extraction "
            "WHERE run_kind = 'production'")).fetchall()
        facts = s.execute(text(
            """SELECT e.handoff_hash, sf.rec_key, sf.status FROM school_fact sf
               JOIN extraction e ON e.extraction_id = sf.extraction_id
               WHERE e.run_kind = 'production'""")).fetchall()
        appr = dict(s.execute(text(
            """SELECT DISTINCT ON (district_id) district_id, disposition FROM stage8_approval
               ORDER BY district_id, approval_id DESC""")).fetchall())
    if not rows:
        print(f"  {NOTHING} — no production extractions")
        return
    dispatched_d = {d for h in handoffs for d in (h[2] or [])}
    extracted_d = {r[0] for r in rows}
    yielded = [r for r in rows if r[1] > 0]
    print(f"  districts in a production handoff: {len(dispatched_d)}; with a production extraction "
          f"(non-benchmark-provenance): {len(extracted_d)}; benchmark-provenance excluded: {n_prov}")
    print(f"  dispatched but never extracted: {len(dispatched_d - extracted_d)}")
    print(f"  districts with >=1 accepted fact: {pct(len(yielded), len(rows))}  bar {BAR_DISTRICT}")
    share = [r[1] / (r[1] + r[2]) for r in rows if (r[1] + r[2])]
    print(f"  per-district accepted/(accepted+unresolved): deciles {deciles(share)}")
    print(f"  latest gate@8 disposition among extracted: "
          f"{dict(Counter(appr.get(d, 'none') for d in extracted_d))}")
    # ---- rep (record) grain: every record a production handoff sent ----
    by_h = defaultdict(lambda: defaultdict(set))
    for hh, rk, stt in facts:
        by_h[hh][rk].add(stt)
    extracted_h = defaultdict(set)
    for _eid, hh, did, _sk in ext:
        extracted_h[hh].add(did)
    outcome = defaultdict(Counter)
    missing = 0
    for hh, pth, _dids in handoffs:
        f = paths.resolve_handoff_file(pth, hh)
        if f is None:
            missing += 1
            continue
        doc = json.loads(f.read_text())
        for d in doc.get("districts", []):
            if d["district_id"] not in extracted_h[hh]:
                continue
            for rec in d.get("records", []):
                if rec.get("decision") != "send":
                    continue
                reason = rec.get("reason", "")
                kind = ("gt://" if BM.is_benchmark_url(rec.get("url")) else
                        "human-target-label" if reason.startswith("target-label") else
                        "auto-tierA" if reason.startswith("auto:tier-A") else reason.split(":")[0])
                stt = by_h[hh].get(rec["rec_key"], set())
                o = "accepted" if "accepted" in stt else ("unresolved-only" if stt else "no-fact-row")
                outcome[kind][o] += 1
    if missing:
        print(f"  handoff files unresolvable: {missing}")
    if not outcome:
        print(f"  rep grain: {NOTHING} — no handoff records joined to an extraction")
        return
    print("  rep grain — dispatched records by why they were sent -> outcome:")
    for kind, c in sorted(outcome.items()):
        n = sum(c.values())
        print(f"     {kind:20s} n={n:4d}  accepted={c['accepted']:4d} ({c['accepted'] / n:.3f})  "
              f"unresolved-only={c['unresolved-only']:4d}  no-fact-row={c['no-fact-row']:4d}")
    print("  NB 'no-fact-row' mixes reps the council read and found nothing in with reps skipped by the "
          "mode-stability early exit (extraction.n_reps_skipped is per district, not per rep).")


def c8(D):
    print("\n== C8: the live random tier-D audit (#211, exploration_live.coverage) ==")
    a = D["audit"]
    print(f"  tier-D population={a['population_size']} sample(p={a['sample_rate']})={a['sample_size']} "
          f"audited={a['window_count']} pending={a['n_pending']} floor_n={a['floor_n']}")
    q = a["quality"]
    if not q["n"]:
        print(f"  {NOTHING} — no audited sampled rejects")
        return
    print(f"  false negatives among audited random rejects: {q['false_neg']}/{q['n']} "
          f"FNR={q['false_negative_rate']} CI95={wilson(q['false_neg'], q['n'])} "
          f"rule-of-3 bound={q['fnr_upper_bound_95']}")


def main():
    D = load()
    if not c1(D):
        return
    c2(D)
    c3(D)
    c4(D)
    c5(D)
    c6(D)
    c7(D)
    c8(D)


if __name__ == "__main__":
    main()
