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

import base64
import json
import struct
import time
import urllib.parse
import urllib.request

from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.stage7_extract import openrouter as OR

API = OR.OPENROUTER_BASE_URL
TEXT_CHARS_PER_TOKEN_EST = 2.5     # deliberately low: over-estimates prompt tokens (spend-conservative)
IMAGE_PX_PER_TOKEN_EST = 750       # ~Anthropic's documented w*h/750; above OpenAI's tiling for tall pages


def routing(*, provider_order=None, allow_fallbacks: bool = True, require_parameters: bool = False,
            seed=None) -> dict:
    """The lab's `extra_body`: OpenRouter provider routing (`order` pins the provider sequence;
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


def prices(entry: dict) -> tuple:
    """(USD per prompt token, USD per completion token, USD per image) from a catalog entry."""
    p = (entry or {}).get("pricing") or {}

    def f(k):
        try:
            return max(0.0, float(p.get(k) or 0))
        except (TypeError, ValueError):
            return 0.0
    return f("prompt"), f("completion"), f("image")


def supports(entry: dict, param: str) -> bool:
    return param in set((entry or {}).get("supported_parameters") or [])


def png_size(data_url: str):
    """(width, height) of a base64 PNG data URL from its IHDR header, or None."""
    try:
        head = base64.b64decode(data_url.split(",", 1)[1][:64])
        if head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return struct.unpack(">II", head[16:24])
    except Exception:  # noqa: BLE001
        return None


def estimate_prompt_tokens(content) -> int:
    """Conservative prompt-token estimate for a text payload or an image data URL."""
    if isinstance(content, str) and content.startswith("data:image"):
        wh = png_size(content)
        px = wh[0] * wh[1] if wh else 30_000_000
        return max(OR.IMAGE_PART_EST_TOKENS, int(px / IMAGE_PX_PER_TOKEN_EST)) + 3000
    return int(len(content or "") / TEXT_CHARS_PER_TOKEN_EST) + 3000


def estimate_attempt_cost(entry: dict, prompt_tokens: int, max_tokens: int, *, images: int = 0) -> float:
    """Worst-case cost of ONE attempt: the prompt plus `max_tokens` of output (plus image fees)."""
    pin, pout, pimg = prices(entry)
    return prompt_tokens * pin + max_tokens * pout + images * pimg


def estimate_cost(entry: dict, prompt_tokens: int, max_tokens: int, *, images: int = 0) -> float:
    """Worst-case cost of ONE `openrouter.call` (#1188): the first attempt and its up-to
    `TRANSIENT_RETRIES` re-attempts, each at `max_tokens`, plus the #169 truncation retry at the ceiling."""
    one = estimate_attempt_cost(entry, prompt_tokens, max_tokens, images=images)
    return (1 + OR.TRANSIENT_RETRIES) * one + estimate_attempt_cost(
        entry, prompt_tokens, OR.MAX_TOKENS_CEILING, images=images)
