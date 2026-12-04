"""Council Lab budget governor + persistent cost ledger (JSONL).

ONE governor sits in front of every paid lab call. The cap is a hard ceiling on the LEDGER total for a
named budget scope (cumulative across runs, so an interrupted job resumed later still respects it):
a call is refused BEFORE it is made when spent + in-flight reservations + this call's conservative
pre-estimate would exceed the cap. After the call the reservation is settled to the reconciled cost:

  * OpenRouter's `usage.cost` from the stream (the billed amount) when present;
  * else, for a call that reached the provider, the generation record (`GET /generation?id=`);
  * else the pre-estimate itself (conservative — an unknown cost is never booked as zero);
  * a pre-flight refusal that never reached the provider (`CallResult.was_billed` False), or a failed
    call that never produced a generation (no generation id, no content, no tokens), books 0.

The 2026-12-02 sieve run saw OpenRouter's key-usage delta run $1.37 ABOVE its ledger because error
calls were settled at $0. Here an errored call that reached the provider is reconciled like any other.
A run also snapshots the key's cumulative usage before and after, so the receipt carries both figures.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable, Optional


class Governor:
    def __init__(self, cap_usd: float, ledger_path, scope: str, run_id: str):
        if cap_usd is None or cap_usd < 0:
            raise ValueError("a non-negative hard cap is required")
        self.cap = float(cap_usd)
        self.ledger_path = Path(ledger_path)
        self.scope, self.run_id = scope, run_id
        self._lock = threading.Lock()
        self.spent = sum(r["cost"] for r in self.rows() if r.get("scope") == scope)
        self.spent_at_start = self.spent
        self.reserved = 0.0
        self.refused = 0

    def rows(self) -> list:
        if not self.ledger_path.exists():
            return []
        return [json.loads(x) for x in self.ledger_path.read_text().splitlines() if x.strip()]

    def reserve(self, est: float) -> bool:
        """Hold `est` against the cap; False (and nothing held) when it would cross it."""
        with self._lock:
            if est < 0 or self.spent + self.reserved + est > self.cap:
                self.refused += 1
                return False
            self.reserved += est
            return True

    def settle(self, est: float, actual: float, entry: dict) -> None:
        """Release the reservation, book `actual`, append one ledger line."""
        with self._lock:
            self.reserved = max(0.0, self.reserved - est)
            self.spent += actual
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ledger_path, "a") as fh:
                fh.write(json.dumps({"ts": time.time(), "scope": self.scope, "run_id": self.run_id,
                                     "cost": actual, "est": est, **entry}) + "\n")

    def run_spend(self) -> float:
        return self.spent - self.spent_at_start


def reconcile_cost(res, est: float, generation_cost: Optional[Callable] = None) -> tuple:
    """(cost, source) for one `openrouter.CallResult` — see the module docstring for the order."""
    if res.cost_usd is not None:
        return float(res.cost_usd), "usage"
    if not res.was_billed:
        return 0.0, "not_billed"
    if not res.ok and not res.generation_id and not res.content \
            and not res.prompt_tokens and not res.completion_tokens:
        return 0.0, "no_generation"      # refused before any chunk (4xx/connect): nothing was generated
    if res.generation_id and generation_cost is not None:
        try:
            c = generation_cost(res.generation_id)
        except Exception:  # noqa: BLE001 — a failed lookup falls back to the conservative estimate
            c = None
        if c is not None:
            return float(c), "generation"
    return float(est), "estimate"
