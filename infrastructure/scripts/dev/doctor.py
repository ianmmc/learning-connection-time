#!/usr/bin/env python3
"""Project doctor (#1117): a fast, loud health check of everything the test suites cannot see.

    python3 infrastructure/scripts/dev/doctor.py            # every check, grouped
    python3 infrastructure/scripts/dev/doctor.py --quiet    # only WARN/FAIL + the summary line

STDLIB-ONLY ON PURPOSE. It must run under the system `python3` when the venv itself is the thing
that is broken (2026-11-30: a drive move left every venv console script pointing at a deleted
interpreter, the hooks path absolute — so the hooks silently stopped — and the container bound to the
old path; none of it failed loudly). Project RULES are never re-spelled here: they are asked of the
real code through the venv interpreter (`paths.DATA_ROOT`, `migrate.py status`) or of the real tool
(`docker compose config`, Playwright's own `executablePath()`).

Exit 1 on any FAIL. WARN is "works, but look". Each check is independent: one failing never hides
another.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
VENV_PY = REPO / ".venv" / "bin" / "python"
CONTAINER = "lct_postgres"
STAGE4_TOOLS = ("pdftotext", "pdftoppm", "pdfinfo", "tesseract", "gs")   # GETTING_STARTED §1a
REQUIRED_UNTRACKED = (".env", "config/secrets.local.json")               # irreplaceable, gitignored
SNAPSHOT_MAX_AGE_DAYS = 30
MIN_FREE_GB = 20
CATALOG_TIMEOUT_S = 5

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"


def _run(cmd, cwd=None, timeout=30):
    """(returncode, stdout, stderr); a missing program or a timeout is a result, never an exception."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"


def _psql(db, sql):
    cmd = ["docker", "exec", CONTAINER, "psql", "-U", "lct_user", "-d", db, "-Atc", sql]
    return _run(cmd)


# ------------------------------------------------------------------ pure helpers (unit-tested) ---
def claude_project_key(path: Path) -> str:
    """Claude Code keys a project's memory by its absolute path with every non-alphanumeric -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def parse_migrate_status(text: str):
    """The `applied/pending/drift/orphans` counters from `migrate.py status`'s summary line, or None."""
    m = re.search(r"applied=(\d+) pending=(\d+) drift=(\d+) orphans=(\d+)", text)
    return dict(zip(("applied", "pending", "drift", "orphans"), map(int, m.groups()))) if m else None


def bind_sources_outside(mounts: list, repo: Path) -> list:
    """Bind-mount sources that are NOT under the repo (Docker Desktop may prefix `/host_mnt`)."""
    out = []
    for m in mounts:
        if m.get("Type") != "bind":
            continue
        src = re.sub(r"^/host_mnt", "", m.get("Source", ""))
        if not (src == str(repo) or src.startswith(str(repo) + "/")):
            out.append(src)
    return out


def snapshot_age_days(names: list, now: datetime):
    """Age in days of the newest `snapshot-<YYYYmmddTHHMMSSZ>` name, or None when there is none."""
    stamps = []
    for n in names:
        m = re.fullmatch(r"snapshot-(\d{8}T\d{6}Z)", n)
        if m:
            stamps.append(datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc))
    return (now - max(stamps)).days if stamps else None


# ------------------------------------------------------------------------------------- checks ---
def check_venv(ctx):
    if not VENV_PY.exists():
        return [(FAIL, "venv", f"{VENV_PY} missing — python3 -m venv .venv && pip install -r requirements.txt && pip install -e .")]
    rc, out, err = _run([str(VENV_PY), "-c", "import sys; print(sys.prefix); print('%d.%d' % sys.version_info[:2])"])
    if rc != 0:
        return [(FAIL, "venv", f"interpreter does not run: {err[:200]}")]
    prefix, ver = out.splitlines()
    res = []
    if Path(prefix).resolve() != (REPO / ".venv").resolve():
        res.append((FAIL, "venv", f"prefix is {prefix}, not this repo's .venv (moved repo? rebuild it)"))
    else:
        res.append((PASS, "venv", f"Python {ver} at {prefix}"))
    ci = (REPO / ".github" / "workflows" / "test.yml")
    m = re.search(r"python-version:\s*'([\d.]+)'", ci.read_text()) if ci.exists() else None
    if m and m.group(1) != ver:
        res.append((WARN, "venv python vs CI", f"venv {ver}, CI {m.group(1)}"))
    rc, _, err = _run([str(REPO / ".venv" / "bin" / "pytest"), "--version"])
    res.append((PASS, "venv console scripts", "pytest launches") if rc == 0 else
               (FAIL, "venv console scripts", f"pytest does not launch (stale shebang after a move?): {err[:160]}"))
    # Editable install + DATA_ROOT, asked of the real code; cwd=/ so the repo is found via the install.
    rc, out, err = _run([str(VENV_PY), "-c", "from infrastructure.acquisition.common import paths as p; "
                         "print(p.REPO_ROOT); print(p.DATA_ROOT)"], cwd="/")
    if rc != 0:
        res.append((FAIL, "editable install", f"project not importable outside the repo: {err[-200:]}"))
    else:
        root, data_root = out.splitlines()
        ctx["data_root"] = Path(data_root)
        res.append((PASS, "editable install", f"resolves to {root}") if Path(root) == REPO else
                   (FAIL, "editable install", f"points at {root}, not {REPO} — pip install -e ."))
    return res


def check_git(ctx):
    res = []
    rc, hp, _ = _run(["git", "-C", str(REPO), "config", "core.hooksPath"])
    if hp != ".githooks":
        res.append((FAIL, "git hooks path", f"core.hooksPath={hp or '(unset)'} — git config core.hooksPath .githooks"))
    elif not all(((REPO / ".githooks" / h).stat().st_mode & 0o111) for h in ("pre-commit", "pre-push")):
        res.append((FAIL, "git hooks path", ".githooks/pre-commit or pre-push is not executable"))
    else:
        res.append((PASS, "git hooks path", ".githooks (relative), hooks executable"))
    _, branch, _ = _run(["git", "-C", str(REPO), "branch", "--show-current"])
    rc, counts, _ = _run(["git", "-C", str(REPO), "rev-list", "--left-right", "--count", "@{u}...HEAD"])
    if rc == 0:
        behind, ahead = counts.split()
        lvl = WARN if behind != "0" else PASS
        res.append((lvl, "git branch", f"{branch}: {behind} behind / {ahead} ahead of upstream (as of last fetch)"))
    else:
        res.append((PASS, "git branch", f"{branch} (no upstream)"))
    _, merged, _ = _run(["git", "-C", str(REPO), "branch", "--merged", "main", "--format=%(refname:short)"])
    stale = [b for b in merged.splitlines() if b and b not in ("main", branch)]
    if stale:
        res.append((WARN, "merged branches", f"{len(stale)} local branch(es) already in main: {', '.join(stale[:5])}"))
    return res


def check_docker(ctx):
    rc, _, err = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15)
    if rc != 0:
        return [(FAIL, "docker", f"daemon not reachable — start Docker Desktop ({err[:120]})")]
    res = []
    rc, out, _ = _run(["docker", "inspect", CONTAINER])
    if rc != 0:
        return [(FAIL, "container", f"{CONTAINER} does not exist — docker compose up -d")]
    info = json.loads(out)[0]
    state = info["State"]
    health = (state.get("Health") or {}).get("Status", "none")
    if state.get("Running") and health == "healthy":
        res.append((PASS, "container", f"{CONTAINER} running, healthy"))
    else:
        res.append((FAIL, "container", f"{CONTAINER} {state.get('Status')} (health={health}, exit={state.get('ExitCode')}) — docker compose up -d"))
    outside = bind_sources_outside(info.get("Mounts", []), REPO)
    res.append((FAIL, "container mounts", f"bound OUTSIDE this repo (moved?): {outside} — docker compose up -d recreates it")
               if outside else (PASS, "container mounts", "all bind mounts under this repo"))
    rc, out, _ = _run(["docker", "compose", "config", "--format", "json"], cwd=str(REPO))
    if rc == 0:
        cfg = json.loads(out)
        want = cfg["volumes"]["postgres_data"]["name"]
        have = [m.get("Name") for m in info.get("Mounts", []) if m.get("Type") == "volume"]
        res.append((PASS, "data volume", want) if want in have else
                   (FAIL, "data volume", f"container uses {have}, compose expects {want}"))
    return res


def check_databases(ctx):
    res = []
    if VENV_PY.exists():
        rc, out, err = _run([str(VENV_PY), str(REPO / "infrastructure/database/migrations/migrate.py"), "status"], cwd=str(REPO))
        st = parse_migrate_status(out)
        if st is None:
            res.append((FAIL, "LCT migrations", f"migrate.py status unreadable: {(err or out)[-200:]}"))
        elif st["pending"] or st["drift"] or st["orphans"]:
            res.append((FAIL, "LCT migrations", f"{st}"))
        else:
            res.append((PASS, "LCT migrations", f"{st['applied']} applied, 0 pending/drift/orphans"))
    # Non-empty, not just reachable: an empty volume (renamed project, new machine) looks "up" but is blank.
    for db, table in (("learning_connection_time", "districts"), ("governance", "label"), ("governance", "handoff")):
        rc, out, err = _psql(db, f"SELECT COUNT(*) FROM {table}")
        if rc != 0:
            res.append((FAIL, f"{db}.{table}", f"unreadable: {err[:160]}"))
        elif out == "0":
            res.append((FAIL, f"{db}.{table}", "EMPTY — wrong/new volume? see GETTING_STARTED 'Moving the project'"))
        else:
            res.append((PASS, f"{db}.{table}", f"{int(out):,} rows"))
    return res


def check_data(ctx):
    res = []
    data_root = ctx.get("data_root") or (REPO / "data")
    if not data_root.is_dir():
        return [(FAIL, "DATA_ROOT", f"{data_root} missing (drive not mounted? LCT_DATA_ROOT wrong?)")]
    free_gb = shutil.disk_usage(data_root).free / 1e9
    res.append((WARN if free_gb < MIN_FREE_GB else PASS, "DATA_ROOT", f"{data_root} ({free_gb:,.0f} GB free)"))
    missing = [f for f in REQUIRED_UNTRACKED if not (REPO / f).exists()]
    res.append((FAIL, "untracked essentials", f"missing {missing} — gitignored, copy them from the old machine")
               if missing else (PASS, "untracked essentials", ", ".join(REQUIRED_UNTRACKED)))
    backups = data_root / "backups"
    age = snapshot_age_days([p.name for p in backups.glob("snapshot-*")] if backups.is_dir() else [],
                            datetime.now(timezone.utc))
    if age is None:
        res.append((WARN, "DB snapshot", "none — python3 -m infrastructure.database.snapshot export --verify"))
    else:
        res.append((WARN if age > SNAPSHOT_MAX_AGE_DAYS else PASS, "DB snapshot", f"newest is {age} day(s) old"))
    return res


def check_toolchain(ctx):
    res = []
    missing = [t for t in STAGE4_TOOLS if not shutil.which(t)]
    res.append((FAIL, "stage-4 tools", f"missing {missing} — brew install poppler tesseract ghostscript")
               if missing else (PASS, "stage-4 tools", ", ".join(STAGE4_TOOLS)))
    scraper = REPO / "infrastructure" / "scraper"
    if not (scraper / "node_modules").is_dir():
        res.append((FAIL, "node_modules", "missing — cd infrastructure/scraper && npm ci"))
        return res
    cmd = ["node", "-e", "const p=require('playwright').chromium.executablePath();"
           "console.log(require('fs').existsSync(p)?'ok':'missing '+p)"]
    rc, out, err = _run(cmd, cwd=str(scraper))
    res.append((PASS, "playwright browser", "chromium installed") if out == "ok" else
               (FAIL, "playwright browser", f"{out or err[:160]} — npx playwright install chromium"))
    return res


def check_claude_memory(ctx):
    base = Path.home() / ".claude" / "projects"
    here = base / claude_project_key(REPO) / "memory"
    have = {p.name for p in here.glob("*.md")} if here.is_dir() else set()
    res = [(PASS, "claude memory", f"{len(have)} file(s) for this path") if have else
           (WARN, "claude memory", "none for this path")]
    # A memory dir for the same folder name under ANOTHER path = memories orphaned by a move.
    suffix = "-" + claude_project_key(Path(REPO.name)).lstrip("-")
    for other in base.glob("*" + suffix) if base.is_dir() else []:
        if other.name == claude_project_key(REPO) or not (other / "memory").is_dir():
            continue
        orphaned = {p.name for p in (other / "memory").glob("*.md")} - have
        if orphaned:
            res.append((WARN, "claude memory", f"{len(orphaned)} memory file(s) only under old key {other.name} — copy them here"))
    return res


def format_catalog_check(report: dict) -> tuple:
    """Turn a `model_catalog.check_catalog_health()` report into one doctor (level, name, detail) tuple.
    Always PASS or WARN — never FAIL — so an offline check or a catalog finding never breaks doctor."""
    status = report.get("status")
    if status != "checked":
        return (WARN, "model catalog", f"skipped ({status or 'unknown'})")
    issues = list(report.get("blocking") or []) + list(report.get("warnings") or [])
    if issues:
        shown = "; ".join(f.get("message", str(f)) for f in issues[:5])
        extra = f" (+{len(issues) - 5} more)" if len(issues) > 5 else ""
        return (WARN, "model catalog", f"{len(issues)} finding(s): {shown}{extra}")
    n_models = len(report.get("models") or {})
    return (PASS, "model catalog", f"{n_models} active model(s) healthy")


def check_catalog(ctx):
    if not VENV_PY.exists():
        return [(WARN, "model catalog", "skipped (venv missing)")]
    code = (
        "import json; from infrastructure.acquisition.common import model_catalog as mc; "
        f"print(json.dumps(mc.check_catalog_health(timeout={CATALOG_TIMEOUT_S})))"
    )
    rc, out, err = _run([str(VENV_PY), "-c", code], cwd=str(REPO), timeout=CATALOG_TIMEOUT_S + 5)
    if rc != 0:
        return [(WARN, "model catalog", f"skipped ({(err or out or 'error')[:160]})")]
    try:
        report = json.loads(out)
    except json.JSONDecodeError as e:
        return [(WARN, "model catalog", f"skipped (unreadable output: {e})")]
    return [format_catalog_check(report)]


CHECKS = (("environment", check_venv), ("git", check_git), ("services", check_docker),
          ("databases", check_databases), ("data", check_data), ("toolchain", check_toolchain),
          ("catalog", check_catalog), ("claude", check_claude_memory))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Project health check (#1117).")
    ap.add_argument("--quiet", action="store_true", help="print only WARN/FAIL lines and the summary")
    a = ap.parse_args(argv)
    ctx, tally = {}, {PASS: 0, WARN: 0, FAIL: 0}
    for group, fn in CHECKS:
        try:
            results = fn(ctx)
        except Exception as e:   # a crashing check is itself a finding, and must not hide the others
            results = [(FAIL, group, f"check crashed: {type(e).__name__}: {e}")]
        shown = [r for r in results if not (a.quiet and r[0] == PASS)]
        if shown and not a.quiet:
            print(f"\n[{group}]")
        for lvl, name, detail in shown:
            print(f"  {lvl}  {name} — {detail}")
        for lvl, _, _ in results:
            tally[lvl] += 1
    verdict = "FAIL" if tally[FAIL] else ("WARN" if tally[WARN] else "HEALTHY")
    print(f"\ndoctor: {verdict} — {tally[PASS]} pass, {tally[WARN]} warn, {tally[FAIL]} fail")
    return 1 if tally[FAIL] else 0


if __name__ == "__main__":
    sys.exit(main())
