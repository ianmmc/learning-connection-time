"""Wiring-layer translation: console gate actions → calibration records (REQ-121 / issue #210).

Lives in process_governance, NOT in `common/calibration` — mapping the console's decision vocabulary
(a labeled target shape, a dispatch click) into the calibration vocabulary (accept/reject/escalate) is
the WIRING layer's job; `common/` must not carry app wording (#217 review). These are pure builders of the
calibration-record dict; the gate handler calls `calibration.record_calibration(sess, rec)` to persist it
on the SAME session/transaction as the gate's existing write, so the audit row commits atomically.

The four human-supervision gates each get a hook:
  - gate@5 (label): the CALIBRATION-VALUABLE gate — the record's tier is what auto WOULD do to it
    unlabeled (release.decide's tier gate), so `agreed` carries real signal, including the survivorship
    case (tier-D reject that the human labels a target = a false negative auto would have made).
  - gate@6 (dispatch): weak by construction — accept-only (a skipped district is the absence of a row,
    not a reject) and auto is near-tautological (dispatch keys off n_send). Logged for completeness.
  - gate@7 (extract-request review): the human approves/rejects a request-more-evidence DIRECTIVE the
    deterministic detector proposed; the continuous proxy is the district's council agreement ratio
    (n_accepted / (n_accepted + n_unresolved)) — does low council agreement predict the human overriding?
  - gate@8 (district approval, REQ-126): the human approves/sends-back the WHOLE closing argument; the
    continuous proxy is the district roll-up min_band_coverage (the weakest band's coverage). WIRED
    2026-07-14 (closes the seam this docstring used to call deferred — see gate8_decision_record below).
    auto_recommendation is always None: gate@8 has no auto policy yet (#90/#104 part b), so the record
    accrues from day one without anything to agree/disagree with (the #108 instrument-before-you-can-
    measure lesson).
"""
import json

from infrastructure.acquisition.common import calibration as CAL
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage5_filter.build_signals import (
    NONTARGET_PRIMARIES, TARGET_LABELS, TIER_RANK,
)

# Vocabulary translation only (release_core decision -> calibration auto_recommendation);
# the release rule itself lives solely in release.release_core (#1149).
_DECISION_TO_AUTO = {"send": "accept", "hold": "escalate", "reject": "reject"}


def _reject_json_constant(token: str):
    raise ValueError(f"invalid JSON constant in signals_json: {token}")


def _validate_sendable_rep(value):
    """Validate has_sendable_rep: None (absent/null) keeps the legacy fallback; bool is exact;
    any other present non-null value raises ValueError so calibration is skipped (#1149)."""
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"has_sendable_rep must be boolean or null, got {type(value).__name__}")


def decode_gate5_signals(signals_json) -> tuple:
    """Decode calibration inputs (content_school_year, has_sendable_rep) from raw signals_json text.
    SQL NULL (None) keeps the legacy fallback; empty/malformed text, non-JSON constants (NaN/Infinity),
    non-object JSON, or a present non-null non-boolean has_sendable_rep raise ValueError so the caller
    can skip calibration without discarding the human label (#1149)."""
    if signals_json is None:
        return None, None
    sig = (json.loads(signals_json, parse_constant=_reject_json_constant)
           if isinstance(signals_json, str) else signals_json)
    if not isinstance(sig, dict):
        raise ValueError(f"signals_json must be a JSON object, got {type(sig).__name__}")
    return sig.get("content_school_year"), _validate_sendable_rep(sig.get("has_sendable_rep"))


def gate5_label_record(*, rec_key, district_id, tier, sort_score, primary_label, status,
                       state=None, batch_type=None, created_at, content_school_year=None,
                       has_sendable_rep=None):
    """A calibration record for a gate@5 human label — or None when there is no CONFIDENT terminal
    decision to log: any status other than "labeled" (WHITELIST, #218 review — the console's "unsure"
    status means 'reviewed but couldn't decide' and can arrive with a stale primary_label still checked;
    a hedge must never enter the corpus as a confident decision), a missing primary_label, or an
    off-vocabulary label. The proxy is the combiner's continuous `sort_score`; `agreed` is computed by
    calibration.agreement against the auto recommendation from `release.release_core`.

    CASCADE INVARIANT (#218 review, decided): a label that cascades to cluster members logs exactly ONE
    calibration row — the representative the human actually looked at. Members are near-duplicates of the
    rep; logging them too would pseudo-replicate a single human judgment N times in certification math
    (rule of three) that assumes independent trials. Tested in test_gate_calibration."""
    if status != "labeled" or not primary_label:
        return None
    if primary_label in TARGET_LABELS:
        human = "accept"
    elif primary_label in NONTARGET_PRIMARIES:
        human = "reject"
    else:
        return None                      # an off-axis label is not a clean accept/reject data point
    parsed_rep = _validate_sendable_rep(has_sendable_rep)
    # #1149: derive auto from release.release_core (the one Python release rule) rather than a
    # second tier table. Missing or unrecognized tiers stay "no recommendation" (None) rather than
    # falling into release_core's unknown-tier reject branch.
    if tier not in TIER_RANK:
        auto = None
    else:
        decision, _ = REL.release_core(
            None, False, tier, content_school_year,
            True if parsed_rep is None else parsed_rep)
        auto = _DECISION_TO_AUTO[decision]
    return CAL.build_record(
        "gate@5", rec_key, district_id=district_id, proxy_name="sort_score", proxy_value=sort_score,
        human_decision=human, auto_recommendation=auto,
        slices={"state": state, "batch_type": batch_type}, created_at=created_at)


def gate6_dispatch_record(*, handoff_hash, district_id, n_send, state=None, batch_type=None, created_at):
    """A calibration record for a gate@6 district dispatch. Accept-only by construction (a dispatched
    district is a human 'accept'; a skipped one leaves no row — a documented #210 limitation), and auto is
    near-tautologically 'accept' when n_send>0 — low calibration value, logged for a forward-accruing
    record. item_id is handoff-scoped so re-dispatches of the same district are distinct rows."""
    return CAL.build_record(
        "gate@6", f"{handoff_hash}:{district_id}", district_id=district_id,
        proxy_name="n_send", proxy_value=float(n_send),
        human_decision="accept", auto_recommendation="accept" if n_send > 0 else "reject",
        slices={"state": state, "batch_type": batch_type}, created_at=created_at)


def gate7_request_record(*, request_id, district_id, status, n_accepted, n_unresolved,
                         band=None, state=None, run_kind=None, batch_type=None, created_at):
    """A calibration record for a gate@7 request-more-evidence review — or None for a non-terminal status
    (a 'pending' reopen). The human approves/rejects a DIRECTIVE the deterministic detector proposed (auto
    'accept' = the directive exists), and the continuous proxy is the district extraction's council
    agreement ratio n_accepted/(n_accepted+n_unresolved) — the calibration question is whether low council
    agreement predicts the human overriding the directive. school_level = the request's band."""
    human = {"approved": "accept", "rejected": "reject"}.get(status)
    if human is None:
        return None
    denom = (n_accepted or 0) + (n_unresolved or 0)
    agreement_ratio = (n_accepted / denom) if denom else None
    return CAL.build_record(
        "gate@7", f"request:{request_id}", district_id=district_id, proxy_name="council_agreement",
        proxy_value=agreement_ratio, human_decision=human, auto_recommendation="accept",
        slices={"state": state, "run_kind": run_kind, "batch_type": batch_type, "school_level": band},
        created_at=created_at)


def gate8_decision_record(*, district_id, disposition, min_coverage, state=None,
                          run_kind=None, batch_type=None, created_at):
    """A calibration record for a gate@8 per-district approval decision (STAGE8 §2c.6, §2e). The human
    approves / sends back the WHOLE closing argument; the continuous proxy is a district roll-up of
    confidence — the weakest band's coverage (schools sampled / NCES total) — the calibration question
    being whether thin coverage predicts a send-back. `auto_recommendation=None` on purpose: gate@8 has
    no auto policy yet (#90/#104 part b), so there is nothing to agree/disagree with — but the record
    ACCRUES NOW (the #108 'instrument before you can measure' lesson), from the manual gate's day one, so
    the threshold can be swept post-hoc once a policy exists. Returns None on a non-terminal disposition."""
    human = {"approved": "accept", "sent_back": "reject"}.get(disposition)
    if human is None:
        return None
    return CAL.build_record(
        "gate@8", f"district:{district_id}", district_id=district_id, proxy_name="min_band_coverage",
        proxy_value=min_coverage, human_decision=human, auto_recommendation=None,
        slices={"state": state, "run_kind": run_kind, "batch_type": batch_type}, created_at=created_at)
