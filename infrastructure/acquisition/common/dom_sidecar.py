"""Reader for the Stage-3 DOM sidecar, `page.dom.json.gz` (#864; written by capture_discovery.mjs).

Stage 3 records the rendered DOM once per HTML capture: the late-read innerText strings (`full`,
`main`, and the chrome segments) plus per-text-node render facts (path, frame, landmark, visible or
hidden with the hiding mechanism, font size/weight, y, text-transform, <option>) and per-container
facts, all from ONE in-page evaluate. These pure functions derive views from it.

Three-valued absence: `load` never raises. A capture made before the sidecar, an unreadable file, an
unknown version, or a capture whose read failed all come back as {"status": "absent", "reason": ...},
and every view returns None for them -- distinguishable from a measured, empty view ("").

Nothing in Stage 4/5 consumes this yet; the parity table (tests/fixtures/dom_sidecar/) pins the views
against the flat files written from the same read.
"""
import gzip
import json
import zlib
from pathlib import Path

SIDECAR_FILE = "page.dom.json.gz"
VERSION = 1
_NOT_CONTENT = {"non-body", "replaced-content"}


def _absent(reason: str) -> dict:
    return {"status": "absent", "reason": reason}


def load(record_dir: Path) -> dict:
    """The sidecar of one capture dir, or an explicit absent marker. Never raises into a stage."""
    p = Path(record_dir) / SIDECAR_FILE
    if not p.exists():
        return _absent("no sidecar file")
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, EOFError, ValueError, zlib.error) as e:
        return _absent(f"corrupt: {type(e).__name__}: {e}"[:200])
    if not isinstance(doc, dict) or doc.get("schema") != "dom_sidecar":
        return _absent("corrupt: not a dom_sidecar document")
    if doc.get("version") != VERSION:
        return _absent(f"unsupported version {doc.get('version')!r}")
    if doc.get("status") == "ok" and not isinstance(doc.get("main_frame"), dict):
        return _absent("corrupt: status ok without main_frame")
    return doc


def is_present(sc: dict) -> bool:
    return sc.get("status") == "ok"


def page_text(sc: dict):
    """page.txt as captureInto persists the late read: "\\n" + main-frame full + "\\n" + each frame's text.
    None unless page.txt holds this read (`text_phase == 'final'`, #1176): when the late read came back
    empty and the early read was kept, the sidecar's `full` is not what page.txt holds."""
    if not is_present(sc) or sc.get("text_phase") != "final":
        return None
    frames = "".join("\n" + f.get("text", "") for f in sc.get("frames", []) if "absent" not in f)
    return "\n" + sc["main_frame"].get("full", "") + frames


def main_text(sc: dict):
    """page.main.txt: the main frame's body innerText after the chrome landmarks were removed."""
    return sc["main_frame"].get("main", "") if is_present(sc) else None


def chrome_text(sc: dict):
    """page.header/footer/nav.txt: {segment: innerText of its landmarks}."""
    if not is_present(sc):
        return None
    mf = sc["main_frame"]
    return {k: mf.get(k, "") for k in ("header", "footer", "nav")}


def hidden_panel_text(sc: dict, has_time):
    """Text innerText cannot see (#685): hidden text nodes in the main frame and the same-origin frames,
    grouped by the element that hides them -- the writer records the OUTERMOST hiding ancestor, so a
    hidden table is one group (#1170) -- keeping only groups where `has_time(text)` is true.
    Not page content, so skipped: <head>/<noscript> text, media/canvas/object fallback text, and
    <option> text (innerText already carries it, #1169). `has_time` is the caller's clock-time
    predicate (this module carries no time policy). Groups in document order, joined by a blank line;
    "" when nothing hidden carries a time."""
    if not is_present(sc):
        return None
    doms = [sc["main_frame"]] + [f["dom"] for f in sc.get("frames", [])
                                 if isinstance(f.get("dom"), dict) and "nodes" in f["dom"]]
    groups: dict = {}
    for fi, dom in enumerate(doms):
        hiders = dom.get("hiders", [])
        for n in dom.get("nodes", []):
            k = n.get("hidden")
            if n.get("visible") or n.get("option") or not isinstance(k, int) or not 0 <= k < len(hiders):
                continue
            if hiders[k].get("how") in _NOT_CONTENT:
                continue
            groups.setdefault((fi, k), []).append(n["text"])
    texts = ["\n".join(v) for v in groups.values()]
    return "\n\n".join(t for t in texts if has_time(t))
