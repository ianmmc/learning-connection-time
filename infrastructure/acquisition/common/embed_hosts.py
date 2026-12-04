"""Embed/iframe host categorization (REQ-115) — the Python twin of capture_discovery.mjs::categorizeEmbedHost.

Both read the same table, config `embed_host_categories.json`, and both test suites run the shared
vectors in `embed_host_cases.json` (#1127), so a change to the rule in one language fails the other.
"""
import re

from infrastructure.acquisition.common import config_loader

_TABLE = [(c["category"], [re.compile(p, re.IGNORECASE) for p in c["patterns"]])
          for c in config_loader.load("embed_host_categories")["categories"]]


def categorize_embed_host(hostname: str) -> str:
    """The category of a bare hostname: the first table category with a matching pattern, else 'other'."""
    h = hostname or ""
    for category, patterns in _TABLE:
        if any(p.search(h) for p in patterns):
            return category
    return "other"
