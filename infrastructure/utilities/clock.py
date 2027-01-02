"""Shared by acquisition and the database writer, which cannot import one another."""
import re
from typing import Optional


def hhmm_to_min(t) -> Optional[int]:
    """Canonical 'HH:MM' (24h) → minutes-since-midnight, or None if absent/unparseable (#638).
    Tolerant of surrounding whitespace and of a trailing :SS (ignored); fullmatch + 24h range check (#1349) rejects
    AM/PM or other suffixes and out-of-range hours (>23), minutes or seconds (>59)."""
    if not t:
        return None
    m = re.fullmatch(r"\s*([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?\s*", str(t))
    if not m:
        return None
    h, mins = int(m.group(1)), int(m.group(2))
    if h > 23 or mins > 59 or int(m.group(3) or 0) > 59:
        return None
    return h * 60 + mins


def clock_minutes(field, value):
    """Distinguish a missing endpoint from a malformed one at write boundaries."""
    minutes = hhmm_to_min(value)
    if value is not None and minutes is None:
        raise ValueError(f"Invalid {field}: {value!r}; expected 24-hour H:MM or H:MM:SS")
    return minutes
