"""Council Lab task `image-designs`: image-council DESIGNS scored from single reads, plus the loss
diagnosis that explains why a council scores below its best single reader.

Designs (each scored per school (start, end) within ±15 min against the gate@8-approved facts, the
`extract_image` reference):
  d1  A,B,J  production shape — two cross-family voters through production consensus, the judge J
             (third family) consulted only when the pair leaves schools unresolved
  d2  A,B,C  three cross-family readers through production consensus, no judge: a school is accepted when
             >= 2 readers of >= 2 families agree. NB consensus clusters START and END separately, so the
             start and end agreement may come from different pairs of readers.
  d3  A      one reader alone: its rows after the consensus row gate (`aggregate.normalize_row`)

A design's reads are the same cached single reads `extract-image` makes (one per model per image), so
designs differ only in how reads are combined — plus the judge calls d1 makes where it needs them.

PRECISION (`precision`): an accepted fact is CORRECT when it matches an approved fact on (start, end)
within ±15 (one-to-one), WRONG when its school is an approved school of that record but no approved fact
matches its times, and UNJUDGEABLE otherwise (a school not in the approved set, or named differently).
Limits: the approved set is what a human approved from the TEXT read, so a school visible only in the image,
a correctly read school the receipt does not hold, or a name variant all land in UNJUDGEABLE, never in
WRONG — precision here is an upper-bound-leaning estimate over the judgeable part.

LOSS DIAGNOSIS (`diagnose_loss`): for every approved fact some voter read correctly ALONE (a raw row within
±15) but the council did not accept, one reason: (a) the readers named the school differently (or the
judge did), (b) the readers named it the same but disagreed on times beyond ±15, (c) only one voter read it
and the other was silent or errored, and the judge was silent or not consulted, (d) the matching row was
dropped by the consensus row gate (no known band / unparseable time), (e) other (same school and both within
±15 of truth but > 15 apart, the plausibility gate, a degenerate name, a non-representative row).
School identity here is (band, normalised name) — production's roster resolution can merge names this
approximation keeps apart, so (a) is an upper bound.
"""
from __future__ import annotations

from collections import Counter

from infrastructure.acquisition.common.school_match import norm_school
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

TASK = "image-designs"
DESIGNS = {"d1": 3, "d2": 3, "d3": 1}


def parse_designs(specs) -> list:
    """['d1:A,B,J', 'd2:A,B,C', 'd3:A'] -> [(kind, models)], the family rule applied (production's
    `councils.diversity_error`)."""
    out = []
    for spec in specs or []:
        kind, _, ms = spec.partition(":")
        models = tuple(m for m in ms.split(",") if m)
        if kind not in DESIGNS or len(models) != DESIGNS[kind]:
            raise SystemExit(f"design {spec!r}: expected d1:A,B,JUDGE | d2:A,B,C | d3:A")
        err = C6.diversity_error(list(models[:2]), models[2]) if kind in ("d1", "d2") else None
        if err:
            raise SystemExit(f"design {spec!r}: {err}")
        out.append((kind, models))
    return out


def design_models(designs) -> list:
    """Every model whose single read a design set needs (d1 judges excluded: read only where needed)."""
    seen = []
    for kind, ms in designs:
        for m in (ms[:2] if kind == "d1" else ms):
            if m not in seen:
                seen.append(m)
    return seen


def run_design(design, rows_by_model: dict, rep_ctx, get_judge) -> dict:
    """Combine cached single reads per `design`. rows_by_model[m] = parsed rows, or None when that read
    failed / was refused / is not cached (then the design is unmeasured on this record).
    get_judge(model) -> judge call record (only d1 calls it, only on unresolved)."""
    kind, ms = design
    if kind == "d3":
        rows = rows_by_model.get(ms[0])
        if rows is None:
            return {"measured": False}
        return {"measured": True, "accepted": XI.solo_facts(rows), "unresolved": [], "judged": False,
                "judge_rec": None}
    voters = ms[:2] if kind == "d1" else ms
    if any(rows_by_model.get(m) is None for m in voters):
        return {"measured": False}
    model_rows = {m: rows_by_model[m] for m in voters}
    acc, unres = AGG.consensus_school_facts(model_rows, context=rep_ctx)
    judged, jrec = False, None
    if kind == "d1" and unres:
        jrec = get_judge(ms[2])
        if jrec is None or jrec.get("refused"):
            return {"measured": False}
        judged = True
        acc, unres = AGG.consensus_school_facts(model_rows, {ms[2]: XI.rows_of(jrec) or []}, context=rep_ctx)
    return {"measured": True, "accepted": acc, "unresolved": unres, "judged": judged, "judge_rec": jrec}


# ------------------------------------------------------------------ precision
def precision(truth: list, accepted: list) -> dict:
    """{correct, wrong, unjudgeable} over `accepted` — see the module docstring for the definitions."""
    used = set()                                   # accepted facts consumed one-to-one by an approved fact
    for t in truth:
        for i, a in enumerate(accepted):
            if i in used:
                continue
            if XI.match([t], [a])["per_truth"][0]:
                used.add(i)
                break
    names = {norm_school(t.get("school") or "") for t in truth}
    rest = [a for i, a in enumerate(accepted) if i not in used]
    wrong = sum(1 for a in rest if norm_school(a.get("school", a.get("school_name")) or "") in names)
    return {"correct": len(used), "wrong": wrong, "unjudgeable": len(rest) - wrong}


# ------------------------------------------------------------------ loss diagnosis
def _key(r) -> tuple:
    nr = AGG.normalize_row(r)
    return (nr[0], norm_school(r.get("school_name") or "")) if nr else None


def _close(t, r) -> bool:
    return bool(XI.match([t], [r])["per_truth"][0])


def diagnose_loss(truth, rows_by_model: dict, voters, judge, judge_rows, accepted) -> dict:
    """Counter of loss reasons for the facts a voter read correctly alone that the council did not
    accept. `judge_rows` None = the judge was not consulted; [] = consulted, nothing returned."""
    acc_hit = XI.match(truth, accepted)["per_truth"]
    out = Counter()
    for k, t in enumerate(truth):
        if acc_hit[k]:
            continue
        hits = {m: [r for r in (rows_by_model.get(m) or []) if _close(t, r)] for m in voters}
        if not any(hits.values()):
            continue                                            # no voter read it alone: not a council loss
        passing = {m: [r for r in rs if AGG.normalize_row(r)] for m, rs in hits.items()}
        if not any(passing.values()):
            out["d_row_gate"] += 1
            continue
        keys = {m: {_key(r) for r in rs} for m, rs in passing.items() if rs}
        if len(keys) == len(voters):
            sets = list(keys.values())
            out["e_other" if set.intersection(*sets) else "a_naming"] += 1
            continue
        good = set().union(*keys.values())
        others = [m for m in voters if m not in keys]
        if any(_key(r) in good for m in others for r in (rows_by_model.get(m) or []) if AGG.normalize_row(r)):
            out["b_times_disagree"] += 1
            continue
        jhits = [r for r in (judge_rows or []) if AGG.normalize_row(r) and _close(t, r)]
        if jhits:
            out["e_other" if any(_key(r) in good for r in jhits) else "a_naming"] += 1
        else:
            out["c_voter_silent_judge_silent"] += 1
    return dict(out)
