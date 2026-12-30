"""#1137 DOM confounder-region detection and suppression (DB-free)."""
import gzip
import importlib.util
import json
import time
from pathlib import Path

import pytest

from infrastructure.acquisition.common import dom_regions as DR
from infrastructure.acquisition.common import dom_sidecar as DS
from infrastructure.acquisition.stage5_filter import build_signals as BS

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dom_sidecar"
MEASURE_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "docs" / "technical-notes" / "production-quality-control-research"
    / "2026-12-28-dom-suppression-measure.py"
)


def _load_measure_script():
    spec = importlib.util.spec_from_file_location("dom_suppression_measure", MEASURE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _count_times(text: str) -> int:
    return len(BS.time_positions(text or ""))


def _make_frame(node_specs, *, main_text=None, containers=(), hiders=(),
                truncated=False, containers_truncated=False, budget_exhausted=False):
    paths: list[str] = []
    path_idx: dict[str, int] = {}

    def pid(p: str) -> int:
        if p not in path_idx:
            path_idx[p] = len(paths)
            paths.append(p)
        return path_idx[p]

    nodes = []
    vis_texts = []
    for path, text, kw in node_specs:
        o = {
            "text": text,
            "path": pid(path),
            "landmark": kw.get("landmark", "main"),
            "visible": kw.get("visible", True),
            "font_px": 16,
            "font_weight": 400,
            "y": 100 if kw.get("visible", True) else None,
        }
        for opt in ("hidden", "option", "in_time", "in_article", "in_feed", "container"):
            if opt in kw:
                o[opt] = kw[opt]
        nodes.append(o)
        if o["visible"] and o["landmark"] not in ("header", "footer", "nav"):
            vis_texts.append(text)

    built_containers = []
    for c in containers:
        built_containers.append({
            "path": pid(c["path"]),
            "item_tag": c.get("item_tag", "div"),
            "repeated": c.get("repeated", 3),
            "has_time": c.get("has_time", False),
            "has_article": c.get("has_article", False),
            "role": c.get("role", ""),
            "iframe_hosts": [],
            "link_density": c.get("link_density", 0.0),
        })

    if main_text is None:
        main_text = "\n".join(vis_texts)

    return {
        "full": main_text,
        "main": main_text,
        "header": "",
        "footer": "",
        "nav": "",
        "paths": paths,
        "hiders": list(hiders),
        "nodes": nodes,
        "containers": built_containers,
        "iframes": [],
        "truncated": truncated,
        "containers_truncated": containers_truncated,
        "budget_exhausted": budget_exhausted,
    }


def _make_sidecar(node_specs, *, main_text=None, containers=(), hiders=(), frames=(),
                  truncated=False, containers_truncated=False, budget_exhausted=False):
    return {
        "schema": "dom_sidecar",
        "version": DS.VERSION,
        "url": None,
        "text_phase": "final",
        "status": "ok",
        "main_frame": _make_frame(
            node_specs, main_text=main_text, containers=containers, hiders=hiders,
            truncated=truncated, containers_truncated=containers_truncated,
            budget_exhausted=budget_exhausted,
        ),
        "frames": list(frames),
    }


def _write_sidecar(rec_dir: Path, doc: dict) -> None:
    rec_dir.mkdir(parents=True, exist_ok=True)
    with gzip.open(rec_dir / DS.SIDECAR_FILE, "wt", encoding="utf-8") as f:
        json.dump(doc, f)


def test_absent_sidecar_returns_absent_and_none_wrappers(tmp_path):
    sc = DS.load(tmp_path)
    m = DR.measure(sc, _count_times)
    assert m["status"] == "absent"
    assert DR.confounder_regions(sc, _count_times) is None
    assert DR.countable_text(sc, _count_times) is None
    assert DR.countable_hidden_text(sc, _count_times) is None


def test_bell_page_keeps_every_time_and_main_text_byte_for_byte():
    raw_main = (
        "Bell Schedule 2025-2026\n\n"
        "Monday - Thursday\n"
        "First Bell @ 8:05 a.m.\n"
        "Period 1: 8:10 - 9:30 a.m.\n"
        "Period 2: 9:35 - 10:45 a.m.\n"
        "Lunch: 10:50 - 11:20 a.m.\n"
        "Period 3: 11:25 - 12:45 p.m.\n"
        "Period 4: 12:50 - 2:10 p.m.\n"
        "Dismissal: 3:15 p.m.\n\n"
        "Friday (Early Out)\n"
        "Period 1: 8:10 - 8:45 a.m.\n"
        "Dismissal: 12:15 p.m."
    )
    base = "html:1>body:1>main:1>div:1"
    nodes = [
        (f"{base}>h1:1", "Bell Schedule 2025-2026", {}),
        (f"{base}>p:1>strong:1", "Monday - Thursday", {}),
        (f"{base}>p:1", "First Bell @ 8:05 a.m.", {}),
        (f"{base}>p:2", "Period 1: 8:10 - 9:30 a.m.", {}),
        (f"{base}>p:3", "Period 2: 9:35 - 10:45 a.m.", {}),
        (f"{base}>p:4", "Lunch: 10:50 - 11:20 a.m.", {}),
        (f"{base}>p:5", "Period 3: 11:25 - 12:45 p.m.", {}),
        (f"{base}>p:6", "Period 4: 12:50 - 2:10 p.m.", {}),
        (f"{base}>p:7", "Dismissal: 3:15 p.m.", {}),
        (f"{base}>p:8>strong:1", "Friday (Early Out)", {}),
        (f"{base}>p:9", "Period 1: 8:10 - 8:45 a.m.", {}),
        (f"{base}>p:10", "Dismissal: 12:15 p.m.", {}),
    ]
    sc = _make_sidecar(nodes, main_text=raw_main)
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert m["regions"] == []
    assert m["visible_before"] == m["visible_after"]
    assert DR.countable_text(sc, _count_times) == raw_main
    assert DR.countable_hidden_text(sc, _count_times) == ""


def test_relative_age_feed_removes_items_not_parent():
    base = "html:1>body:1>main:1>div:1"
    nodes = [
        (f"{base}>div:1>p:1", "Game night starts at 6:00 PM in the gym.", {}),
        (f"{base}>div:1>div:2", "2 days ago, District Office", {}),
        (f"{base}>div:2>p:1", "5K fun run check-in 8:00 AM - 8:30 AM.", {}),
        (f"{base}>div:2>div:2", "5 days ago, District Office", {}),
        (f"{base}>div:3>p:1", "Parent forum from 5:30 PM to 7:00 PM.", {}),
        (f"{base}>div:3>div:2", "about 1 month ago, District Office", {}),
        (f"{base}>div:4>p:1", "Doors open at 9:00 AM for registration.", {}),
        (f"{base}>div:4>div:2", "2 months ago, District Office", {}),
    ]
    sc = _make_sidecar(nodes)
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert [r["path"] for r in m["regions"]] == [f"{base}>div:{i}" for i in range(1, 5)]
    assert sum(r["n_times"] for r in m["regions"]) == 6
    assert m["visible_before"] == 6 and m["visible_after"] == 0
    assert "6:00 PM" not in m["visible_text"]


def test_post_metadata_removes_items_but_read_more_alone_never_removes():
    base = "html:1>body:1>main:1>div:1"
    sc_meta = _make_sidecar([
        (f"{base}>article:1>p:1", "Posted by Admin: Concert at 6:00 PM.", {"in_article": True}),
        (f"{base}>article:2>p:1", "Posted on Dec 1: Board meeting at 7:00 PM.", {"in_article": True}),
        (f"{base}>article:3>p:1", "Published Dec 2: Open house 5:30 PM.", {"in_article": True}),
    ])
    m = DR.measure(sc_meta, _count_times)
    assert m["status"] == "ok" and len(m["regions"]) == 3
    assert m["visible_after"] == 0
    assert "6:00 PM" not in m["visible_text"]

    sc_rm = _make_sidecar([
        (f"{base}>article:1>p:1", "Concert at 6:00 PM.", {}),
        (f"{base}>article:1>a:1", "Read More", {}),
        (f"{base}>article:2>p:1", "Board meeting at 7:00 PM.", {}),
        (f"{base}>article:2>a:1", "Read More", {}),
        (f"{base}>article:3>p:1", "Open house 5:30 PM.", {}),
        (f"{base}>article:3>a:1", "Read More", {}),
    ])
    m_rm = DR.measure(sc_rm, _count_times)
    assert m_rm["regions"] == []
    assert m_rm["visible_text"] == DS.main_text(sc_rm)


def test_dated_event_list_with_split_badges_removes_each_item():
    base = "html:1>body:1>main:1>div:2"
    nodes = [
        (f"{base}>div:1>div:1", "Dec", {}),
        (f"{base}>div:1>div:2", "1", {}),
        (f"{base}>div:1>p:1", "8:00 AM - 3:00 PM", {}),
        (f"{base}>div:2>div:1", "Dec", {}),
        (f"{base}>div:2>div:2", "2", {}),
        (f"{base}>div:2>p:1", "4:30 PM - 6:00 PM", {}),
        (f"{base}>div:3>div:1", "Dec", {}),
        (f"{base}>div:3>div:2", "3", {}),
        (f"{base}>div:3>p:1", "7:00 PM - 9:00 PM", {}),
        (f"{base}>div:4>p:1", "Office opens 7:45 AM", {}),
    ]
    sc = _make_sidecar(nodes)
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert [r["path"] for r in m["regions"]] == [f"{base}>div:1", f"{base}>div:2", f"{base}>div:3"]
    assert m["visible_after"] == 1
    assert "Office opens 7:45 AM" in m["visible_text"]
    assert "4:30 PM" not in m["visible_text"]


def test_month_calendar_grid_removes_only_timed_day_cells():
    grid = "html:1>body:1>main:1>section:1>div:1"
    nodes = []
    for i, wd in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"), 1):
        nodes.append((f"{grid}>div:1>div:{i}", wd, {}))
    for day in range(1, 15):
        week = 2 + (day - 1) // 7
        col = 1 + (day - 1) % 7
        nodes.append((f"{grid}>div:{week}>div:{col}>span:1", str(day), {}))
        if day in (2, 5):
            nodes.append((f"{grid}>div:{week}>div:{col}>span:2", "4:15 PM Basketball Game", {}))
        if day == 9:
            nodes.append((f"{grid}>div:{week}>div:{col}>span:2", "Early release 1:15 PM", {}))
    sc = _make_sidecar(nodes)
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert len(m["regions"]) == 2
    assert m["visible_before"] == 3 and m["visible_after"] == 1
    assert "Early release 1:15 PM" in m["visible_text"]
    assert "Basketball Game" not in m["visible_text"]


def test_schedule_table_next_to_feed_on_same_page_survives():
    sched = "html:1>body:1>main:1>div:1>table:1>tbody:1"
    feed = "html:1>body:1>main:1>aside:1>div:1"
    nodes = [
        (f"{sched}>tr:1>td:1", "Period 1", {}),
        (f"{sched}>tr:1>td:2", "8:00 AM - 8:50 AM", {}),
        (f"{sched}>tr:2>td:1", "Period 2", {}),
        (f"{sched}>tr:2>td:2", "8:55 AM - 9:45 AM", {}),
        (f"{sched}>tr:3>td:1", "Period 3", {}),
        (f"{sched}>tr:3>td:2", "9:50 AM - 10:40 AM", {}),
        (f"{sched}>tr:4>td:1", "Dismissal", {}),
        (f"{sched}>tr:4>td:2", "3:00 PM", {}),
        (f"{feed}>div:1>p:1", "PTA meeting 6:00 PM", {}),
        (f"{feed}>div:1>span:1", "3 days ago", {}),
        (f"{feed}>div:2>p:1", "Concert at 7:00 PM", {}),
        (f"{feed}>div:2>span:1", "1 week ago", {}),
        (f"{feed}>div:3>p:1", "Open house 5:30 PM - 7:30 PM", {}),
        (f"{feed}>div:3>span:1", "2 weeks ago", {}),
    ]
    sc = _make_sidecar(nodes)
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok" and len(m["regions"]) == 3
    assert m["visible_after"] == 7
    assert "8:00 AM - 8:50 AM" in m["visible_text"]
    assert "3:00 PM" in m["visible_text"]
    assert "6:00 PM" not in m["visible_text"]


def test_hidden_bell_panel_survives_while_hidden_event_badge_panel_is_suppressed():
    bell_tab = "html:1>body:1>main:1>div:1"
    cal_tab = "html:1>body:1>main:1>div:2"
    nodes = [
        (f"{bell_tab}>p:1", "Elementary Bell Schedule: 8:15 AM - 2:55 PM", {"visible": False, "hidden": 0}),
        (f"{cal_tab}>div:1>div:1", "Dec", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:1>div:2", "7", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:1>p:1", "4:30 PM Game", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:2>div:1", "Dec", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:2>div:2", "8", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:2>p:1", "5:30 PM Choir", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:3>div:1", "Dec", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:3>div:2", "9", {"visible": False, "hidden": 1}),
        (f"{cal_tab}>div:3>p:1", "7:00 PM Band", {"visible": False, "hidden": 1}),
    ]
    sc = _make_sidecar(nodes, main_text="Visible intro", hiders=[
        {"how": "display-none", "path": 0},
        {"how": "display-none", "path": 1},
    ])
    m = DR.measure(sc, _count_times)
    assert m["visible_text"] == "Visible intro"
    assert m["hidden_before"] == 5 and m["hidden_after"] == 2
    assert "8:15 AM - 2:55 PM" in m["hidden_text"]
    assert "4:30 PM" not in m["hidden_text"]
    assert all(r["hider"] == 1 for r in m["regions"])


def test_explicit_role_feed_removes_items_and_protects_schedule_item():
    feed = "html:1>body:1>main:1>div:1"
    nodes = [
        (f"{feed}>article:1>p:1", "Assembly at 9:00 AM", {"in_feed": True, "in_article": True}),
        (f"{feed}>article:2>p:1", "Game at 4:00 PM", {"in_feed": True, "in_article": True}),
        (f"{feed}>article:3>p:1", "Bell schedule 8:00 AM", {"in_feed": True, "in_article": True}),
    ]
    sc = _make_sidecar(nodes, containers=[{"path": feed, "role": "feed", "repeated": 3}])
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert [r["path"] for r in m["regions"]] == [f"{feed}>article:1", f"{feed}>article:2"]
    assert "Bell schedule 8:00 AM" in m["visible_text"]
    assert "Assembly at 9:00 AM" not in m["visible_text"]


def test_committed_dom_sidecar_parity_fixtures_are_untouched():
    checked = 0
    for d in sorted(FIXTURES.iterdir()):
        if not d.is_dir():
            continue
        sc = DS.load(d)
        if not DS.is_present(sc):
            continue
        checked += 1
        m = DR.measure(sc, _count_times)
        assert m["status"] == "ok" and m["regions"] == [], d.name
        assert m["visible_text"] == DS.main_text(sc), d.name
        assert m["hidden_text"] == DS.hidden_panel_text(sc, lambda t: _count_times(t) > 0), d.name
    assert checked >= 8


def test_unicode_dotted_i_and_odd_strings_never_raise():
    base = "html:1>body:1>main:1>ul:1"
    sc = _make_sidecar([
        (f"{base}>li:1", "APR\u0130L 2 8:00 am", {}),
        (f"{base}>li:2", "a", {}),
        (f"{base}>li:3", "b", {}),
    ])
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok" and m["regions"] == []
    assert m["visible_text"] == DS.main_text(sc)


# ---- Review 2 reproductions (every test asserts SURVIVING TEXT, not only count) ----


def test_review2_uppercase_strasse_and_option_duplicates_never_cut_wrong_copy():
    """Review2 Major: no span excision; Straße transform keeps schedule clock; option parity guarded."""
    # 1a: Schedule Straße 6:00 pm (uppercased in innerText) + explicit feed node 6:00 pm
    sc_str = _make_sidecar(
        [
            ("html:1>body:1>main:1>p:1", "Schedule Stra\u00dfe 6:00 pm", {}),
            ("html:1>body:1>main:1>div:1>article:1", "6:00 pm", {"in_feed": True}),
        ],
        main_text="Schedule STRASSE 6:00 pm\n\n6:00 pm",
    )
    m_str = DR.measure(sc_str, _count_times)
    assert m_str["status"] == "ok"
    assert m_str["visible_before"] == 2 and m_str["visible_after"] == 1
    assert m_str["visible_text"] == "Schedule Stra\u00dfe 6:00 pm"

    # 1b: Schedule + <option> holding 6:00 pm + feed 6:00 pm, when main_text holds only 1 copy -> ambiguous
    sc_opt_one = _make_sidecar(
        [
            ("html:1>body:1>main:1>p:1", "Schedule", {}),
            ("html:1>body:1>main:1>select:1>option:1", "6:00 pm", {"option": True, "visible": False}),
            ("html:1>body:1>main:1>div:1>article:1", "6:00 pm", {"in_feed": True}),
        ],
        main_text="Schedule\n6:00 pm",
    )
    m_opt_one = DR.measure(sc_opt_one, _count_times)
    assert m_opt_one["status"] == "ambiguous"
    assert m_opt_one["visible_before"] == 1 and m_opt_one["visible_after"] == 1
    assert m_opt_one["visible_text"] == "Schedule\n6:00 pm"

    # 1c: <option> Dismissal 6:00 pm + feed tokens Dismissal / 7:00 pm -> option label & clock survive
    sc_opt_lbl = _make_sidecar(
        [
            ("html:1>body:1>main:1>select:1>option:1", "Dismissal 6:00 pm", {"option": True, "visible": False}),
            ("html:1>body:1>main:1>div:1>article:1>span:1", "Dismissal", {"in_feed": True}),
            ("html:1>body:1>main:1>div:1>article:1>span:2", "7:00 pm", {"in_feed": True}),
        ],
        main_text="Dismissal 6:00 pm\nDismissal\n7:00 pm",
    )
    m_opt_lbl = DR.measure(sc_opt_lbl, _count_times)
    assert "Dismissal 6:00 pm" in m_opt_lbl["visible_text"]

    # 1d: <option> Dismissal 6:00 pm + non-schedule feed Concert / 7:00 pm -> option survives, feed removed
    sc_opt_ok = _make_sidecar(
        [
            ("html:1>body:1>main:1>select:1>option:1", "Dismissal 6:00 pm", {"option": True, "visible": False}),
            ("html:1>body:1>main:1>div:1>article:1>span:1", "Concert", {"in_feed": True}),
            ("html:1>body:1>main:1>div:1>article:1>span:2", "7:00 pm", {"in_feed": True}),
        ],
        main_text="Dismissal 6:00 pm\nConcert\n7:00 pm",
    )
    m_opt_ok = DR.measure(sc_opt_ok, _count_times)
    assert m_opt_ok["status"] == "ok"
    assert m_opt_ok["visible_text"] == "Dismissal 6:00 pm"

    # 1e: Split spans "8:" and "15 am" -> node-text clock count != innerText clock count -> ambiguous
    feed = "html:1>body:1>main:1>aside:1"
    sc_split = _make_sidecar(
        [
            ("html:1>body:1>main:1>p:1>span:1", "8:", {}),
            ("html:1>body:1>main:1>p:1>span:2", "15 am", {}),
            (f"{feed}>div:1", "News 6:00 pm 1 day ago", {}),
            (f"{feed}>div:2", "Update 2 days ago", {}),
            (f"{feed}>div:3", "Alert 3 days ago", {}),
        ],
        main_text="8:15 am\nNews 6:00 pm 1 day ago\nUpdate 2 days ago\nAlert 3 days ago",
    )
    m_split = DR.measure(sc_split, _count_times)
    assert m_split["status"] == "ambiguous"
    assert m_split["visible_text"] == DS.main_text(sc_split)
    assert "8:15 am" in m_split["visible_text"]


def test_review2_period_rows_survive_read_more_and_age_cues():
    """Review2 Major: schedule protection runs first; ages require real time units."""
    base = "html:1>body:1>main:1>ul:1"
    for suffix in ("Read More", "updated 1 hour ago", "2 grades ago", "ago", "changed long ago"):
        rows = [(f"{base}>li:{i}", f"Period {i} 8:00 am {suffix}", {}) for i in range(1, 4)]
        sc = _make_sidecar(rows)
        m = DR.measure(sc, _count_times)
        assert m["regions"] == [], suffix
        assert m["visible_text"] == DS.main_text(sc), suffix
        for i in range(1, 4):
            assert f"Period {i} 8:00 am {suffix}" in m["visible_text"]

    # Hidden panel with Period i 8:00 am Read More
    hid_rows = [
        (f"{base}>li:{i}", f"Period {i} 8:00 am Read More", {"visible": False, "hidden": 0})
        for i in range(1, 4)
    ]
    sc_h = _make_sidecar(hid_rows, main_text="Intro", hiders=[{"how": "display-none", "path": 0}])
    m_h = DR.measure(sc_h, _count_times)
    assert m_h["regions"] == []
    assert m_h["hidden_before"] == 3 and m_h["hidden_after"] == 3
    for i in range(1, 4):
        assert f"Period {i} 8:00 am Read More" in m_h["hidden_text"]

    # Non-period rows with bogus age units ("2 grades ago", "8:00 am ago") are not feeds
    for bogus in ("2 grades ago", "ago"):
        sc_b = _make_sidecar([(f"{base}>li:{i}", f"Row {i} 8:00 am {bogus}", {}) for i in range(1, 4)])
        m_b = DR.measure(sc_b, _count_times)
        assert m_b["regions"] == []
        assert m_b["visible_text"] == DS.main_text(sc_b)


def test_review2_untimed_grid_never_removes_unrelated_bell_or_period_row():
    """Review2 Major: calendar rule cuts only timed day cells, never parent or sibling."""
    main = "html:1>body:1>main:1"
    nodes = (
        [(f"{main}>div:1>span:{i}", wd, {}) for i, wd in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"), 1)]
        + [(f"{main}>div:2>span:{i}", str(i), {}) for i in range(1, 8)]
        + [(f"{main}>div:3>span:{i}", str(i + 7), {}) for i in range(1, 8)]
        + [(f"{main}>section:1>p:1", "Bell schedule 8:00 am", {})]
    )
    sc1 = _make_sidecar(nodes)
    m1 = DR.measure(sc1, _count_times)
    assert m1["regions"] == []
    assert m1["visible_before"] == 1 and m1["visible_after"] == 1
    assert "Bell schedule 8:00 am" in m1["visible_text"]

    tbl = f"{main}>table:1"
    tnodes = (
        [(f"{tbl}>thead:1>tr:1>th:{i}", wd, {}) for i, wd in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"), 1)]
        + [(f"{tbl}>tbody:1>tr:1>td:{i}", str(i), {}) for i in range(1, 6)]
        + [(f"{tbl}>tbody:1>tr:2>td:{i}", str(i + 5), {}) for i in range(1, 6)]
        + [(f"{tbl}>tbody:1>tr:3>td:1", "Period 1 8:00 am", {})]
    )
    sc2 = _make_sidecar(tnodes)
    m2 = DR.measure(sc2, _count_times)
    assert m2["regions"] == []
    assert m2["visible_before"] == 1 and m2["visible_after"] == 1
    assert "Period 1 8:00 am" in m2["visible_text"]


def test_review2_split_badges_and_neighboring_cues_preserve_early_release_and_dismissal():
    """Review2 Major: schedule-protected items and unevidenced siblings survive."""
    ul = "html:1>body:1>main:1>ul:1"
    sc_er = _make_sidecar([
        (f"{ul}>li:1>span:1", "Sept", {}), (f"{ul}>li:1>span:2", "1", {}), (f"{ul}>li:1>span:3", "Early release 12:30 pm", {}),
        (f"{ul}>li:2>span:1", "Sept", {}), (f"{ul}>li:2>span:2", "2", {}), (f"{ul}>li:2>span:3", "Early release 12:30 pm", {}),
        (f"{ul}>li:3>span:1", "Sept", {}), (f"{ul}>li:3>span:2", "3", {}), (f"{ul}>li:3>span:3", "Early release 12:30 pm", {}),
    ])
    m_er = DR.measure(sc_er, _count_times)
    assert m_er["regions"] == []
    assert m_er["visible_text"] == DS.main_text(sc_er)
    assert m_er["visible_text"].count("Early release 12:30 pm") == 3

    sc_dis = _make_sidecar([
        (f"{ul}>li:1>span:1", "Sept 1", {}), (f"{ul}>li:1>span:2", "All Day", {}),
        (f"{ul}>li:2>span:1", "Sept 2", {}), (f"{ul}>li:2>span:2", "All Day", {}),
        (f"{ul}>li:3>span:1", "Sept 3", {}), (f"{ul}>li:3>span:2", "Dismissal 3:00 pm", {}),
    ])
    m_dis = DR.measure(sc_dis, _count_times)
    assert m_dis["regions"] == []
    assert m_dis["visible_text"] == DS.main_text(sc_dis)
    assert "Dismissal 3:00 pm" in m_dis["visible_text"]


@pytest.mark.parametrize("child", [
    {"dom": {"error": "failed"}},
    {"absent": "failed"},
    {"dom": {"truncated": True}},
    {"dom": {"budget_exhausted": True}},
])
def test_review2_failed_or_truncated_child_frame_is_incomplete(child):
    """Review2 Major: failed/absent/truncated child frames make page incomplete."""
    sc = _make_sidecar([("html:1>body:1>main:1>p:1", "Bell 8:00 am", {})], frames=[child])
    m = DR.measure(sc, _count_times)
    assert m["status"] == "incomplete"
    assert DR.confounder_regions(sc, _count_times) is None
    assert DR.countable_text(sc, _count_times) == "Bell 8:00 am"
    assert DR.countable_hidden_text(sc, _count_times) is None


def test_review2_cross_origin_skipped_frame_is_ok_and_preserves_frame_ordinal():
    """Review2 Major + Minor: cross_origin skip does not make page incomplete; frame ordinal preserved."""
    feed = "html:1>body:1>main:1>aside:1"
    child_nodes = [
        (f"{feed}>div:1", "7:00 pm 1 day ago", {}),
        (f"{feed}>div:2", "2 days ago", {}),
        (f"{feed}>div:3", "3 days ago", {}),
    ]
    sc = _make_sidecar(
        [("html:1>body:1>main:1>p:1", "Bell 8:00 am", {})],
        frames=[
            {"url": "https://other.example/", "text": "", "dom": {"skipped": "cross_origin"}},
            {"url": "https://same.example/", "text": "", "dom": _make_frame(child_nodes)},
        ],
    )
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert len(m["regions"]) == 1
    assert m["regions"][0]["frame"] == 2
    assert m["regions"][0]["path"] == f"{feed}>div:1"
    assert m["visible_text"] == "Bell 8:00 am"


def test_review2_hidden_hider_provenance_and_hidden_chrome_excluded():
    """Review2 Minor: distinct hiders keep actual subtree paths and hider indices; hidden chrome excluded."""
    nodes = [
        ("html:1>body:1>main:1>div:1>article:1", "6:00 pm", {"visible": False, "hidden": 0, "in_feed": True}),
        ("html:1>body:1>main:1>div:2>article:1", "7:00 pm", {"visible": False, "hidden": 1, "in_feed": True}),
        ("html:1>body:1>nav:1>div:1>article:1", "5:00 pm", {"visible": False, "hidden": 2, "in_feed": True, "landmark": "nav"}),
    ]
    sc = _make_sidecar(
        nodes,
        main_text="Intro",
        hiders=[{"how": "display-none", "path": 0}, {"how": "display-none", "path": 1}, {"how": "display-none", "path": 2}],
    )
    m = DR.measure(sc, _count_times)
    assert m["status"] == "ok"
    assert m["hidden_before"] == 2 and m["hidden_after"] == 0
    assert m["hidden_text"] == ""
    assert [(r["frame"], r["scope"], r["hider"], r["path"]) for r in m["regions"]] == [
        (0, "hidden", 0, "html:1>body:1>main:1>div:1>article:1"),
        (0, "hidden", 1, "html:1>body:1>main:1>div:2>article:1"),
    ]


def test_review2_malformed_records_return_invalid_and_do_not_stop_sweep(tmp_path, capsys):
    """Review2 Moderate: malformed nested shapes give status=invalid, never raise, and script continues."""
    base = _make_sidecar([("html:1>body:1>main:1>div:1>article:1", "6:00 pm", {"in_feed": True})])

    variants = {
        "null_frames": {**base, "frames": None},
        "null_main": {**base, "main_frame": {**base["main_frame"], "main": None}},
        "null_frame_entry": {**base, "frames": [None]},
        "null_node": {**base, "main_frame": {**base["main_frame"], "nodes": [None]}},
        "null_text": {**base, "main_frame": {**base["main_frame"], "nodes": [{**base["main_frame"]["nodes"][0], "text": None}]}},
        "null_path": {**base, "main_frame": {**base["main_frame"], "paths": [None]}},
        "null_hider": {**base, "main_frame": {**base["main_frame"], "hiders": [None]}},
    }
    for name, doc in variants.items():
        m = DR.measure(doc, _count_times)
        assert m["status"] == "invalid", name
        assert DR.confounder_regions(doc, _count_times) is None
        _write_sidecar(tmp_path / name, doc)

    # Add one valid record to verify the sweep finishes and measures it
    valid = _make_sidecar([("html:1>body:1>main:1>p:1", "Bell 8:00 am", {})])
    _write_sidecar(tmp_path / "valid_bell", valid)

    mod = _load_measure_script()
    assert mod.measure_folder(tmp_path) == 0
    out = capsys.readouterr().out
    assert "ok=1" in out and "invalid=7" in out
    for name in variants:
        assert name in out
    assert "visible times: 1 -> 1" in out


def test_review2_truncated_only_folder_prints_nothing_measured(tmp_path, capsys):
    """Review2 Major: folder with only truncated/incomplete records prints NOTHING MEASURED."""
    trunc = _make_sidecar([("html:1>body:1>main:1>p:1", "Bell 8:00 am", {})], truncated=True)
    _write_sidecar(tmp_path / "only_trunc", trunc)

    mod = _load_measure_script()
    assert mod.measure_folder(tmp_path) == 0
    out = capsys.readouterr().out
    assert "NOTHING MEASURED" in out
    assert "incomplete=1" in out
    assert "visible times:" not in out


def test_review2_8000_detected_sibling_items_under_one_second():
    """Review2 Moderate + Req 6: 8,000 detected sibling items complete in under 1 second."""
    base = "html:1>body:1>main:1>ul:1"
    nodes = [(f"{base}>li:1", "Other", {})] + [
        (f"{base}>li:{i}", "8:00 am 1 day ago", {}) for i in range(2, 8002)
    ]
    sc = _make_sidecar(nodes)

    t0 = time.perf_counter()
    m = DR.measure(sc, _count_times)
    elapsed = time.perf_counter() - t0

    assert m["status"] == "ok"
    assert len(m["regions"]) == 8000
    assert m["visible_before"] == 8000 and m["visible_after"] == 0
    assert m["visible_text"] == "Other"
    assert elapsed < 1.0, f"8,000 detected sibling items took {elapsed:.3f}s (limit 1.0s)"
