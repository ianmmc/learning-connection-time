"""Catalog liveness for council models (#1120).

A council config names OpenRouter model ids; a model delisted from OpenRouter's public catalog 404s
every call ("No endpoints found", #1121) while the static checks (family map, vision list) still pass.
`check_catalog_liveness` is the ONE refusal rule, called at the gate@6 freeze (`handoff.freeze`) and at
Stage 7 start (`run_council_streaming`).

Only a SUCCESSFUL catalog fetch that lacks a model refuses. A failed or empty fetch fails OPEN with a
logged warning — the catalog being unreachable says nothing about the models, and must not block
dispatch. The fetcher is injectable (tests pass a fake); the real one is an unauthenticated GET of the
public models list that sends no identifying headers.
"""
from __future__ import annotations

import json
import logging
import urllib.request

log = logging.getLogger(__name__)

CATALOG_URL = "https://openrouter.ai/api/v1/models"
FETCH_TIMEOUT_S = 15


class ModelAbsentError(ValueError):
    """A council names a model that a successful catalog fetch does not list."""


def fetch_catalog_ids() -> set:
    """Every model id (and canonical slug) in OpenRouter's public catalog. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=FETCH_TIMEOUT_S) as r:
        data = json.load(r)["data"]
    return {v for m in data for v in (m.get("id"), m.get("canonical_slug")) if v}


def check_catalog_liveness(councils: dict, fetcher=None) -> None:
    """Raise ModelAbsentError naming every council member absent from the catalog. `councils` is
    {council_id: config} (as embedded in a handoff). `fetcher() -> iterable of ids`; default is the
    real fetch, looked up at call time. A fetch failure or an empty catalog returns with a warning."""
    try:
        catalog = set((fetcher or fetch_catalog_ids)() or ())
    except Exception as e:  # noqa: BLE001 — any fetch failure fails open
        log.warning("model catalog liveness check skipped: catalog fetch failed (%s: %s)",
                    type(e).__name__, e)
        return
    if not catalog:
        log.warning("model catalog liveness check skipped: catalog fetch returned no models")
        return
    missing = {}
    for cid, cfg in sorted((councils or {}).items()):
        for m in list((cfg or {}).get("voters") or []) + [(cfg or {}).get("judge")]:
            if m and m not in catalog:
                missing.setdefault(cid, []).append(m)
    if missing:
        detail = "; ".join(f"council '{cid}': {ms}" for cid, ms in missing.items())
        raise ModelAbsentError(
            f"council model(s) absent from the OpenRouter catalog — {detail}. Every call to them "
            f"would 404 ('No endpoints found', #1120/#1121). Replace the model in the council "
            f"config (a Council Lab decision) and re-freeze the dispatch.")
