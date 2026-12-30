"""DOM confounder-region detection and suppression over the Stage-3 sidecar (#1137).

Pure module (no I/O, no database, no stage5_filter imports); callers inject `count_times(text) -> int`.

Rules:
- Unit of removal is a single ITEM (one repeated sibling, or one day cell in an aligned month grid)
  that itself contains BOTH a clock time AND positive widget evidence: a relative age with a real
  time unit (minute, hour, day, week, month, year), post metadata (posted by/on, published, view
  post; never "Read More" alone), role=feed/in_feed ancestry, a split date badge inside the item,
  or a day cell inside an aligned 7-day month grid. Never a parent; never an unevidenced sibling.
- Schedule protection runs FIRST: items containing period, bell, dismissal, early release/out,
  start/end, arrival, homeroom, or school-hours wording are never removed.
- No text excision: `countable_text` returns `main_text` unchanged when nothing is removed; when
  items are removed it returns the node-joined text of remaining eligible nodes ONLY IF the page's
  node-text clock count equals its `main_text` (innerText) clock count before removal, else status
  is "ambiguous" and `main_text` is returned unchanged.
- Hidden chrome (header, footer, nav, banner, contentinfo, navigation) is excluded from both the
  hidden baseline (`hidden_before`) and hidden detection (`hidden_after`).
"""
import re

from infrastructure.acquisition.common import dom_sidecar as DS

_CHROME_LANDMARKS = frozenset({"header", "footer", "nav", "banner", "contentinfo", "navigation"})
_NOT_CONTENT = frozenset({"non-body", "replaced-content"})
_MONTH_3 = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_WEEKDAY_3 = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_STANDALONE_MONTH_RE = re.compile(
    r"^(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?$", re.I | re.ASCII)
_STANDALONE_WEEKDAY_RE = re.compile(
    r"^(sun(?:day)?|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|"
    r"thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?)\.?$", re.I | re.ASCII)
_STANDALONE_DAY_RE = re.compile(r"^([1-3]?\d)$", re.ASCII)
_REL_AGE_RE = re.compile(
    r"\b(?:\d+|a|an)\s+(?:minute|hour|day|week|month|year)s?\s+ago\b", re.I | re.ASCII)
_POST_META_RE = re.compile(r"\b(?:view post|posted (?:by|on)|published)\b", re.I | re.ASCII)
_SCHEDULE_RE = re.compile(
    r"\b(?:period|bell|dismissal|early\s+(?:release|out)|arrival|homeroom|"
    r"school[\s-]+hours|(?:start|end)\s+time|start\s*(?:/|&|and|-)\s*end|"
    r"(?:school|class|classes)\s+(?:start|end)s?)\b", re.I | re.ASCII)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _tag_of(path: str) -> str:
    return path.rsplit(">", 1)[-1].split(":", 1)[0]


def _incomplete(dom: dict) -> bool:
    return bool(dom.get("error") or dom.get("truncated") or dom.get("budget_exhausted") or "nodes" not in dom)


def _validate_dom(dom: dict) -> str | None:
    for key, etype in (("nodes", dict), ("paths", str), ("hiders", dict), ("containers", dict)):
        if key in dom:
            val = dom[key]
            if not isinstance(val, list):
                return f"{key} must be list"
            if (bad := next((i for i, x in enumerate(val) if not isinstance(x, etype)), None)) is not None:
                return f"{key}[{bad}] must be {etype.__name__}"
    for i, n in enumerate(dom.get("nodes", ())):
        if not isinstance(n.get("text"), str):
            return f"nodes[{i}].text must be str"
        if n.get("landmark") is not None and not isinstance(n["landmark"], str):
            return f"nodes[{i}].landmark must be str"
    return None


def _is_content_node(n: dict, paths: list, hiders: list) -> bool:
    pidx = n.get("path")
    if n.get("option") or not _is_int(pidx) or not 0 <= pidx < len(paths):
        return False
    if (n.get("landmark") or "") in _CHROME_LANDMARKS:
        return False
    if not n.get("visible"):
        k = n.get("hidden")
        return _is_int(k) and 0 <= k < len(hiders) and hiders[k].get("how") not in _NOT_CONTENT
    return True


def _split_date_badge(nodes: list[dict]) -> tuple[int, int] | None:
    mon = day = None
    for n in nodes:
        s = n["text"].strip()
        if not s or len(s) > 12:
            continue
        if mon is None and (mm := _STANDALONE_MONTH_RE.match(s)) and mm.group(1) != "may":
            mon = _MONTH_3.get(mm.group(1)[:3].lower())
        elif day is None and (dm := _STANDALONE_DAY_RE.match(s)) and 1 <= (d := int(dm.group(1))) <= 31:
            day = d
        if mon is not None and day is not None:
            return (mon, day)
    return None


def _group_confounders(items, container_by_path, count_times, frame_idx: int, scope: str, hider_idx: int | None):
    """Detect item-level confounder regions in one (frame, scope, hider) group."""
    children: dict[str, dict[str, None]] = {}
    subtree_nodes: dict[str, list] = {}
    direct_nodes: dict[str, list] = {}
    for item in items:
        p = item[1]
        direct_nodes.setdefault(p, []).append(item)
        parts = p.split(">")
        cur = parts[0]
        subtree_nodes.setdefault(cur, []).append(item)
        for part in parts[1:]:
            parent, cur = cur, cur + ">" + part
            subtree_nodes.setdefault(cur, []).append(item)
            children.setdefault(parent, {})[cur] = None

    all_paths = sorted(subtree_nodes, key=lambda p: (-p.count(">"), subtree_nodes[p][0][0]))
    all_in_feed: dict[str, bool] = {}
    for p in all_paths:
        all_in_feed[p] = (
            all(n.get("in_feed") for _, _, n in direct_nodes.get(p, ()))
            and all(all_in_feed[c] for c in children.get(p, ()))
        )

    suppressed: dict[str, dict] = {}
    suppressed_ids: set[int] = set()

    def _active_nodes(p: str) -> list[dict]:
        return [n for idx, _, n in subtree_nodes[p] if idx not in suppressed_ids]

    def _try_record(p: str, kind: str, reason: str, text: str | None = None) -> None:
        if p in suppressed:
            return
        if text is None:
            text = "\n".join(n["text"] for n in _active_nodes(p))
        if not text or _SCHEDULE_RE.search(text):
            return
        if (n_times := count_times(text)) > 0:
            suppressed[p] = {
                "frame": frame_idx, "scope": scope, "hider": hider_idx, "path": p,
                "kind": kind, "reason": reason, "n_times": n_times, "_order": subtree_nodes[p][0][0],
            }
            suppressed_ids.update(idx for idx, _, _ in subtree_nodes[p])

    def _row_children(p: str) -> list[str]:
        direct = list(children.get(p, ()))
        if _tag_of(p) != "table":
            return direct
        return [r for c in direct for r in (children.get(c, ()) if _tag_of(c) in ("thead", "tbody", "tfoot") else (c,))]

    def _weekday_header_row(row: str) -> bool:
        cells = list(children.get(row, ()))
        if len(cells) != 7 or len({_tag_of(c) for c in cells}) != 1:
            return False
        wds: set[int] = set()
        for c in cells:
            texts = [n["text"].strip() for n in _active_nodes(c) if n["text"].strip()]
            if len(texts) != 1 or len(texts[0]) > 12 or not _STANDALONE_WEEKDAY_RE.match(texts[0]):
                return False
            wds.add(_WEEKDAY_3[texts[0][:3].lower()])
        return len(wds) == 7

    def _day_row_cells(row: str) -> list[tuple[str, int]]:
        cells = list(children.get(row, ()))
        if not 4 <= len(cells) <= 7 or len({_tag_of(c) for c in cells}) != 1:
            return []
        found = []
        for c in cells:
            d = next((int(s) for n in _active_nodes(c)
                      if len(s := n["text"].strip()) <= 2 and _STANDALONE_DAY_RE.match(s) and 1 <= int(s) <= 31), None)
            if d is not None:
                found.append((c, d))
        return found if len(found) >= 4 else []

    for p in all_paths:
        cmeta = container_by_path.get(p, {})
        parent_p = p.rsplit(">", 1)[0] if ">" in p else ""

        # Rule 1: Explicit role=feed / in_feed ancestry (item-level, never parent).
        if cmeta.get("role") == "feed" or (all_in_feed[p] and not all_in_feed.get(parent_p, False)):
            cur = p
            while not direct_nodes.get(cur) and len(children.get(cur, ())) == 1 and container_by_path.get(cur, {}).get("role") != "feed":
                cur = next(iter(children[cur]))
            ch = list(children.get(cur, ()))
            is_box = container_by_path.get(cur, {}).get("role") == "feed" or (
                _tag_of(cur) != "article" and len(ch) >= 2 and all(_tag_of(c) in ("article", "div", "li", "section") for c in ch)
            )
            for t in (ch if is_box and ch and not direct_nodes.get(cur) else [cur]):
                _try_record(t, "feed", "item in role=feed")
            continue

        # Rule 2: Day cells inside an aligned 7-weekday month grid (never the grid parent).
        rows = [r for r in _row_children(p) if r not in suppressed]
        if len(rows) >= 3 and (hset := {r for r in rows if _weekday_header_row(r)}):
            day_rows = [dc for r in rows if r not in hset and (dc := _day_row_cells(r))]
            grid_days = {d for dc in day_rows for _, d in dc}
            if len(day_rows) >= 2 and len(grid_days) >= 10:
                reason = f"calendar grid day cell ({len(grid_days)} day cells)"
                for cell, _ in (x for dc in day_rows for x in dc):
                    _try_record(cell, "calendar", reason)
                continue

        # Rules 3 & 4: Same-tag repeated siblings (>= 3), item-level removal only.
        by_tag: dict[str, list[str]] = {}
        for c in children.get(p, ()):
            if c not in suppressed:
                by_tag.setdefault(_tag_of(c), []).append(c)

        for group in by_tag.values():
            if len(group) < 3:
                continue
            item_nodes = [_active_nodes(c) for c in group]
            item_joined = ["\n".join(n["text"] for n in inodes) for inodes in item_nodes]

            age_hits = [bool(_REL_AGE_RE.search(jt)) for jt in item_joined]
            feed_items = [(c, jt) for c, a, jt in zip(group, age_hits, item_joined) if a or _POST_META_RE.search(jt)]
            if len(feed_items) >= 3:
                reason = f"feed item with {'relative age' if any(age_hits) else 'post metadata'}"
                for c, jt in feed_items:
                    _try_record(c, "feed", reason, jt)
                continue

            badges = [_split_date_badge(inodes) for inodes in item_nodes]
            badge_items = [(c, jt) for c, b, jt in zip(group, badges, item_joined) if b is not None]
            distinct_dates = {b for b in badges if b is not None}
            if len(badge_items) >= 3 and len(distinct_dates) >= 2:
                reason = f"event item with split date badge ({len(distinct_dates)} distinct dates)"
                for c, jt in badge_items:
                    _try_record(c, "calendar", reason, jt)

    for sp in list(suppressed):
        anc = sp.rsplit(">", 1)[0] if ">" in sp else ""
        while anc:
            if anc in suppressed:
                del suppressed[sp]
                break
            anc = anc.rsplit(">", 1)[0] if ">" in anc else ""

    ordered = sorted(suppressed.values(), key=lambda r: r["_order"])
    return [{k: v for k, v in r.items() if k != "_order"} for r in ordered], suppressed_ids


def _dom_confounders(dom: dict, count_times, frame_idx: int):
    paths, hiders = dom.get("paths") or [], dom.get("hiders") or []
    container_by_path = {
        paths[c["path"]]: c for c in (dom.get("containers") or [])
        if _is_int(c.get("path")) and 0 <= c["path"] < len(paths)
    }
    groups: dict[tuple[str, int | None], list] = {}
    for idx, n in enumerate(dom.get("nodes") or []):
        if _is_content_node(n, paths, hiders):
            key = ("visible", None) if n.get("visible") else ("hidden", n["hidden"])
            groups.setdefault(key, []).append((idx, paths[n["path"]], n))
    regions, sup_ids = [], set()
    for (scope, hider_idx), items in groups.items():
        regs, sids = _group_confounders(items, container_by_path, count_times, frame_idx, scope, hider_idx)
        regions.extend(regs)
        sup_ids.update(sids)
    return regions, sup_ids


def _visible_eligible_nodes(dom: dict) -> list[tuple[int, str]]:
    """Visible non-chrome main-frame nodes plus non-chrome <option> nodes carried in innerText."""
    paths, hiders, out = dom.get("paths") or [], dom.get("hiders") or [], []
    for idx, n in enumerate(dom.get("nodes") or []):
        pidx = n.get("path")
        if not _is_int(pidx) or not 0 <= pidx < len(paths) or (n.get("landmark") or "") in _CHROME_LANDMARKS:
            continue
        if n.get("visible"):
            out.append((idx, n["text"]))
        elif n.get("option"):
            k = n.get("hidden")
            if k is None or (_is_int(k) and 0 <= k < len(hiders) and hiders[k].get("how") not in _NOT_CONTENT):
                out.append((idx, n["text"]))
    return out


def _hidden_text(frame_doms: list[tuple[int, dict]], sup_by_frame: dict[int, set[int]], count_times) -> str:
    """Non-chrome hidden panel text (#685) with suppressed node indices omitted."""
    groups: dict[tuple[int, int], list[str]] = {}
    for fi, dom in frame_doms:
        paths, hiders, sup = dom.get("paths") or [], dom.get("hiders") or [], sup_by_frame.get(fi, ())
        for idx, n in enumerate(dom.get("nodes") or []):
            if idx not in sup and _is_content_node(n, paths, hiders) and not n.get("visible"):
                groups.setdefault((fi, n["hidden"]), []).append(n["text"])
    return "\n\n".join(t for v in groups.values() if count_times(t := "\n".join(v)) > 0)


def measure(sc: dict, count_times) -> dict:
    """Single-pass measurement returning {status, reason, regions, visible_before, visible_after,
    hidden_before, hidden_after, visible_text, hidden_text}. Status is one of "ok", "incomplete",
    "ambiguous", "absent", "invalid". Never raises on malformed nested shapes.

    Visible text is never excised: when items are removed, `visible_text` is the node-joined text of
    remaining eligible nodes ONLY IF node-text clock count equals `main_text` (innerText) clock count
    before removal; otherwise status is "ambiguous" and `main_text` is returned unchanged. Hidden
    chrome (header/footer/nav) is excluded from both `hidden_before` and `hidden_after`.
    """
    def _res(status, reason="", regions=None, vb=None, va=None, hb=None, ha=None, vt=None, ht=None):
        return {"status": status, "reason": reason, "regions": [] if regions is None else regions,
                "visible_before": vb, "visible_after": va, "hidden_before": hb, "hidden_after": ha,
                "visible_text": vt, "hidden_text": ht}

    if not isinstance(sc, dict):
        return _res("invalid", "sidecar must be dict")
    if sc.get("status") == "absent":
        return _res("absent", str(sc.get("reason") or "absent"))
    if not DS.is_present(sc):
        return _res("invalid", f"unexpected status {sc.get('status')!r}")

    mf = sc.get("main_frame")
    if not isinstance(mf, dict):
        return _res("invalid", "main_frame must be dict")
    if "main" in mf and not isinstance(mf["main"], str):
        return _res("invalid", "main_frame.main must be str")
    raw_main = mf.get("main", "")
    if _incomplete(mf):
        return _res("incomplete", "main_frame incomplete", vt=raw_main)
    if err := _validate_dom(mf):
        return _res("invalid", f"main_frame.{err}")

    frames = sc.get("frames", [])
    if not isinstance(frames, list):
        return _res("invalid", "frames must be list")

    frame_doms: list[tuple[int, dict]] = [(0, mf)]
    for fi, f in enumerate(frames, start=1):
        if not isinstance(f, dict):
            return _res("invalid", f"frames[{fi - 1}] must be dict")
        if f.get("absent"):
            return _res("incomplete", f"frame {fi} absent: {f['absent']}", vt=raw_main)
        dom = f.get("dom")
        if not isinstance(dom, dict):
            return _res("invalid", f"frames[{fi - 1}].dom must be dict")
        if dom.get("skipped") == "cross_origin":
            continue
        if _incomplete(dom):
            return _res("incomplete", f"frame {fi} incomplete", vt=raw_main)
        if err := _validate_dom(dom):
            return _res("invalid", f"frames[{fi - 1}].dom.{err}")
        frame_doms.append((fi, dom))

    regions, sup_by_frame = [], {}
    for fi, dom in frame_doms:
        regs, sids = _dom_confounders(dom, count_times, fi)
        regions.extend(regs)
        sup_by_frame[fi] = sids

    vis_before = count_times(raw_main)
    status, reason, vis_text, vis_after = "ok", "", raw_main, vis_before
    if any(r["frame"] == 0 and r["scope"] == "visible" for r in regions):
        elig = _visible_eligible_nodes(mf)
        node_before = count_times("\n".join(t for _, t in elig))
        if node_before != vis_before:
            status, reason = "ambiguous", f"innerText={vis_before} != nodeText={node_before}"
        else:
            cand = "\n".join(t for idx, t in elig if idx not in sup_by_frame[0])
            cand_times = count_times(cand)
            if cand_times > vis_before:
                status, reason = "ambiguous", f"after={cand_times} > before={vis_before}"
            else:
                vis_text, vis_after = cand, cand_times

    hid_before_text = _hidden_text(frame_doms, {}, count_times)
    hid_after_text = _hidden_text(frame_doms, sup_by_frame, count_times)
    return _res(status, reason, regions, vis_before, vis_after,
                count_times(hid_before_text), count_times(hid_after_text), vis_text, hid_after_text)


def confounder_regions(sc: dict, count_times):
    """Thin wrapper over `measure`: detected regions or None when absent/invalid/incomplete."""
    m = measure(sc, count_times)
    return m["regions"] if m["status"] in ("ok", "ambiguous") else None


def countable_text(sc: dict, count_times):
    """Thin wrapper over `measure`: main-frame visible text, unchanged when nothing is removed,
    incomplete, or ambiguous (node-text clock count != innerText clock count before removal)."""
    return measure(sc, count_times)["visible_text"]


def countable_hidden_text(sc: dict, count_times):
    """Thin wrapper over `measure`: non-chrome hidden text with confounder items removed,
    or None when absent/invalid/incomplete. Excludes hidden chrome (header/footer/nav)."""
    m = measure(sc, count_times)
    return m["hidden_text"] if m["status"] in ("ok", "ambiguous") else None
