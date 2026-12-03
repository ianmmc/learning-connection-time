"""Stage-5 "four-screen sieve" measured against human labels + facets (read-only, ~2 s).

Question (Ian, 2026-12-02): could Stage 5 shrink to a sieve — (1) resource has time-formatted
data, then reject when that data sits in (2) a news/blog feed, (3) a social embed, (4) an embedded
calendar — and leave everything else to the Stage-7 council?

Screens 2-4 have no detector yet (they need the rendered DOM, epic #864). This script therefore
uses the HUMAN gate@5 facets (`news_feed`, `community_calendar`) as an ORACLE for them: an upper
bound on what perfect feed/calendar detection could do. There is no social-feed facet; the
Stage-5 `embed_hosts` signal is reported instead.

Check-map
  C1  population: labeled, non-gt:// records; positive = primary_label in release.TARGET_LABELS
  C2  screen 1 (Stage-5 signal n_times_in_window >= k): pass rate for positives and negatives
  C3  page-level reading of screens 2/4: positives that carry a feed/calendar facet (would be lost
      if the screen rejects the RESOURCE rather than the feed REGION)
  C4  negatives left after screen 1 + oracle feed/calendar rejection, by human facet
  C5  council load and precision under the oracle sieve; districts losing every positive
Caveats (printed): labels under-sample tier D; facets are human judgments recorded per resource,
not per time token; nothing here measures what the council DOES with a kept negative.
"""
import collections
import json

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.stage5_filter import release

FEED_FACETS = {"news_feed", "community_calendar"}


def _j(x):
    if x is None:
        return {}
    return x if isinstance(x, dict) else json.loads(x)


def main():
    with gdb.get_engine().connect() as c:
        rows = c.execute(text(
            "select r.rec_key, r.kind, r.tier, r.signals_json, r.district_id,"
            " l.primary_label, l.facets_json from record r join label l using (rec_key)"
            " where l.status = 'labeled' and r.url not like 'gt://%'")).all()
    targets = set(release.TARGET_LABELS)
    pos = [r for r in rows if r.primary_label in targets]
    neg = [r for r in rows if r.primary_label not in targets]
    print(f"== C1: labeled non-gt records={len(rows)} positive={len(pos)} negative={len(neg)}")
    if not pos or not neg:
        print("VERDICT: NOTHING MEASURED (need both positive and negative labels)")
        return

    facets = lambda r: {k for k, v in _j(r.facets_json).items() if v == "yes"}
    nw = lambda r: _j(r.signals_json).get("n_times_in_window", 0)
    rate = lambda xs, f: f"{sum(map(f, xs))}/{len(xs)}={sum(map(f, xs)) / len(xs):.3f}"

    print("== C2: screen 1 = n_times_in_window >= k")
    for k in (1, 2, 4):
        f = lambda r, k=k: nw(r) >= k
        print(f"  k={k}: positives pass {rate(pos, f)}   negatives pass {rate(neg, f)}")
    s1 = lambda r: nw(r) >= 1
    lost = [r for r in pos if not s1(r)]
    print(f"  positives failing k=1: {len(lost)} kinds={dict(collections.Counter(r.kind for r in lost))}")

    print("== C3: positives that ALSO carry a feed/calendar facet (lost if the screen is page-level)")
    print(f"  {rate(pos, lambda r: bool(facets(r) & FEED_FACETS))}")
    print(f"  all facets on positives: {collections.Counter(k for r in pos for k in facets(r)).most_common(8)}")

    n1 = [r for r in neg if s1(r)]
    rem = [r for r in n1 if not (facets(r) & FEED_FACETS)]
    print(f"== C4: negatives passing screen 1: {len(n1)}; left after ORACLE feed/calendar reject: {len(rem)}")
    for k, v in collections.Counter(tuple(sorted(facets(r))) or ("(no facet)",) for r in rem).most_common(10):
        print(f"    {v:4d}  {', '.join(k)}")
    print(f"  tiers of the remainder: {dict(collections.Counter(r.tier for r in rem))}")
    print(f"  embed_hosts on negatives passing screen 1: "
          f"{collections.Counter(h for r in n1 for h in _j(r.signals_json).get('embed_hosts', [])).most_common(5)}")

    kept_pos = [r for r in pos if s1(r)]
    by_d = collections.defaultdict(list)
    for r in pos:
        by_d[r.district_id].append(s1(r))
    total = len(kept_pos) + len(rem)
    print(f"== C5: to council under the oracle sieve: {len(kept_pos)} positive + {len(rem)} negative"
          f" = {total} (precision {len(kept_pos) / total:.3f})")
    print(f"  districts with a positive: {len(by_d)}; losing every positive at screen 1: "
          f"{sum(1 for v in by_d.values() if not any(v))}")
    print("CAVEATS: labels under-sample tier D; facets are per resource, not per time token;"
          " this does not measure what the council does with a kept negative.")
    print(f"VERDICT: screen 1 keeps {len(kept_pos)}/{len(pos)} positives; perfect feed/calendar"
          f" rejection still leaves {len(rem)}/{len(neg)} negatives for the council.")


if __name__ == "__main__":
    main()
