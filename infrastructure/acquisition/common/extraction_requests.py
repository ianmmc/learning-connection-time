"""THE one home for what makes a gate@7 evidence request OPEN (#1420, REQ-182).

Both `stage7_extract` (emission/withdrawal) and `stage8_aggregate` (approval guard) need the same
definition of an open `extraction_request`, and the layering contract keeps stages 1–8 independent
siblings. Placing the status tuple and query here in `common` lets every stage and the console
share ONE predicate rather than maintaining a second copy.
"""
from __future__ import annotations

from sqlalchemy import text

# The statuses under which a directive is OPEN (a human can still action it) — the ONE definition
# (PR #240 review: this pair was previously spelled inline six times across three files). The _SQL
# form is for inlining into raw text() queries (module constant, never user input).
OPEN_STATUSES = ("pending", "approved")
OPEN_STATUSES_SQL = "(" + ", ".join(f"'{s}'" for s in OPEN_STATUSES) + ")"


def lock_district_requests(con, district_id: str) -> None:
    """Acquire the per-district transaction-scoped advisory lock serializing
    extraction_request openings (detection, gate@7 reopen/re-approve, recover-band) and gate@8
    approval checks (#1420, PR #240). Held until commit/rollback."""
    con.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('extreq:' || CAST(:d AS text)))"),
        {"d": district_id},
    )


def open_requests_for_district(con, district_id: str) -> list[dict]:
    """Open gate@7 evidence requests for `district_id` — the ONE quiescence query (#1420, STAGE8 §2).
    Ordered by request_id for deterministic error messages and console display."""
    rows = con.execute(text(
        "SELECT request_id, route, altitude, target, band, status, reason "
        f"FROM extraction_request WHERE district_id = :d AND status IN {OPEN_STATUSES_SQL} "
        "ORDER BY request_id"),
        {"d": district_id}).mappings().all()
    return [dict(r) for r in rows]


def format_open_requests_message(district_id: str, open_requests: list[dict]) -> str:
    """Human-readable refusal naming every open gate@7 evidence request blocking approval."""
    parts = []
    for r in open_requests:
        detail = r.get("band") or (r.get("target") if r.get("target") != district_id else None)
        label = f"#{r['request_id']} ({r['route']}, {r['status']}"
        if detail:
            label += f", {detail}"
        label += ")"
        parts.append(label)
    n = len(open_requests)
    noun = "request" if n == 1 else "requests"
    return (f"cannot approve district {district_id} while gate@7 has {n} open evidence {noun}: "
            + ", ".join(parts) + " — resolve at gate@7 first")
