"""Council Lab (#80, P1 #1132) — measured council composition, never guessed.

Tasks: `screen` (Stage-5 yes/no screen: a cross-family pair, default rule `hold_on_disagreement`;
judge / either-keeps / any-of-three measurable) and `extract-image` (image-council
members scored against gate@8-approved facts); `extract-text` is a reserved seam; `judge-replay` is the
first experiment (re-run a candidate judge over a persisted run's escalations).

Every paid call goes through one budget governor (hard cap, JSONL cost ledger, conservative
pre-estimate, reconciliation to OpenRouter's billed cost) and a response cache under
DATA_ROOT/cache/council-lab/; each run writes a scorecard receipt through `common/receipts.py`.
Promotion of a composition stays a human edit of `common/config/council_configs.json`.

APP layer (process_governance): reuses the production paid client and Stage-7 call path, Stage-8
consensus, and Stage-5 release predicates; the stage packages stay independent.
"""
from infrastructure.acquisition.process_governance.council_lab.judge_replay import (  # noqa: F401
    _tag, _voter_rows, live_labels, load_receipts, replay_judge)
