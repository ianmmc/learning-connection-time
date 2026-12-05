#!/usr/bin/env python3
"""Stage 5 gate signals on what Stage 7 was actually sent (read-only; zero spend).

Two questions raised while drawing the Stage 5 data flow (docs/diagrams/LCT_Stage_5.drawio.xml):

  G0  How many representations did production send, counted from the receipts BEFORE `load_units` drops
      the ones with no voter row, accepted or unresolved fact (#1280)?
  G1  If a representation had to NAME A SCHOOL to pass Stage 5, how many productive sends would be lost?
      And with "a school name OR a schedule keyword"?  Scored on the text Stage 7 was sent
      (`stage7_run.resolve_content`), names against the slot-spine roster the council resolves against,
      keywords with production's own `build_signals.keyword_hits` over `POSITIVE_KW` / `HOURS_INTENT_KW`.
      The headline rows are unchanged; variants (files changed since the send, name-collision districts,
      the stored record signal, band level) are printed beneath them (#1281, #1282).
  G2  Do those two signals separate target pages from non-target pages?  Scored on every human-labelled
      record, from the STORED record-level signals (`roster_school_names_hit`, `positive_kw`), then on
      canonical records only and per district (#1284).
  G3  How much of production rests on IMAGE extraction?  Representation units by kind, and written
      district-bands (`bell_schedules`) whose accepted facts came only from image units.

Population and unit construction are IMPORTED from the reviewed sibling
`2026-12-04-record-coverage-vs-extracted-measure.py` (`load_units`), never re-spelled. Each section prints
`NOTHING MEASURED` rather than a confident zero when its population is degenerate (#1283).

Limits, stated so the numbers are not over-read (independent review of 2026-12-05, epic #1139: issues
#1280-#1284; it found D4, D5 and D10 survive):
  * G1 sees only representations that WERE dispatched (survivorship): it measures loss on productive
    sends, not what a gate would do to never-sent records. `load_units` also drops representations with no
    voter row, no accepted and no unresolved fact, so the "G0" section counts sends from the receipts BEFORE
    that filter (#1280); the pre-filter figures are the ones to quote for "how many sends".
  * G1 reads the file as it is on disk NOW (`resolve_content`), not the text that was sent. Units whose file
    changed after their last send (mtime > extraction created_at, read as UTC) are counted, and the loss is
    printed with and without them (#1281). The SENT variants of the sibling coverage script share this weakness.
  * "Productive" is a union over all runs. The decision-relevant figure is per written band: the band-level
    rows say how many text-supported written bands would be left with no surviving unit (#1282).
  * The name gate is blind in name-collision districts (the school's name equals the district's, so
    `roster_match_keys` keeps no key); the loss is printed with those districts exempted (#1282).
  * G2's basis differs from G1's: the stored name signal uses the Stage 1 sample roster on de-chromed
    text and undercounts names (#1246). Compare G2's columns with each other, not with G1. G2's labelled
    population may be SELECTED on the keyword signal itself (records reach labelling partly through a tier
    that uses `positive_kw`); that most likely SHRINKS the measured keyword gap.
  * "Keyword separates only weakly" undersells it: on canonical records the keyword gap is much larger than
    the name gap, and per district it is larger still (printed below).
  * G2 checks the review tried: canonical records only (printed here), zero-key districts excluded,
    re-derived on the slot-spine roster, per district (printed here), and a "names 3 or more schools" row
    (printed here; it runs the WRONG way: targets name 3+ schools LESS often than non-targets). The
    zero-key and slot-spine re-derivations were run in the review and are NOT reproduced by this script.
  * G3 counts what has been sent; it does NOT count how many open band holes an image could fill. The image
    share is produced by `best_send`'s current policy (an image is sent only on `visual_text_gap`,
    `needs_vision`, or no usable text), so "production barely depends on images" partly describes itself.
    Forward-looking, the population decision D10 changes is the distinct image sends against canonical
    target-labelled records (printed in G3); its real cost per record is a text send that by definition missed
    the content, then a Stage 8 hole, then a human approval.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-05-stage5-gate-signals-measure.py
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import pathlib
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter.release import CANONICAL_RECORD_WHERE
from infrastructure.database.connection import session_scope

NOTHING = "NOTHING MEASURED"
HERE = pathlib.Path(__file__).resolve()


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.parent / fname)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


COV = _import("record_coverage_measure", "2026-12-04-record-coverage-vs-extracted-measure.py")
DS = COV.DS


def pct(k, n):
    return f"{k}/{n} ({100 * k / n:.1f}%)" if n else f"{k}/0"


def _ts(v):
    """An extraction's `created_at` (ISO string or datetime; naive is read as UTC) as an aware datetime."""
    if isinstance(v, str):
        v = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)


def load_sends():
    """Every distinct representation in the production receipts BEFORE `load_units` drops the ones with no
    voter row / accepted / unresolved fact (#1280). Reads the receipts through the sibling's `DS.load_reps`.
    Returns ({(did, rec_key, file): {"kinds", "prod", "last"}}, {rec_key: stored signals}); `last` is the
    newest extraction created_at of that representation."""
    with gdb.get_engine().connect() as c:
        exts = [dict(r._mapping) for r in c.execute(text(
            "select extraction_id, district_id, receipt_path, created_at from extraction "
            "where run_kind = 'production' order by extraction_id")).all()]
        labels = dict(c.execute(text("select rec_key, primary_label from label order by 1")).all())
        rsig = {r[0]: (json.loads(r[1] or "{}"), json.loads(r[2] or "[]"), r[3]) for r in c.execute(text(
            "select rec_key, signals_json, intended_schools_json, district_id from record order by 1"))}
        nchars = {(r[0], r[1]): r[2] for r in c.execute(text(
            "select rec_key, filename, n_chars from representation order by 1, 2"))}
        c.rollback()
    reps, _missing = DS.load_reps({"exts": exts, "labels": labels, "rsig": rsig, "nchars": nchars})
    made = {e["extraction_id"]: _ts(e["created_at"]) for e in exts}
    sends = {}
    for r in reps:
        u = sends.setdefault((r["did"], r["rec_key"], r["file"]), {"kinds": set(), "prod": False, "last": None})
        u["kinds"].add(r["kind"])
        u["prod"] = u["prod"] or any(f[2] == "acc" for f in r["facts"])
        u["last"] = max(filter(None, (u["last"], made.get(r["eid"]))), default=None)
    return sends, {k: v[0] for k, v in rsig.items()}


def g0(sends, units):
    print("\n== G0  sends counted from the receipts BEFORE the voter-row filter (#1280) ==")
    if not sends:
        print(f"  {NOTHING}: no representation in the production receipts")
        return
    print(f"  distinct representations in receipts: {len(sends)}; kept by load_units (any voter row / accepted / "
          f"unresolved): {len(units)}; dropped: {len(sends) - len(units)}")
    for k in ("text", "image"):
        sel = [v for v in sends.values() if ("image" in v["kinds"]) == (k == "image")]
        if not sel:
            print(f"  {k:<6} {NOTHING}: no {k} sends")
            continue
        print(f"  {k:<6} sends: {len(sel):>4}   productive: {pct(sum(v['prod'] for v in sel), len(sel))}")


def changed_after_send(did, ddir, rec_key, file, last):
    """Was the file `resolve_content` reads for this text unit modified after its last send? The slice
    resolver first (as `resolve_content` does), else the capture dir."""
    if last is None:
        return False
    fp = BS.resolve_slice(did, ddir, rec_key, file) or paths.RAW_CAPTURES / ddir / "captures" / rec_key.split(":", 1)[1] / file
    try:
        return dt.datetime.fromtimestamp(fp.stat().st_mtime, dt.timezone.utc) > last
    except OSError:
        return False


def g1(units, spine_cache, ddirs, collide, sends, rsig, written):
    print("\n== G1  name / keyword on the SENT text, text units only ==")
    rows, zero = [], 0
    for key, u in units.items():
        if u.get("sent_status") != "ok":
            continue
        if not u["acc"]:
            zero += 1
            continue
        did = u["did"]
        t = S7R.resolve_content(ddirs[did], u["rec_key"], u["file"], "text").lower()
        kw = bool(BS.keyword_hits(t, BS.POSITIVE_KW))
        sg = rsig.get(u["rec_key"]) or {}
        rows.append({"u": u, "did": did, "nokey": not spine_cache[did][0], "name": bool(u["sent_hits"].get("spine")),
                     "kw": kw, "intent": kw or bool(BS.keyword_hits(t, BS.HOURS_INTENT_KW)),
                     "collide": bool(collide.get(did)),
                     "changed": changed_after_send(did, ddirs[did], u["rec_key"], u["file"],
                                                   (sends.get(key) or {}).get("last")),
                     "s_name": (sg.get("roster_school_names_hit") or 0) > 0, "s_kw": bool(sg.get("positive_kw")),
                     "s_has": "roster_school_names_hit" in sg and "positive_kw" in sg})
    n = len(rows)
    if not n:
        print(f"  {NOTHING}: no productive text unit with readable sent text")
        return

    def lost(f, sub=None):
        return sum(1 for r in (rows if sub is None else sub) if f(r))

    print(f"  productive text units with sent text: {n}  (zero-accepted, for contrast, AFTER the voter-row "
          f"filter: {zero}; the pre-filter count is in G0)")
    name_ok = any(not r["nokey"] for r in rows)
    print(f"  LOST if a keyword is required:                     {pct(lost(lambda r: not r['kw']), n)}")
    if name_ok:
        print(f"  LOST if a school name is required:                 {pct(lost(lambda r: not r['name']), n)}")
        print(f"  LOST if name OR keyword is required:               {pct(lost(lambda r: not r['name'] and not r['kw']), n)}")
        print(f"  LOST if name OR keyword OR hours-intent phrase:    {pct(lost(lambda r: not r['name'] and not r['intent']), n)}")
    else:
        print(f"  name rows: {NOTHING}: every productive unit is in a district with no usable roster key")
    z = [r for r in rows if r["nokey"]]
    print(f"  of which in ZERO-ROSTER-KEY districts (no name can match): {len(z)} productive, "
          f"{sum(r['kw'] for r in z)} with a keyword")
    if not name_ok:
        return

    print("  -- variants of the sent-text loss (the rows above stay the headline) --")
    ch = [r for r in rows if r["changed"]]
    print(f"  units whose sent file changed on disk AFTER their last send: {pct(len(ch), n)}  "
          f"(slices among them: {sum(1 for r in ch if r['u']['file'].endswith('_slice.txt'))})  [#1281]")
    stable = [r for r in rows if not r["changed"]]
    if stable:
        print(f"  name gate, files UNCHANGED since the send only:    {pct(lost(lambda r: not r['name'], stable), len(stable))}")
    else:
        print(f"  name gate, unchanged files only: {NOTHING}")
    lost_rows = [r for r in rows if not r["name"]]
    col = [r for r in lost_rows if r["collide"]]
    print(f"  name-gate loss sitting in NAME-COLLISION districts: {pct(len(col), len(lost_rows))} lost units in "
          f"{len({r['did'] for r in col})} districts  [#1282]")
    notcol = [r for r in rows if not r["collide"]]
    if notcol:
        print(f"  name gate, collision districts EXEMPTED:           {pct(lost(lambda r: not r['name'], notcol), len(notcol))}")
    else:
        print(f"  name gate, collision districts exempted: {NOTHING}")
    top = Counter(r["did"] for r in lost_rows).most_common(3)
    print(f"  name-gate loss clusters by district: top three carry {sum(v for _, v in top)} of {len(lost_rows)} "
          f"({', '.join(f'{d}:{v}' for d, v in top)})")
    srows = [r for r in rows if r["s_has"]]
    if not srows:
        print(f"  STORED record signal basis: {NOTHING}: no productive unit's record carries both signal keys")
    else:
        print(f"  STORED record signal (what a Stage 5 gate would read), {len(srows)} of {n} units carry both keys:")
        print(f"    LOST if a school name is required:               {pct(lost(lambda r: not r['s_name'], srows), len(srows))}")
        print(f"    LOST if name OR keyword is required:             {pct(lost(lambda r: not r['s_name'] and not r['s_kw'], srows), len(srows))}")

    print("  -- band level: text-supported written district-bands left with NO surviving unit --")
    supp = defaultdict(list)
    for r in rows:
        for _, b in r["u"]["acc"]:
            if (r["did"], b) in written:
                supp[(r["did"], b)].append(r)
    if not supp:
        print(f"  {NOTHING}: no written band is supported by a readable productive text unit")
        return
    print(f"  text-supported written bands: {len(supp)}")
    for label, ok in (("name gate", lambda r: r["name"]),
                      ("name gate, collision districts exempted", lambda r: r["name"] or r["collide"]),
                      ("name OR keyword", lambda r: r["name"] or r["kw"])):
        print(f"  {label:<42} {pct(sum(1 for rs in supp.values() if not any(ok(r) for r in rs)), len(supp))}")


def g2():
    print("\n== G2  stored signals vs human label (every labelled record) ==")
    q = ("select r.signals_json, l.primary_label, r.district_id from record r "
         "join label l using (rec_key) where l.primary_label is not null")
    with gdb.get_engine().connect() as c:
        allrows = c.execute(text(q)).all()
        canon = c.execute(text(f"{q} and {CANONICAL_RECORD_WHERE}")).all()
        c.rollback()

    def show(title, rows):
        recs, miss = [], Counter()
        for sj, lab, did in rows:
            s = json.loads(sj or "{}")
            miss["roster_school_names_hit"] += "roster_school_names_hit" not in s
            miss["positive_kw"] += "positive_kw" not in s
            recs.append((lab in BS.TARGET_LABELS, did, s.get("roster_school_names_hit") or 0, bool(s.get("positive_kw"))))
        print(f"  [{title}] {len(recs)} labelled records; lacking the stored key: "
              f"names {miss['roster_school_names_hit']}, keyword {miss['positive_kw']}")
        nt = sum(1 for r in recs if r[0])
        nn = len(recs) - nt
        if not nt or not nn:
            print(f"    {NOTHING}: need both target and non-target labels (targets={nt}, non-targets={nn})")
            return None
        for k, v in miss.items():
            if v == len(recs):
                print(f"    {NOTHING}: no record carries `{k}` (stale signals schema?)")
                return None
        for label, f in (("names a school", lambda r: r[2] > 0), ("has a schedule keyword", lambda r: r[3]),
                         ("either", lambda r: r[2] > 0 or r[3]), ("names 3 or more schools", lambda r: r[2] >= 3)):
            print(f"    {label:<26} targets {pct(sum(1 for r in recs if r[0] and f(r)), nt):<22} "
                  f"non-targets {pct(sum(1 for r in recs if not r[0] and f(r)), nn)}")
        return recs

    show("all labelled records", allrows)
    recs = show("CANONICAL records only, release.CANONICAL_RECORD_WHERE", canon)
    if not recs:
        return
    by = defaultdict(list)
    for r in recs:
        by[r[1]].append(r)
    both = {d: rs for d, rs in by.items() if any(r[0] for r in rs) and any(not r[0] for r in rs)}
    if not both:
        print(f"    per district: {NOTHING}: no district has both target and non-target canonical records")
        return
    print(f"    per district, canonical (mean of district rates over the {len(both)} districts with both classes):")
    for label, f in (("names a school", lambda r: r[2] > 0), ("has a schedule keyword", lambda r: r[3])):
        rate = lambda rs, tgt: sum(1 for r in rs if r[0] == tgt and f(r)) / sum(1 for r in rs if r[0] == tgt)  # noqa: E731
        t = sum(rate(rs, True) for rs in both.values()) / len(both)
        x = sum(rate(rs, False) for rs in both.values()) / len(both)
        print(f"      {label:<26} targets {100 * t:.1f}%   non-targets {100 * x:.1f}%")


def g3(sends, units, written):
    print("\n== G3  dependence on IMAGE extraction ==")
    if not units:
        print(f"  {NOTHING}: no representation units")
        return
    kc, band = Counter(), defaultdict(set)
    for u in units.values():
        k = "image" if "image" in u["kinds"] else "text"
        kc[(k, bool(u["acc"]))] += 1
        for _, b in u["acc"]:
            band[(u["did"], b)].add(k)
    for k in ("text", "image"):
        sent = kc[(k, True)] + kc[(k, False)]
        if not sent:
            print(f"  {k:<6} {NOTHING}: no {k} units")
            continue
        print(f"  {k:<6} units sent (after the voter-row filter): {sent:>4}   productive: {kc[(k, True)]}")
    n_img = sum(1 for v in sends.values() if "image" in v["kinds"])
    with gdb.get_engine().connect() as c:
        ntarget = c.execute(text(
            "select count(*) from record r join label l using (rec_key) "
            f"where l.primary_label = any(:t) and {CANONICAL_RECORD_WHERE}"), {"t": sorted(BS.TARGET_LABELS)}).scalar()
        c.rollback()
    if ntarget:
        print(f"  forward-looking (D10): distinct image sends {pct(n_img, ntarget)} of canonical target-labelled records "
              f"(the image share is itself produced by best_send's policy; see Limits)")
    else:
        print(f"  forward-looking (D10): {NOTHING}: no canonical target-labelled record")
    if not written:
        print(f"  {NOTHING}: bell_schedules is empty")
        return
    seen = [kinds for key, kinds in band.items() if key in written]
    print(f"  written district-bands: {len(written)}; with accepted facts in the receipts: {len(seen)}")
    if not seen:
        print(f"  {NOTHING}: no written band matches a unit's accepted facts")
        return
    for name, want in (("text only", {"text"}), ("image only", {"image"}), ("both", {"text", "image"})):
        print(f"    resting on {name:<11}{sum(1 for k in seen if k == want):>5}")


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        units, _rh, _sc, _si, _kb, spine_cache, collide, *_ = COV.load_units()
    sends, rsig = load_sends()
    if not units and not sends:
        print(NOTHING + ": no representation units in the production receipts")
        return
    with gdb.get_engine().connect() as c:
        ddirs = dict(c.execute(text("select district_id, district_dir from district")).all())
        c.rollback()
    with session_scope() as s:
        written = {(r[0], r[1]) for r in s.execute(text("select district_id, grade_level from bell_schedules"))}
    print(f"representation units: {len(units)} in {len({u['did'] for u in units.values()})} districts")
    g0(sends, units)
    g1(units, spine_cache, ddirs, collide, sends, rsig, written)
    g2()
    g3(sends, units, written)


if __name__ == "__main__":
    main()
