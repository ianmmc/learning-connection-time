"""Council Lab scorecard receipts — one per run, written through the shared receipt writer
(`common/receipts.py::write_receipt`, always datetime-stamped) under
DATA_ROOT/acquisition/council_lab/receipts/. The run id names the task, the time and the reference-set
fingerprint, so a promoted council config's `provenance` block can cite exactly one receipt."""
from __future__ import annotations

from pathlib import Path

from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import receipts as RCPT
from infrastructure.acquisition.common.timeutil import fs_stamp, utcnow
from infrastructure.acquisition.process_governance.council_lab.stats import NOTHING_MEASURED

RECEIPT_DIR = paths.ACQUISITION / "council_lab" / "receipts"
RECEIPT_OWNER = "council-lab"      # write_receipt's district slot: the lab is not a district


def run_id(task: str, reference_fingerprint: str) -> str:
    return f"{task}-{fs_stamp()}-{reference_fingerprint[:8]}"


def verdict(n_measured: int) -> str:
    """A sweep that measured nothing says so — never a green zero."""
    return "MEASURED" if n_measured else NOTHING_MEASURED


def build(task: str, rid: str, reference: dict, n_measured: int, body: dict, spend: dict) -> dict:
    return {"lab": "council-lab", "task": task, "run_id": rid, "generated_at": utcnow(),
            "verdict": verdict(n_measured), "n_measured": n_measured,
            "reference": reference, "spend": spend, **body}


def write(task: str, payload: dict, ddir: Path = None) -> Path:
    """One literal basename per task, so the arch-manifest audit-receipt check sees each producer (#1193)."""
    d = ddir if ddir is not None else RECEIPT_DIR
    if task == "screen":
        return RCPT.write_receipt(RECEIPT_OWNER, "", "council_lab_screen", payload, ddir=d)
    if task == "extract-image":
        return RCPT.write_receipt(RECEIPT_OWNER, "", "council_lab_extract_image", payload, ddir=d)
    if task == "image-designs":
        return RCPT.write_receipt(RECEIPT_OWNER, "", "council_lab_image_designs", payload, ddir=d)
    raise ValueError(f"no scorecard receipt basename for task {task!r}")
