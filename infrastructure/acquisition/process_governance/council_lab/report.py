"""Console tables for a Council Lab scorecard (the receipt is the record; this only prints it)."""
from __future__ import annotations


def _r(x: dict) -> str:
    if not x or x.get("p") is None:
        return "  n/a"
    lo, hi = x["ci95"]
    return f"{x['p']:.3f} [{lo:.3f},{hi:.3f}] ({x['k']}/{x['n']})"


def _short(m: str) -> str:
    return m.split("/", 1)[-1]


def print_report(out: dict) -> None:
    print(f"\n== Council Lab {out['task']} — run {out['run_id']} — {out['verdict']}")
    ref = out["reference"]
    print(f"   reference fingerprint {ref['fingerprint'][:16]}…  " +
          "  ".join(f"{k}={v}" for k, v in ref.items() if k.startswith("n_")))
    sp = out["spend"]
    print(f"   spend: {sp.get('mode')}  run ${sp.get('run_spend_usd', 0):.4f}  scope total "
          f"${sp.get('scope_total_usd', 0):.4f}  cache hits {sp.get('cache_hits')}  paid calls "
          f"{sp.get('paid_calls')}  refused {sp.get('refused_for_budget', sp.get('refused'))}  "
          f"key usage delta {sp.get('key_usage_delta')}")
    if out["task"] == "screen":
        print(f"\n   rule: {out['decision_rule']}   DEV compositions (e2e recall/specificity, review share, $/1k):")
        for t in out["dev_compositions"]:
            third = f" | third {_short(t['third']):24s}" if t.get("third") else ""
            print(f"   {_short(t['voters'][0]):28s} + {_short(t['voters'][1]):28s}{third}"
                  f" R {_r(t['recall'])}  S {_r(t['specificity'])}  review {_r(t['to_review'])}"
                  f"  ${t['cost_per_1000_records_usd']}{'  INCOMPLETE' if t['incomplete'] else ''}")
        for t in out["test_scorecards"]:
            third = f" third {t['third']}" if t.get("third") else ""
            print(f"\n   TEST {t['rank']} [{t['rule']}]: {t['voters']}{third}  "
                  f"(n={t['n']}: {t['n_pos']} pos / {t['n_neg']} neg; unmeasured {t['n_unmeasured']})")
            for k in ("recall", "specificity", "recall_auto", "specificity_auto", "auto_kept", "auto_rejected",
                      "to_review", "third_model_rate"):
                print(f"     {k:20s} {_r(t[k])}")
            print(f"     false rejects {t['false_rejects']}  false keeps {t['false_keeps']}  "
                  f"$/1k {t['cost_per_1000_records_usd']}  latency {t['latency_ms']}  "
                  f"meets bar: {t['meets_planning_bar']}  residual FR {t['residual_false_rejects']}")
            for sk in ("by_tier", "by_cms", "by_page_type"):
                for v, c in t[sk]["cells"].items():
                    print(f"       {sk[3:]:9s} {v:28s} n={c['n']:4d} R {_r(c['recall'])} "
                          f"S {_r(c['specificity'])} review {_r(c['to_review'])}")
        if out.get("rule_comparison"):
            print("\n   TEST decision rules (recall/specificity e2e: review resolved correctly; kept/rejected/review shares):")
        for t in out.get("rule_comparison") or []:
            third = f" third {_short(t['third'])}" if t["third"] else ""
            flag = "  INCOMPLETE" if t["incomplete"] else ""
            print(f"   {t['rule']:22s} {_short(t['voters'][0])} + {_short(t['voters'][1])}{third}  "
                  f"n={t['n']} unmeasured={t['n_unmeasured']}{flag}")
            print(f"      R {_r(t['recall'])}  S {_r(t['specificity'])}  kept {_r(t['auto_kept'])}  "
                  f"rejected {_r(t['auto_rejected'])}  review {_r(t['to_review'])}")
            print(f"      FR {t['false_rejects']} FK {t['false_keeps']}  $/1k {t['cost_per_1000_records_usd']}  "
                  f"third calls {t['third_model_calls']}  residual FR {t['residual_false_rejects']}")
            for tier, c in t["by_tier"].items():
                print(f"      tier {tier}: R {_r(c['recall'])}  S {_r(c['specificity'])}  review {_r(c['to_review'])}"
                      f"  FR {c['false_rejects']} FK {c['false_keeps']}")
        for split, tel in (out.get("model_telemetry") or {}).items():
            for t in tel:
                print(f"   [{split}] {_short(t['model']):28s} n={t['n']:4d} R {_r(t['recall_solo'])} "
                      f"S {_r(t['specificity_solo'])} parse {_r(t['parse_valid'])} $/1k {t['cost_per_1000_docs_usd']} "
                      f"lat {t['latency_ms']} src {t['sources']}")
        for p in out.get("pin_experiments") or []:
            print(f"\n   PIN {p['model']} {p['pin']}: n={p['n']} agreement {_r(p['verdict_agreement_with_unpinned'])}"
                  f"  $/1k unpinned {p['cost_per_1000_unpinned_usd']} -> pinned {p['cost_per_1000_pinned_usd']}"
                  f"  served {p['providers_served_pinned']} seed {p['seed_sent']}")
    elif out["task"] == "image-designs":
        for t in out["designs"]:
            print(f"\n   {t['design']} {[_short(m) for m in t['models']]}  records {t['n_records']} facts "
                  f"{t['n_truth_facts']} unmeasured {t['n_unmeasured']}")
            print(f"     recall {_r(t['fact_recall'])}  precision {_r(t['precision'])}  "
                  f"(correct {t['accepted_correct']} wrong {t['accepted_wrong']} unjudgeable "
                  f"{t['accepted_unjudgeable']})")
            print(f"     unresolved {t['unresolved_schools']}  judge rate {_r(t['judge_rate'])}  "
                  f"$/1k {t['cost_per_1000_records_usd']}  latency {t['latency_ms']}")
            if "verifier_verdicts" in t:
                print(f"     VERIFIER {t['verifier_verdicts']}")
            if "loss_diagnosis" in t:
                print(f"     LOSS DIAGNOSIS {t['loss_diagnosis']}")
    else:
        for m, a in out["arms"].items():
            print(f"\n   {m} [{a.get('role', 'candidate')}] records={a.get('n_records')} facts={a.get('n_truth_facts')}")
            if "solo_fact_recall" in a:
                print(f"     solo fact recall {_r(a['solo_fact_recall'])}  named {_r(a['solo_fact_recall_named'])}"
                      f"  all-recovered {_r(a['solo_records_all_recovered'])}  extra {a['solo_unmatched_extracted']}")
                print(f"     schema-valid {_r(a['schema_valid'])}  $/1k docs {a['cost_per_1000_docs_usd']}  "
                      f"latency {a['latency_ms']}  providers {a['providers']}  errors {a['error_kinds']}")
            if "council" in a:
                c = a["council"]
                print(f"     COUNCIL (+{_short(c['with'][0])}, judge {_short(c['with'][1])}): fact recall "
                      f"{_r(c['fact_recall'])}  all-recovered {_r(c['records_all_recovered'])}  judge rate "
                      f"{_r(c['judge_rate'])}  extra {c['accepted_not_in_truth']}  unresolved "
                      f"{c['unresolved_schools']}  $/1k {c['cost_per_1000_records_usd']}")
    print(f"\n   receipt: {out.get('receipt_path')}")
