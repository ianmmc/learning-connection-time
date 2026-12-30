"""Compare #1261 request emission with the original 6c78927 detector."""

import json
from itertools import product
from pathlib import Path

import pytest

from infrastructure.acquisition.common import model_families as MF
from infrastructure.acquisition.stage7_extract import requests as RQ


_KINDS = (
    (),
    (MF.DEGRADED_UNAVAILABLE,),
    (MF.DEGRADED_OVERFLOW,),
    (MF.DEGRADED_REFUSED,),
    (MF.DEGRADED_LOOPED,),
    (MF.DEGRADED_TRUNCATED,),
    (MF.DEGRADED_TRANSIENT,),
    (MF.DEGRADED_JUDGE_UNAVAILABLE,),
    (MF.DEGRADED_TRUNCATED, MF.DEGRADED_LOOPED),
    (MF.DEGRADED_REFUSED, MF.DEGRADED_TRUNCATED),
    (MF.DEGRADED_REFUSED, MF.DEGRADED_LOOPED),
    (MF.DEGRADED_REFUSED, MF.DEGRADED_TRUNCATED, MF.DEGRADED_LOOPED),
    (MF.DEGRADED_TRANSIENT, MF.DEGRADED_TRUNCATED),
    (MF.DEGRADED_TRANSIENT, MF.DEGRADED_UNAVAILABLE),
    (MF.DEGRADED_TRANSIENT, MF.DEGRADED_JUDGE_UNAVAILABLE),
    (MF.DEGRADED_OVERFLOW, MF.DEGRADED_TRUNCATED),
    (MF.DEGRADED_OVERFLOW, MF.DEGRADED_LOOPED),
    (MF.DEGRADED_UNAVAILABLE, MF.DEGRADED_TRUNCATED),
)
_BANDS = (
    ([], []),
    (["elementary"], []),
    (["high"], []),
    (["elementary", "high"], []),
    (["elementary", "high"], ["high"]),
    (["high"], ["high"]),
)
_CASES = tuple(product((False, True, None), _KINDS, (0, 1, 2), (False, True), _BANDS))
_GOLDEN = Path(__file__).with_name("fixtures") / "stage7_detect_requests_6c78927.json"


def _detect(overflow, kinds, n_acc, has_alt, bands):
    key = "D1:page"
    facts = [{"rec_key": key, "band": "elementary", "school": f"School {i}"} for i in range(n_acc)]
    rep = {"rec_key": key, "file": "page.txt", "kind": "text",
           "accepted": facts, "overflow": overflow}
    if kinds:
        rep["council_degraded"] = {"kinds": dict(enumerate(kinds))}
    result = {"district_id": "D1", "reps": [rep], "accepted": facts}
    explain = {}
    claimed, covered = bands
    requests = RQ.detect_requests(
        result, claimed_bands=claimed, covered_bands=covered,
        alternates_by_rec={key: [{"file": "page.png", "kind": "image"}]} if has_alt else {},
        explain=explain)
    return requests, explain


@pytest.fixture(scope="module")
def baseline():
    return json.loads(_GOLDEN.read_text(encoding="utf-8"))


def test_remedies_match_baseline(baseline):
    # One test over the whole cross product (1,944 inputs, 60 distinct outputs): the fixture
    # indexes outputs in _CASES order. Collect every mismatch so a failure names them all.
    assert len(baseline["case_outputs"]) == len(_CASES)
    old = "council-degraded (a voter's context window refused the rep — "
    new = "council-degraded (estimated output exceeded the issued max_tokens cap — "
    bad = []
    for index, case in enumerate(_CASES):
        expected, expected_explain = baseline["outputs"][baseline["case_outputs"][index]]
        overflow, kinds, n_acc, _, _ = case
        if n_acc == 0 and (overflow is True or MF.DEGRADED_OVERFLOW in kinds):
            expected = [
                {**request, "reason": new + request["reason"][len(old):]}
                if request["route"] in ("7->3", "7->6") and request["reason"].startswith(old)
                else request
                for request in expected
            ]
        if _detect(*case) != (expected, expected_explain):
            bad.append((index, case))
    assert not bad, f"{len(bad)} of {len(_CASES)} inputs changed their requests; first: {bad[:3]}"
