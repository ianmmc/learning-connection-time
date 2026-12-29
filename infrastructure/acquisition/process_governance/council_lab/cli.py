"""Council Lab command line.

  python -m infrastructure.acquisition.process_governance.council_lab screen [--rule R] [...]
  python -m infrastructure.acquisition.process_governance.council_lab extract-image --candidates M --anchor A --judge J [...]
  python -m infrastructure.acquisition.process_governance.council_lab judge-replay <handoff_hash> --judge MODEL [...]
  (a command line that does not START with a task name still runs the judge replay, as the single
  module did — `<hash> --judge MODEL --limit 1` and `--limit 1 --judge MODEL <hash>` alike)

Default = OFFLINE: cache only, zero spend, every table reproduced from cached responses (no key is
needed). `--spend` requires `--cap-usd` (a hard cap on the ledger total of `--scope`, cumulative across
runs) and routes every paid call through the one governor. DB access is read-only. `extract-text` is
reserved (not built).

The screen's decision rule defaults to `hold_on_disagreement` (the owner's choice, 2026-12-04): agreement
stands, any non-agreement is a HOLD for a person, no judge. `--rules` additionally compares rules on TEST.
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

TASKS = ("screen", "extract-image", "image-designs", "extract-text", "judge-replay")
BAKEOFF_PRIOR = "stage5-bakeoff"   # DATA_ROOT/cache/<this>/llm — the v1 screen responses (read-only)
THIRD_RULES = ("judge", "any_of_three")


def _lab(args, task: str, rid: str):
    """(Lab, governor|None, catalog). Offline unless --spend; --spend requires --cap-usd."""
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
        return {"mode": "offline", **lab.stats}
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
    provider list allows fallbacks). A spec without '=' or without a provider is refused (#1189)."""
    out = {}
    for s in specs or []:
        model, eq, provs = s.partition("=")
        order = [p for p in provs.rstrip("+").split(",") if p]
        if not eq or not model or not order:
            raise SystemExit(f"--pin {s!r}: expected MODEL=Provider[,Provider][+]")
        out[model] = {"order": order, "allow_fallbacks": provs.endswith("+")}
    return out


def _validate_screen_specs(args, pool: list) -> dict:
    """Every model named by --pin / --report-also / --rule-pair / --rules is checked against the pool and
    the family rule BEFORE the first fetch (#1189): a bad spec costs nothing and loses no receipt."""
    def known(m, flag):
        if m not in pool:
            raise SystemExit(f"{flag}: {m!r} is not in the model pool {pool}")
    pins = _parse_pins(args.pin)
    for m in pins:
        known(m, "--pin")
    for spec in args.report_also or []:
        parts = spec.split(",")
        if len(parts) != 3:
            raise SystemExit(f"--report-also {spec!r}: expected VOTER_A,VOTER_B,JUDGE")
        for m in parts:
            known(m, "--report-also")
        err = C6.diversity_error(parts[:2], parts[2])
        if err:
            raise SystemExit(f"--report-also {spec!r}: {err}")
    for spec in args.rule_pair or []:
        parts = spec.split(",")
        if len(parts) != 2:
            raise SystemExit(f"--rule-pair {spec!r}: expected VOTER_A,VOTER_B")
        for m in parts:
            known(m, "--rule-pair")
        err = C6.diversity_error(parts, None)
        if err:
            raise SystemExit(f"--rule-pair {spec!r}: {err}")
    rules = []
    for r in [args.rule] + [x for x in (args.rules or "").split(",") if x]:
        try:
            rules.append(SCR.canonical_rule(r))
        except ValueError as e:
            raise SystemExit(str(e))
    return {"pins": pins, "primary_rule": rules[0], "rules": list(dict.fromkeys(rules[1:]))}


def _comps(rule: str, models: list, judges: list) -> list:
    """Compositions for `rule`: triples (third family) when the rule consults a third model, else pairs."""
    if rule in THIRD_RULES:
        return SCR.compositions(models, judges)
    return sorted((a, b, None) for a in models for b in models
                  if a < b and C6.diversity_error([a, b], None) is None)


# ------------------------------------------------------------------ screen
def run_screen(args, rows=None) -> dict:
    voters = args.models.split(",") if args.models else list(SCR.DEFAULT_MODELS)
    judges = args.judges.split(",") if args.judges else voters
    models = sorted(set(voters) | set(judges))
    specs = _validate_screen_specs(args, models)
    rule = specs["primary_rule"]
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

    def fetch(model, rs, pin=None):
        entry = catalog.get(model, {})
        res = _parallel([(lambda r=r: SCR.call_screen(lab, cache, model, r["payload"], entry, pin))
                         for r in rs], args.workers)
        return {r["rec_key"]: v for r, v in zip(rs, res)}

    verdicts = {m: fetch(m, usable) for m in voters}
    # #1186: a model that is only ever a THIRD model is fetched exactly where some rule in use consults it
    # (the judge on non-agreement; any_of_three on a double no) — never assumed from another rule's need.
    rules_in_use = [rule] + specs["rules"]
    for j in judges:
        if j in verdicts:
            continue
        need = [r for r in usable if any(
            SCR.third_needed(rl, SCR.verdict_of(verdicts[a].get(r["rec_key"])),
                             SCR.verdict_of(verdicts[b].get(r["rec_key"])))
            for rl in rules_in_use if rl in THIRD_RULES
            for a, b, jj in SCR.compositions(voters, [j]) if jj == j)]
        verdicts[j] = fetch(j, need)

    dev = [r for r in usable if r["split"] == "dev"]
    test = [r for r in usable if r["split"] == "test"]
    dev_table = []
    for c in _comps(rule, voters, judges):
        mm = SCR.rule_metrics(SCR.rule_outcomes(dev, c, verdicts, rule), with_residuals=False)
        dev_table.append({"voters": list(c[:2]), "third": c[2], **mm})
    measured = [t for t in dev_table if t["n"]]
    measured.sort(key=lambda t: SCR.rank_key(t, args.bar_recall, args.bar_spec))
    chosen = measured[:1]
    if measured and rule in THIRD_RULES:
        # with a third model the final verdict depends on the model SET; the runner-up uses another set
        best = set(measured[0]["voters"]) | {measured[0]["third"]}
        chosen += [t for t in measured if set(t["voters"]) | {t["third"]} != best][:1]
    else:
        chosen = measured[:2]
    ranked = [("recommended" if i == 0 else "runner_up", t) for i, t in enumerate(chosen)]
    for spec in args.report_also or []:
        a, b, j = spec.split(",")
        ranked.append(("comparator", {"voters": [a, b], "third": j if rule in THIRD_RULES else None}))
    test_cards = []
    for label, t in ranked:
        c = (t["voters"][0], t["voters"][1], t["third"])
        outs = SCR.rule_outcomes(test, c, verdicts, rule)
        mm = SCR.rule_metrics(outs)
        test_cards.append({"rank": label, "rule": rule, "voters": list(c[:2]), "third": c[2], **mm,
                           "meets_planning_bar": bool(mm["n"]) and not mm["incomplete"]
                           and (mm["recall"]["p"] or 0) >= args.bar_recall
                           and (mm["specificity"]["p"] or 0) >= args.bar_spec,
                           "by_tier": SCR.strata(outs, "tier"), "by_cms": SCR.strata(outs, "cms"),
                           "by_page_type": SCR.strata(outs, "page_type")})
    pins = []
    for model, pin in specs["pins"].items():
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
    rules_cmp = _rule_comparison(args, specs["rules"], test, verdicts, models)
    n_measured = sum(t["n"] for t in test_cards) + sum(t["n"] for t in rules_cmp)
    body = {"prompt_version": SCR.PROMPT_VERSION, "decision_rule": rule,
            "rule_definitions": SCR.decide_rule.__doc__,
            "planning_bar": {"recall": args.bar_recall, "specificity": args.bar_spec,
                             "basis": "end to end: every HOLD / review record resolved correctly by a person"},
            "selection": "DEV ranking: complete rows > meets both bars > smallest review share > fewest errors > cost",
            "dev_compositions": dev_table, "test_scorecards": test_cards, "rule_comparison": rules_cmp,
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


def _rule_comparison(args, rules: list, test, verdicts, models) -> list:
    """`--rules` x `--rule-pair` on TEST: each decision rule per voter pair; rules that use a third model
    are scored once per third-family model in the pool. Every row is also cut by tier; a row with an
    unmeasured record is marked `incomplete` (#1186)."""
    if not rules:
        return []
    pairs = [tuple(p.split(",")) for p in args.rule_pair] if args.rule_pair else \
        sorted({(a, b) for a, b, _ in _comps("hold_on_disagreement", models, models)})
    out = []
    for a, b in pairs:
        thirds = [m for m in models if m not in (a, b) and C6.diversity_error([a, b], m) is None]
        for rule in rules:
            for j in (thirds if rule in THIRD_RULES else [None]):
                outs = SCR.rule_outcomes(test, (a, b, j), verdicts, rule)
                by_tier = {t: SCR.rule_metrics([o for o in outs if str(o["rec"].get("tier")) == t],
                                               with_residuals=False)
                           for t in sorted({str(r.get("tier")) for r in test})}
                out.append({"rule": rule, "voters": [a, b], "third": j, **SCR.rule_metrics(outs),
                            "by_tier": by_tier})
    return out


# ------------------------------------------------------------------ extract-image
def _pool(units: list, split: str, limit) -> list:
    """THE record pool of the image tasks (#1239): every unit stamped with its district split, then the
    `split` subset in the seeded shuffle order, cut to `limit`."""
    by_district = SCR.split_districts([u["district_id"] for u in units], force_dev=())
    for u in units:
        u["split"] = by_district[u["district_id"]]
    pool = [u for u in units if split == "all" or u["split"] == split]
    random.Random(XI.SEED).shuffle(pool)
    return pool[:limit] if limit else pool


def _extract_cache():
    """THE extraction response cache of the image tasks (#1232): the lab's own, with the 2026-12-02
    stage5-sieve responses as a read-only prior under the same request key."""
    return CACHE.ResponseCache(CACHE.ROOT, "extract", priors=[
        (paths.DATA_ROOT / "cache" / "stage5-sieve" / "extract", lambda r: {**r, "source": "prior:stage5-sieve"})])


def run_extract_image(args, units=None) -> dict:
    solo_only = getattr(args, "solo", False)
    anchor = None if solo_only else args.anchor
    judge = None if solo_only else args.judge
    # #1264: require explicit --anchor and --judge (no default following live council_configs.json)
    # so model identities stay pinned across council edits (exact receipt replay still depends on
    # prompt mapping, reference inputs, consensus context, and the response cache).
    if not solo_only and (not anchor or not judge):
        missing = [f for f, v in (("--anchor", anchor), ("--judge", judge)) if not v]
        raise SystemExit(f"extract-image requires {' and '.join(missing)} unless --solo is set")
    units = units if units is not None else XI.load_reference()
    pool = _pool(units, args.split, args.limit)
    ref_fp = fingerprint(XI.reference_items(pool))
    rid = SC.run_id("extract-image", ref_fp)
    lab, gov, catalog = _lab(args, "extract-image", rid)
    usage_before = CLI.key_usage() if gov else None
    cfg = C6.get("image")
    cands = args.candidates.split(",")
    if solo_only:                       # single readers: no council, so no family rule — vision/liveness only
        if gov is not None:
            _check_vision(cands, catalog)
    else:
        _check_family(cands, anchor, judge)
        if gov is not None:
            _check_candidates(cands, anchor, judge, catalog)
    cache = _extract_cache()
    pid = XI.prompt_id_for(cfg, anchor or cands[0])
    labels = None if args.no_context else _live_labels()
    ctxs = {d: (R7.consensus_context_for_district(d, labels) if labels is not None else None)
            for d in sorted({u["district_id"] for u in pool})}
    pins = _parse_pins(args.pin)

    def one(u):
        try:
            content = R7.resolve_content(u["ddir"], u["rec_key"], u["file"], XI.KIND)
        except OSError as e:
            return {"rec_key": u["rec_key"], "error": f"unreadable: {e}"}
        readers = cands + ([anchor] if anchor else [])
        calls = {m: XI.call_extract(lab, cache, m, content, catalog.get(m, {}), XI.prompt_id_for(cfg, m),
                                    pins.get(m)) for m in readers}
        jbox = {}

        def get_judge():                # one record = one thread: no lock (#1238)
            if "rec" not in jbox:
                jbox["rec"] = XI.call_extract(lab, cache, judge, content, catalog.get(judge, {}),
                                              XI.prompt_id_for(cfg, judge), pins.get(judge))
            return jbox["rec"]
        rep_ctx = R7._rep_consensus_context(ctxs.get(u["district_id"]), u["rec_key"])
        solo, councils = {}, {}
        for m in readers:
            rows = XI.rows_of(calls[m])
            solo[m] = XI.match(u["truth"], XI.solo_facts(rows)) if rows is not None else None
        for c in ([] if solo_only else cands):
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
            solo[judge] = XI.match(u["truth"], XI.solo_facts(jr)) if jr is not None else None
        return {"rec_key": u["rec_key"], "file": u["file"], "n_truth": len(u["truth"]),
                "calls": calls, "solo": solo, "council": councils}

    results = [r for r in _parallel([(lambda u=u: one(u)) for u in pool], args.workers)]
    errors = [r for r in results if r.get("error")]
    results = [r for r in results if not r.get("error")]
    arms = XI.summarize(results, cands, anchor, judge)
    n_measured = sum(1 for r in results if any((r["council"].get(c) or {}).get("measured") for c in cands)
                     or (solo_only and any(r["solo"].get(c) for c in cands)))
    reference = {"name": "gate@8-approved (newest row), Stage-9-incorporated receipt facts with their "
                         "override-effective times; record read as production's best image",
                 "fingerprint": ref_fp, "n_records_total": len(units), "n_records_run": len(pool),
                 "n_truth_facts_run": sum(len(u["truth"]) for u in pool), "split": args.split,
                 "split_seed": SCR.SPLIT_SEED, "dev_fraction": SCR.DEV_FRACTION,
                 "image_file_kinds": dict(Counter(u["file"].split("_")[0] for u in pool))}
    body = {"council": "image", "mode": "solo" if solo_only else "council", "fixed_voter": anchor,
            "judge": judge, "candidates": cands,
            "prompt_id": pid, "seed": XI.SEED, "tolerance_min": XI.AGG.TOL, "arms": arms,
            "solo_rows": "aggregate.normalize_row (the consensus per-row gate)",
            "unreadable": [e["rec_key"] for e in errors],
            "per_record": [{"rec_key": r["rec_key"], "file": r["file"], "n_truth": r["n_truth"],
                            "solo": {m: (s["per_truth"] if s else None) for m, s in r["solo"].items()},
                            "council": {c: (v.get("per_truth") if v.get("measured") else None)
                                        for c, v in r["council"].items()}} for r in results]}
    payload = SC.build("extract-image", rid, reference, n_measured, body, _spend_block(gov, lab, usage_before))
    payload["receipt_path"] = str(SC.write("extract-image", payload)) if not args.no_receipt else None
    return payload


def run_image_designs(args, units=None) -> dict:
    """Score `--design`s on the extract-image reference from single reads (cached, else bought under the
    governor), with the d1 judge only where a design needs it; optional loss diagnosis of one d1 design."""
    from infrastructure.acquisition.process_governance.council_lab import image_designs as ID
    from infrastructure.acquisition.process_governance.council_lab.stats import rate as _rate
    designs = ID.parse_designs(args.design)
    diags = ID.parse_designs([f"d1:{d}" for d in (args.diagnose or [])])
    designs += [d for d in diags if d not in designs]
    units = units if units is not None else XI.load_reference()
    pool = _pool(units, args.split, args.limit)
    readers = ID.design_models(designs)
    verifiers = [ms[1] for k, ms in designs if k == "d4"]
    judges = [ms[2] for k, ms in designs if k == "d1"]
    pins = _parse_pins(args.pin)
    for m in pins:                                          # #1231: a pin is honoured or refused, never ignored
        if m not in readers + verifiers + judges:
            raise SystemExit(f"--pin: {m!r} is not a model of any --design / --diagnose")
    ref_fp = fingerprint(XI.reference_items(pool))
    rid = SC.run_id("image-designs", ref_fp)
    lab, gov, catalog = _lab(args, "image-designs", rid)
    usage_before = CLI.key_usage() if gov else None
    cfg = C6.get("image")
    scored = [x for k, ms in designs for x in ([("d4a", ms), ("d4b", ms)] if k == "d4" else [(k, ms)])]
    if gov is not None:
        _check_vision(readers + judges + verifiers, catalog)
    cache = _extract_cache()
    labels = _live_labels()
    ctxs = {d: R7.consensus_context_for_district(d, labels) for d in sorted({u["district_id"] for u in pool})}

    def one(u):
        try:
            content = R7.resolve_content(u["ddir"], u["rec_key"], u["file"], XI.KIND)
        except OSError as e:
            return {"rec_key": u["rec_key"], "error": f"unreadable: {e}"}
        calls = {m: XI.call_extract(lab, cache, m, content, catalog.get(m, {}), XI.prompt_id_for(cfg, m),
                                    pins.get(m)) for m in readers}
        rows = {m: XI.rows_of(c) for m, c in calls.items()}
        jcache = {}

        def get_judge(m):               # one record = one thread: no lock (#1238)
            if m not in jcache:
                jcache[m] = XI.call_extract(lab, cache, m, content, catalog.get(m, {}), XI.prompt_id_for(cfg, m),
                                            pins.get(m))
            return jcache[m]
        rep_ctx = R7._rep_consensus_context(ctxs.get(u["district_id"]), u["rec_key"])
        roster = (rep_ctx or {}).get("roster_recs")
        res = {}
        for k, ms in [d for d in designs if d[0] == "d4"]:
            reader_rows = rows.get(ms[0])
            if reader_rows is None:
                res[("d4a", ms)] = res[("d4b", ms)] = {"measured": False}
                continue
            facts = XI.solo_facts(reader_rows)
            vrec = ID.call_verify(lab, cache, ms[1], facts, content, catalog.get(ms[1], {}), pins.get(ms[1])) \
                if facts else {"ok": True, "content": '{"rows": []}', "cost": 0.0, "latency_ms": 0}
            if vrec is None or vrec.get("refused") or not vrec.get("ok"):     # #1229: a failure is unmeasured
                res[("d4a", ms)] = res[("d4b", ms)] = {"measured": False}
                continue
            base = calls[ms[0]] or {}
            for label, loose in (("d4a", False), ("d4b", True)):
                v = ID.apply_verdicts(facts, vrec.get("content"), accept_corrections=loose)
                res[(label, ms)] = {"measured": True, **XI.match(u["truth"], v["accepted"]),
                                    "precision": ID.precision(u["truth"], v["accepted"], roster), "n_unresolved": 0,
                                    "judged": False, "verdicts": v["counts"],
                                    "cost": (base.get("cost") or 0) + (vrec.get("cost") or 0),
                                    "latency_ms": (base.get("latency_ms") or 0) + (vrec.get("latency_ms") or 0)}
        for dz in [d for d in designs if d[0] != "d4"]:
            r = ID.run_design(dz, calls, rep_ctx, get_judge)
            if not r["measured"]:
                res[dz] = {"measured": False}
                continue
            used = [calls[m] for m in (dz[1][:2] if dz[0] == "d1" else dz[1])]
            cost = sum((c or {}).get("cost") or 0 for c in used) + ((r["judge_rec"] or {}).get("cost") or 0)
            lat = max((c or {}).get("latency_ms") or 0 for c in used) + \
                (((r["judge_rec"] or {}).get("latency_ms") or 0) if r["judged"] else 0)
            res[dz] = {"measured": True, **XI.match(u["truth"], r["accepted"]),
                       "precision": ID.precision(u["truth"], r["accepted"], roster),
                       "n_unresolved": len(r["unresolved"]), "judged": r["judged"], "cost": cost, "latency_ms": lat}
            if dz in diags:
                jrows = XI.rows_of(r["judge_rec"]) if r["judged"] else None
                res[dz]["loss"] = ID.diagnose_loss(u["truth"], rows, list(dz[1][:2]), jrows, r["accepted"])
        return {"rec_key": u["rec_key"], "n_truth": len(u["truth"]), "designs": res}

    results = _parallel([(lambda u=u: one(u)) for u in pool], args.workers)
    unreadable = [r["rec_key"] for r in results if r.get("error")]                    # #1230: reported, unmeasured
    results = [r for r in results if not r.get("error")]
    table = []
    for dz in scored:
        rs = [r["designs"][dz] for r in results if r["designs"][dz]["measured"]]
        hits = [x for r in rs for x in r["per_truth"]]
        pc = Counter()
        for r in rs:
            pc.update(r["precision"])
        row = {"design": dz[0], "models": list(dz[1]), "n_records": len(rs), "n_truth_facts": len(hits),
               "n_unmeasured": sum(1 for r in results if not r["designs"][dz]["measured"]) + len(unreadable),
               "fact_recall": _rate(sum(1 for x in hits if x), len(hits)),
               "precision": _rate(pc["correct"], pc["correct"] + pc["wrong"]),
               "accepted_correct": pc["correct"], "accepted_wrong": pc["wrong"],
               "accepted_unjudgeable": pc["unjudgeable"],
               "unresolved_schools": sum(r["n_unresolved"] for r in rs),
               "judge_rate": _rate(sum(1 for r in rs if r["judged"]), len(rs)),
               "cost_per_1000_records_usd": round(1000 * sum(r["cost"] for r in rs) / len(rs), 4) if rs else None,
               "latency_ms": {"p50": percentile([r["latency_ms"] for r in rs], 50),
                              "p90": percentile([r["latency_ms"] for r in rs], 90)}}
        if dz[0].startswith("d4"):
            vc = Counter()
            for r in rs:
                vc.update(r.get("verdicts") or {})
            row["verifier_verdicts"] = dict(vc)
        if dz in diags:
            loss = Counter()
            for r in rs:
                loss.update(r.get("loss") or {})
            row["loss_diagnosis"] = dict(sorted(loss.items()))
        table.append(row)
    n_measured = sum(t["n_records"] for t in table)
    reference = {"name": "gate@8-approved (newest row), Stage-9-incorporated receipt facts; production's best image",
                 "fingerprint": ref_fp, "n_records_run": len(pool), "split": args.split,
                 "n_truth_facts_run": sum(len(u["truth"]) for u in pool)}
    body = {"designs": table, "definitions": ID.__doc__, "tolerance_min": XI.AGG.TOL, "pins": pins,
            "unreadable": unreadable,
            "verify_prompt": ID.VERIFY_PROMPT if any(k == "d4" for k, _ in designs) else None}
    payload = SC.build("image-designs", rid, reference, n_measured, body, _spend_block(gov, lab, usage_before))
    payload["receipt_path"] = str(SC.write("image-designs", payload)) if not args.no_receipt else None
    return payload


def _check_family(cands, anchor, judge) -> None:
    """The production REQ-056 family rule (`councils.diversity_error`, the function `validate()` uses) on
    every candidate council (candidate + fixed voter, judge). Zero spend; runs offline too."""
    for c in cands:
        err = C6.diversity_error([c, anchor], judge)
        if err:
            raise SystemExit(f"candidate {c}: {err}")


def _check_vision(models, catalog) -> None:
    """Every model live in the catalog and taking image input (catalog `input_modalities`)."""
    for m in models:
        if m not in catalog:
            raise SystemExit(f"{m} is not in the live OpenRouter catalog")
        if "image" not in ((catalog[m].get("architecture") or {}).get("input_modalities") or []):
            raise SystemExit(f"{m} does not take image input (catalog input_modalities)")


def _check_candidates(cands, anchor, judge, catalog) -> None:
    """Pre-flight before spending: the family rule, then every member live in the catalog and taking
    image input. Vision is read from the catalog's `input_modalities` — the evidence the curated
    `VISION_CAPABLE` allowlist is built from; a candidate cannot be on the allowlist before it is measured."""
    _check_family(cands, anchor, judge)
    _check_vision(cands + [anchor, judge], catalog)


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


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Council Lab")
    sub = ap.add_subparsers(dest="task", required=True)
    s = sub.add_parser("screen")
    _common(s)
    s.add_argument("--rule", default=SCR.DEFAULT_RULE,
                   help=f"the screen's decision rule (default {SCR.DEFAULT_RULE}); one of {', '.join(SCR.RULES)}")
    s.add_argument("--models", help="voter pool (default: the four v1 bake-off models)")
    s.add_argument("--judges", help="third-model pool for rules that use one (default: the voter pool)")
    s.add_argument("--bar-recall", type=float, default=0.97)
    s.add_argument("--bar-spec", type=float, default=0.95)
    s.add_argument("--pin-sample", type=int, default=200)
    s.add_argument("--sample", type=int, help="seeded sample of the reference rows (a pilot)")
    s.add_argument("--rules", help=f"also compare decision rules on TEST: comma list of {','.join(SCR.RULES)}")
    s.add_argument("--rule-pair", action="append", help="VOTER_A,VOTER_B for --rules (default: every pair)")
    s.add_argument("--report-also", action="append",
                   help="VOTER_A,VOTER_B,JUDGE also scored on TEST as a comparator (not selected on DEV)")
    x = sub.add_parser("extract-image")
    _common(x)
    x.add_argument("--candidates", required=True)
    x.add_argument("--anchor", help="fixed voter model id (required unless --solo)")
    x.add_argument("--judge", help="judge model id (required unless --solo)")
    x.add_argument("--split", default="test", choices=["dev", "test", "all"])
    x.add_argument("--limit", type=int)
    x.add_argument("--no-context", action="store_true", help="consensus without production context (diagnostic)")
    x.add_argument("--solo", action="store_true", help="single readers only: no fixed voter, judge or council")
    d = sub.add_parser("image-designs", help="score image-council designs (d1/d2/d3) from single reads")
    _common(d)
    d.add_argument("--design", action="append", required=True,
                   help="d1:A,B,JUDGE | d2:A,B,C | d3:A | d4:READER,VERIFIER")
    d.add_argument("--diagnose", action="append",
                   help="A,B,JUDGE (repeatable): decompose that d1 council's losses against its voters alone")
    d.add_argument("--split", default="test", choices=["dev", "test", "all"])
    d.add_argument("--limit", type=int)
    sub.add_parser("extract-text", help="reserved: the text-council re-benchmark (not built in P1)")
    sub.add_parser("judge-replay", help="re-run a candidate judge over a persisted run's escalations")
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "judge-replay":
        argv = argv[1:]
    elif argv and argv[0] not in TASKS and argv not in (["-h"], ["--help"]):
        pass                                  # #1200: no leading task name -> the old judge-replay CLI
    else:
        a = build_parser().parse_args(argv)
        if a.task == "extract-text":
            raise SystemExit("extract-text is not built yet (P1 scope: screen + extract-image)")
        out = (run_screen(a) if a.task == "screen" else run_extract_image(a) if a.task == "extract-image"
               else run_image_designs(a))
        from infrastructure.acquisition.process_governance.council_lab.report import print_report
        print_report(out)
        return out
    from infrastructure.acquisition.process_governance.council_lab import judge_replay as JR
    return JR.main(argv)
