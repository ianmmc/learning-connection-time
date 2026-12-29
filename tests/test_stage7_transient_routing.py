"""#1145: a transient-failure marker must not choose a different remedy."""
import pytest

from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage7_extract import requests as RQ


_CALLS = {
    "truncated": {"ok": True, "finish_reason": "length"},
    "looped": {"ok": True, "degenerate_repetition": {"n_rows": 32, "n_distinct": 2}},
    "refused": {"ok": False, "error_kind": "context"},
    "dead_judge": {"role": "judge", "ok": False, "error_kind": "model_unavailable"},
}
_ALT = {"file": "pdftotext.txt", "kind": "text", "n_times": 20}
_KEY = "D1:abc"

# Baseline 14a86d1; cases 1–10 follow the review table. The last rows also
# pin transient-only zero yield with/without an alternate and with no gap,
# plus the baseline suppression for an unavailable judge.
_CASES = [
    # case, second signal, accepted, sibling rep, alternate, covered, record route, counter
    (1, "truncated", False, False, True, False, "7->6", None),
    (2, "truncated", False, False, False, False, "7->3", None),
    (3, "looped", False, False, True, False, "7->6", None),
    (4, "refused", False, False, True, False, "7->6", None),
    (5, "overflow", False, False, True, False, "7->6", None),
    (6, "overflow", False, False, False, False, "7->3", None),
    (7, "truncated", True, True, True, False, "7->6", None),
    (8, "looped", True, True, True, False, "7->6", None),
    (9, "truncated", True, False, True, False, "7->6", None),
    (10, "looped", True, False, False, False, None, "suppressed_looped_reps"),
    (11, None, False, False, True, False, "7->6", None),
    (12, None, False, False, False, False, "7->3", None),
    (13, None, False, False, True, True, None, "suppressed_barren_reps"),
    (14, "dead_judge", False, False, True, False, None, "suppressed_unavailable_reps"),
]


def _detect(signal, accepted, sibling, alternate, covered):
    transient = {"role": "voter", "model": "voter1", "ok": False,
                 "error_kind": "transient", "error": "Error code: 429"}
    other = {"role": "voter", "model": "voter2", **_CALLS[signal]} if signal in _CALLS else None
    facts = [{"band": "elementary"}] if accepted else []
    reps = [{"rec_key": _KEY, "file": "first.txt", "accepted": [] if sibling else facts,
             "calls": [transient]}]
    if sibling:
        reps.append({"rec_key": _KEY, "file": "second.txt", "accepted": facts, "calls": []})
    if other:
        reps[-1]["calls"].append(other)
    if signal == "overflow":
        reps[0]["overflow"] = True
    for rep in reps:
        rep["council_degraded"] = S7R.council_degraded(rep["calls"])
        S7R._stamp_degraded_kind(rep)
    explain = {}
    reqs = RQ.detect_requests(
        {"district_id": "D1", "reps": reps, "accepted": facts},
        claimed_bands=["high"], covered_bands=["high"] if covered else [],
        alternates_by_rec={_KEY: [_ALT]} if alternate else {}, explain=explain)
    return reqs, explain


@pytest.mark.parametrize(
    "case,signal,accepted,sibling,alternate,covered,route,counter",
    [pytest.param(*row, id=f"case-{row[0]}") for row in _CASES],
)
def test_transient_routing_matches_14a86d1(
    case, signal, accepted, sibling, alternate, covered, route, counter,
):
    reqs, explain = _detect(signal, accepted, sibling, alternate, covered)
    expected = []
    if route:
        params = {"sent_file": "first.txt", "sent_files": ["first.txt", "second.txt"]
                  if sibling else ["first.txt"]}
        if route == "7->6":
            params["alternate_reps"] = [_ALT]
        if signal is not None:
            params["council_degraded"] = True
        if accepted:
            params["partial_read"] = True
            if signal == "looped":
                params["degenerate_repetition"] = True
        expected.append({"district_id": "D1", "route": route, "target": _KEY, "band": None,
                         "altitude": "representation" if route == "7->6" else "url",
                         "params": params})
    if not covered:
        params = {"band": "high", "schools": []}
        if route == "7->6":
            params["pending_alt_reps"] = 1
        expected.append({"district_id": "D1", "route": "7->2", "target": "D1", "band": "high",
                         "altitude": "district", "params": params})
    assert [{k: v for k, v in req.items() if k != "reason"} for req in reqs] == expected
    if signal is None and route:
        reason = reqs[0]["reason"]
        assert "a voter's call failed with a transient error" in reason
        assert "the zero is not evidence about the document" in reason
        assert "context window refused" not in reason
    assert explain == {
        "phantom_bands": [],
        **{key: int(key == counter) for key in (
            "suppressed_barren_reps", "suppressed_nameless_reps", "suppressed_degraded_reps",
            "suppressed_truncated_reps", "suppressed_looped_reps", "suppressed_unavailable_reps",
        )},
    }


def test_legacy_replay_stamps_and_rolls_up_a_transient_failure():
    from infrastructure.acquisition.process_governance.reaggregate import _rebuild_rep

    failed = {"model": "mistralai/mistral-small-24b-instruct-2501", "role": "voter", "ok": False,
              "error": "JSON error injected into SSE stream", "facts": []}
    survived = {"model": "google/gemini-2.5-flash-lite", "role": "voter", "ok": True,
                "facts": [{"school_name": "Central High", "grade_level": "high",
                           "start_time": "08:00", "end_time": "14:30"}]}
    rep = {"rec_key": _KEY, "file": "first.txt", "calls": [failed, survived]}
    rebuilt = _rebuild_rep(rep)
    unmarked = _rebuild_rep({**rep, "calls": [{**failed, "error_kind": "other"}, survived]})
    assert rebuilt["accepted"] == unmarked["accepted"] == []
    assert rebuilt["unresolved"] == unmarked["unresolved"] and rebuilt["unresolved"]
    assert "degraded_kind" not in unmarked
    tel = S7R._rollup_tel([rebuilt])
    assert tel["errors"] == tel["degraded_reps"] == 1
    assert tel["degraded_kinds"] == {"transient_failure": 1}


@pytest.mark.parametrize("message,expected", [
    ("Error code: 400 - maximum context length exceeded (nested: error code: 429)", False),
    ("Error code: 400 - context_length_exceeded (upstream error code: 500)", False),
    ("Error code: 401 - auth backend timeout", False),
    ("Error code: 402 - Insufficient credits; see rate limit docs", False),
    ("Error code: 403 - account temporarily unavailable", False),
    ("Error code: 429 - rate limit (context length 32768)", True),
    ("Error code: 502 - Bad Gateway (context window: 32768)", True),
    ("Request timed out.", True),
])
def test_1145_only_the_leading_http_status_decides(message, expected):
    from infrastructure.acquisition.common import model_families as MF
    from infrastructure.acquisition.stage7_extract import openrouter as OR
    for legacy_kind in (None, ""):
        assert MF.is_transient_failure(legacy_kind, message, OR.CONTEXT_ERROR_MARKERS) is expected
