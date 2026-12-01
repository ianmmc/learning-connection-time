"""Move-the-database snapshots (#1115): export, verify, import BOTH Postgres databases.

The data lives in a Docker named volume inside Docker Desktop's VM, NOT in the repo folder, so it
does not travel when the folder moves to another machine. This is the one supported way to carry it:

    python3 -m infrastructure.database.snapshot export [--verify]   # -> data/backups/snapshot-<ts>/
    python3 -m infrastructure.database.snapshot verify <dir>        # restore into scratch DBs, compare
    python3 -m infrastructure.database.snapshot import <dir> [--replace]

A snapshot directory holds one `pg_dump -Fc` per database plus `manifest.json`: per-table EXACT row
counts, sha256 of each dump, and the server version. Verification is a function of state: a restore is
compared table-by-table against the manifest, and an empty comparison is `NOTHING MEASURED`, never a
green zero.

The client tools run INSIDE the container (they are not installed on the host — GETTING_STARTED §3a),
and the dump crosses the boundary on stdout only (`-f` would write inside the container and exit 0).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from infrastructure.utilities import source_manifest

CONTAINER = "lct_postgres"
DATABASES = ("learning_connection_time", "governance")
MANIFEST = "manifest.json"

# Exact per-table row counts for the public schema, one round trip (query_to_xml runs each COUNT).
_COUNTS_SQL = (
    "SELECT table_name, (xpath('/row/c/text()', query_to_xml(format("
    "'SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text "
    "FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
    "ORDER BY 1"
)


def _user() -> str:
    return os.environ.get("POSTGRES_USER") or "lct_user"


def _exec(args: list[str], *, stdin=None, stdout=None, check=True) -> subprocess.CompletedProcess:
    cmd = ["docker", "exec", "-i", CONTAINER, *args]
    return subprocess.run(cmd, stdin=stdin, stdout=stdout if stdout is not None else subprocess.PIPE,
                          stderr=subprocess.PIPE, check=check)


def _psql(db: str, sql: str) -> str:
    return _exec(["psql", "-U", _user(), "-d", db, "-At", "-F", "\t", "-v", "ON_ERROR_STOP=1",
                  "-c", sql]).stdout.decode()


def database_exists(db: str) -> bool:
    return _psql("postgres", f"SELECT 1 FROM pg_database WHERE datname = '{db}'").strip() == "1"


def table_counts(db: str) -> dict[str, int]:
    out = {}
    for line in _psql(db, _COUNTS_SQL).splitlines():
        name, n = line.split("\t")
        out[name] = int(n)
    return out


def compare(expected: dict[str, int], actual: dict[str, int]) -> dict:
    """Pure: the verdict for one database. MATCH only when every expected table is present with the
    same count AND no table appeared that the manifest does not know about."""
    if not expected:
        return {"verdict": "NOTHING MEASURED", "diffs": []}
    diffs = []
    for t in sorted(set(expected) | set(actual)):
        e, a = expected.get(t), actual.get(t)
        if e != a:
            diffs.append({"table": t, "expected": e, "actual": a})
    return {"verdict": "MATCH" if not diffs else "MISMATCH", "diffs": diffs}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def default_out_dir() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return source_manifest.base_dir("data/backups") / f"snapshot-{stamp}"


def export(out_dir: Path | None = None, dbs=DATABASES) -> Path:
    out = Path(out_dir) if out_dir else default_out_dir()
    out.mkdir(parents=True, exist_ok=False)
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(),
                "server_version": _psql("postgres", "SHOW server_version").strip(),
                "databases": {}}
    for db in dbs:
        counts = table_counts(db)            # counted BEFORE the dump; a concurrent write shows as MISMATCH
        dump = out / f"{db}.dump"
        with open(dump, "wb") as fh:
            _exec(["pg_dump", "-U", _user(), "-d", db, "-Fc"], stdout=fh)
        if dump.stat().st_size == 0:
            raise RuntimeError(f"{db}: pg_dump produced an empty file")
        manifest["databases"][db] = {"file": dump.name, "sha256": _sha256(dump),
                                     "bytes": dump.stat().st_size, "tables": counts}
        print(f"exported {db}: {len(counts)} tables, {sum(counts.values()):,} rows, "
              f"{dump.stat().st_size / 1e6:.1f} MB")
    (out / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True))
    print(f"snapshot: {out}")
    return out


def _load_manifest(snap: Path) -> dict:
    m = json.loads((Path(snap) / MANIFEST).read_text())
    for db, spec in m["databases"].items():
        f = Path(snap) / spec["file"]
        if _sha256(f) != spec["sha256"]:
            raise RuntimeError(f"{db}: {f.name} does not match its manifest sha256 (corrupt or edited)")
    return m


def _restore(snap: Path, spec: dict, target_db: str) -> None:
    _psql("postgres", f'CREATE DATABASE "{target_db}"')
    with open(Path(snap) / spec["file"], "rb") as fh:
        _exec(["pg_restore", "-U", _user(), "-d", target_db, "--no-owner", "--exit-on-error"],
              stdin=fh, stdout=subprocess.DEVNULL)


def _drop(db: str) -> None:
    _psql("postgres", f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db}'")
    _psql("postgres", f'DROP DATABASE IF EXISTS "{db}"')


def verify(snap: Path) -> bool:
    """Restore every dump into a throwaway database, compare to the manifest, drop it. Live DBs are
    never touched."""
    m = _load_manifest(snap)
    ok = True
    for db, spec in m["databases"].items():
        scratch = f"{db}_snapverify"
        _drop(scratch)
        try:
            _restore(snap, spec, scratch)
            res = compare(spec["tables"], table_counts(scratch))
        finally:
            _drop(scratch)
        ok &= res["verdict"] == "MATCH"
        print(f"verify {db}: {res['verdict']} ({len(spec['tables'])} tables)")
        for d in res["diffs"][:20]:
            print(f"   {d['table']}: expected {d['expected']}, got {d['actual']}")
    return ok


def import_snapshot(snap: Path, *, replace: bool = False) -> bool:
    """Load a snapshot as the live databases. A database that already holds rows is refused unless
    `replace` — and even then it is exported first, so the replace is itself reversible."""
    m = _load_manifest(snap)
    occupied = [db for db in m["databases"] if database_exists(db) and sum(table_counts(db).values())]
    if occupied and not replace:
        print(f"REFUSED: {occupied} already hold rows. Re-run with --replace "
              f"(a safety snapshot of the current data is taken first).")
        return False
    if occupied:
        print("taking a safety snapshot of the current data before replacing it ...")
        export(dbs=occupied)
    ok = True
    for db, spec in m["databases"].items():
        _drop(db)          # a fresh container's schema.sql init leaves empty tables that would collide
        _restore(snap, spec, db)
        res = compare(spec["tables"], table_counts(db))
        ok &= res["verdict"] == "MATCH"
        print(f"import {db}: {res['verdict']} ({len(spec['tables'])} tables)")
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--out", type=Path)
    e.add_argument("--verify", action="store_true", help="restore-verify the snapshot right after export")
    v = sub.add_parser("verify")
    v.add_argument("snapshot", type=Path)
    i = sub.add_parser("import")
    i.add_argument("snapshot", type=Path)
    i.add_argument("--replace", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "export":
        snap = export(a.out)
        return 0 if (not a.verify or verify(snap)) else 1
    if a.cmd == "verify":
        return 0 if verify(a.snapshot) else 1
    return 0 if import_snapshot(a.snapshot, replace=a.replace) else 1


if __name__ == "__main__":
    sys.exit(main())
