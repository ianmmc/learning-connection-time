#!/usr/bin/env python3
"""#1137: read-only measurement of DOM confounder suppression over a folder of Stage-3 captures.

READ-ONLY, ZERO SPEND. No database, no network, no file written.

Imports the LIVE functions (`dom_sidecar`, `dom_regions.measure`, `build_signals.time_positions`)
and reports counts by status (`ok`, `ambiguous`, `incomplete`, `absent`, `invalid`) over every
record directory holding `page.dom.json.gz` under the given folder.

Check-map (each: what it measures -> what result falsifies it)
  M0  POPULATION: record dirs holding `page.dom.json.gz` under `<captures_dir>`. Whenever zero
      pages have status `ok`, prints `NOTHING MEASURED` rather than a measured zero.
  M1  COMPLETENESS & VALIDITY: failed, absent, or truncated frames (`incomplete`) and malformed
      nested shapes (`invalid`) are skipped, named, and never reported as measured zeros.
  M2  PARITY: pages where items are detected but node-text clock count != innerText clock count
      are flagged `ambiguous` with `main_text` kept unchanged.
  M3  SUPPRESSION: per `ok` page and in total, visible and hidden (non-chrome) clock times before
      vs after (`time_positions`), plus every region's frame, scope, hider, path, kind, count,
      and reason.

Usage:  PYTHONPATH=. python3 \
          docs/technical-notes/production-quality-control-research/2026-12-28-dom-suppression-measure.py \
          <captures_dir>
"""
from __future__ import annotations

import argparse
from pathlib import Path

from infrastructure.acquisition.common import dom_regions as DR
from infrastructure.acquisition.common import dom_sidecar as DS
from infrastructure.acquisition.stage5_filter import build_signals as BS

NOTHING = "NOTHING MEASURED"


def _count_times(text: str) -> int:
    return len(BS.time_positions(text or ""))


def measure_folder(captures_dir: Path) -> int:
    sidecars = sorted(captures_dir.rglob(DS.SIDECAR_FILE))
    if not sidecars:
        print(f"{NOTHING}: no {DS.SIDECAR_FILE} files found under {captures_dir}")
        return 0

    by_status: dict[str, list[tuple[str, str]]] = {
        s: [] for s in ("ok", "ambiguous", "incomplete", "absent", "invalid")
    }
    tot_vis_before = tot_vis_after = 0
    tot_hid_before = tot_hid_after = 0
    tot_regions = 0

    print(f"DOM suppression measurement: {len(sidecars)} sidecar(s) under {captures_dir}\n")
    for sc_path in sidecars:
        rec_dir = sc_path.parent
        rel = rec_dir.relative_to(captures_dir)
        label = str(rel) if str(rel) != "." else rec_dir.name
        sc = DS.load(rec_dir)
        m = DR.measure(sc, _count_times)
        st = m["status"]
        by_status[st].append((label, m["reason"]))

        if st == "ok":
            tot_vis_before += m["visible_before"]
            tot_vis_after += m["visible_after"]
            tot_hid_before += m["hidden_before"]
            tot_hid_after += m["hidden_after"]
            tot_regions += len(m["regions"])
            print(
                f"{label}: ok visible {m['visible_before']} -> {m['visible_after']}, "
                f"hidden {m['hidden_before']} -> {m['hidden_after']}, "
                f"regions={len(m['regions'])}"
            )
            for r in m["regions"]:
                print(
                    f"  - frame={r['frame']} scope={r['scope']} hider={r['hider']} "
                    f"path={r['path']} kind={r['kind']} n_times={r['n_times']} reason={r['reason']}"
                )
        elif st == "ambiguous":
            print(
                f"{label}: AMBIGUOUS ({m['reason']}) "
                f"visible {m['visible_before']} -> {m['visible_after']}, "
                f"hidden {m['hidden_before']} -> {m['hidden_after']}, "
                f"regions={len(m['regions'])}"
            )
        else:
            tag = {"incomplete": "SKIPPED INCOMPLETE", "absent": "ABSENT", "invalid": "SKIPPED INVALID"}[st]
            print(f"{label}: {tag} ({m['reason']})")

    print("\n--- TOTALS ---")
    print(
        f"pages: found={len(sidecars)} ok={len(by_status['ok'])} "
        f"ambiguous={len(by_status['ambiguous'])} incomplete={len(by_status['incomplete'])} "
        f"absent={len(by_status['absent'])} invalid={len(by_status['invalid'])}"
    )
    if not by_status["ok"]:
        print(f"{NOTHING}: 0 pages with status ok")
    else:
        print(f"visible times: {tot_vis_before} -> {tot_vis_after}")
        print(f"hidden times:  {tot_hid_before} -> {tot_hid_after}")
        print(f"regions:       {tot_regions}")
    for key in ("ambiguous", "incomplete", "invalid", "absent"):
        if by_status[key]:
            detail = ", ".join(f"{name} ({why})" if why else name for name, why in by_status[key])
            print(f"{key}: {detail}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Measure DOM confounder suppression over a captures folder.")
    ap.add_argument("captures_dir", type=Path, help="Folder containing record dirs with page.dom.json.gz")
    args = ap.parse_args()
    return measure_folder(args.captures_dir)


if __name__ == "__main__":
    raise SystemExit(main())
