"""G3 (#972 generalization): no hand-typed school-year literal may act as behaviour in operational code
without being DECLARED. "Current" is spelled NCES_PRIMARY_YEAR (infrastructure/utilities/school_year.py).

A literal that names a FIXED source vintage (the 2017-18 SPED baseline, the year of a SEA workbook on
disk, a download catalog key) is legitimate — but it must be declared in arch-manifest.json
`data_year_literals.exemptions` with a reason AND its occurrence count, so that the review surface is
the manifest edit, not a silent default. Both ways: an undeclared (file, literal) fails; a declared one
whose count no longer matches fails — a NEW site under an already-declared literal (the #980 hole: a
(file, literal) key blessed every future site in the file) and a stale exemption alike.

The Python scan is AST-based (#980; repo precedent tests/test_frames.py): every `ast.Constant` whose value is
exactly a school year (`20YY-YY` or `20YY_YY`) is behaviour — a default, a filter value, a dict value, a VALUES
literal, a sheet-name piece, an annotated-parameter default, a module constant. Docstrings and bare
string statements are not behaviour and are skipped; comments never reach the AST. Longer strings that
merely CONTAIN a year (help text, log lines, paths) are not exact matches and are not scanned — they
carry no behaviour either.

Python follows the manifest roots (infrastructure/, scripts/). The console sends a pinned folder
year to the server, so scan .js and .mjs under infrastructure/ for both spellings too (#1045).
Skip test modules by name (they carry fixture years).
"""

from __future__ import annotations

import ast
import functools
import os
import re
from collections import Counter

import pytest

from tests.test_arch_manifest import MANIFEST, REPO, _scanned_py_files   # the ONE loader + walker (#1091)

SECTION = MANIFEST["data_year_literals"]

YEAR = re.compile(r"^20\d\d[-_]\d\d$")
# Consume comments and whole strings together: neither can start inside the other.
JS_TOKEN = re.compile(
    r"""//[^\n\r\u2028\u2029]*|/\*.*?\*/|"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|`(?:\\.|[^`\\])*`""",
    re.DOTALL,
)


def _scanned_files():
    """The manifest's scan roots minus test modules (a test may spell a year on purpose)."""
    for p in sorted(_scanned_py_files()):
        if not p.name.startswith("test_"):
            yield p


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """ids of Constant nodes that are docstrings / bare string statements (not behaviour)."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            out.add(id(node.value))
    return out


def _js_year_literals(src: str):
    """Exact quoted years only; no evaluation of expressions or template interpolation."""
    for match in JS_TOKEN.finditer(src):
        token = match.group()
        if not token.startswith("/") and YEAR.fullmatch(token[1:-1]):
            yield src.count("\n", 0, match.start()) + 1, token[1:-1]


def _scanned_js_files():
    for p in sorted(_scanned_py_files(roots=[REPO / "infrastructure"], suffixes=(".js", ".mjs"))):
        if ".test." not in p.name:
            yield p


@functools.lru_cache(maxsize=1)
def _hits() -> tuple[tuple[str, int, str], ...]:
    """(relpath, lineno, literal) for every behavioural school-year literal in scope. Cached — the
    parametrized exemption test alone calls it once per declaration."""
    out = []
    for p in _scanned_files():
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        skip = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and YEAR.match(node.value) and id(node) not in skip):
                out.append((str(p.relative_to(REPO)), node.lineno, node.value))
    for p in _scanned_js_files():
        rel = str(p.relative_to(REPO))
        out += [(rel, n, lit) for n, lit in _js_year_literals(p.read_text(encoding="utf-8"))]
    return tuple(out)


def _counts() -> Counter:
    return Counter((f, lit) for f, _, lit in _hits())


def _declared() -> dict[tuple[str, str], int]:
    return {(e["file"], e["literal"]): e["count"] for e in SECTION["exemptions"]}


def test_section_schema():
    assert SECTION["exemptions"], "data_year_literals.exemptions emptied — the baseline/SEA-vintage declarations would vanish"
    seen = set()
    for e in SECTION["exemptions"]:
        assert {"file", "literal", "count", "why"} <= set(e), f"exemption incomplete: {e}"
        assert YEAR.match(e["literal"]), f"exemption literal is not a school year: {e}"
        assert (REPO / e["file"]).exists(), f"exemption names a file that does not exist: {e['file']}"
        assert isinstance(e["count"], int) and e["count"] >= 1, f"exemption count must be a positive int: {e}"
        assert len(e["why"]) > 20, f"exemption needs a real reason: {e}"
        key = (e["file"], e["literal"])
        assert key not in seen, f"duplicate exemption for {key} — merge them into one count"
        seen.add(key)


def test_scanner_sees_the_known_baseline_literal():
    """A measurement that cannot fail is not a verdict: the scanner must find the one 2017-18 literal
    that is KNOWN to be in the tree (BELL_VALIDITY_FLOOR_YEAR), or it is not scanning."""
    hits = _hits()
    assert any(f.endswith("utilities/school_year.py") and lit == "2017-18" for f, _, lit in hits), \
        f"scanner did not find BELL_VALIDITY_FLOOR_YEAR = '2017-18' in school_year.py — NOTHING MEASURED (hits={len(hits)})"


def test_scanner_sees_the_forms_the_regex_version_missed():
    """#980: the forms the line-regex scanner was blind to must be hits for the AST scanner."""
    src = '''
def f(year: str = "2023-24"):           # annotated default
    q = text("""
        SELECT 1 WHERE y = '2023-24'
    """)                                  # multi-line SQL body (the triple-quote toggle skipped it)
    d = {"year": "2023-24"}               # dict value
    g = cfg.get("year", "2023-24")        # .get default
    """Docstring with '2023-24' is NOT behaviour."""
    return q, d, g
'''
    tree = ast.parse(src)
    skip = _docstring_nodes(tree)
    found = [n.value for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str) and YEAR.match(n.value) and id(n) not in skip]
    # the SQL body is a longer string (not an exact year) — a year INSIDE text() must be a bound
    # parameter, which the raw-SQL scan in tests/test_stage6_dispatch_bridge.py covers; here: 3 exact literals
    assert found == ["2023-24", "2023-24", "2023-24"]


def test_scanner_sees_the_underscore_folder_form(tmp_path, monkeypatch):
    """#1045: exercise both real walks and isolate their cached results."""
    monkeypatch.setattr("tests.test_arch_manifest.REPO", tmp_path)
    monkeypatch.setitem(globals(), "REPO", tmp_path)
    root = tmp_path / "infrastructure"
    (root / "sub/node_modules").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (root / "pin.py").write_text('"""2024_25"""\ndef f(year="2024_25"): return "raw/2024_25"')
    (root / "pin.js").write_text(r'''/* pin */ use("2025_26", '2025-26'); // "2024_25"
/* "2024_25"
   '2024_25'
*/ use(`2026_27`, "2026-27");
const help = "NCES \"folder\" (e.g. '2024_25')";
el.innerHTML = `<input placeholder="2024_25">`;
const n = 2
* foo('2027_28');
''')
    (root / "sub/pin.mjs").write_text('use("https://host/*", `2027-28`);')
    for p in (root / "skip.test.js", root / "sub/node_modules/pkg.js", tmp_path / "scripts/skip.js"):
        p.write_text('use("2024_25");')
    scandir = os.scandir

    def checked(path="."):
        assert not str(path).startswith(str(root / "sub/node_modules"))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", checked)
    _hits.cache_clear()
    try:
        hits = _hits()
    finally:
        _hits.cache_clear()
    assert hits == (
        ("infrastructure/pin.py", 2, "2024_25"),
        ("infrastructure/pin.js", 1, "2025_26"), ("infrastructure/pin.js", 1, "2025-26"),
        ("infrastructure/pin.js", 4, "2026_27"), ("infrastructure/pin.js", 4, "2026-27"),
        ("infrastructure/pin.js", 8, "2027_28"),
        ("infrastructure/sub/pin.mjs", 1, "2027-28"),
    )


def test_no_undeclared_hand_typed_year():
    undeclared = sorted(set(_counts()) - set(_declared()))
    detail = [(f, n, lit) for f, n, lit in _hits() if (f, lit) in set(undeclared)]
    assert not undeclared, (
        "Hand-typed school-year literal(s) acting as behaviour in operational code. Use "
        "NCES_PRIMARY_YEAR for 'current', or declare a FIXED source vintage in arch-manifest.json "
        "data_year_literals.exemptions with its count and a reason:\n  " +
        "\n  ".join(f"{f}:{n}  {lit!r}" for f, n, lit in detail)
    )


@pytest.mark.parametrize("exemption", SECTION["exemptions"], ids=lambda e: f"{e['file']}:{e['literal']}")
def test_every_exemption_matches_its_declared_count(exemption):
    """Both directions (#980): a NEW site of a declared literal raises the count (declare it on purpose);
    a removed site lowers it (delete or trim the exemption, or it hides a future regression)."""
    key = (exemption["file"], exemption["literal"])
    actual = _counts().get(key, 0)
    assert actual == exemption["count"], (
        f"{exemption['file']} carries {exemption['literal']!r} as behaviour {actual}× but the manifest "
        f"declares {exemption['count']}× — "
        + ("stale exemption" if actual < exemption["count"] else "an UNDECLARED new site; review it, then bump the count")
        + ":\n  " + "\n  ".join(f"line {n}" for f, n, lit in _hits() if (f, lit) == key)
    )
