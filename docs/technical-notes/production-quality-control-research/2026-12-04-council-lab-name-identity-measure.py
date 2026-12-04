"""#1233 — does production's roster resolution change a SOLO fact's school-name key, and does it move
image-designs precision? READ-ONLY, OFFLINE, ZERO SPEND (response cache + governance DB + CCD rosters).

Council (d1/d2) facts carry the key consensus groups on (`resolve_school_identity`); solo (d3/d4) facts
carry the reader's raw name. Precision's WRONG-vs-UNJUDGEABLE split compares names, so the two were judged
in different name spaces. This script reads every cached TEST solo read of MODELS and reports:
  * name_key_changed — solo facts whose resolved key != their bare normalised name;
  * the precision counts in the raw space (`ID.precision(truth, facts)`) and in the identity space
    (`ID.precision(truth, facts, roster)`, the #1233 fix) — the live functions, imported, not re-spelled.
Truth names are reported the same way (an approved name can itself resolve elsewhere).

A cached read is looked up under both request variants (seeded / unseeded), since which one the paid run
sent depended on the live catalog; a record with neither is counted `records_missing`, never scored.

    PYTHONPATH=. LCT_DATA_ROOT=... python3 docs/technical-notes/production-quality-control-research/\\
        2026-12-04-council-lab-name-identity-measure.py [MODEL ...]
"""
import json
import sys
from collections import Counter

from infrastructure.acquisition.common.school_match import norm_school, resolve_school_identity
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.process_governance.council_lab import image_designs as ID
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage7_extract import openrouter as OR

MODELS = sys.argv[1:] or ["qwen/qwen3.8-flash", "google/gemini-2.5-flash-lite", "openai/gpt-6-luna",
                          "google/gemini-3.1-flash-lite"]


def cached_read(cache, cfg, m, content):
    mt = OR.size_max_tokens(R7._content_n_times(XI.KIND, content))
    for seed in (XI.SEED, None):
        rec = cache.get(CACHE.extract_key(m, XI.prompt_id_for(cfg, m), XI.KIND, mt, content,
                                          CLI.routing(seed=seed) or None))
        if rec is not None:
            return rec
    return None


def main():
    pool = CLIMOD._pool(XI.load_reference(), "test", None)
    cache, cfg = CLIMOD._extract_cache(), C6.get("image")
    ctx = {d: R7.consensus_context_for_district(d, {}) for d in sorted({u["district_id"] for u in pool})}
    truth = Counter()
    for u in pool:
        rr = ctx[u["district_id"]].get("roster_recs") or {}
        for t in u["truth"]:
            same = resolve_school_identity(t["school"], t["band"], rr)[0] == norm_school(t["school"])
            truth["unchanged" if same else "resolves_elsewhere"] += 1
    print(json.dumps({"pool": "TEST", "records": len(pool), "truth_names": dict(truth)}))
    scored = 0
    for m in MODELS:
        n = changed = missing = 0
        raw, ident = Counter(), Counter()
        for u in pool:
            rows = XI.rows_of(cached_read(cache, cfg, m, R7.resolve_content(u["ddir"], u["rec_key"], u["file"],
                                                                           XI.KIND)))
            if rows is None:
                missing += 1
                continue
            rr = ctx[u["district_id"]].get("roster_recs") or {}
            facts = XI.solo_facts(rows)
            n += len(facts)
            changed += sum(resolve_school_identity(f["school"], f["band"], rr)[0] != norm_school(f["school"] or "")
                           for f in facts)
            raw.update(ID.precision(u["truth"], facts))
            ident.update(ID.precision(u["truth"], facts, rr))
        scored += n
        print(json.dumps({"model": m, "records_missing": missing, "solo_facts": n, "name_key_changed": changed,
                          "share_changed": round(changed / n, 4) if n else None,
                          "precision_raw_names": dict(raw), "precision_identity": dict(ident)}))
    print("VERDICT: NOTHING MEASURED — no cached solo fact was found." if not scored else
          f"VERDICT: MEASURED — {scored} solo facts over {len(MODELS)} models.")


if __name__ == "__main__":
    main()
