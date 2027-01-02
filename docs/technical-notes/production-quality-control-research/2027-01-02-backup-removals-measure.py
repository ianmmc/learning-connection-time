"""#1439, read-only. Run with Python from anywhere in the checkout.

Inventory literal SQL mutations and ORM references for manual review, then
measure the tracked twins. Not a parser for dynamically constructed SQL.
"""
import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TABLES = ("cluster_split", "followup_flag", "state_event")
WRITES = re.compile(r"\b(insert into|update|delete from|truncate(?: table)?|drop table)"
                    rf" (?:if exists )?({'|'.join(TABLES)})\b", re.I)


def report(root):
    seen = set()
    removals = []
    for path in sorted((root / "infrastructure").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                sql = " ".join(node.value.split())
                for match in WRITES.finditer(sql):
                    seen.add(match[2].lower())
                    if match[1].lower().startswith(("delete", "drop", "truncate")):
                        removals.append(f"{path.name}:{node.lineno}")
                    print(path.relative_to(root), node.lineno, sql[match.start():][:108])
            elif isinstance(node, ast.Name) and node.id in {"ClusterSplit", "FollowupFlag", "StateEvent"}:
                print(path.relative_to(root), node.lineno, "review ORM:", node.id)
    if missing := set(TABLES) - seen:
        raise SystemExit(f"NOTHING MEASURED for {sorted(missing)} — check source paths or SQL")

    data = root / "data/acquisition"
    for name in ("stage5_review/cluster_splits", "stage5_review/followup_flags", "status/district_status"):
        path = data / f"{name}.json"
        if not path.exists():
            print(path.name, "NOTHING MEASURED — absent")
            continue
        doc = json.loads(path.read_text())
        rows = doc if isinstance(doc, list) else doc["districts"]
        print(path.name, len(rows) if rows else "NOTHING MEASURED — empty backup")
        if isinstance(rows, dict):
            events = [h for d in rows.values() for h in d["history"]]
            print("history:", len(events), "approved with actor:",
                  sum(h.get("event_type") == "approved" and bool(h.get("actor")) for h in events))
    print("VERDICT:", f"review removal sites {removals}" if removals else "no literal SQL removals")
    print("Check ORM, dynamic SQL, exporter filters and restore paths manually.")


if __name__ == "__main__":
    report(ROOT)
