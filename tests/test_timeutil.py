"""Tests for common/timeutil.hhmm_to_min hardening (#1349).

Valid 24-hour HH:MM / H:MM inputs (with optional surrounding whitespace) parse unchanged;
AM/PM or other suffixes, out-of-range hours (>23) or minutes (>59), and malformed strings
return None. Downstream callers treat None via their existing conventions (dropped row in
normalize_row / consensus_school_facts, (None, 'unparseable') in gross_from_times).
"""
import pytest

from infrastructure.acquisition.common.timeutil import hhmm_to_min
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG


HHMM_CASES = [
    # --- valid 24-hour HH:MM / H:MM (unchanged) ---
    ("00:00", 0),
    ("0:00", 0),
    ("00:01", 1),
    ("00:59", 59),
    ("01:00", 60),
    ("1:00", 60),
    ("06:59", 419),
    ("7:00", 420),
    ("07:05", 425),
    ("07:30", 450),
    ("07:40", 460),
    ("7:40", 460),
    ("08:00", 480),
    ("8:00", 480),
    ("08:15", 495),
    ("09:59", 599),
    ("10:00", 600),
    ("12:00", 720),
    ("12:30", 750),
    ("13:00", 780),
    ("14:45", 885),
    ("15:00", 900),
    ("15:25", 925),
    ("15:30", 930),
    ("17:30", 1050),
    ("18:59", 1139),
    ("20:05", 1205),
    ("23:00", 1380),
    ("23:59", 1439),
    # --- valid with surrounding whitespace (unchanged) ---
    (" 08:00", 480),
    ("08:00 ", 480),
    ("  08:15  ", 495),
    ("\t7:45\n", 465),
    (" 00:00 ", 0),
    (" 23:59 ", 1439),
    # --- invalid: AM/PM suffixes (#1349) ---
    ("1:00 PM", None),
    ("1:00PM", None),
    ("1:00 pm", None),
    ("1:00 p.m.", None),
    ("5:30 PM", None),
    ("8:00 AM", None),
    ("08:00 AM", None),
    ("08:00am", None),
    ("08:00 a.m.", None),
    ("3:00 PM", None),
    ("12:00 PM", None),
    ("12:00 AM", None),
    ("3pm", None),
    ("8am", None),
    # --- invalid: other suffixes / extra tokens ---
    ("08:00:00", 480),
    ("8:15:30", 495),
    (" 15:00:59 ", 900),
    ("08:15:60", None),
    ("08:15:0", None),
    ("08:15:00 AM", None),
    ("08:15:00:00", None),
    ("08:00 EST", None),
    ("08:00-15:00", None),
    ("08:00 approx", None),
    ("08:005", None),
    ("08:00.", None),
    ("about 08:00", None),
    ("08:00 15:00", None),
    # --- invalid: out-of-range hours (#1349) ---
    ("24:00", None),
    ("24:01", None),
    ("25:00", None),
    ("31:00", None),
    ("99:00", None),
    ("-1:00", None),
    ("-08:00", None),
    ("+08:00", None),
    ("008:00", None),
    ("100:00", None),
    # --- invalid: out-of-range minutes (#1349) ---
    ("08:60", None),
    ("08:75", None),
    ("08:99", None),
    ("00:60", None),
    ("23:60", None),
    # --- invalid: absent / malformed / non-ASCII digits ---
    (None, None),
    ("", None),
    ("   ", None),
    ("garbage", None),
    ("8:5", None),
    ("08:5", None),
    ("8", None),
    (":30", None),
    ("08:", None),
    ("08.00", None),
    ("08 : 00", None),
    ("\u0660\u0668:\u0660\u0660", None),
]


def test_hhmm_table_has_at_least_60_cases():
    assert len(HHMM_CASES) >= 60


@pytest.mark.parametrize("raw,expected", HHMM_CASES)
def test_hhmm_to_min_table(raw, expected):
    assert hhmm_to_min(raw) == expected


@pytest.mark.parametrize("start,end", [
    ("1:00 PM", "5:30 PM"),
    ("8:00 AM", "3:00 PM"),
    ("08:75", "15:00"),
    ("25:00", "31:00"),
    ("08:00", "24:00"),
])
def test_gross_from_times_rejects_1349_inputs_as_unparseable(start, end):
    assert AGG.gross_from_times(start, end) == (None, "unparseable")


@pytest.mark.parametrize("start,end", [
    ("1:00 PM", "5:30 PM"),
    ("08:75", "15:00"),
    ("25:00", "31:00"),
])
def test_normalize_row_drops_1349_invalid_times(start, end):
    row = {"grade_level": "elementary", "school_name": "Lincoln Elementary",
           "start_time": start, "end_time": end}
    assert AGG.normalize_row(row) is None
    accepted, unresolved = AGG.consensus_school_facts({"m1": [row], "m2": [row]})
    assert accepted == [] and unresolved == []
