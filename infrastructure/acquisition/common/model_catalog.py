"""Catalog liveness for council models (#1120).

A council config names OpenRouter model ids; a model delisted from OpenRouter's public catalog 404s
every call ("No endpoints found", #1121) while the static checks (family map, vision list) still pass.
`check_catalog_liveness` is the ONE refusal rule, called by every freeze caller (via
`handoff.check_liveness`, BEFORE its governance session opens) and at Stage 7 start.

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
# openrouter.ai/docs/guides/routing/model-variants/overview: these suffixes are accepted on any model
# id at request time and are never catalog entries. (`:free`/`:batch` are listed separately.)
ROUTING_VARIANTS = ("nitro", "floor", "exacto", "online")


class ModelAbsentError(ValueError):
    """A council names a model that a successful catalog fetch does not list."""


def fetch_catalog_ids() -> set:
    """Every model id (and canonical slug) in OpenRouter's public catalog. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=FETCH_TIMEOUT_S) as r:
        data = json.load(r)["data"]
    return {v for m in data for v in (m.get("id"), m.get("canonical_slug")) if v}


def load_catalog(fetcher=None) -> dict:
    """Fetch the catalog ONCE, up front — callers do this BEFORE opening a governance session (#1160),
    then pass the result to `check_catalog_liveness`. {'ids': set | None, 'status': 'checked' |
    'skipped:<reason>'}: a fetch failure or an empty catalog fails OPEN (ids None) with a warning."""
    try:
        ids = set((fetcher or fetch_catalog_ids)() or ())
    except Exception as e:  # noqa: BLE001 — any fetch failure fails open
        log.warning("model catalog liveness check skipped: catalog fetch failed (%s: %s)",
                    type(e).__name__, e)
        return {"ids": None, "status": "skipped:fetch_failed"}
    if not ids:
        log.warning("model catalog liveness check skipped: catalog fetch returned no models")
        return {"ids": None, "status": "skipped:empty_catalog"}
    return {"ids": ids, "status": "checked"}


def base_id(model: str) -> str:
    """The id the catalog lists: documented ROUTING variants (':nitro', ':floor', ':exacto',
    ':online') are accepted on any model and never listed, so they are dropped; CATALOG variants
    (':free', ':batch', ...) are separate entries and stay verbatim."""
    head, *rest = model.split(":")
    return ":".join([head] + [p for p in rest if p not in ROUTING_VARIANTS])


def check_catalog_liveness(councils: dict, fetcher=None, catalog: dict = None) -> str:
    """Raise ModelAbsentError naming every council member absent from the catalog; return the status
    ('checked' | 'skipped:<reason>') for the caller to stamp durably (#1159). `councils` is
    {council_id: config} (as embedded in a handoff); `catalog` is a prior `load_catalog()` result,
    else the catalog is fetched here."""
    cat = catalog or load_catalog(fetcher)
    if cat["ids"] is None:
        return cat["status"]
    missing = {}
    for cid, cfg in sorted((councils or {}).items()):
        for m in list((cfg or {}).get("voters") or []) + [(cfg or {}).get("judge")]:
            if m and base_id(m) not in cat["ids"]:
                missing.setdefault(cid, []).append(m)
    if missing:
        detail = "; ".join(f"council '{cid}': {ms}" for cid, ms in missing.items())
        raise ModelAbsentError(
            f"council model(s) absent from the OpenRouter catalog — {detail}. Every call to them "
            f"would 404 ('No endpoints found', #1120/#1121). Replace the model in the council "
            f"config (a Council Lab decision) and re-freeze the dispatch.")
    return "checked"
