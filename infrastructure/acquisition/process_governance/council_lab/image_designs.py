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

PRECISION (`precision`): an accepted fact is CORRECT when the recall match pairs it with an approved fact
((start, end) within ±15, one-to-one, named-first), WRONG when its school is an approved school of that
record but no approved fact matches its times, and UNJUDGEABLE otherwise (a school not in the approved set,
or named so that it resolves elsewhere). School identity = production's roster resolution of the name, for
approved, council and solo facts alike (a council fact's name is already resolved; a solo fact's is raw).
Limits: the approved set is what a human approved from the TEXT read, so a school visible only in the image,
a correctly read school the receipt does not hold, or a name variant all land in UNJUDGEABLE, never in
WRONG — precision here is an upper-bound-leaning estimate over the judgeable part.

LOSS DIAGNOSIS (`diagnose_loss`): a voter READ an approved fact when one of its raw rows is paired with it by
the recall match (`XI.match`: one-to-one, named-first, ±15 on production's normalised times — the 12-hour
end included — whatever the row's band). For every approved fact some voter read but the council did not
accept, one reason: (a) the readers named the school differently (or the judge did), (b) the readers named
it the same, in the same band, but disagreed on times beyond ±15, (c) only one voter read it and the other
was silent or errored, and the judge was silent or not consulted, (d) the reading row was dropped by the
consensus row gate (no known band — a row whose times do not parse cannot be shown to have read anything,
so it never reaches this count), (e) other (same school and both within ±15 of truth but > 15 apart, the
plausibility gate, a degenerate name, a non-representative row), (f) the judge was consulted and named the
school but read other times, (g) the same name under different bands (voters, or a voter and the judge).
School identity here is (band, normalised name) — production's roster resolution can merge names this
approximation keeps apart, so (a) is an upper bound.
"""
from __future__ import annotations

import json
from collections import Counter

from infrastructure.acquisition.common.school_match import norm_school, resolve_school_identity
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


def run_design(design, calls: dict, rep_ctx, get_judge) -> dict:
    """Combine cached single reads per `design`. calls[m] = that model's call record; a read that failed
    / was refused / is not cached (`XI.rows_of` None) leaves the design unmeasured on this record.
    get_judge(model) -> judge call record (only d1 calls it, only on unresolved). d1 IS the extract-image
    council (`XI.council`, #1239)."""
    kind, ms = design
    if kind == "d1":
        return XI.council(ms[0], ms[1], ms[2], calls, rep_ctx, lambda: get_judge(ms[2]))
    rows = {m: XI.rows_of(calls.get(m)) for m in ms}
    if any(r is None for r in rows.values()):
        return {"measured": False}
    if kind == "d3":
        return {"measured": True, "accepted": XI.solo_facts(rows[ms[0]]), "unresolved": [], "judged": False,
                "judge_rec": None}
    acc, unres = AGG.consensus_school_facts(rows, context=rep_ctx)
    return {"measured": True, "accepted": acc, "unresolved": unres, "judged": False, "judge_rec": None}


# ------------------------------------------------------------------ precision
def _identity(f: dict, roster_recs) -> str:
    """A fact's school identity: production's roster resolution (`resolve_school_identity`, the key
    consensus groups on) of its name in its band; the bare normalised name when there is no roster."""
    name = f.get("school", f.get("school_name")) or ""
    return resolve_school_identity(name, f.get("band"), roster_recs)[0] if roster_recs else norm_school(name)


def precision(truth: list, accepted: list, roster_recs=None) -> dict:
    """{correct, wrong, unjudgeable} over `accepted` — see the module docstring for the definitions. The
    correct facts are exactly the ones the recall match (`XI.match`, named-first, one-to-one) pairs (#1227).
    WRONG vs UNJUDGEABLE compares school IDENTITIES: truth, council and solo names all pass through the
    same roster resolution, so a council fact (already resolved by consensus) and a solo fact (a raw
    name) are judged in one name space (#1233)."""
    used = {i for i in XI.match(truth, accepted)["assigned"] if i is not None}
    names = {_identity(t, roster_recs) for t in truth}
    rest = [a for i, a in enumerate(accepted) if i not in used]
    wrong = sum(1 for a in rest if _identity(a, roster_recs) in names)
    return {"correct": len(used), "wrong": wrong, "unjudgeable": len(rest) - wrong}


# ------------------------------------------------------------------ loss diagnosis
_ANY_BAND = AGG.BANDS[0]


def _view(r) -> "dict | None":
    """One raw row as the diagnosis sees it: production's row normalisation of its TIMES (the #716 12-hour
    end included, `aggregate.normalize_row`) whatever its band, plus whether the consensus row gate passes
    it. None when its times do not parse — such a row cannot be shown to have read anything (#1228)."""
    nr = AGG.normalize_row(r)
    timed = nr or AGG.normalize_row({**r, "grade_level": _ANY_BAND})
    if timed is None:
        return None
    _b, s, e = timed
    return {"band": nr[0] if nr else None, "school": r.get("school_name"), "name": norm_school(r.get("school_name") or ""),
            "start": f"{s // 60:02d}:{s % 60:02d}", "end": f"{e // 60:02d}:{e % 60:02d}", "gated": nr is None}


def _reads(truth, rows) -> list:
    """Per truth fact, the row of `rows` that read it (the one-to-one, named-first `XI.match` pairing over
    the row views, #1226), else None."""
    views = [v for v in (_view(r) for r in rows or []) if v is not None]
    return [views[i] if i is not None else None for i in XI.match(truth, views)["assigned"]]


def _same(a, b) -> str:
    """'same' (band and name), 'band' (same name, other band) or 'name'."""
    if a["name"] != b["name"]:
        return "name"
    return "same" if a["band"] == b["band"] else "band"


_REASON = {"name": "a_naming", "band": "g_band_disagree"}


def diagnose_loss(truth, rows_by_model: dict, voters, judge_rows, accepted) -> dict:
    """Counter of loss reasons for the facts a voter read correctly alone that the council did not
    accept. `judge_rows` None = the judge was not consulted; [] = consulted, nothing returned."""
    acc_hit = XI.match(truth, accepted)["per_truth"]
    reads = {m: _reads(truth, rows_by_model.get(m)) for m in voters}
    gate_rows = {m: [v for v in (_view(r) for r in rows_by_model.get(m) or []) if v and not v["gated"]]
                 for m in voters}
    jreads = _reads(truth, judge_rows)
    jrows = [v for v in (_view(r) for r in judge_rows or []) if v and not v["gated"]]
    out = Counter()
    for k in range(len(truth)):
        if acc_hit[k]:
            continue
        hits = {m: reads[m][k] for m in voters if reads[m][k] is not None}
        if not hits:
            continue                                            # no voter read it alone: not a council loss
        passing = {m: h for m, h in hits.items() if not h["gated"]}
        if not passing:
            out["d_row_gate"] += 1
            continue
        if len(passing) == len(voters):
            rel = {_same(a, b) for a in passing.values() for b in passing.values()}
            out["a_naming" if "name" in rel else "g_band_disagree" if "band" in rel else "e_other"] += 1
            continue
        good = list(passing.values())
        others = [m for m in voters if m not in passing]
        rel = {_same(g, v) for g in good for m in others for v in gate_rows[m]}
        if "same" in rel:
            out["b_times_disagree"] += 1
            continue
        if "band" in rel:
            out["g_band_disagree"] += 1
            continue
        jh = jreads[k]
        if jh is not None and not jh["gated"]:
            jrel = {_same(g, jh) for g in good}
            out["e_other" if "same" in jrel else _REASON["band" if "band" in jrel else "name"]] += 1
            continue
        jrel = {_same(g, v) for g in good for v in jrows}
        if "same" in jrel:
            out["f_judge_times_disagree"] += 1
        elif "band" in jrel:
            out["g_band_disagree"] += 1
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
    except ValueError:              # an unparseable reply confirms nothing
        obj = None
    listed = obj if isinstance(obj, list) else (obj.get("rows") if isinstance(obj, dict) else None)
    verdicts = {_row_id(v.get("id")): v for v in (listed if isinstance(listed, list) else [])
                if isinstance(v, dict)}                                          # #1237: a bare list; "0" == 0
    counts = Counter({"confirm": 0, "correct": 0, "not_visible": 0, "no_verdict": 0})
    accepted = []
    for i, r in enumerate(rows):
        v = verdicts.get(i) or {}
        kind = v.get("verdict") if v.get("verdict") in ("confirm", "correct", "not_visible") else "no_verdict"
        counts[kind] += 1
        if kind == "confirm":
            accepted.append(dict(r))
        elif kind == "correct" and accept_corrections:
            # #1236: a null time in a correction is 'unchanged' — the reader's value stands
            nr = AGG.normalize_row({"grade_level": r["band"], "start_time": v.get("start_time") or r["start"],
                                    "end_time": v.get("end_time") or r["end"]})
            if nr:
                accepted.append({**r, "start": f"{nr[1] // 60:02d}:{nr[1] % 60:02d}",
                                 "end": f"{nr[2] // 60:02d}:{nr[2] % 60:02d}"})
    return {"accepted": accepted, "counts": dict(counts)}


def _row_id(x):
    try:
        return int(str(x).strip())
    except (TypeError, ValueError):
        return x


VERIFY_MAX_TOKENS = 4000


def call_verify(lab, cache, model: str, rows: list, content: str, entry: dict, pin: dict = None):
    """One verifier call through the lab gate (cache -> governor -> production `openrouter.call`), with an
    optional provider pin (the same routing `XI.call_extract` sends)."""
    from infrastructure.acquisition.process_governance.council_lab import client as CLI
    from infrastructure.acquisition.process_governance.council_lab.stats import sha
    from infrastructure.acquisition.stage7_extract import openrouter as OR
    body = verify_request(model, rows, content)
    text = body["messages"][1]["content"][0]["text"]
    extra = CLI.routing(provider_order=(pin or {}).get("order"),
                        allow_fallbacks=(pin or {}).get("allow_fallbacks", True),
                        seed=XI.SEED if CLI.supports(entry, "seed") else None)
    key = sha(model, VERIFY_VERSION, text, sha(content), json.dumps(extra, sort_keys=True))
    pt = CLI.estimate_prompt_tokens(content) + int(len(VERIFY_PROMPT + text) / CLI.TEXT_CHARS_PER_TOKEN_EST)
    return lab.call(cache, key, model, CLI.estimate_cost(entry, pt, VERIFY_MAX_TOKENS, images=1),
                    lambda: OR.call(body, max_tokens=VERIFY_MAX_TOKENS, extra_body=extra or None),
                    {"task": TASK, "role": "verifier", "pin": pin},
                    attempt_est=CLI.estimate_attempt_cost(entry, pt, VERIFY_MAX_TOKENS, images=1))
