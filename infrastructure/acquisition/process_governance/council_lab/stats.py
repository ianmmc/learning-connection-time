"""Council Lab statistics: Wilson intervals, rates, percentiles, reference-set fingerprints. Pure."""
from __future__ import annotations

import hashlib
import json

from statsmodels.stats.proportion import proportion_confint

NOTHING_MEASURED = "NOTHING MEASURED"


def wilson(k: int, n: int) -> tuple:
    """95% Wilson score interval for k successes in n, or (None, None) when n == 0. Same estimator as
    `stage5_filter.drift.wilson_lower` (statsmodels, method='wilson')."""
    if not n:
        return (None, None)
    k = min(max(int(k), 0), int(n))
    lo, hi = proportion_confint(k, n, alpha=0.05, method="wilson")
    return (round(float(lo), 4), round(float(hi), 4))


def rate(k: int, n: int) -> dict:
    """{k, n, p, ci95} — p and ci95 are None on an empty denominator (never a green zero)."""
    lo, hi = wilson(k, n)
    return {"k": int(k), "n": int(n), "p": round(k / n, 4) if n else None, "ci95": [lo, hi]}


def percentile(xs: list, q: float):
    """Nearest-rank percentile (q in [0, 100]); None for an empty list."""
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    i = max(0, min(len(xs) - 1, int(round(q / 100 * (len(xs) - 1)))))
    return xs[i]


def sha(*parts: str) -> str:
    """sha256 over the parts joined by U+001F — the same key scheme as the 2026-12-01/02 Stage-5
    measurement caches, so a prior response with an identical request key can be reused."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "replace")).hexdigest()


def fingerprint(items) -> str:
    """Order-independent fingerprint of a reference set: sha256 over the sorted canonical JSON items."""
    canon = sorted(json.dumps(i, sort_keys=True, separators=(",", ":"), default=str) for i in items)
    return hashlib.sha256("\n".join(canon).encode("utf-8")).hexdigest()
