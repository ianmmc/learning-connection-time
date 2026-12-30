"""Catalog health & liveness for council models (#1120, #1382).

A council config names OpenRouter model ids; a model delisted from OpenRouter's public catalog 404s
every call ("No endpoints found", #1121) while the static checks (family map, vision list) still pass.
`check_catalog_health` is the ONE base-layer health check, returning per-model findings for delisting,
announced retirement (`expiration_date`), window-limit drift vs `MODEL_WINDOWS`, price changes vs
`council_cost_model.json`, and missing `MODEL_WINDOWS` rows.

`check_catalog_liveness` delegates to `check_catalog_health` and is the ONE refusal rule, called by
every freeze caller (via `handoff.check_liveness`, BEFORE its governance session opens), at Stage 7
start, and by the Stage 5 screen. It refuses delisted models (`ModelAbsentError`) and models retiring
within `RETIREMENT_BLOCK_DAYS` (14 days, `ModelRetiringError`), and surfaces all other findings as
warnings.

Only a SUCCESSFUL catalog fetch can refuse. A failed or empty fetch fails OPEN with a logged warning —
the catalog being unreachable says nothing about the models, and must not block dispatch. The fetcher
is injectable (tests pass a fake); the real one is an unauthenticated GET of the public models list
that sends no identifying headers.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import logging
import math
import urllib.request

from infrastructure.acquisition.common import config_loader
from infrastructure.acquisition.common.model_families import MODEL_WINDOWS

log = logging.getLogger(__name__)

CATALOG_URL = "https://openrouter.ai/api/v1/models"
FETCH_TIMEOUT_S = 15
RETIREMENT_BLOCK_DAYS = 14
# openrouter.ai/docs/guides/routing/model-variants/overview: these suffixes are accepted on any model
# id at request time and are never catalog entries. (`:free`/`:batch` are listed separately.)
ROUTING_VARIANTS = ("nitro", "floor", "exacto", "online")


class ModelAbsentError(ValueError):
    """A council names a model that a successful catalog fetch does not list."""


class ModelRetiringError(ValueError):
    """A council names a model whose catalog expiration_date is within RETIREMENT_BLOCK_DAYS."""


def fetch_catalog_ids() -> set:
    """Every model id (and canonical slug) in OpenRouter's public catalog. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=FETCH_TIMEOUT_S) as r:
        data = json.load(r)["data"]
    return {v for m in data for v in (m.get("id"), m.get("canonical_slug")) if v}


def fetch_catalog_entries(timeout: int = 60) -> dict:
    """{model_id: catalog entry (pricing, architecture, supported_parameters)} — the same public list,
    unauthenticated, no identifying headers. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=timeout) as r:
        return {m["id"]: m for m in json.load(r)["data"] if m.get("id")}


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


def load_catalog(fetcher=None, *, timeout: int = FETCH_TIMEOUT_S) -> dict:
    """Fetch the catalog ONCE, up front — callers do this BEFORE opening a governance session (#1160),
    then pass the result to `check_catalog_liveness` / `check_catalog_health`.
    Returns {'ids': set | None, 'entries': dict | None, 'status': 'checked' | 'skipped:<reason>'}:
    a fetch failure or an empty catalog fails OPEN (ids None, entries None) with a warning."""
    try:
        raw = fetcher() if fetcher is not None else fetch_catalog_entries(timeout=timeout)
    except Exception as e:  # noqa: BLE001 — any fetch failure fails open
        log.warning("model catalog check skipped: catalog fetch failed (%s: %s)",
                    type(e).__name__, e)
        return {"ids": None, "entries": None, "status": "skipped:fetch_failed"}
    if isinstance(raw, dict):
        entries = raw
        ids = {v for k, m in raw.items()
               for v in (k, (m or {}).get("id"), (m or {}).get("canonical_slug")) if v}
    else:
        entries = None
        ids = set(raw or ())
    if not ids:
        log.warning("model catalog check skipped: catalog fetch returned no models")
        return {"ids": None, "entries": None, "status": "skipped:empty_catalog"}
    return {"ids": ids, "entries": entries, "status": "checked"}


def base_id(model: str) -> str:
    """The id the catalog lists: documented ROUTING variants (':nitro', ':floor', ':exacto',
    ':online') are accepted on any model and never listed, so they are dropped; CATALOG variants
    (':free', ':batch', ...) are separate entries and stay verbatim."""
    head, *rest = model.split(":")
    return ":".join([head] + [p for p in rest if p not in ROUTING_VARIANTS])


def active_councils() -> dict:
    """Every active extraction council (`council_configs.json`) plus the active screening council
    (`screen_councils.json`), in the `{council_id: {'voters': [...], 'judge': ...}}` shape."""
    out = {}
    for cfg in config_loader.values("council_configs"):
        cid = (cfg or {}).get("id")
        if cid:
            out[cid] = {"voters": list(cfg.get("voters") or []), "judge": cfg.get("judge")}
    screen_doc = config_loader.load("screen_councils")
    active_id = screen_doc.get("active")
    for entry in screen_doc.get("entries") or []:
        val = (entry or {}).get("value") or {}
        if val.get("id") == active_id:
            out[f"screen:{active_id}"] = {"voters": list(val.get("voters") or []), "judge": None}
            break
    return out


def _parse_expiration_date(raw) -> "date | None":
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        if "T" in s or "t" in s:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
        return date.fromisoformat(s)
    except ValueError:
        return None


def _entry_index(entries: "dict | None") -> dict:
    if not entries:
        return {}
    idx = {}
    for k, m in entries.items():
        if not isinstance(m, dict):
            continue
        idx[k] = m
        if m.get("id"):
            idx.setdefault(m["id"], m)
        if m.get("canonical_slug"):
            idx.setdefault(m["canonical_slug"], m)
    return idx


def _load_cost_model_safe() -> "dict | None":
    try:
        return config_loader.load("council_cost_model")
    except Exception:  # noqa: BLE001 — advisory price comparison must never break a health check
        return None


def _price_finding(model: str, cids: list, entry: dict, cost_model: "dict | None") -> "dict | None":
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict) or not ("prompt" in pricing or "completion" in pricing):
        return None
    cm_entry = ((cost_model or {}).get("models") or {}).get(base_id(model))
    if not isinstance(cm_entry, dict):
        return None
    p_in, p_out, _ = prices(entry)
    cat_in = round(p_in * 1e6, 6)
    cat_out = round(p_out * 1e6, 6)
    if "per_call_usd" in cm_entry:
        per_call = float(cm_entry["per_call_usd"])
        return {
            "kind": "price_not_comparable",
            "severity": "info",
            "model": model,
            "councils": cids,
            "comparable": False,
            "cost_model_per_call_usd": per_call,
            "catalog_in_per_mtok": cat_in,
            "catalog_out_per_mtok": cat_out,
            "message": (
                f"{model}: price not comparable (flat ${per_call:.5f}/call in cost model vs "
                f"catalog ${cat_in:.4f}/${cat_out:.4f} per Mtok)"
            ),
        }
    if "price_in_per_mtok" not in cm_entry or "price_out_per_mtok" not in cm_entry:
        return None
    old_in = float(cm_entry["price_in_per_mtok"])
    old_out = float(cm_entry["price_out_per_mtok"])
    if (math.isclose(old_in, cat_in, rel_tol=1e-9, abs_tol=1e-9)
            and math.isclose(old_out, cat_out, rel_tol=1e-9, abs_tol=1e-9)):
        return None
    in_diff = cat_in - old_in
    out_diff = cat_out - old_out
    if in_diff >= 0 and out_diff >= 0:
        direction = "rise"
    elif in_diff <= 0 and out_diff <= 0:
        direction = "fall"
    else:
        direction = "mixed"
    return {
        "kind": "price_change",
        "severity": "warn",
        "model": model,
        "councils": cids,
        "comparable": True,
        "direction": direction,
        "old_in_per_mtok": old_in,
        "new_in_per_mtok": cat_in,
        "old_out_per_mtok": old_out,
        "new_out_per_mtok": cat_out,
        "message": (
            f"{model}: price {direction} — in ${old_in:.4f}->${cat_in:.4f}/Mtok, "
            f"out ${old_out:.4f}->${cat_out:.4f}/Mtok"
        ),
    }


def check_catalog_health(
    councils: "dict | None" = None,
    *,
    fetcher=None,
    catalog: "dict | None" = None,
    cost_model: "dict | None" = None,
    today: "date | None" = None,
    timeout: int = FETCH_TIMEOUT_S,
) -> dict:
    """ONE base-layer health check for every model named in `councils` (#1382).

    Reuses `load_catalog()` and its fail-open behaviour on fetch failure or an empty catalog.
    Returns a JSON-serializable report with per-model findings for:
      - `delisted` (block): model absent from a successful catalog fetch
      - `retirement` (block when <= 14 days, warn when > 14 days): catalog `expiration_date`
      - `limits_drift` (warn): catalog `context_length` or `top_provider.max_completion_tokens`
        differs from `MODEL_WINDOWS`
      - `price_change` (warn) / `price_not_comparable` (info): catalog `pricing` vs cost model
      - `missing_window` (warn): model absent from `MODEL_WINDOWS`
    """
    if councils is None:
        councils = active_councils()
    cat = catalog if catalog is not None else load_catalog(fetcher, timeout=timeout)
    cm = cost_model if cost_model is not None else _load_cost_model_safe()
    now = datetime.now(timezone.utc)
    ref_today = today or now.date()

    # Collect unique models -> sorted list of councils naming them.
    model_councils: dict[str, list[str]] = {}
    for cid, cfg in sorted((councils or {}).items()):
        for m in list((cfg or {}).get("voters") or []) + [(cfg or {}).get("judge")]:
            if m:
                cids = model_councils.setdefault(m, [])
                if cid not in cids:
                    cids.append(cid)

    cat_ids = cat.get("ids")
    by_id = _entry_index(cat.get("entries"))
    models_out: dict[str, dict] = {}
    all_findings: list[dict] = []

    for m, cids in sorted(model_councils.items()):
        bid = base_id(m)
        m_findings: list[dict] = []

        # Local check: window row presence in MODEL_WINDOWS.
        window = MODEL_WINDOWS.get(bid)
        if window is None:
            m_findings.append({
                "kind": "missing_window",
                "severity": "warn",
                "model": m,
                "councils": cids,
                "message": f"{m}: absent from MODEL_WINDOWS",
            })

        # Catalog-dependent checks run only when a fetch succeeded.
        if cat_ids is not None:
            if bid not in cat_ids:
                m_findings.append({
                    "kind": "delisted",
                    "severity": "block",
                    "model": m,
                    "councils": cids,
                    "message": f"{m}: absent from the OpenRouter catalog",
                })
            else:
                entry = by_id.get(bid)
                if entry is not None:
                    exp = _parse_expiration_date(entry.get("expiration_date"))
                    if exp is not None:
                        days_left = (exp - ref_today).days
                        sev = "block" if days_left <= RETIREMENT_BLOCK_DAYS else "warn"
                        m_findings.append({
                            "kind": "retirement",
                            "severity": sev,
                            "model": m,
                            "councils": cids,
                            "expiration_date": exp.isoformat(),
                            "days_remaining": days_left,
                            "message": f"{m}: retires {exp.isoformat()} ({days_left}d remaining)",
                        })

                    if window is not None:
                        drifts = {}
                        if "context_length" in entry and entry.get("context_length") != window["context"]:
                            drifts["context"] = {"configured": window["context"],
                                                 "catalog": entry.get("context_length")}
                        if "top_provider" in entry:
                            cat_max = (entry.get("top_provider") or {}).get("max_completion_tokens")
                            if cat_max != window["max_out"]:
                                drifts["max_out"] = {"configured": window["max_out"], "catalog": cat_max}
                        if drifts:
                            parts = [f"{k} {d['configured']}->{d['catalog']}" for k, d in drifts.items()]
                            m_findings.append({
                                "kind": "limits_drift",
                                "severity": "warn",
                                "model": m,
                                "councils": cids,
                                "drifts": drifts,
                                "message": f"{m}: limits drifted ({', '.join(parts)})",
                            })

                    pf = _price_finding(m, cids, entry, cm)
                    if pf is not None:
                        m_findings.append(pf)

        models_out[m] = {"councils": cids, "findings": m_findings}
        all_findings.extend(m_findings)

    return {
        "status": cat.get("status", "checked"),
        "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "models": models_out,
        "findings": all_findings,
        "blocking": [f for f in all_findings if f["severity"] == "block"],
        "warnings": [f for f in all_findings if f["severity"] == "warn"],
    }


def check_catalog_liveness(
    councils: dict,
    fetcher=None,
    catalog: dict = None,
    *,
    warnings_out: "list | None" = None,
    today: "date | None" = None,
    cost_model: "dict | None" = None,
) -> str:
    """Raise ModelAbsentError for any delisted model or ModelRetiringError for any model retiring
    within RETIREMENT_BLOCK_DAYS (14 days); return the status ('checked' | 'skipped:<reason>') for
    the caller to stamp durably (#1159, #1382). Non-blocking findings are logged and appended to
    `warnings_out` when provided."""
    report = check_catalog_health(
        councils, fetcher=fetcher, catalog=catalog, cost_model=cost_model, today=today,
    )
    if warnings_out is not None:
        warnings_out.extend(report["warnings"])
    if report["status"] != "checked":
        return report["status"]

    missing: dict[str, list[str]] = {}
    retiring: dict[str, list[str]] = {}
    for f in report["blocking"]:
        if f["kind"] == "delisted":
            for cid in f["councils"]:
                missing.setdefault(cid, []).append(f["model"])
        elif f["kind"] == "retirement":
            label = f"{f['model']} ({f['expiration_date']}, {f['days_remaining']}d)"
            for cid in f["councils"]:
                retiring.setdefault(cid, []).append(label)

    if missing:
        detail = "; ".join(f"council '{cid}': {ms}" for cid, ms in sorted(missing.items()))
        raise ModelAbsentError(
            f"council model(s) absent from the OpenRouter catalog — {detail}. Every call to them "
            f"would 404 ('No endpoints found', #1120/#1121). Replace the model in the council "
            f"config (a Council Lab decision) and re-freeze the dispatch.")
    if retiring:
        detail = "; ".join(f"council '{cid}': {ms}" for cid, ms in sorted(retiring.items()))
        raise ModelRetiringError(
            f"council model(s) retiring within {RETIREMENT_BLOCK_DAYS} days — {detail} (#1382). "
            f"Replace the retiring model in the council config (a Council Lab decision) before running.")

    for w in report["warnings"]:
        log.warning("model catalog health warning: %s", w["message"])
    return "checked"
