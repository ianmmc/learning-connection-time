"""Catalog liveness for council models (#1120).

A council config names OpenRouter model ids; a model delisted from OpenRouter's public catalog 404s
every call ("No endpoints found", #1121) while the static checks (family map, vision list) still pass.
`check_catalog_liveness` is the ONE refusal rule, called by every freeze caller (via
`handoff.check_liveness`, with the catalog fetched before its governance session opens), Stage 7
start and the Stage 5 screen.

A successful fetch can also refuse an imminent retirement (#1382). A failed or empty fetch fails
OPEN for dispatch — the catalog being unreachable says nothing about the models. The screen still
requires a readable catalog. The fetcher is injectable; the real one is an unauthenticated GET of the
public models list that sends no identifying headers.
"""
from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Mapping
from datetime import date, datetime, timezone

log = logging.getLogger(__name__)

CATALOG_URL = "https://openrouter.ai/api/v1/models"
FETCH_TIMEOUT_S = 15
RETIREMENT_BLOCK_DAYS = 14   # Ian, 2026-12-29 (#1382): retiring within two weeks blocks the run
# openrouter.ai/docs/guides/routing/model-variants/overview: these suffixes are accepted on any model
# id at request time and are never catalog entries. (`:free`/`:batch` are listed separately.)
ROUTING_VARIANTS = ("nitro", "floor", "exacto", "online")


class ModelAbsentError(ValueError):
    """A council names a model that a successful catalog fetch does not list."""


class ModelRetiringError(ValueError):
    """A configured model retires in at most fourteen UTC calendar days."""


class _CatalogIds(set):
    """Keep the original rows without changing the set interface or the injected fetcher seam."""
    rows: list


class _CatalogEntries(dict):
    """The screen needs last-row-wins entries, but retirement needs every duplicate."""
    rows: list


def fetch_catalog_ids() -> set:
    """Every model id (and canonical slug) in OpenRouter's public catalog. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=FETCH_TIMEOUT_S) as r:
        data = json.load(r)["data"]
    ids = _CatalogIds(v for m in data for v in (m.get("id"), m.get("canonical_slug")) if v)
    ids.rows = data
    return ids


def fetch_catalog_entries(timeout: int = 60) -> dict:
    """{model_id: catalog entry (pricing, architecture, supported_parameters)} — the same public list,
    unauthenticated, no identifying headers. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=timeout) as r:
        data = json.load(r)["data"]
    entries = _CatalogEntries({m["id"]: m for m in data if m.get("id")})
    entries.rows = data
    return entries


def supports(entry: dict, param: str) -> bool:
    """Does the catalog entry list `param` among the model's supported request parameters?"""
    return param in set((entry or {}).get("supported_parameters") or [])


def prices(entry: dict) -> tuple:
    """(USD per prompt token, USD per completion token, USD per image) from a catalog entry."""
    p = (entry or {}).get("pricing") or {}

    def f(k):
        try:
            return max(0.0, float(p.get(k) or 0))
        except (TypeError, ValueError):
            return 0.0
    return f("prompt"), f("completion"), f("image")


def routing(*, provider_order=None, allow_fallbacks: bool = True, require_parameters: bool = False,
            seed=None) -> dict:
    """An OpenRouter `extra_body`: provider routing (`order` pins the provider sequence;
    `allow_fallbacks=False` makes the pin strict) and an optional `seed`. {} = production routing."""
    prov = {}
    if provider_order:
        prov["order"] = list(provider_order)
        prov["allow_fallbacks"] = bool(allow_fallbacks)
    if require_parameters:
        prov["require_parameters"] = True
    eb = {"provider": prov} if prov else {}
    if seed is not None:
        eb["seed"] = int(seed)
    return eb


def load_catalog(fetcher=None) -> dict:
    """Fetch the catalog ONCE, up front — callers do this BEFORE opening a governance session (#1160),
    then pass the result to `check_catalog_liveness`. {'ids': set | None, 'status': 'checked' |
    'skipped:<reason>'}: a fetch failure or an empty catalog fails OPEN (ids None) with a warning."""
    try:
        fetched = (fetcher or fetch_catalog_ids)()
        ids = set(fetched or ())
    except Exception as e:  # noqa: BLE001 — any fetch failure fails open
        log.warning("model catalog liveness check skipped: catalog fetch failed (%s: %s)",
                    type(e).__name__, e)
        return {"ids": None, "status": "skipped:fetch_failed"}
    if not ids:
        log.warning("model catalog liveness check skipped: catalog fetch returned no models")
        return {"ids": None, "status": "skipped:empty_catalog"}
    rows = getattr(fetched, "rows", ())
    # Freeze learns the used subset inside the transaction. Do the catalog scan before it opens.
    return {"ids": ids, "status": "checked", "rows": rows, "retirements": _retirement_index(rows)}


def base_id(model: str) -> str:
    """The id the catalog lists: documented ROUTING variants (':nitro', ':floor', ':exacto',
    ':online') are accepted on any model and never listed, so they are dropped; CATALOG variants
    (':free', ':batch', ...) are separate entries and stay verbatim."""
    head, *rest = model.split(":")
    return ":".join([head] + [p for p in rest if p not in ROUTING_VARIANTS])


def _retirement_index(rows) -> dict:
    """{exact model id: earliest valid UTC retirement date}. Dates only: the 14-day test is applied at
    check time, so a catalog loaded before UTC midnight is still judged against the day it is used."""
    dates = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        model = row.get("id")
        if not isinstance(model, str) or "expiration_date" not in row:
            continue
        value = row["expiration_date"]
        if value is None:  # OpenRouter publishes null for unannounced retirements.
            log.debug("no expiration_date for %s (null)", model)
            continue
        try:
            dt = datetime.fromisoformat(value)
            when = dt.astimezone(timezone.utc).date() if dt.tzinfo else dt.date()
        except (TypeError, ValueError, OverflowError):
            log.warning("ignoring invalid expiration_date for %s", model)
            continue
        dates[model] = min(when, dates.get(model, when))
    return dates


def check_catalog_retirements(councils: dict, rows, *, today: date = None, index=None) -> list[str]:
    """Raise ModelRetiringError for imminent retirements, otherwise log and return later warnings.

    Only the configured side is normalized: a catalog variant or slug is not the same offering.
    Freeze supplies the index built before its session (#1160); only selection remains there.
    """
    if index is None:
        index = _retirement_index(rows)
    today = today or datetime.now(timezone.utc).date()
    warnings, blocked = [], []
    for cid, cfg in sorted((councils or {}).items()):
        for model in list((cfg or {}).get("voters") or []) + [(cfg or {}).get("judge")]:
            when = index.get(base_id(model)) if model else None
            if when:
                blocks = (when - today).days <= RETIREMENT_BLOCK_DAYS
                message = f"council '{cid}': {model} retires on {when} UTC"
                if blocks:
                    blocked.append(message)
                else:
                    warnings.append(message)
                    log.warning(message)
    if blocked:
        raise ModelRetiringError("; ".join(blocked))
    return warnings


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
    check_catalog_retirements(councils, cat.get("rows", ()), index=cat.get("retirements"))
    return "checked"
