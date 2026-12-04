"""Cross-language parity pin for the embed-host categorizer (#1127).

`categorize_embed_host` (common/embed_hosts.py) and `categorizeEmbedHost` (capture_discovery.mjs)
read the same table, embed_host_categories.json. This suite and capture_fingerprint.test.mjs both run
every vector in embed_host_cases.json, so a rule change in one language fails the other's suite.
"""
import json

import pytest

from infrastructure.acquisition.common import embed_hosts as EH
from infrastructure.acquisition.common import paths

FIXTURE = paths.CONFIG_DIR / "embed_host_cases.json"
CASES = json.loads(FIXTURE.read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["host"] or "<empty>" for c in CASES])
def test_categorize_embed_host_agrees_with_golden_vectors(case):
    assert EH.categorize_embed_host(case["host"]) == case["category"], case["why"]


def test_none_host_is_other():
    assert EH.categorize_embed_host(None) == "other"
