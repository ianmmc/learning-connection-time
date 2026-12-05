#!/usr/bin/env python3
"""Stage 5 gate signals on what Stage 7 was actually sent (read-only; zero spend).

Two questions raised while drawing the Stage 5 data flow (docs/diagrams/LCT_Stage_5.drawio.xml):

  G1  If a representation had to NAME A SCHOOL to pass Stage 5, how many productive sends would be lost?
      And with "a school name OR a schedule keyword"?  Scored on the text Stage 7 was sent
      (`stage7_run.resolve_content`), names against the slot-spine roster the council resolves against,
      keywords with production's own `build_signals.keyword_hits` over `POSITIVE_KW` / `HOURS_INTENT_KW`.
  G2  Do those two signals separate target pages from non-target pages?  Scored on every human-labelled
      record, from the STORED record-level signals (`roster_school_names_hit`, `positive_kw`).
  G3  How much of production rests on IMAGE extraction?  Representation units by kind, and written
      district-bands (`bell_schedules`) whose accepted facts came only from image units.

Population and unit construction are IMPORTED from the reviewed sibling
`2026-12-04-record-coverage-vs-extracted-measure.py` (`load_units`), never re-spelled.

Limits, stated so the numbers are not over-read:
  * G1 sees only representations that WERE dispatched (survivorship): it measures loss on productive
    sends, not what a gate would do to never-sent records.
  * G2's basis differs from G1's: the stored name signal uses the Stage 1 sample roster on de-chromed
    text and undercounts names (#1246). Compare G2's two columns with each other, not with G1.
  * G3 counts what has been sent; it does NOT count how many open band holes an image could fill.
  * This script has had no independent review.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-05-stage5-gate-signals-measure.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.database.connection import session_scope

NOTHING = "NOTHING MEASURED"
HERE = pathlib.Path(__file__).resolve()


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.parent / fname)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


COV = _import("record_coverage_measure", "2026-12-04-record-coverage-vs-extracted-measure.py")


def pct(k, n):
    return f"{k}/{n} ({100 * k / n:.1f}%)" if n else f"{k}/0"


def g1(units, spine_cache, ddirs):
    print("\n== G1  name / keyword on the SENT text, text units only ==")
    tab = Counter()
    for u in units.values():
        if u.get("sent_status") != "ok":
            continue
        t = S7R.resolve_content(ddirs[u["did"]], u["rec_key"], u["file"], "text").lower()
        kw = bool(BS.keyword_hits(t, BS.POSITIVE_KW))
        intent = kw or bool(BS.keyword_hits(t, BS.HOURS_INTENT_KW))
        tab[("productive" if u["acc"] else "zero-accepted", not spine_cache[u["did"]][0],
             bool(u["sent_hits"].get("spine")), kw, intent)] += 1
    prod = {k: v for k, v in tab.items() if k[0] == "productive"}
    n = sum(prod.values())
    if not n:
        print(f"  {NOTHING}: no productive text unit with readable sent text")
        return
    lost = lambda f: sum(v for k, v in prod.items() if f(k))  # noqa: E731
    print(f"  productive text units with sent text: {n}  (zero-accepted, for contrast: "
          f"{sum(v for k, v in tab.items() if k[0] != 'productive')})")
    print(f"  LOST if a school name is required:                 {pct(lost(lambda k: not k[2]), n)}")
    print(f"  LOST if a keyword is required:                     {pct(lost(lambda k: not k[3]), n)}")
    print(f"  LOST if name OR keyword is required:               {pct(lost(lambda k: not k[2] and not k[3]), n)}")
    print(f"  LOST if name OR keyword OR hours-intent phrase:    {pct(lost(lambda k: not k[2] and not k[4]), n)}")
    z = {k: v for k, v in prod.items() if k[1]}
    print(f"  of which in ZERO-ROSTER-KEY districts (no name can match): {sum(z.values())} productive, "
          f"{sum(v for k, v in z.items() if k[3])} with a keyword")


def g2():
    print("\n== G2  stored signals vs human label (every labelled record) ==")
    with gdb.get_engine().connect() as c:
        rows = c.execute(text("select r.signals_json, l.primary_label from record r "
                              "join label l using (rec_key) where l.primary_label is not null")).all()
        c.rollback()
    t = Counter()
    for sj, lab in rows:
        s = json.loads(sj or "{}")
        t[(lab in BS.TARGET_LABELS, (s.get("roster_school_names_hit") or 0) > 0, bool(s.get("positive_kw")))] += 1
    nt, nn = sum(v for k, v in t.items() if k[0]), sum(v for k, v in t.items() if not k[0])
    if not nt or not nn:
        print(f"  {NOTHING}: need both target and non-target labels (targets={nt}, non-targets={nn})")
        return
    for label, f in (("names a school", lambda k: k[1]), ("has a schedule keyword", lambda k: k[2]),
                     ("either", lambda k: k[1] or k[2])):
        print(f"  {label:<26} targets {pct(sum(v for k, v in t.items() if k[0] and f(k)), nt):<22} "
              f"non-targets {pct(sum(v for k, v in t.items() if not k[0] and f(k)), nn)}")


def g3(units):
    print("\n== G3  dependence on IMAGE extraction ==")
    kc, band = Counter(), defaultdict(set)
    for u in units.values():
        k = "image" if "image" in u["kinds"] else "text"
        kc[(k, bool(u["acc"]))] += 1
        for _, b in u["acc"]:
            band[(u["did"], b)].add(k)
    for k in ("text", "image"):
        print(f"  {k:<6} units sent: {kc[(k, True)] + kc[(k, False)]:>4}   productive: {kc[(k, True)]}")
    with session_scope() as s:
        written = {(r[0], r[1]) for r in s.execute(text("select district_id, grade_level from bell_schedules"))}
    if not written:
        print(f"  {NOTHING}: bell_schedules is empty")
        return
    seen = [kinds for key, kinds in band.items() if key in written]
    print(f"  written district-bands: {len(written)}; with accepted facts in the receipts: {len(seen)}")
    for name, want in (("text only", {"text"}), ("image only", {"image"}), ("both", {"text", "image"})):
        print(f"    resting on {name:<11}{sum(1 for k in seen if k == want):>5}")


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        units, _rh, _sc, _si, _kb, spine_cache, *_ = COV.load_units()
    if not units:
        print(NOTHING + ": no representation units in the production receipts")
        return
    with gdb.get_engine().connect() as c:
        ddirs = dict(c.execute(text("select district_id, district_dir from district")).all())
        c.rollback()
    print(f"representation units: {len(units)} in {len({u['did'] for u in units.values()})} districts")
    g1(units, spine_cache, ddirs)
    g2()
    g3(units)


if __name__ == "__main__":
    main()
