"""The ONE gate every paid lab call passes: cache -> catalog liveness -> governor reservation -> the
production call -> cost reconciliation -> ledger line -> cache. Thread-safe (the governor locks)."""
from __future__ import annotations

import threading
from typing import Callable, Optional

from infrastructure.acquisition.process_governance.council_lab.governor import Governor, reconcile_cost
from infrastructure.acquisition.stage7_extract import openrouter as OR


class ModelNotInCatalog(ValueError):
    """A candidate absent from the live catalog — every call would 404, and it has no price to govern."""


def record_from(res, cost: float, cost_source: str) -> dict:
    """The cached/ledgered view of one `openrouter.CallResult` (raw content kept for re-parsing)."""
    return {"source": "lab", "model": res.model, "ok": res.ok, "error": res.error,
            "error_kind": res.error_kind, "content": res.content, "provider": res.provider,
            "generation_id": res.generation_id, "cost": cost, "cost_source": cost_source,
            "latency_ms": res.latency_ms, "finish_reason": res.finish_reason,
            "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "max_tokens_sent": res.max_tokens_sent, "truncation_retried": res.truncation_retried,
            "transient_retries": res.transient_retries}


class Lab:
    def __init__(self, *, governor: Optional[Governor], catalog: Optional[dict],
                 generation_cost: Optional[Callable] = None):
        """governor None = OFFLINE: cache only, no paid call is possible."""
        self.governor, self.catalog = governor, catalog or {}
        self.generation_cost = generation_cost
        self.stats = {"cache_hits": 0, "paid_calls": 0, "refused": 0, "errors": 0, "param_mismatch": 0}
        self._lock = threading.Lock()          # workers share the counters (#1197)

    def count(self, name: str) -> None:
        with self._lock:
            self.stats[name] = self.stats.get(name, 0) + 1

    def call(self, cache, key: str, model: str, est: float, invoke: Callable, meta: dict = None,
             attempt_est: float = None, accept: Callable = None):
        """Cached record (when `accept(record)` allows it — a request-parameter check, #1185), else make
        the call through `invoke()` (returns a CallResult) under the governor. Returns the record,
        {'refused': True} when the budget would be crossed, or None offline. Only successful replies
        are cached (an error is retried on a later run)."""
        rec = cache.get(key) if cache is not None else None
        if rec is not None and accept is not None and not accept(rec):
            self.count("param_mismatch")
            rec = None
        if rec is not None:
            self.count("cache_hits")
            return rec
        if self.governor is None:
            return None
        if model not in self.catalog:
            raise ModelNotInCatalog(f"{model} is not in the live OpenRouter catalog")
        if not self.governor.reserve(est):
            self.count("refused")
            return {"refused": True, "model": model}
        try:
            res = invoke()
        except OR.BillingAuthError:
            # 401/402: refused for the key or balance — never billed (#1196)
            self.governor.settle(est, 0.0, {"model": model, "key": key, "ok": False,
                                            "cost_source": "billing_auth", **(meta or {})})
            raise
        except BaseException:
            self.governor.settle(est, est, {"model": model, "key": key, "ok": False,
                                            "cost_source": "estimate(exception)", **(meta or {})})
            raise
        cost, src = reconcile_cost(res, est, self.generation_cost, attempt_est)
        self.governor.settle(est, cost, {"model": model, "key": key, "ok": res.ok,
                                         "error_kind": res.error_kind, "provider": res.provider,
                                         "generation_id": res.generation_id, "cost_source": src,
                                         **(meta or {})})
        self.count("paid_calls")
        rec = record_from(res, cost, src)
        if meta and meta.get("sent_params") is not None:
            rec["sent_params"] = meta["sent_params"]
        if res.ok:
            cache.put(key, rec)
        else:
            self.count("errors")
        return rec
