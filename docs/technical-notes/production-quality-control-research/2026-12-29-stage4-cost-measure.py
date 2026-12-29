"""Read-only #890 companion to 2026-08-23-tool-redundancy-measure.py.

Run with Python against current processed.json receipts. All-attempt totals include
errors. For the original C2 comparison, restrict BOTH cost and yield to the same
readable PDF tool set. A saved millisecond is tool time, not a batch speedup.
"""
import json
from collections import Counter, defaultdict
from math import ceil
from statistics import median

from infrastructure.acquisition.common.paths import RAW_CAPTURES
from infrastructure.acquisition.stage4_process.process_stage4 import PDF_TOOLS
from infrastructure.acquisition.stage5_filter.build_signals import time_positions

PDF = {name for name, _ in PDF_TOOLS} | {"tesseract_raster"}
COMBINED = PDF & {"pdfplumber_lines", "camelot_stream", "camelot_hybrid"}
IMAGES = {"tesseract_screenshot", "tesseract_image"}


def clock_times(directory, entry):
    text = (directory / entry["text_file"]).read_text(errors="replace")
    return {minute for _, minute in time_positions(text)}


def report(root):
    samples = defaultdict(list)
    costs, lost = Counter(), Counter()
    paired = total_times = 0
    image_times, skipped = Counter(), Counter()
    for path in sorted(root.glob("*/processed.json")):
        for rec in json.loads(path.read_text()):
            timed = {}
            for entry in rec["texts"]:
                name = entry["source"]
                if "elapsed_ms" in entry:
                    samples[name].append(entry["elapsed_ms"])
                    timed[name] = entry
                if "rasterize_elapsed_ms" in entry:
                    samples["rasterize"].append(entry["rasterize_elapsed_ms"])
            images = IMAGES & timed.keys()
            for s in sorted(images):
                if not timed[s].get("text_file"):
                    skipped[s] += 1
                    print(f"{path.parent.name}/{rec['hash']} {s}: NOTHING MEASURED — no output")
            images = {s for s in images if timed[s].get("text_file")}
            full_pdf = PDF <= timed.keys() and all(timed[s].get("text_file") for s in PDF)
            if not full_pdf and not images:
                continue
            directory = path.parent / "captures" / rec["hash"]
            times = {}
            for entry in rec["texts"]:
                name = entry["source"]
                if not entry.get("text_file") or not (images or name in PDF):
                    continue
                try:
                    times[name] = clock_times(directory, entry)
                except OSError:
                    # Only image comparisons depend on non-PDF siblings.
                    dropped = sorted(images)
                    if full_pdf and name in PDF:
                        dropped.append("PDF pair")
                        full_pdf = False
                    skipped.update(dropped)
                    print(f"{path.parent.name}/{rec['hash']} unreadable {name} "
                          f"({entry['text_file']}): NOTHING MEASURED — {', '.join(dropped)}")
                    images.clear()
                    if not full_pdf:
                        break
            for s in images:
                costs[s] += timed[s]["elapsed_ms"]
                others = set().union(*(times[t] for t in times.keys() - {s}))
                image_times[s] += len(times[s] | others)
                lost[s] += len(times[s] - others)
            if not full_pdf:
                continue
            times = {s: times[s] for s in PDF}
            paired += 1
            observed = set().union(*times.values())
            total_times += len(observed)
            for s in PDF:
                costs[s] += timed[s]["elapsed_ms"]
                lost[s] += len(times[s] - set().union(*(times[t] for t in PDF - {s})))
            # A minute shared only among retired tools is lost once, not zero times.
            costs["combined"] += sum(timed[s]["elapsed_ms"] for s in COMBINED)
            lost["combined"] += len(observed -
                                    set().union(*(times[s] for s in PDF - COMBINED)))

    if not samples:
        print("NOTHING MEASURED — no timed attempts")
        return
    print("tool attempts total_ms median_ms p95_ms (nearest rank; includes failures)")
    for name, values in sorted(samples.items()):
        values.sort()
        p95 = values[ceil(.95 * len(values)) - 1]
        print(f"{name} {len(values)} {sum(values):.3f} {median(values):.3f} {p95:.3f}")
    for name, count in sorted(skipped.items()):
        print(f"{name} comparisons skipped: {count}")
    print(f"Paired PDFs: {paired}; observed clock times: {total_times}")

    def ratio(s):
        return costs[s] / lost[s] if lost[s] else float("inf")

    def row(s):
        rate = f"{ratio(s):.3f}" if lost[s] else "no loss"
        print(f"{s} {costs[s]:.3f} {lost[s]} {rate}")

    if IMAGES & costs.keys():
        print("Images vs all sibling texts: tool ms unique_times_lost ms_saved_per_time_lost")
        for s in sorted(IMAGES & costs.keys()):
            if image_times[s]:
                row(s)
            else:
                print(f"{s}: NOTHING MEASURED — zero clock times")
    if not paired:
        print("NOTHING MEASURED — no fully timed, readable PDF pairs")
        return
    if not total_times:
        print("NOTHING MEASURED — paired PDFs contain zero clock times")
        return
    print("PDF drop ranking (OCR only; rasterization reported separately)")
    print("tool paired_ms unique_times_lost ms_saved_per_time_lost")

    for s in sorted(PDF, key=lambda s: (-ratio(s), -costs[s], s)):
        row(s)
    if COMBINED:
        row("combined")
        print("combined = " + " + ".join(sorted(COMBINED)))


if __name__ == "__main__":
    report(RAW_CAPTURES)
