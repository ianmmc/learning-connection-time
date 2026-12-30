"""Catalog health & liveness for council models (#1120, #1382).

A council config names OpenRouter model ids; a model delisted from OpenRouter's public catalog 404s
every call ("No endpoints found", #1121) while the static checks (family map, vision list) still pass.
`check_catalog_health` is the ONE base-layer health check, returning per-model findings for delisting,
announced retirement (`expiration_date`), window-limit drift vs `MODEL_WINDOWS`, and missing
`MODEL_WINDOWS` rows.

`check_catalog_liveness` delegates to `check_catalog_health` and is the ONE refusal rule, called by
every freeze caller (via `handoff.check_liveness`, BEFORE its governance session opens), at Stage 7
start, and by the Stage 5 screen. It refuses delisted models (`ModelAbsentError`) and models retiring
within `RETIREMENT_BLOCK_DAYS` (14 days, `ModelRetiringError`), and surfaces all other findings as
warnings.

Only a SUCCESSFUL catalog fetch can refuse. A failed or empty fetch fails OPEN with a logged warning —
the catalog being unreachable says nothing about the models, and must not block dispatch (the Stage 5
screen fails closed separately because its request parameters come from each voter's catalog entry).
The fetcher is injectable (tests pass a fake); the real one is an unauthenticated GET of the public
models list that sends no identifying headers.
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


def _is_finite_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _parse_expiration_date(raw) -> "date | None":
    if raw is None:
        return None
    if not isinstance(raw, str):
        log.warning("model catalog: ignoring non-string expiration_date %r", raw)
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if "T" in s or "t" in s or " " in s:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            return dt.date()
        return date.fromisoformat(s)
    except ValueError:
        return None


def _normalize_row(row: dict) -> "tuple[str | None, str | None, dict]":
    norm = dict(row)
    raw_id = norm.get("id")
    if raw_id is not None and not isinstance(raw_id, str):
        log.warning("model catalog: ignoring non-string id %r", raw_id)
        norm.pop("id", None)
        row_id = None
    else:
        row_id = raw_id or None

    raw_slug = norm.get("canonical_slug")
    if raw_slug is not None and not isinstance(raw_slug, str):
        log.warning("model catalog: ignoring non-string canonical_slug %r on row %r", raw_slug, row_id)
        norm.pop("canonical_slug", None)
        slug = None
    else:
        slug = raw_slug or None

    label = row_id or slug
    if ("expiration_date" in norm and norm["expiration_date"] is not None
            and not isinstance(norm["expiration_date"], str)):
        log.warning("model catalog: ignoring non-string expiration_date %r on row %r",
                    norm["expiration_date"], label)
        norm.pop("expiration_date", None)

    if ("context_length" in norm and norm["context_length"] is not None
            and not _is_finite_number(norm["context_length"])):
        log.warning("model catalog: ignoring non-numeric context_length %r on row %r",
                    norm["context_length"], label)
        norm.pop("context_length", None)

    if "top_provider" in norm and norm["top_provider"] is not None:
        tp = norm["top_provider"]
        if not isinstance(tp, dict):
            log.warning("model catalog: ignoring non-mapping top_provider %r on row %r", tp, label)
            norm.pop("top_provider", None)
        elif ("max_completion_tokens" in tp and tp["max_completion_tokens"] is not None
              and not _is_finite_number(tp["max_completion_tokens"])):
            log.warning("model catalog: ignoring non-numeric max_completion_tokens %r on row %r",
                        tp["max_completion_tokens"], label)
            tp = dict(tp)
            tp.pop("max_completion_tokens", None)
            norm["top_provider"] = tp

    return row_id, slug, norm


def _prefer_entry(existing: dict, candidate: dict) -> dict:
    exp_a = _parse_expiration_date(existing.get("expiration_date"))
    exp_b = _parse_expiration_date(candidate.get("expiration_date"))
    if exp_a is None:
        return candidate
    if exp_b is None:
        return existing
    return candidate if exp_b < exp_a else existing


def build_catalog_index(raw) -> dict:
    """ONE validated row/index builder for catalog ids, canonical slugs, duplicate resolution
    (earliest expiration wins), and entry lookup (#1382).

    Accepts a list of raw OpenRouter rows, a `{key: row}` dict, or an iterable of bare model id
    strings (legacy test injection). Malformed rows and optional fields are ignored with a logged
    warning and never raise.
    """
    ids: set[str] = set()
    entries: dict[str, dict] = {}
    by_id: dict[str, dict] = {}

    def _add_row(row, fallback_key: "str | None" = None) -> None:
        if not isinstance(row, dict):
            log.warning("model catalog: ignoring non-mapping row (%s)", type(row).__name__)
            return
        row_id, slug, norm = _normalize_row(row)
        primary = row_id or slug or fallback_key
        if not primary:
            log.warning("model catalog: ignoring row with no valid id or canonical_slug")
            return
        entries[primary] = _prefer_entry(entries[primary], norm) if primary in entries else norm
        for key in (fallback_key, row_id, slug):
            if key:
                ids.add(key)
                by_id[key] = _prefer_entry(by_id[key], norm) if key in by_id else norm

    if isinstance(raw, dict):
        for k, row in raw.items():
            fk = k if isinstance(k, str) and k else None
            if k is not None and fk is None:
                log.warning("model catalog: ignoring non-string catalog key %r", k)
            _add_row(row, fallback_key=fk)
        return {"ids": ids, "entries": entries, "by_id": by_id}

    if isinstance(raw, list):
        for row in raw:
            _add_row(row)
        return {"ids": ids, "entries": entries, "by_id": by_id}

    for item in (raw or ()):
        if isinstance(item, str) and item:
            ids.add(item)
        else:
            log.warning("model catalog: ignoring non-string model id %r", item)
    return {"ids": ids, "entries": None, "by_id": {}}


def fetch_catalog_entries(timeout: int = 60) -> dict:
    """{model_id: catalog entry (pricing, architecture, supported_parameters)} — the same public list,
    unauthenticated, no identifying headers. Raises on any failure."""
    with urllib.request.urlopen(CATALOG_URL, timeout=timeout) as r:
        body = json.load(r)
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise ValueError("malformed catalog response: expected object with list 'data'")
    return build_catalog_index(body["data"])["entries"]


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
        idx = build_catalog_index(raw)
    except Exception as e:  # noqa: BLE001 — any fetch or normalisation failure fails open
        log.warning("model catalog check skipped: catalog fetch failed (%s: %s)",
                    type(e).__name__, e)
        return {"ids": None, "entries": None, "status": "skipped:fetch_failed"}
    if not idx["ids"]:
        log.warning("model catalog check skipped: catalog fetch returned no models")
        return {"ids": None, "entries": None, "status": "skipped:empty_catalog"}
    return {"ids": idx["ids"], "entries": idx["by_id"] if idx["entries"] is not None else None,
            "status": "checked"}


def base_id(model: str) -> str:
    """The id the catalog lists: documented ROUTING variants (':nitro', ':floor', ':exacto',
    ':online') are accepted on any model and never listed, so they are dropped; CATALOG variants
    (':free', ':batch', ...) are separate entries and stay verbatim."""
    head, *rest = model.split(":")
    return ":".join([head] + [p for p in rest if p not in ROUTING_VARIANTS])


def select_active_screen(doc: "dict | None" = None) -> dict:
    """Select the active entry from `screen_councils.json` — the ONE active-screen selector shared
    by `stage5_screen.load_config` and `active_councils` (#1382). Raises ValueError on duplicate
    ids or when `active` does not name an entry."""
    doc = doc if doc is not None else config_loader.load("screen_councils")
    entries = [e.get("value") or {} for e in doc.get("entries") or []]
    ids = [e.get("id") for e in entries]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate screen config ids: {ids}")
    active = [e for e in entries if e.get("id") == doc.get("active")]
    if not active:
        raise ValueError(f"active screen config {doc.get('active')!r} is not an entry ({ids})")
    return active[0]


def _extraction_councils() -> dict:
    out = {}
    for cfg in config_loader.values("council_configs"):
        cid = (cfg or {}).get("id")
        if cid:
            out[cid] = {"voters": list(cfg.get("voters") or []), "judge": cfg.get("judge")}
    return out


def active_councils() -> dict:
    """Every active extraction council (`council_configs.json`) plus the active screening council
    (`screen_councils.json`), in the `{council_id: {'voters': [...], 'judge': ...}}` shape."""
    out = _extraction_councils()
    screen = select_active_screen()
    out[f"screen:{screen['id']}"] = {"voters": list(screen.get("voters") or []), "judge": None}
    return out


def compare_entry_limits(entry: dict, window: dict) -> dict:
    """Compare one catalog entry's context and completion limits against a `MODEL_WINDOWS` row.
    Shared by `check_catalog_health` and `tests/test_model_windows_integration.py` (#1382).

    Returns `{field: {'status': 'changed' | 'unknown', 'configured': ..., 'catalog': ...}}` for
    each limit that does not match. A limit the catalog omits or leaves null is `'unknown'`,
    distinct from `'changed'`.
    """
    _, _, norm = _normalize_row(entry) if isinstance(entry, dict) else (None, None, {})
    drifts = {}
    if "context_length" in norm and norm["context_length"] is not None:
        cat_ctx = norm["context_length"]
        if cat_ctx != window["context"]:
            drifts["context"] = {"status": "changed", "configured": window["context"], "catalog": cat_ctx}
    else:
        drifts["context"] = {"status": "unknown", "configured": window["context"], "catalog": None}

    tp = norm.get("top_provider") if isinstance(norm.get("top_provider"), dict) else None
    if tp is not None and "max_completion_tokens" in tp and tp["max_completion_tokens"] is not None:
        cat_max = tp["max_completion_tokens"]
        if cat_max != window["max_out"]:
            drifts["max_out"] = {"status": "changed", "configured": window["max_out"], "catalog": cat_max}
    elif window["max_out"] is not None:
        drifts["max_out"] = {"status": "unknown", "configured": window["max_out"], "catalog": None}
    return drifts


def check_catalog_health(
    councils: "dict | None" = None,
    *,
    fetcher=None,
    catalog: "dict | None" = None,
    today: "date | None" = None,
    timeout: int = FETCH_TIMEOUT_S,
) -> dict:
    """ONE base-layer health check for every model named in `councils` (#1382).

    Reuses `load_catalog()` and its fail-open behaviour on fetch failure or an empty catalog.
    Returns a JSON-serializable report with per-model findings for:
      - `delisted` (block): model absent from a successful catalog fetch
      - `retirement` (block when <= 14 days, warn when > 14 days): catalog `expiration_date`
      - `limits_drift` (warn): catalog `context_length` or `top_provider.max_completion_tokens`
        differs from or is omitted relative to `MODEL_WINDOWS`
      - `missing_window` (warn): model absent from `MODEL_WINDOWS`
      - `invalid_config` (block): active screen pointer in `screen_councils.json` is invalid
    """
    all_findings: list[dict] = []
    if councils is None:
        try:
            councils = active_councils()
        except ValueError as e:
            councils = _extraction_councils()
            all_findings.append({
                "kind": "invalid_config",
                "severity": "block",
                "model": "screen_councils",
                "councils": ["screen"],
                "message": f"screen_councils: {e}",
            })
    cat = catalog if catalog is not None else load_catalog(fetcher, timeout=timeout)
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
    raw_entries = cat.get("entries")
    by_id = build_catalog_index(raw_entries)["by_id"] if raw_entries else {}
    models_out: dict[str, dict] = {}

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
                        drifts = compare_entry_limits(entry, window)
                        if drifts:
                            parts = [
                                f"{k} {d['configured']}->unknown" if d["status"] == "unknown"
                                else f"{k} {d['configured']}->{d['catalog']}"
                                for k, d in drifts.items()
                            ]
                            m_findings.append({
                                "kind": "limits_drift",
                                "severity": "warn",
                                "model": m,
                                "councils": cids,
                                "drifts": drifts,
                                "message": f"{m}: limits drifted ({', '.join(parts)})",
                            })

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
) -> str:
    """Raise ModelAbsentError for any delisted model or ModelRetiringError for any model retiring
    within RETIREMENT_BLOCK_DAYS (14 days); return the status ('checked' | 'skipped:<reason>') for
    the caller to stamp durably (#1159, #1382). Non-blocking findings are logged and appended to
    `warnings_out` when provided."""
    report = check_catalog_health(
        councils, fetcher=fetcher, catalog=catalog, today=today,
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
