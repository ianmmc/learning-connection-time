"""Embed-host recategorisation under the #1127 table (#1172, #1177). Read-only, DB-free.

Reads every district's CURRENT `captures.json` under paths.RAW_CAPTURES (honours LCT_DATA_ROOT; the
same records Stage 5 ingests into `capture.fingerprint_json`). Per HTML record it uses the stored
`fingerprint.iframe_hosts` (the raw hosts, capped at 20 per record by the writer) and
`fingerprint.embed_hosts` (the categories stored at capture time, computed over ALL iframe hosts).

Two rules are compared:
  OLD  the pre-#1127 inline regexes of capture_discovery.mjs::categorizeEmbedHost, restated below
       ONLY as the historical baseline (`_old_category`). Nothing in the pipeline uses it.
  NEW  the live table, imported: common/embed_hosts.py::categorize_embed_host over
       common/config/embed_host_categories.json (pinned to the JS by embed_host_cases.json).

Sections (each prints NOTHING MEASURED on an empty sweep, never a green zero):
  H  every distinct iframe host whose category changes OLD -> NEW, with record counts (#1172)
  S  stored records whose `embed_hosts` would differ if re-derived under NEW (#1177 sizing), split into
     differences the rule change causes vs. records whose stored value OLD cannot reproduce either

Run: LCT_DATA_ROOT=<checkout>/data python3 docs/technical-notes/production-quality-control-research/2026-12-03-embed-host-recategorisation-measure.py
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common.embed_hosts import categorize_embed_host

# HISTORICAL BASELINE ONLY -- the pre-#1127 categorizeEmbedHost, verbatim (order social, calendar,
# doc-viewer; unanchored substrings).
_OLD = [
    ("social", re.compile(r"facebook|twitter|x\.com|instagram|tiktok|youtube|linkedin|juicer|curator|elfsight|sociablekit|livewhale")),
    ("calendar", re.compile(r"calendar|(?:^|\.)cal\.|teamup|localist|trumba|helloasso|fullcalendar|google\.com\/calendar")),
    ("doc-viewer", re.compile(r"docs\.google|drive\.google|scribd|issuu|flipsnack|smore|padlet|box\.com|onedrive|sharepoint|acrobat|documentcloud")),
]


def _old_category(host: str) -> str:
    h = (host or "").lower()
    for cat, rx in _OLD:
        if rx.search(h):
            return cat
    return "other"


def _records():
    for cap_json in sorted(paths.RAW_CAPTURES.glob("*/captures.json")):
        try:
            recs = json.loads(cap_json.read_text())
        except (OSError, ValueError):
            print(f"  unreadable: {cap_json}")
            continue
        for r in recs:
            fp = r.get("fingerprint") or {}
            if r.get("kind") == "html" and isinstance(fp.get("iframe_hosts"), list):
                yield cap_json.parent.name, r, fp


def main() -> None:
    # A zero in H must be a finding, not an inert comparison: the two rules must disagree on the
    # #1127 hosts, or this script cannot see a change at all.
    probe = {h: (_old_category(h), categorize_embed_host(h)) for h in ("box.com", "www.dropbox.com", "www.wix.com")}
    assert all(o != n for o, n in probe.values()), f"self-check failed, OLD and NEW agree: {probe}"
    print(f"self-check (OLD -> NEW on the #1127 hosts): {probe}")
    print(f"captures root: {paths.RAW_CAPTURES}")
    recs = list(_records())
    n_with_hosts = sum(1 for _, _, fp in recs if fp["iframe_hosts"])
    print(f"html records with a fingerprint.iframe_hosts list: {len(recs)} ({n_with_hosts} non-empty) "
          f"across {len({d for d, _, _ in recs})} districts")

    print("\n## H  hosts whose category changes OLD -> NEW (#1172)")
    host_recs: Counter = Counter()
    for _, _, fp in recs:
        for h in set(fp["iframe_hosts"]):
            host_recs[h] += 1
    if not host_recs:
        print("NOTHING MEASURED: no iframe hosts on disk")
    else:
        changed = [(h, _old_category(h), categorize_embed_host(h), n) for h, n in host_recs.items()
                   if _old_category(h) != categorize_embed_host(h)]
        print(f"distinct hosts: {len(host_recs)}; changed: {len(changed)}")
        print("host | old | new | records")
        for h, o, nw, n in sorted(changed, key=lambda x: (-x[3], x[0])):
            print(f"{h} | {o} | {nw} | {n}")
        by_cat = Counter(categorize_embed_host(h) for h in host_recs)
        print("NEW category of every distinct host:", dict(sorted(by_cat.items())))

    print("\n## S  stored embed_hosts that a NEW re-derivation would change (#1177)")
    with_stored = [(d, r, fp) for d, r, fp in recs if isinstance(fp.get("embed_hosts"), list)]
    if not with_stored:
        print("NOTHING MEASURED: no record stores embed_hosts")
        return
    out = Counter()
    examples = defaultdict(list)
    for d, r, fp in with_stored:
        stored = sorted(set(fp["embed_hosts"]))
        old = sorted({_old_category(h) for h in fp["iframe_hosts"]})
        new = sorted({categorize_embed_host(h) for h in fp["iframe_hosts"]})
        if old != stored:
            key = "stored != OLD re-derivation (not reproducible from stored hosts)"
        elif new != stored:
            key = "stored == OLD, NEW differs (caused by the #1127 rule change)"
        else:
            key = "unchanged"
        out[key] += 1
        if key != "unchanged" and len(examples[key]) < 10:
            examples[key].append(f"{d}:{r.get('hash')} stored={stored} old={old} new={new}")
    print(f"records with stored embed_hosts: {len(with_stored)}")
    for k, v in sorted(out.items()):
        print(f"  {k}: {v}")
        for e in examples.get(k, []):
            print(f"      {e}")


if __name__ == "__main__":
    main()
