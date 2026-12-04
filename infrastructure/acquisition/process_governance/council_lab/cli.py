"""Council Lab command line.

  python -m infrastructure.acquisition.process_governance.council_lab screen [...]
  python -m infrastructure.acquisition.process_governance.council_lab extract-image [...]
  python -m infrastructure.acquisition.process_governance.council_lab judge-replay <handoff_hash> [...]
  (a bare `<handoff_hash>` first argument still runs the judge replay, as the single module did)

Default = OFFLINE: cache only, zero spend, every table reproduced from cached responses. `--spend`
requires `--cap-usd` (a hard cap on the ledger total of `--scope`, cumulative across runs) and routes
every paid call through the one governor. DB access is read-only. `extract-text` is reserved (not built).
"""
from __future__ import annotations

import argparse
import random
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from infrastructure.acquisition.common import paths

from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.process_governance.council_lab import scorecard as SC
from infrastructure.acquisition.process_governance.council_lab import screen as SCR
from infrastructure.acquisition.process_governance.council_lab.governor import Governor
from infrastructure.acquisition.process_governance.council_lab.runner import Lab
from infrastructure.acquisition.process_governance.council_lab.stats import fingerprint, percentile, rate
from infrastructure.acquisition.stage6_handoff import councils as C6

TASKS = ("screen", "extract-image", "extract-text", "judge-replay")
BAKEOFF_PRIOR = "stage5-bakeoff"   # DATA_ROOT/cache/<this>/llm — the v1 screen responses (read-only)


def _lab(args, task: str, rid: str):
    """(Lab, governor|None, catalog). Offline unless --spend; --spend requires --cap-usd."""
    CLI.strip_attribution()
    if not args.spend:
        # The public catalog decides request fields (seed, reasoning) and so the cache KEY: an offline
        # replay must build the identical request the paid run built, or every seeded call misses.
        try:
            catalog = CLI.fetch_catalog()
        except Exception as e:  # noqa: BLE001 — offline without network: keys of seed-capable models differ
            print(f"[offline] catalog unavailable ({type(e).__name__}); cache keys may not match paid runs",
                  flush=True)
            catalog = {}
        return Lab(governor=None, catalog=catalog), None, catalog
    if args.cap_usd is None:
        raise SystemExit("--spend requires --cap-usd (the hard cap for this scope)")
    R7._require_key()
    catalog = CLI.fetch_catalog()
    gov = Governor(args.cap_usd, CACHE.LEDGER, args.scope or task, rid)
    print(f"[governor] scope={gov.scope} cap ${gov.cap:.2f} already spent ${gov.spent:.4f}", flush=True)
    return Lab(governor=gov, catalog=catalog, generation_cost=CLI.generation_cost), gov, catalog


def _spend_block(gov, lab, usage_before) -> dict:
    if gov is None:
        return {"mode": "offline", "paid_calls": 0, **lab.stats}
    usage_after = CLI.key_usage()
    delta = (usage_after - usage_before) if None not in (usage_after, usage_before) else None
    return {"mode": "spend", "scope": gov.scope, "cap_usd": gov.cap, "ledger": str(CACHE.LEDGER),
            "run_spend_usd": round(gov.run_spend(), 6), "scope_total_usd": round(gov.spent, 6),
            "refused_for_budget": gov.refused, **lab.stats,
            "key_usage_before": usage_before, "key_usage_after": usage_after,
            "key_usage_delta": round(delta, 6) if delta is not None else None}


def _per1k(recs: list):
    """USD per 1,000 calls over `recs` (their recorded costs), None when empty."""
    return round(1000 * sum(r.get("cost") or 0 for r in recs) / len(recs), 4) if recs else None


def _parallel(jobs, workers: int):
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        return list(ex.map(lambda f: f(), jobs))


def _parse_pins(specs) -> dict:
    """['model=ProvA,ProvB'] -> {model: {'order': [...], 'allow_fallbacks': False}} ('+' suffix on the
    provider list allows fallbacks)."""
    out = {}
    for s in specs or []:
        model, _, provs = s.partition("=")
        fallbacks = provs.endswith("+")
        out[model] = {"order": [p for p in provs.rstrip("+").split(",") if p], "allow_fallbacks": fallbacks}
    return out


# ------------------------------------------------------------------ screen
def run_screen(args, rows=None) -> dict:
    rows = rows if rows is not None else SCR.load_reference()
    if getattr(args, "sample", None):
        rows = random.Random(SCR.SPLIT_SEED).sample(rows, min(args.sample, len(rows)))
    usable = [r for r in rows if r.get("payload")]
    ref_fp = fingerprint(SCR.reference_items(rows))
    rid = SC.run_id("screen", ref_fp)
    lab, gov, catalog = _lab(args, "screen", rid)
    usage_before = CLI.key_usage() if gov else None
    cache = CACHE.ResponseCache(CACHE.ROOT, "screen", priors=[
        (paths.DATA_ROOT / "cache" / BAKEOFF_PRIOR / "llm", SCR.normalize_bakeoff)])
    voters = args.models.split(",") if args.models else list(SCR.DEFAULT_MODELS)
    judges = args.judges.split(",") if args.judges else voters
    models = sorted(set(voters) | set(judges))

    def fetch(model, rs, pin=None):
        entry = catalog.get(model, {})
        res = _parallel([(lambda r=r: SCR.call_screen(lab, cache, model, r["payload"], entry, pin))
                         for r in rs], args.workers)
        return {r["rec_key"]: v for r, v in zip(rs, res)}

    verdicts = {m: fetch(m, usable) for m in voters}
    for j in judges:                                   # a judge is only asked where voters disagree
        if j in verdicts:
            continue
        need = [r for r in usable if any(
            SCR.verdict_of(verdicts[a].get(r["rec_key"])) != SCR.verdict_of(verdicts[b].get(r["rec_key"]))
            or SCR.verdict_of(verdicts[a].get(r["rec_key"])) is None
            for a, b, jj in SCR.compositions(voters, [j]) if jj == j)]
        verdicts[j] = fetch(j, need)

    dev = [r for r in usable if r["split"] == "dev"]
    test = [r for r in usable if r["split"] == "test"]
    comps = SCR.compositions(voters, judges)
    dev_table = []
    for c in comps:
        mm = SCR.metrics(SCR.outcomes(dev, c, verdicts))
        dev_table.append({"voters": list(c[:2]), "judge": c[2], **mm})
    measured = [t for t in dev_table if t["n"]]
    measured.sort(key=lambda t: SCR.rank_key(t, args.bar_recall, args.bar_spec))
    # Under 2-of-3 the final verdict is the MAJORITY of the three models whoever judges, so the runner-up
    # is the best composition over a DIFFERENT model set (else it would repeat the recommendation).
    chosen = measured[:1]
    if measured:
        best_set = set(measured[0]["voters"]) | {measured[0]["judge"]}
        chosen += [t for t in measured if set(t["voters"]) | {t["judge"]} != best_set][:1]
    ranked = [("recommended" if i == 0 else "runner_up", t) for i, t in enumerate(chosen)]
    for spec in args.report_also or []:
        a, b, j = spec.split(",")
        ranked.append(("comparator", {"voters": [a, b], "judge": j}))
    test_cards = []
    for label, t in ranked:
        c = (t["voters"][0], t["voters"][1], t["judge"])
        outs = SCR.outcomes(test, c, verdicts)
        mm = SCR.metrics(outs)
        test_cards.append({"rank": label, "voters": list(c[:2]),
                           "judge": c[2], **mm,
                           "meets_planning_bar": bool(mm["n"]) and (mm["recall_auto"]["p"] or 0) >= args.bar_recall
                           and (mm["specificity_auto"]["p"] or 0) >= args.bar_spec,
                           "by_tier": SCR.strata(outs, "tier"), "by_cms": SCR.strata(outs, "cms"),
                           "by_page_type": SCR.strata(outs, "page_type")})
    pins = []
    for model, pin in _parse_pins(args.pin).items():
        sample = random.Random(SCR.SPLIT_SEED).sample(dev, min(args.pin_sample, len(dev)))
        pv = fetch(model, sample, pin)
        both = [(verdicts[model].get(r["rec_key"]), pv.get(r["rec_key"])) for r in sample]
        both = [(a, b) for a, b in both if a and b and not b.get("refused")]
        agree = sum(1 for a, b in both if SCR.verdict_of(a) == SCR.verdict_of(b))
        unp, pnd = [a for a, _ in both], [b for _, b in both]
        pins.append({"model": model, "pin": pin, "n": len(both),
                     "verdict_agreement_with_unpinned": rate(agree, len(both)),
                     "cost_per_1000_unpinned_usd": _per1k(unp), "cost_per_1000_pinned_usd": _per1k(pnd),
                     "latency_p50_ms_unpinned": percentile([a.get("latency_ms") for a in unp], 50),
                     "latency_p50_ms_pinned": percentile([b.get("latency_ms") for b in pnd], 50),
                     "providers_served_unpinned": dict(Counter(str(a.get("provider")) for a in unp)),
                     "providers_served_pinned": dict(Counter(str(b.get("provider")) for b in pnd)),
                     # unknown offline (no catalog loaded): None, not a false "no"
                     "seed_sent": (bool(SCR.settings_for(model)["seed"]
                                        and CLI.supports(catalog.get(model, {}), "seed")) if catalog else None)})
    rules_cmp = _rule_comparison(args, test, verdicts, models)
    n_measured = sum(t["n"] for t in test_cards) + sum(t["n"] for t in rules_cmp)
    body = {"prompt_version": SCR.PROMPT_VERSION,
            "rule_comparison": rules_cmp,
            "planning_bar": {"recall": args.bar_recall, "specificity": args.bar_spec},
            "decision_rule": "2-of-3: voters agree -> stands; else judge; judge silent/unparseable -> HOLD",
            "selection": "DEV ranking: meets both bars (auto-decided) > lowest hold rate > fewest errors > cost",
            "dev_compositions": dev_table, "test_scorecards": test_cards,
            "model_telemetry": {"dev": [SCR.model_telemetry(dev, m, verdicts) for m in models],
                                "test": [SCR.model_telemetry(test, m, verdicts) for m in models]},
            "pin_experiments": pins}
    reference = {"name": "gate@5 human labels, tier A/B, canonical non-benchmark", "fingerprint": ref_fp,
                 "n_records": len(rows), "n_screenable": len(usable), "n_dev": len(dev), "n_test": len(test),
                 "n_districts_dev": len({r["district_id"] for r in dev}),
                 "n_districts_test": len({r["district_id"] for r in test}),
                 "unscreenable": dict(Counter(r["pnote"] for r in rows if not r.get("payload"))),
                 "split": {"seed": SCR.SPLIT_SEED, "dev_fraction": SCR.DEV_FRACTION,
                           "forced_dev": list(SCR.PROMPT_TUNING_DISTRICTS)}}
    payload = SC.build("screen", rid, reference, n_measured, body, _spend_block(gov, lab, usage_before))
    payload["receipt_path"] = str(SC.write("screen", payload)) if not args.no_receipt else None
    return payload


def _rule_comparison(args, test, verdicts, models) -> list:
    """`--rules` x `--rule-pair` on TEST: each decision rule per voter pair; rules that use a third model
    are scored once per third-family model in the pool. Every row is also cut by tier."""
    rules = [r for r in (args.rules or "").split(",") if r]
    if not rules:
        return []
    fam = C6.family_of
    pairs = [tuple(p.split(",")) for p in args.rule_pair] if args.rule_pair else \
        sorted({tuple(c[:2]) for c in SCR.compositions(models)})
    out = []
    for a, b in pairs:
        thirds = [m for m in models if m not in (a, b) and fam(m) not in (fam(a), fam(b))]
        for rule in rules:
            for j in (thirds if rule in ("judge", "any_of_three") else [None]):
                outs = SCR.rule_outcomes(test, (a, b, j), verdicts, rule)
                by_tier = {t: SCR.rule_metrics([o for o in outs if o["rec"].get("tier") == t], with_residuals=False)
                           for t in sorted({str(r.get("tier")) for r in test})}
                out.append({"rule": rule, "voters": [a, b], "third": j, **SCR.rule_metrics(outs),
                            "by_tier": by_tier})
    return out


# ------------------------------------------------------------------ extract-image
def run_extract_image(args, units=None) -> dict:
    units = units if units is not None else XI.load_reference()
    split = SCR.split_districts([u["district_id"] for u in units], force_dev=())
    for u in units:
        u["split"] = split[u["district_id"]]
    pool = [u for u in units if args.split == "all" or u["split"] == args.split]
    random.Random(XI.SEED).shuffle(pool)
    pool = pool[:args.limit] if args.limit else pool
    ref_fp = fingerprint(XI.reference_items(pool))
    rid = SC.run_id("extract-image", ref_fp)
    lab, gov, catalog = _lab(args, "extract-image", rid)
    usage_before = CLI.key_usage() if gov else None
    cfg = C6.get("image")
    anchor = args.anchor
    judge = args.judge or cfg["judge"]
    cands = args.candidates.split(",")
    if gov is not None:
        _check_candidates(cands, anchor, judge, catalog)
    cache = CACHE.ResponseCache(CACHE.ROOT, "extract", priors=[
        (paths.DATA_ROOT / "cache" / "stage5-sieve" / "extract", lambda r: {**r, "source": "prior:stage5-sieve"})])
    pid = XI.prompt_id_for(cfg, anchor)
    labels = None if args.no_context else _live_labels()
    ctxs = {d: (R7.consensus_context_for_district(d, labels) if labels is not None else None)
            for d in sorted({u["district_id"] for u in pool})}
    pins = _parse_pins(args.pin)

    def one(u):
        try:
            content = R7.resolve_content(u["ddir"], u["rec_key"], u["file"], XI.KIND)
        except OSError as e:
            return {"rec_key": u["rec_key"], "error": f"unreadable: {e}"}
        calls = {m: XI.call_extract(lab, cache, m, content, catalog.get(m, {}), XI.prompt_id_for(cfg, m),
                                    pins.get(m)) for m in cands + [anchor]}
        jbox = {}

        def get_judge():
            if "rec" not in jbox:
                jbox["rec"] = XI.call_extract(lab, cache, judge, content, catalog.get(judge, {}),
                                              XI.prompt_id_for(cfg, judge), pins.get(judge))
            return jbox["rec"]
        rep_ctx = R7._rep_consensus_context(ctxs.get(u["district_id"]), u["rec_key"])
        solo, councils = {}, {}
        for m in cands + [anchor]:
            rows = XI.rows_of(calls[m])
            solo[m] = XI.match(u["truth"], rows) if rows is not None else None
        for c in cands:
            cr = XI.council(c, anchor, judge, calls, rep_ctx, get_judge)
            if cr["measured"]:
                mt = XI.match(u["truth"], cr["accepted"])
                cost = sum((calls[m] or {}).get("cost") or 0 for m in (c, anchor)) + \
                    (((cr["judge_rec"] or {}).get("cost") or 0) if cr["judged"] else 0)
                councils[c] = {"measured": True, **mt, "judged": cr["judged"],
                               "n_unresolved": len(cr["unresolved"]), "cost": cost}
            else:
                councils[c] = {"measured": False}
        if "rec" in jbox:
            calls[judge] = jbox["rec"]
            jr = XI.rows_of(jbox["rec"])
            solo[judge] = XI.match(u["truth"], jr) if jr is not None else None
        return {"rec_key": u["rec_key"], "file": u["file"], "n_truth": len(u["truth"]),
                "calls": calls, "solo": solo, "council": councils}

    results = [r for r in _parallel([(lambda u=u: one(u)) for u in pool], args.workers)]
    errors = [r for r in results if r.get("error")]
    results = [r for r in results if not r.get("error")]
    arms = XI.summarize(results, cands, anchor, judge)
    n_measured = sum(1 for r in results if any((r["council"].get(c) or {}).get("measured") for c in cands))
    reference = {"name": "gate@8-approved, Stage-9-incorporated facts; record read as production's best image",
                 "fingerprint": ref_fp, "n_records_total": len(units), "n_records_run": len(pool),
                 "n_truth_facts_run": sum(len(u["truth"]) for u in pool), "split": args.split,
                 "split_seed": SCR.SPLIT_SEED, "dev_fraction": SCR.DEV_FRACTION,
                 "image_file_kinds": dict(Counter(u["file"].split("_")[0] for u in pool))}
    body = {"council": "image", "fixed_voter": anchor, "judge": judge, "candidates": cands,
            "prompt_id": pid, "seed": XI.SEED, "tolerance_min": XI.AGG.TOL, "arms": arms,
            "unreadable": [e["rec_key"] for e in errors],
            "per_record": [{"rec_key": r["rec_key"], "file": r["file"], "n_truth": r["n_truth"],
                            "solo": {m: (s["per_truth"] if s else None) for m, s in r["solo"].items()},
                            "council": {c: (v.get("per_truth") if v.get("measured") else None)
                                        for c, v in r["council"].items()}} for r in results]}
    payload = SC.build("extract-image", rid, reference, n_measured, body, _spend_block(gov, lab, usage_before))
    payload["receipt_path"] = str(SC.write("extract-image", payload)) if not args.no_receipt else None
    return payload


def _check_candidates(cands, anchor, judge, catalog) -> None:
    """Pre-flight, zero spend: every member live in the catalog and image-capable; every candidate a
    family distinct from the fixed voter and the judge (the councils.validate() family rule)."""
    fam = C6.family_of
    for m in cands + [anchor, judge]:
        if m not in catalog:
            raise SystemExit(f"{m} is not in the live OpenRouter catalog")
        if "image" not in ((catalog[m].get("architecture") or {}).get("input_modalities") or []):
            raise SystemExit(f"{m} does not take image input (catalog input_modalities)")
    for c in cands:
        if fam(c) in (fam(anchor), fam(judge)):
            raise SystemExit(f"candidate {c} ({fam(c)}) collides with the fixed voter/judge families")


def _live_labels() -> dict:
    from infrastructure.acquisition.process_governance.council_lab.judge_replay import live_labels
    return live_labels()


# ------------------------------------------------------------------ entry
def _common(ap):
    ap.add_argument("--spend", action="store_true", help="make missing paid calls (default: cache only)")
    ap.add_argument("--cap-usd", type=float, help="hard cap on this scope's ledger total (required with --spend)")
    ap.add_argument("--scope", help="budget scope name (default: the task)")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--pin", action="append", help="MODEL=Provider[,Provider][+]  pin provider order (+ allows fallbacks)")
    ap.add_argument("--no-receipt", action="store_true")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in TASKS and not argv[0].startswith("-"):
        argv = ["judge-replay"] + argv                     # the single module's CLI shape
    if argv and argv[0] == "judge-replay":
        from infrastructure.acquisition.process_governance.council_lab.judge_replay import main as jr_main
        return jr_main(argv[1:])
    ap = argparse.ArgumentParser(description="Council Lab")
    sub = ap.add_subparsers(dest="task", required=True)
    s = sub.add_parser("screen")
    _common(s)
    s.add_argument("--models", help="voter pool (default: the four v1 bake-off models)")
    s.add_argument("--judges", help="judge pool (default: the voter pool)")
    s.add_argument("--bar-recall", type=float, default=0.97)
    s.add_argument("--bar-spec", type=float, default=0.95)
    s.add_argument("--pin-sample", type=int, default=200)
    s.add_argument("--sample", type=int, help="seeded sample of the reference rows (a pilot)")
    s.add_argument("--rules", help=f"compare decision rules on TEST: comma list of {','.join(SCR.RULES)}")
    s.add_argument("--rule-pair", action="append", help="VOTER_A,VOTER_B for --rules (default: every pair)")
    s.add_argument("--report-also", action="append",
                   help="VOTER_A,VOTER_B,JUDGE also scored on TEST as a comparator (not selected on DEV)")
    x = sub.add_parser("extract-image")
    _common(x)
    x.add_argument("--candidates", required=True)
    x.add_argument("--anchor", default="mistralai/mistral-large-2512")
    x.add_argument("--judge")
    x.add_argument("--split", default="test", choices=["dev", "test", "all"])
    x.add_argument("--limit", type=int)
    x.add_argument("--no-context", action="store_true", help="consensus without production context (diagnostic)")
    sub.add_parser("extract-text", help="reserved: the text-council re-benchmark (not built in P1)")
    a = ap.parse_args(argv)
    if a.task == "extract-text":
        raise SystemExit("extract-text is not built yet (P1 scope: screen + extract-image)")
    out = run_screen(a) if a.task == "screen" else run_extract_image(a)
    from infrastructure.acquisition.process_governance.council_lab.report import print_report
    print_report(out)
    return out
