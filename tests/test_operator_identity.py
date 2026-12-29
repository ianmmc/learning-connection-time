"""#260: operator identity has ONE client-side home (common.js::currentActor) and every console
call site sends its value, which must stay byte-identical to the old literal ("ian")."""
import json
import re
import subprocess
from pathlib import Path

from infrastructure.acquisition.process_governance import server as console_server

REPO = Path(__file__).resolve().parent.parent
# Anchor to the directory the console server actually mounts at /static.
STATIC = Path(console_server.HERE) / "static"
CALL_SITE_FILES = (
    "app.js", "gate1.js", "outcomes.js", "settings.js",
    "stage2.js", "stage3.js", "stage4.js", "stage6.js", "stage7.js", "stage8.js",
)
# Actor payload sites per file: dropping one `actor:` key must fail, not silently shrink the sample.
ACTOR_PAYLOAD_SITES = {
    "app.js": 3, "gate1.js": 6, "outcomes.js": 1, "settings.js": 3,
    "stage2.js": 2, "stage3.js": 1, "stage4.js": 1, "stage6.js": 4,
    "stage7.js": 4, "stage8.js": 10,
}
# JS object keys may be bare or quoted (`actor:` / `"actor":`); both must be inspected.
ACTOR_KEY = r"""(?<![\w$.])["']?actor["']?\s*:"""
ACTOR_LITERAL = ACTOR_KEY + r"""\s*["'`]"""
ACTOR_VALUE = ACTOR_KEY + r"\s*([^,}\n]+)"


def _js_files():
    return sorted(STATIC.glob("*.js"))


def _hits(pattern):
    rx = re.compile(pattern)
    out = []
    for p in _js_files():
        text = p.read_text()
        for m in rx.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            out.append(f"{p.name}:{line}: {m.group(0).strip()}")
    return out


def _actor_payload_values(text):
    return [m.group(1).strip() for m in re.finditer(ACTOR_VALUE, text)]


def test_current_actor_is_defined_once_in_common_js_and_returns_ian():
    # The single home for operator identity (arch-manifest single_definition_helpers pins the home).
    text = (STATIC / "common.js").read_text()
    m = re.search(r'\bconst currentActor = \(\) => ("[^"]*");', text)
    assert m, "common.js lost the currentActor accessor"
    assert m.group(1) == '"ian"', f"operator identity changed from the recorded value: {m.group(1)}"


def test_current_actor_export_returns_ian():
    # Execute the real common.js with a minimal window: a renamed export (`getActor: currentActor`)
    # or a changed return value must fail at the public property, not merely at the source text.
    script = (
        "const fs = require('fs');\n"
        "const vm = require('vm');\n"
        "const window = {};\n"
        f"vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / 'common.js'))}, 'utf8'), {{ window }});\n"
        "if (!window.LCT || typeof window.LCT.currentActor !== 'function') {\n"
        "  console.error('window.LCT.currentActor is not exported as a function');\n"
        "  process.exit(2);\n"
        "}\n"
        "process.stdout.write(JSON.stringify(window.LCT.currentActor()));\n"
    )
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout == '"ian"', f"operator identity changed from the recorded value: {r.stdout}"


def test_current_actor_has_no_second_definition():
    defs = _hits(r"\b(?:const|let|var|function)\s+currentActor\b|\bwindow\.LCT\.currentActor\s*=(?!=)")
    assert [h.split(":")[0] for h in defs] == ["common.js"], defs


def test_current_actor_is_registered_in_arch_manifest():
    manifest = json.loads((REPO / "arch-manifest.json").read_text())
    helpers = [h for h in manifest["client_server_boundaries"]["single_definition_helpers"]
               if h["name"] == "currentActor"]
    rel_static = STATIC.relative_to(REPO).as_posix()
    assert len(helpers) == 1, f"currentActor must be registered once in arch-manifest: {helpers}"
    assert helpers[0]["home"] == f"{rel_static}/common.js", helpers[0]
    assert helpers[0]["scope"] == rel_static, helpers[0]


def test_each_calling_file_aliases_current_actor_from_window_lct():
    for name in CALL_SITE_FILES:
        text = (STATIC / name).read_text()
        assert re.search(r"\{[^}]*\bcurrentActor\b[^}]*\}\s*=\s*window\.LCT", text), \
            f"{name} calls currentActor() without aliasing it off window.LCT"


def test_no_actor_literal_survives_in_client_js():
    payload_literals = _hits(ACTOR_LITERAL)
    query_literals = [h for h in _hits(r"[?&]actor=[^\"'`\s]+")
                      if "currentActor()" not in h]
    assert not payload_literals and not query_literals, (
        "client JS spells an operator actor literal instead of using currentActor():\n  "
        + "\n  ".join(payload_literals + query_literals))


def test_actor_checks_can_fail_on_a_quoted_key():
    # Negative fixture: quoted keys must be inspected like bare keys, so they cannot bypass the checks.
    quoted = 'JSON.stringify({ scope, target_id, "actor": "other" })'
    assert re.search(ACTOR_LITERAL, quoted), "quoted-key actor literal slipped past the literal check"
    assert _actor_payload_values(quoted) == ['"other"'], "quoted-key actor value slipped past the value check"


def test_every_actor_call_site_sends_current_actor():
    # Every payload `actor:` value is the accessor call -> same value ("ian") as every old literal.
    per_file = {}
    values = []
    for p in _js_files():
        vals = _actor_payload_values(p.read_text())
        if vals:
            per_file[p.name] = len(vals)
        values += vals
    assert values, "found no actor payload call sites"
    assert set(values) == {"currentActor()"}, f"actor payload is not the accessor: {sorted(set(values))}"
    assert per_file == ACTOR_PAYLOAD_SITES, f"actor payload sites changed: {per_file}"

    # The saved-view query carries the same accessor value (URL-encoded; "ian" is unchanged by it).
    queries = []
    for p in _js_files():
        queries += re.findall(r"[?&]actor=([^\"'`\s]+)", p.read_text())
    assert queries, "found no actor query call site"
    assert set(queries) <= {"${encodeURIComponent(currentActor())}", "${currentActor()}"}, queries
