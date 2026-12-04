"""Council Lab response cache — one JSON file per request key, under DATA_ROOT/cache/council-lab/
(gitignored `data/cache/`). A cached response costs nothing and is reused.

Earlier measurement caches can be read as read-only PRIORS, but only under the SAME request key (model,
prompt version, payload — and routing when it differs from production's): a prior is a response to
exactly the request the lab would send, never an approximation of it. Priors are never written."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple

from infrastructure.acquisition.common import paths
from infrastructure.acquisition.process_governance.council_lab.stats import sha

ROOT = paths.DATA_ROOT / "cache" / "council-lab"
LEDGER = ROOT / "ledger.jsonl"


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def screen_key(model: str, prompt_version: str, payload: str, routing: dict = None) -> str:
    """The screen request key. With production routing ({}), byte-identical to the 2026-12-01 bake-off
    cache key sha(model, version, salt='', payload) — so its responses are valid priors."""
    parts = [model, prompt_version, "", payload]
    if routing:
        parts.append(_canon(routing))
    return sha(*parts)


def extract_key(model: str, prompt_id: str, kind: str, max_tokens: int, content: str,
                routing: dict = None) -> str:
    """The extraction request key — the 2026-12-02 sieve's scheme (model, prompt id, kind, max_tokens,
    sha(content)), plus routing when it is not production's."""
    parts = [model, prompt_id, kind, str(max_tokens), sha(content)]
    if routing:
        parts.append(_canon(routing))
    return sha(*parts)


class ResponseCache:
    def __init__(self, root: Path, namespace: str,
                 priors: Iterable[Tuple[Path, Callable[[dict], dict]]] = ()):
        self.dir = Path(root) / namespace
        self.priors = list(priors)

    def _own(self, key: str) -> Path:
        return self.dir / f"{key}.json"

    def get(self, key: str) -> Optional[dict]:
        fp = self._own(key)
        if fp.exists():
            return json.loads(fp.read_text())
        for d, normalize in self.priors:
            pf = Path(d) / f"{key}.json"
            if pf.exists():
                return normalize(json.loads(pf.read_text()))
        return None

    def put(self, key: str, rec: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(rec, fh)
        os.replace(tmp, self._own(key))
