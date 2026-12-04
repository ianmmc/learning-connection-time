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
  d4  A,V    reader A, then a different-family VERIFIER V shown the image and A's normalised rows, which
             answers per row confirm / correct / not_visible (times only; it never computes minutes).
             Scored twice: d4a accepts confirmed rows; d4b also accepts V's corrected times.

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

import json
from collections import Counter

from infrastructure.acquisition.common.school_match import norm_school
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

TASK = "image-designs"
DESIGNS = {"d1": 3, "d2": 3, "d3": 1, "d4": 2}
VERIFY_VERSION = "verify-v1"
VERIFY_PROMPT = """You check school bell-schedule times against the attached image of a school-district document.
You are given rows another reader extracted, each with an id, a grade band, a school name, a start time and an end time.
For each row, look at the image and give one verdict:
- "confirm": the image shows this school (or grade band) with these start and end times.
- "correct": the image shows this school but with different regular-day start or end times; give the times exactly as shown.
- "not_visible": the image does not show this school's regular-day times.
Do not calculate anything. Reply with JSON only: {"rows": [{"id": <id>, "verdict": "confirm" | "correct" | "not_visible", "start_time": "HH:MM" or null, "end_time": "HH:MM" or null}]}"""


def parse_designs(specs) -> list:
    """['d1:A,B,J', 'd2:A,B,C', 'd3:A'] -> [(kind, models)], the family rule applied (production's
    `councils.diversity_error`)."""
    out = []
    for spec in specs or []:
        kind, _, ms = spec.partition(":")
        models = tuple(m for m in ms.split(",") if m)
        if kind not in DESIGNS or len(models) != DESIGNS[kind]:
            raise SystemExit(f"design {spec!r}: expected d1:A,B,JUDGE | d2:A,B,C | d3:A | d4:READER,VERIFIER")
        err = (C6.diversity_error(list(models[:2]), models[2]) if kind in ("d1", "d2")
               else C6.diversity_error(list(models), None) if kind == "d4" else None)
        if err:
            raise SystemExit(f"design {spec!r}: {err}")
        out.append((kind, models))
    return out


def design_models(designs) -> list:
    """Every model whose single read a design set needs (d1 judges excluded: read only where needed)."""
    seen = []
    for kind, ms in designs:
        for m in (ms[:2] if kind == "d1" else ms[:1] if kind == "d4" else ms):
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


# ------------------------------------------------------------------ d4: the verifier
def verify_rows(rows: list) -> list:
    """The reader's normalised rows as the verifier sees them (id = position)."""
    return [{"id": i, "band": r["band"], "school": r.get("school"), "start_time": r["start"], "end_time": r["end"]}
            for i, r in enumerate(rows)]


def verify_request(model: str, rows: list, image_data_url: str) -> dict:
    return {"model": model,
            "messages": [{"role": "system", "content": VERIFY_PROMPT},
                         {"role": "user", "content": [
                             {"type": "text", "text": json.dumps({"rows": verify_rows(rows)})},
                             {"type": "image_url", "image_url": {"url": image_data_url}}]}]}


def apply_verdicts(rows: list, reply: str, *, accept_corrections: bool) -> dict:
    """Accepted facts from the verifier's reply: confirmed rows keep the reader's times; corrected rows
    take the verifier's times only when `accept_corrections`; anything else is not accepted."""
    from infrastructure.acquisition.stage7_extract import parse as PARSE
    try:
        obj = json.loads(PARSE._strip_fences(reply or ""))
        verdicts = {v.get("id"): v for v in (obj.get("rows") or []) if isinstance(v, dict)}
    except Exception:  # noqa: BLE001 — an unparseable reply confirms nothing
        verdicts = {}
    counts = Counter({"confirm": 0, "correct": 0, "not_visible": 0, "no_verdict": 0})
    accepted = []
    for i, r in enumerate(rows):
        v = verdicts.get(i) or {}
        kind = v.get("verdict") if v.get("verdict") in ("confirm", "correct", "not_visible") else "no_verdict"
        counts[kind] += 1
        if kind == "confirm":
            accepted.append(dict(r))
        elif kind == "correct" and accept_corrections:
            nr = AGG.normalize_row({"grade_level": r["band"], "start_time": v.get("start_time"),
                                    "end_time": v.get("end_time")})
            if nr:
                accepted.append({**r, "start": f"{nr[1] // 60:02d}:{nr[1] % 60:02d}",
                                 "end": f"{nr[2] // 60:02d}:{nr[2] % 60:02d}"})
    return {"accepted": accepted, "counts": dict(counts)}


VERIFY_MAX_TOKENS = 4000


def call_verify(lab, cache, model: str, rows: list, content: str, entry: dict):
    """One verifier call through the lab gate (cache -> governor -> production `openrouter.call`)."""
    from infrastructure.acquisition.process_governance.council_lab import client as CLI
    from infrastructure.acquisition.process_governance.council_lab.stats import sha
    from infrastructure.acquisition.stage7_extract import openrouter as OR
    body = verify_request(model, rows, content)
    text = body["messages"][1]["content"][0]["text"]
    extra = CLI.routing(seed=XI.SEED if CLI.supports(entry, "seed") else None)
    key = sha(model, VERIFY_VERSION, text, sha(content), json.dumps(extra, sort_keys=True))
    pt = CLI.estimate_prompt_tokens(content) + int(len(VERIFY_PROMPT + text) / CLI.TEXT_CHARS_PER_TOKEN_EST)
    return lab.call(cache, key, model, CLI.estimate_cost(entry, pt, VERIFY_MAX_TOKENS, images=1),
                    lambda: OR.call(body, max_tokens=VERIFY_MAX_TOKENS, extra_body=extra or None),
                    {"task": TASK, "role": "verifier"},
                    attempt_est=CLI.estimate_attempt_cost(entry, pt, VERIFY_MAX_TOKENS, images=1))
