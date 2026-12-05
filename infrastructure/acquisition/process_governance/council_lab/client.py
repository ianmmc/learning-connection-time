"""Council Lab paid call path — the PRODUCTION client (`stage7_extract.openrouter.call`, and
`stage7_run._call` for extraction) with three lab-only options and no new paid surface:

  * provider routing + seed, passed as `extra_body` (Stage 7 never passes it, so its requests are
    unchanged — pinned by tests/test_council_lab_call_path.py);
  * the serving provider and generation id, read off every `CallResult`;
  * NO identifying headers: the production client sends none (#1182), and the catalog, generation and
    key-usage reads below send only the Authorization header (catalog: none).

The key comes only from the production loader (`openrouter.resolve_key`) and is never printed.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request

from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.common.model_catalog import prices, routing, supports  # noqa: F401  (moved, P2b #1134)
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.acquisition.stage7_extract.openrouter import (  # noqa: F401  (moved, P2b #1134)
    estimate_attempt_cost, png_size)

API = OR.OPENROUTER_BASE_URL


def _get_json(url: str, *, auth: bool, timeout: int = 30):
    headers = {}
    if auth:
        key = OR.resolve_key()
        if not key:
            raise RuntimeError("no OpenRouter key from the production loader")
        headers["Authorization"] = f"Bearer {key}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return json.load(r)


def fetch_catalog() -> dict:
    """{model_id: catalog entry (pricing, architecture, supported_parameters)} — the public list, no auth."""
    return {m["id"]: m for m in _get_json(MC.CATALOG_URL, auth=False, timeout=60)["data"]}


def generation_cost(generation_id: str, *, tries: int = 3, wait_s: float = 2.0):
    """The billed cost of one generation (`GET /generation?id=` -> data.total_cost); None if unknown.
    The record can lag the stream by a few seconds, so a miss is retried briefly."""
    url = f"{API}/generation?{urllib.parse.urlencode({'id': generation_id})}"
    for i in range(tries):
        try:
            c = (_get_json(url, auth=True).get("data") or {}).get("total_cost")
            if c is not None:
                return float(c)
        except Exception:  # noqa: BLE001 — not found yet / transient
            pass
        if i + 1 < tries:
            time.sleep(wait_s)
    return None


def key_usage():
    """The key's cumulative usage in USD (`GET /key` -> data.usage), or None when unavailable."""
    try:
        return (_get_json(f"{API}/key", auth=True).get("data") or {}).get("usage")
    except Exception:  # noqa: BLE001
        return None


estimate_prompt_tokens = OR.estimate_payload_tokens
estimate_cost = OR.estimate_call_cost
