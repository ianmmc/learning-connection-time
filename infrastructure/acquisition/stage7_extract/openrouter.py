"""Stage 7 — the paid OpenRouter chat client (REQ-117).

One model call in, raw content + telemetry out. Parsing (`parse.py`), consensus, and the run
orchestration (`process_governance/stage7_run.py`) live elsewhere — this module only knows how to
POST a chat completion and report what came back. Common-only imports (independent stage).

This is the pipeline's second (and last) paid surface, after Stage-2 discovery. Like the Stage-2
reliability harness it is gated on a key being present — callers check `has_key()` and skip when
absent, so the DB-free test suite never issues a paid call. 401/402 (bad key / exhausted balance)
raises `BillingAuthError` — every later call would fail identically, so the run must halt, not
degrade (mirrors `common.discover`'s BILLING_AUTH split); transient errors (429/5xx/timeout) come
back as a non-ok `CallResult` for the caller to retry or record.

Calls are made with **SSE streaming** (`stream: true` — openrouter.ai/docs/api/reference/streaming;
reviewed against the docs 2026-07-03): OpenRouter's keep-alive comments prevent idle-connection
timeouts on long generations (a big hub district's JSON is a long single read non-streaming), a
mid-stream failure yields a structured error event (`finish_reason: "error"`) with the partial
content instead of a dropped connection, and the SDK's iterator handles SSE parsing. `usage`
telemetry (native token counts + cost, via `usage: {include: true}`) arrives on the FINAL chunk.
`finish_reason` is captured on every call — `"length"` marks a **silently truncated** reply (the
Orange `MAX_TEXT_LEN` lesson, output-side): the salvage parser would quietly keep only the head of
the JSON, so truncation must be visible, never inferred. Cancellation caveat: aborting a stream
stops billing on DeepSeek but NOT Google/Mistral — a killed run still pays for in-flight calls.
"""
from __future__ import annotations

import base64
import functools
import json
import os
import re
import struct
import time
from dataclasses import dataclass
from typing import Callable, Optional

from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common.model_catalog import prices
from infrastructure.acquisition.common.model_families import (  # noqa: F401  (re-exports)
    # #822: the output/prompt sizing model moved to `common` so Stage 6 can reach it at DISPATCH
    # (stages 1-8 may not import each other; `common` is the shared base). Re-exported here under
    # the same names so every existing caller — stage7_run.py, four test modules — is unchanged.
    # These are IMPORTS, not copies: there is one implementation, so drift is not expressible.
    DEFAULT_MAX_TOKENS,
    is_model_unavailable,
    IMAGE_PART_EST_TOKENS,
    MAX_TOKENS_CEILING,
    MIN_USEFUL_OUTPUT,
    _EST_CHARS_PER_TOKEN,
    context_refused,
    estimate_prompt_tokens,
    issued_max_tokens,
    size_max_tokens,
    usable_output,
)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_TIMEOUT = 90               # with stream=True this bounds connect/read GAPS, not total duration
# DEFAULT_MAX_TOKENS (the floor) / MAX_TOKENS_CEILING (the hard ceiling) / the output-token model
# are imported from `common.model_families` above (#822). MAX_TOKENS_CEILING remains ONE constant
# shared by two mechanisms so they can never disagree (#187):
#   • #180 pre-sizing: `size_max_tokens(n_times)` clamps UP to it, so a big roster is sized right on
#     the FIRST call (no truncate-then-retry double prompt-charge);
#   • #169 retry: a truncated reply is re-run ONCE at it to recover the dropped tail — but only when
#     the call was BELOW it. A call already sent AT the ceiling that still truncates gets no retry
#     (nowhere higher to go within the model windows — >680 schools, never observed in 840 calls);
#     `finish_reason == "length"` persists so the incompleteness stays visible.

# #711: a TRANSIENT provider error (429 rate-limit, 5xx, timeout) says nothing about the document —
# the same rep would very likely succeed seconds later. Left unretried it scored the rep zero-yield
# and consumed a rung of the finite 7->6 alternate ladder, so escalation ordering (cheap text ->
# expensive vision) was partly driven by provider weather rather than evidence. Bounded, because the
# budget governor must not be exposed to an unbounded loop; measured corpus population: 4 calls.
# It shares the #169 truncation-retry's accumulator (`_accumulate`, #859) — the two mechanisms
# decide differently WHEN to retry, but fold an attempt's spend/lineage the same ONE way.
TRANSIENT_RETRIES = 2                # attempts AFTER the first (so at most 3 total)
TRANSIENT_BACKOFF_S = (1.0, 3.0)     # per-attempt sleep; tests monkeypatch to ()

DEFAULT_TEMPERATURE = 0.1
BILLING_AUTH_STATUS = {401, 402}   # key/balance — every later call fails identically → halt
# #714 (REQ-174): per-model window accounting. The 2026-08-16 OpenRouter fetch falsified the
# ceiling's "inside all six models' completion windows" premise for THREE catalogued models
# (mistral-small: 16,384 completion AND 32,768 TOTAL context — so an at-ceiling request with any
# real prompt was auto-400'd; the low-cost-text judge qwen3-235b: 16,384). Every call now clamps
# to `usable_output(model, est_prompt)`; when even that leaves less than MIN_USEFUL_OUTPUT the
# call is REFUSED pre-flight at zero spend (error_kind='context') — the spend-conservative
# direction, and the honest one: a doomed call recorded as a clean zero was #709's silent
# single-family degradation. MIN_USEFUL_OUTPUT and the chars-per-token divisor are imported above.

# Provider 400 messages that mean the CONTEXT WINDOW was exceeded (structural, not transient):
# OpenRouter/Mistral: "This endpoint's maximum context length is 32768 tokens. However, you
# requested ...". Matched case-insensitively on stable substrings, not exact text.
CONTEXT_ERROR_MARKERS = ("maximum context length", "context length", "context window",
                         "context_length_exceeded")


def classify_error(status: "int | None", message: str) -> str:
    """'model_unavailable' when the provider says the model does not exist / has no endpoints (HTTP
    404, or the marker text on a status-less mid-stream error — #1121), 'context' when a provider error
    says the model window was exceeded (structural — retrying the identical request fails
    identically), else 'transient'. ONE rule for every error path
    (#803: the mid-stream SSE branch used to hardcode 'transient', so a provider that rejects on
    context AFTER the stream opens dodged #709's whole classification). An HTTP status, when
    present, must be 400 for 'context' — a 500/timeout whose message merely echoes window metadata stays
    transient; a mid-stream error event has no status (None) and the markers alone decide."""
    low = (message or "").lower()
    if is_model_unavailable(status, message):     # #1121/#1154: the ONE predicate, in `common`
        return "model_unavailable"
    if status is not None and status != 400:
        return "transient"
    return "context" if any(mk in low for mk in CONTEXT_ERROR_MARKERS) else "transient"


def _error_detail(e: Exception) -> str:
    """The SDK error as ONE string, for classification and the persisted CallResult.error: `str(e)` — which
    openai >= 3.38 reduces to `error.message` alone (#949) — plus the response body when it carries more
    (OpenRouter's 'Provider returned error' wrapper keeps the upstream text in metadata.raw; a bare
    {error: '<text>'} or {detail: ...} body has no .message at all), plus the transport cause openai >= 3.14
    hides behind 'Connection error.' / 'Request timed out.' (#948). Markers are matched on the whole."""
    parts = [str(e)]
    body = getattr(e, "body", None)
    if body:
        text = body if isinstance(body, str) else json.dumps(body, default=str)
        if text not in parts[0]:
            parts.append(text)
    cause = e.__cause__
    if cause is not None and str(cause) and str(cause) not in parts[0]:
        parts.append(f"{type(cause).__name__}: {cause}")
    return " | ".join(parts)


def _body_content_size(request_body: dict) -> tuple:
    """(text chars, image-part count) across an assembled request body's messages. The base64 length
    of an image is NOT counted as chars (base64 chars are not tokens) — each image contributes the
    flat IMAGE_PART_EST_TOKENS instead, via `estimate_prompt_tokens`."""
    total = 0
    images = 0
    for m in request_body.get("messages") or []:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):                      # multimodal parts
            for part in c:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    total += len(part["text"])
                elif part.get("type") == "image_url" or "image_url" in part:
                    images += 1
    return total, images


def _est_prompt_tokens(request_body: dict) -> int:
    """Conservative prompt-size estimate for the pre-flight window clamp (#714), measured off an
    ASSEMBLED request body. Delegates the arithmetic to `common.model_families.estimate_prompt_tokens`
    — the same function Stage 6 calls at dispatch from `n_chars`/`n_images` (#822), so the two
    lifecycle points cannot drift; only the way the inputs are obtained differs."""
    total, images = _body_content_size(request_body)
    return estimate_prompt_tokens(total, images)


class BillingAuthError(RuntimeError):
    """HTTP 401/402 — bad/revoked key or exhausted balance. Halts the run (not a per-call miss)."""


@dataclass
class CallResult:
    """One model call's outcome + telemetry (the cost lab consumes tokens/cost later)."""
    model: str
    ok: bool
    content: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Optional[float] = None
    latency_ms: int = 0
    error: Optional[str] = None
    error_kind: Optional[str] = None   # 'transient' | 'context' (structural: the model window
    #                                    cannot take this request — #709/#714) | 'model_unavailable'
    #                                    (structural: 404 / no endpoints — #1121, never retried) | 'other'
    #                                    (billing/auth raises instead)
    finish_reason: Optional[str] = None  # 'stop' | 'length' (TRUNCATED) | 'error' | ...
    generation_id: Optional[str] = None  # OpenRouter gen-... id (chunk.id) — the handle for
    #                                      GET /api/v1/generation (fallback cost/stats + support)
    transient_retries: int = 0           # #711: how many times this call was re-attempted after a
    #                                      TRANSIENT provider error (429/5xx/timeout). A silent
    #                                      retry is its own auditability problem, so it rides the
    #                                      record and the telemetry rollup.
    truncation_retried: bool = False     # #169: this call was re-run once at MAX_TOKENS_CEILING
    #                                      after a first truncated reply (recovery attempt; the tail)
    max_tokens_sent: int = 0             # #801: the max_tokens the FINAL attempt actually sent
    #                                      (post-clamp, post-retry) — the effective ceiling the run
    #                                      log must report; the global constant may be double it
    provider: Optional[str] = None       # #1132: the provider OpenRouter routed THIS call to (the
    #                                      chunk's top-level `provider`) — the Council Lab's scorecard
    #                                      reports it per call (a model's price and output vary by
    #                                      provider). Not part of Stage 7's receipt row (`_call_record`
    #                                      builds that field by field).
    error_class: Optional[str] = None
    error_code: int | str | None = None

    @property
    def truncated(self) -> bool:
        """The reply was cut by max_tokens — the tail of a multi-school JSON is GONE (the salvage
        parser keeps the head silently, so this flag is the only honest signal)."""
        return self.finish_reason == "length"

    @property
    def was_billed(self) -> bool:
        """Did this call reach the provider at all? A pre-flight context refusal (#714) never
        constructs a client — no request, no bill. ONE definition for every cost-settling site
        (#806: crossfam's SpendGuard booked a $0 refusal at its full pre-call estimate)."""
        return not (self.error_kind == "context"
                    and not self.prompt_tokens and not self.completion_tokens
                    and self.cost_usd is None and self.latency_ms == 0)


@functools.lru_cache(maxsize=8)
def _client(api_key: str, timeout: int):
    """The OpenAI SDK client, CACHED per (key, timeout) so one client OBJECT serves every call in a
    batch (#148). Whether a call also reuses a pooled HTTP connection is NOT established (#957): the
    streamed response is closed at [DONE] before its terminal chunk is drained, and measured, every
    streamed call opened a new TCP/TLS connection — re-measure #148's ~30-60s/batch handshake premise
    on the streamed path before relying on it. The client is safe to reuse across calls. Tests that
    swap `openai.OpenAI` for a fake rely on the autouse `_reset_openrouter_client_cache` conftest
    fixture clearing this each test — else a prior test's cached fake client would be served (same
    (key, timeout))."""
    import openai
    return openai.OpenAI(base_url=OPENROUTER_BASE_URL, api_key=api_key, timeout=timeout)


def resolve_key(explicit: Optional[str] = None) -> Optional[str]:
    """Env first, then the repo-anchored secrets file (same resolution as `common.discover`).
    Never sets os.environ — the return value is used directly, so the key never leaks to
    subprocesses this process might spawn."""
    if explicit:
        return explicit
    key = os.getenv("OPENROUTER_API_KEY")
    if key:
        return key
    try:
        return json.loads(paths.SECRETS_FILE.read_text()).get("OPENROUTER_API_KEY")
    except Exception:
        return None


def has_key() -> bool:
    return bool(resolve_key())


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _usage_cost(usage) -> Optional[float]:
    """OpenRouter returns generation cost in `usage.cost` when the request asks for it
    (`usage:{include:true}`). The OpenAI SDK types don't declare that field, so it lands in
    `model_extra`; check both."""
    if usage is None:
        return None
    c = getattr(usage, "cost", None)
    if c is not None:
        return c
    extra = getattr(usage, "model_extra", None) or {}
    return extra.get("cost")


def _sum_cost(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """Sum two optional generation costs, preserving None only when BOTH are unknown — so a billed
    call summed with a cost-less one still reflects the billed spend (#182)."""
    if a is None and b is None:
        return None
    return (a or 0.0) + (b or 0.0)


def _accumulate(prior: "CallResult", latest: "CallResult") -> "CallResult":
    """Fold a PRIOR attempt's spend and retry lineage into the attempt that follows it, returning
    `latest`. ONE accumulator for both retry mechanisms — the #711 transient loop and the #169
    truncation retry (#859): each used to hand-write the same four-field sum, and the two copies
    drifted — the #169 copy never named `transient_retries`, so a call that survived provider
    weather and THEN recovered its truncated tail reported `transient_retries=0` (#851). Summed:
    tokens/cost/latency — every attempt was a real billed call and the REQ-051 governor must see
    true spend (#182). Carried: `transient_retries` (a count of what happened, not of which attempt
    won) and `truncation_retried`. NOT folded here: `max_tokens_sent` (a `max`, not a sum — #801)
    and the choice of WHICH attempt's content survives; those stay with each mechanism."""
    latest.prompt_tokens = (prior.prompt_tokens or 0) + (latest.prompt_tokens or 0)
    latest.completion_tokens = (prior.completion_tokens or 0) + (latest.completion_tokens or 0)
    latest.cost_usd = _sum_cost(prior.cost_usd, latest.cost_usd)
    latest.latency_ms = prior.latency_ms + latest.latency_ms
    latest.transient_retries = prior.transient_retries + latest.transient_retries
    latest.truncation_retried = prior.truncation_retried or latest.truncation_retried
    return latest


def call(request_body: dict, *, api_key: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT,
         max_tokens: int = DEFAULT_MAX_TOKENS, temperature: Optional[float] = DEFAULT_TEMPERATURE,
         extra_body: Optional[dict] = None) -> CallResult:
    """Execute one OpenRouter chat completion over an SSE STREAM. `request_body` is a
    `stage6_handoff.requests` body ({model, messages}); temperature/max_tokens/usage-telemetry/
    stream are layered on here. Deltas are accumulated to the full content (the caller still sees
    one complete reply); `usage` (native tokens + cost) is read from the final chunk; a mid-stream
    error event ends the call as non-ok but KEEPS the partial content. Callers pre-size `max_tokens`
    from the rep (see `size_max_tokens`, #180); a truncated reply (`finish_reason == "length"`) below
    the ceiling is still retried ONCE at `MAX_TOKENS_CEILING` to recover the dropped tail (#169).
    `extra_body` (#1132, Council Lab only — Stage 7 never passes it, so its request is unchanged) adds
    OpenRouter body fields such as `provider` routing and `seed`; usage telemetry stays forced on.
    `temperature=None` omits the field (a lab request frozen without it, #1185); Stage 7 never passes None.
    Returns a `CallResult`; raises `BillingAuthError` on 401/402."""
    import openai

    model = request_body.get("model", "?")
    key = resolve_key(api_key)
    if not key:
        return CallResult(model=model, ok=False, error="no OPENROUTER_API_KEY", error_kind="other")

    # #714 (REQ-174): per-model window accounting. Clamp the sized max_tokens to what THIS model
    # can legally take given its estimated prompt; refuse pre-flight (zero spend) when the window
    # leaves no useful room. `usable_output` is None for uncatalogued models (test fakes, a model
    # mid-adoption): legacy behavior, byte-identical.
    cap = usable_output(model, _est_prompt_tokens(request_body))
    if context_refused(cap):
        return CallResult(
            model=model, ok=False, error_kind="context",
            error=(f"pre-flight: window cannot take this request (usable output {cap} < "
                   f"{MIN_USEFUL_OUTPUT} after prompt) — council-degraded, re-route (#714)"))
    max_tokens = issued_max_tokens(max_tokens, cap)

    client = _client(key, timeout)

    def _stream_once(mt: int) -> CallResult:
        body = {**({"temperature": temperature} if temperature is not None else {}), "max_tokens": mt,
                **request_body,
                "stream": True, "extra_body": {**(extra_body or {}), "usage": {"include": True}}}
        t0 = time.monotonic()
        parts: list = []
        finish = usage = mid_err = gen_id = provider = None
        try:
            stream = client.chat.completions.create(**body)
            for chunk in stream:
                gen_id = gen_id or getattr(chunk, "id", None)     # the gen-... generation id
                provider = provider or (getattr(chunk, "model_extra", None) or {}).get("provider")
                u = getattr(chunk, "usage", None)
                if u is not None:
                    usage = u                                     # the final chunk carries usage
                err = (getattr(chunk, "model_extra", None) or {}).get("error")
                if err:                                           # mid-stream error event (docs: the
                    mid_err = err                                 # stream terminates after it)
                for ch in (chunk.choices or []):
                    delta = getattr(ch, "delta", None)
                    if delta is not None and getattr(delta, "content", None):
                        parts.append(delta.content)
                    if getattr(ch, "finish_reason", None):
                        finish = ch.finish_reason
        except openai.APIStatusError as e:
            status = getattr(e, "status_code", None)
            if status in BILLING_AUTH_STATUS:
                raise BillingAuthError(f"{model}: HTTP {status} — {e}") from e
            # #709: a context-window 400 is STRUCTURAL — retrying the identical request fails
            # identically, and a voter lost to it makes cross-family consensus impossible by
            # construction. Classified apart from 'transient' so the rep can be marked degraded.
            msg = _error_detail(e)
            return CallResult(model=model, ok=False, content="".join(parts), latency_ms=_ms(t0),
                              error=msg, error_kind=classify_error(status, msg),
                              error_class=type(e).__name__, error_code=status,
                              generation_id=gen_id, max_tokens_sent=mt)
        except (openai.APITimeoutError, openai.APIConnectionError) as e:
            # #948: openai >= 3.14 raises these for a transport failure while ITERATING the stream too, not
            # only on connect. Before any output it is the same weather as a failed connect: transient, #711
            # retries it. After partial output the generation was already billed (OpenRouter keeps billing
            # an aborted stream on Google/Mistral) and #711 keeps only the last generation id and no cost
            # for a failed attempt — so it stays what it was before the SDK change: a per-call miss.
            return CallResult(model=model, ok=False, content="".join(parts), latency_ms=_ms(t0),
                              error=_error_detail(e), error_kind="transient" if not parts else "other",
                              error_class=type(e).__name__,
                              generation_id=gen_id, max_tokens_sent=mt)
        except openai.APIError as e:
            # #958: OpenRouter's mid-stream error EVENT ({"error": {...}} on an HTTP 200 stream) is raised
            # by the SDK's iterator as a bare APIError (body = the event's error) and never YIELDED as a
            # chunk — the `mid_err` chunk branch below was unreachable through the real SDK (measured on
            # openai 1.50 / 2.41 / 3.26 / 3.41: every one raised here). Same ONE classification rule
            # (#803) and the same partial-content retention the chunk branch promised.
            msg = _error_detail(e)
            return CallResult(model=model, ok=False, content="".join(parts), latency_ms=_ms(t0),
                              error=f"mid-stream: {msg}", error_kind=classify_error(None, msg),
                              error_class=type(e).__name__, error_code=e.code,
                              generation_id=gen_id, max_tokens_sent=mt)
        except Exception as e:  # noqa: BLE001 — any other SDK/parse error is a per-call miss, not a halt
            return CallResult(model=model, ok=False, content="".join(parts), latency_ms=_ms(t0),
                              error=str(e), error_kind="other", generation_id=gen_id,
                              max_tokens_sent=mt)

        common = dict(
            model=model, content="".join(parts),
            prompt_tokens=(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0,
            completion_tokens=(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
            cost_usd=_usage_cost(usage), latency_ms=_ms(t0), finish_reason=finish,
            generation_id=gen_id, max_tokens_sent=mt, provider=provider)
        if mid_err or finish == "error":
            msg = (mid_err or {}).get("message") if isinstance(mid_err, dict) else str(mid_err or "stream error")
            # #803: a provider can reject on context AFTER the stream opens (the router accepted,
            # the upstream model refused). Same ONE classification rule as the HTTP-400 branch —
            # hardcoding 'transient' here was the one error path #709's marker could not reach.
            return CallResult(ok=False, error=f"mid-stream: {msg}",
                              error_class="stream_error",
                              error_code=mid_err.get("code") if isinstance(mid_err, dict) else None,
                              error_kind=classify_error(None, msg), **common)
        return CallResult(ok=True, **common)

    res = _stream_once(max_tokens)
    # #711: bounded retry on a TRANSIENT error before the rep is judged. Deliberately NOT applied to
    # 'context' (structural — the identical request fails identically, #709) or 'other'. A retry that
    # succeeds returns the good result carrying the attempt count; one that exhausts returns the LAST
    # failure, still error_kind='transient', which is what lets the caller resolve the rep as
    # not-attempted rather than zero-yield.
    attempt = 0
    while (not res.ok and res.error_kind == "transient" and attempt < TRANSIENT_RETRIES):
        backoff = TRANSIENT_BACKOFF_S[attempt] if attempt < len(TRANSIENT_BACKOFF_S) else 0
        if backoff:
            time.sleep(backoff)
        attempt += 1
        retried = _stream_once(max_tokens)
        # cost/tokens accumulate across attempts: a 429 bills nothing, but a 5xx mid-stream may have
        # billed a partial, and the REQ-051 governor must see true spend (the #182 rule). This
        # attempt IS one transient retry; `_accumulate` carries the running count forward.
        retried.transient_retries = 1
        res = _accumulate(res, retried)
    # #169: a truncated reply silently drops the tail schools — retry ONCE at the ceiling to recover
    # them. Keep the retry's CONTENT when it SUCCEEDED (fully recovered, or at least a longer head — a
    # still-truncated reply is ok=True with finish_reason "length", so the ⚠ flag persists); a retry
    # that ERRORED keeps the first attempt's salvaged head. Either branch: BOTH attempts were real
    # billed calls, so their cost/tokens/latency are SUMMED onto the returned result — the budget
    # governor (REQ-051) must see true spend, not just the surviving call's (#182).
    # #187: the retry escalates to the ceiling and only when the call was BELOW it — a rep pre-sized
    # AT the ceiling that still truncates gets no (futile) retry, and the ⚠ flag stays.
    # #714: the retry target is per-model too. Without the clamp the
    # retry itself would 400 on the very models whose windows caused the truncation.
    retry_ceiling = issued_max_tokens(MAX_TOKENS_CEILING, cap)
    if not (res.truncated and max_tokens < retry_ceiling):
        return res
    retry = _stream_once(retry_ceiling)
    # recovered tail vs. salvaged head — the OTHER attempt's spend and retry lineage fold into
    # whichever survives (#851: `keep = retry` is a fresh CallResult, and the transient count the
    # #711 loop had put on `res` used to be dropped right here).
    keep = _accumulate(res, retry) if retry.ok else _accumulate(retry, res)
    keep.truncation_retried = True
    # #801: the ceiling worth reporting is the highest actually attempted (the retry's), whichever
    # attempt's content survived — "still truncated at N" must name the N that was really sent.
    keep.max_tokens_sent = max(res.max_tokens_sent, retry.max_tokens_sent)
    return keep


# ------------------------------------------------------------------ pre-call estimates + booked cost
# One home for the spend arithmetic shared by the Council Lab and the Stage-5 screen runner (moved here
# from council_lab/client.py and council_lab/governor.py, P2b #1134, so production never imports the lab).
PAYLOAD_CHARS_PER_TOKEN_EST = 2.5   # deliberately low: over-estimates prompt tokens (spend-conservative)
IMAGE_PX_PER_TOKEN_EST = 750        # ~Anthropic's documented w*h/750; above OpenAI's tiling for tall pages


def png_size(data_url: str):
    """(width, height) of a base64 PNG data URL from its IHDR header, or None."""
    try:
        head = base64.b64decode(data_url.split(",", 1)[1][:64])
        if head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return struct.unpack(">II", head[16:24])
    except Exception:  # noqa: BLE001
        return None


def estimate_payload_tokens(content) -> int:
    """Conservative prompt-token estimate for a text payload or an image data URL."""
    if isinstance(content, str) and content.startswith("data:image"):
        wh = png_size(content)
        px = wh[0] * wh[1] if wh else 30_000_000
        return max(IMAGE_PART_EST_TOKENS, int(px / IMAGE_PX_PER_TOKEN_EST)) + 3000
    return int(len(content or "") / PAYLOAD_CHARS_PER_TOKEN_EST) + 3000


def estimate_attempt_cost(entry: dict, prompt_tokens: int, max_tokens: int, *, images: int = 0) -> float:
    """Worst-case cost of ONE attempt: the prompt plus `max_tokens` of output (plus image fees)."""
    pin, pout, pimg = prices(entry)
    return prompt_tokens * pin + max_tokens * pout + images * pimg


def estimate_call_cost(entry: dict, prompt_tokens: int, max_tokens: int, *, images: int = 0) -> float:
    """Worst-case cost of ONE `call` (#1188): the first attempt and its up-to `TRANSIENT_RETRIES`
    re-attempts, each at `max_tokens`, plus the #169 truncation retry at the ceiling."""
    one = estimate_attempt_cost(entry, prompt_tokens, max_tokens, images=images)
    return (1 + TRANSIENT_RETRIES) * one + estimate_attempt_cost(
        entry, prompt_tokens, MAX_TOKENS_CEILING, images=images)


# An HTTP 4xx that the SDK raised before any chunk: the request was refused, never generated, never
# billed (404 no endpoints, 400 context, 429 rate limit). The SDK's message format is "Error code: NNN".
_REFUSED_4XX = re.compile(r"Error code: 4\d\d\b")


def _refused_before_generation(res) -> bool:
    if res.ok or res.generation_id or res.content or res.prompt_tokens or res.completion_tokens:
        return False
    return res.error_kind in ("model_unavailable", "context") or bool(_REFUSED_4XX.search(res.error or ""))


def reconcile_cost(res, est: float, generation_cost: Optional[Callable] = None,
                   attempt_est: Optional[float] = None) -> tuple:
    """(cost, source) for one `CallResult` — never BELOW what may have been billed:
      * `usage.cost` when reported; if the client re-attempted after transient errors (#1188), each
        re-attempt's billing is unknown (a failed attempt reports no usage), so `transient_retries` x
        one attempt's estimate is added ("usage+retries");
      * a pre-flight refusal (`was_billed` False) or an HTTP 4xx refused before any chunk -> 0 (#1187);
      * else the generation record, when there is an id;
      * else the full pre-estimate — including a timeout / connection failure before the first chunk,
        which the provider may still bill (#1187)."""
    if res.cost_usd is not None:
        if res.transient_retries:
            per = attempt_est if attempt_est is not None else est
            return float(res.cost_usd) + res.transient_retries * per, "usage+retries"
        return float(res.cost_usd), "usage"
    if not res.was_billed:
        return 0.0, "not_billed"
    if _refused_before_generation(res):
        return 0.0, "refused_4xx"
    if res.generation_id and generation_cost is not None:
        try:
            c = generation_cost(res.generation_id)
        except Exception:  # noqa: BLE001 — a failed lookup falls back to the conservative estimate
            c = None
        if c is not None:
            return float(c), "generation"
    return float(est), "estimate"
