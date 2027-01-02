#!/usr/bin/env python3
"""
Calculate LCT variants for districts with granular staff data.

LCT Scopes (5 base scopes):
1. LCT-Teachers: K-12 teachers (elem + sec + kinder, NO ungraded, NO prek)
2. LCT-Core: K-12 teachers + ungraded (NO prek)
3. LCT-Instructional: core + coordinators + paraprofessionals
4. LCT-Support: instructional + counselors + psychologists + student support
5. LCT-All: all staff except Pre-K teachers

Teacher-Level Variants (3 additional):
- LCT-Teachers-Elementary: elementary + kindergarten teachers / K-5 enrollment
- LCT-Teachers-Secondary: secondary teachers / 6-12 enrollment

SPED Segmentation Variants (January 2026):
- LCT-Core-SPED: estimated SPED teachers / estimated SPED enrollment (for audit)
- LCT-Teachers-GenEd: estimated GenEd teachers / estimated GenEd enrollment
- LCT-Instructional-SPED: (SPED teachers + paras) / estimated SPED enrollment
  (Uses the applied IDEA 618 + CRDC baseline ratios — SPED_BASELINE_YEAR — to estimate the SPED/GenEd split)

State-Specific Data Integration (January 2026):
- California: Uses actual SPED self-contained enrollment from CA CDE when available
  - DATA PRECEDENCE: CA actual (2023-24) > Federal estimate (the applied baseline)
  - Applies to 990 CA districts with actual SPED environment data
  - Note: Requires CA staff data in NCES (currently unavailable for 2023-24)
  - Teacher estimates still use the federal baseline ratios

Key Decisions (December 2025):
- ALL scopes use K-12 enrollment (exclude Pre-K)
- ALL scopes exclude Pre-K teachers
- Ungraded teachers EXCLUDED from LCT-Teachers variants
- Ungraded teachers INCLUDED in other scopes

Usage:
    # Default: Blended mode - uses most recent data within REQ-026 3-year window
    python calculate_lct_variants.py [--output-dir path]

    # Target year mode: Enrollment anchored to target year, staff/bell blended
    python calculate_lct_variants.py --target-year 2023-24 [--output-dir path]

    # Scoped recompute (#628): recompute + rewrite ONLY these districts' rows (seconds, not minutes)
    python calculate_lct_variants.py --districts 0600153 3600049

    # Dry run (#628): compute + emit the report/CSVs, write NOTHING to the database
    python calculate_lct_variants.py --dry-run [--districts ...]

The FULL recompute (no --districts) rewrites the whole lct_calculations table (~17k districts, ~164k
rows) and takes a few minutes: run it BACKGROUNDED, never in a foreground command window that
SIGTERMs at 2 minutes (exit 143, no traceback — that is a timeout, not a hang).

Reference: docs/METHODOLOGY.md (scope definitions, minutes-source cascade, SPED segmentation)
"""

import argparse
import json
import math
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Iterable, Sequence

import pandas as pd

# Add project root to path
project_root = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(project_root))

# Optional: Parquet support
try:
    import pyarrow
    PARQUET_AVAILABLE = True
except ImportError:
    PARQUET_AVAILABLE = False


def get_utc_timestamp() -> str:
    """
    Generate ISO 8601 UTC timestamp for filenames.

    Format: YYYYMMDDTHHMMSSZ (filesystem-safe, sortable)
    Example: 20251227T170900Z
    """
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


from sqlalchemy import text

from infrastructure.database.connection import session_scope, get_engine
from infrastructure.utilities.frames import db_records
from infrastructure.utilities.lct_scopes import (  # noqa: F401 — re-exported names (tests, per_grade_lct_sample)
    LEVEL_SPLIT_CAVEAT,
    QUARANTINED_SCOPES,
    TEACHER_LEVEL_SCOPES,
    data_quality_notes,
    with_quarantine_token,
)
from infrastructure.database.school_year import (
    COVID_EXCLUDED_YEARS,
    SPED_BASELINE_YEAR,
    is_covid_year,
    within_blend_window,
)
from infrastructure.database.models import (
    STATUTORY_DEFAULT_MINUTES,
    District,
    BellSchedule,
    StateRequirement,
    StaffCountsEffective,
    EnrollmentByGrade,
    CalculationRun,
    CalculationMode,
    SpedEstimate,
    SpedLeaBaseline,
    SpedStateBaseline,
    CASpedDistrictEnvironments,
    LCTCalculation,
)
from infrastructure.scripts.analyze.per_grade_lct import (
    ELEM_GRADES,
    K12_GRADES,
    SEC_GRADES,
    cached_statutory,
    get_all_district_grade_minutes,
    weighted_scope_minutes,
)


# LCT scope definitions - base scopes
# QA dashboard: minimum valid_calculations/total_calculations (%) for overall_status PASS (#918).
QA_MIN_PASS_RATE = 95.0

BASE_SCOPES = [
    "teachers_only",
    "teachers_core",
    "instructional",
    "instructional_plus_support",
    "all",
]

# Teacher-level variants. #1017: CCD counts a teacher as "elementary" by state and local practice (any
# grades up to 8), so in about 22 jurisdictions the elementary numerator holds grade 6-8 teachers whose
# students sit in the 6-12 denominator. Both scopes are QUARANTINED — still computed, labelled wherever
# presented, token-stamped on every row — until the school-file band scopes replace them (#1022). The
# caveat, the token and the scope list have ONE home: infrastructure/utilities/lct_scopes.py.
# (docs/technical-notes/production-quality-control-research/2026-11-01-ccd-level-teacher-split.md)

# SPED segmentation variants (January 2026)
# core_sped: SPED teachers / SPED students (for audit/reconciliation)
# teachers_gened: GenEd teachers / GenEd students
# instructional_sped: (SPED teachers + paras) / SPED students
SPED_SCOPES = [
    "core_sped",
    "teachers_gened",
    "instructional_sped",
]


def get_statutory_minutes(session, state: str, grade_level: str) -> tuple[int, str, Optional[str]]:
    """Statutory fallback: state requirement, else the 360 default. A statutory minimum has
    no school-year identity — year is None, never a fabricated literal (issue #24)."""
    state_req = session.query(StateRequirement).filter(
        StateRequirement.state == (state or "").upper()   # canonical case (matches get_state_requirement)
    ).first()
    if state_req:
        m = state_req.get_minutes(grade_level)
        if m:
            return m, "state_requirement", None
    return STATUTORY_DEFAULT_MINUTES, "default", None   # #638: one policy home (models.py)


def get_instructional_minutes(
    session,
    district_id: str,
    state: str,
    grade_level: str = "high"
) -> tuple[int, str, Optional[str]]:
    """
    Get instructional minutes for a district.

    Priority (REQ-024):
    1. MEASURED bell schedule for requested grade level (gross bell-to-bell)
    2. Measured bell schedule for any available grade level (K-8 districts, etc.)
    3. Stage-9 statutory-fallback row stored in bell_schedules, if any
    4. State requirement (statutory fallback)
    5. Default (360 minutes)

    COVID-era bell rows (Rule #2) are never considered (issue #12). The caller enforces the
    blend window against staff/enrollment years and re-fetches statutory when a bell year
    can't form a coherent set (see calculate_all_variants).

    Basis-aware (issue #582): rows written with method='statutory_fallback' or
    minutes_basis='statutory' are NOT measured bell data — they must never be
    labeled "bell_schedule" (which the write path maps to data tier 1/2 and a
    real bell year). A stored statutory row is preferred over re-deriving from
    state_requirements only when no measured row exists, and reports as
    source='statutory_fallback' with year=None (statutory minutes carry no
    school-year identity — issue #24).

    Returns:
        Tuple of (minutes, source, year) — year is None for statutory/default.
    """
    def _is_statutory(row) -> bool:
        return row.method == 'statutory_fallback' or row.minutes_basis == 'statutory'

    stored_statutory = None

    # Try bell schedules for the requested grade level, then the fallback
    # levels (K-8 districts, etc.; priority high > middle > elementary) —
    # taking the newest MEASURED row per level, remembering the first stored
    # statutory row as a lower-priority candidate.
    levels = [grade_level] + [
        lvl for lvl in ["high", "middle", "elementary"] if lvl != grade_level
    ]
    for level in levels:
        rows = session.query(BellSchedule).filter(
            BellSchedule.district_id == district_id,
            BellSchedule.grade_level == level,
            ~BellSchedule.year.in_(COVID_EXCLUDED_YEARS),
        ).order_by(BellSchedule.year.desc()).all()
        for bell in rows:
            if not bell.instructional_minutes:
                continue
            if _is_statutory(bell):
                if stored_statutory is None:
                    stored_statutory = bell
                continue
            source = "bell_schedule" if level == grade_level else f"bell_schedule_{level}"
            return bell.instructional_minutes, source, bell.year

    if stored_statutory is not None:
        return stored_statutory.instructional_minutes, "statutory_fallback", None

    return get_statutory_minutes(session, state, grade_level)


def calculate_lct(
    instructional_minutes: int,
    staff_count: float,
    enrollment: int
) -> Optional[float]:
    """Calculate LCT value."""
    if not staff_count or staff_count <= 0:
        return None
    if not enrollment or enrollment <= 0:
        return None

    # Convert to float to handle Decimal types from database
    return (float(instructional_minutes) * float(staff_count)) / float(enrollment)


def validate_level_lct(
    lct_teachers: Optional[float],
    lct_elementary: Optional[float],
    lct_secondary: Optional[float],
    teachers_k12: Optional[float],
    teachers_elem: Optional[float],
    teachers_sec: Optional[float],
    enrollment_k12: Optional[int],
    enrollment_elem: Optional[int],
    enrollment_sec: Optional[int],
) -> tuple[bool, bool, List[str]]:
    """
    Validate level-based LCT calculations.

    Returns:
        Tuple of (elem_valid, sec_valid, notes)
    """
    notes = []
    elem_valid = True
    sec_valid = True

    # Check for impossible LCT values (> 360 minutes)
    if lct_elementary and lct_elementary > 360:
        elem_valid = False
        notes.append(f"LCT-Elementary ({lct_elementary:.1f}) exceeds 360 min")

    if lct_secondary and lct_secondary > 360:
        sec_valid = False
        notes.append(f"LCT-Secondary ({lct_secondary:.1f}) exceeds 360 min")

    # Check for mismatched teacher/enrollment (teachers but no students or vice versa)
    if teachers_elem and teachers_elem > 0 and (not enrollment_elem or enrollment_elem == 0):
        elem_valid = False
        notes.append("Elementary teachers but no elementary enrollment")

    if not teachers_elem or teachers_elem == 0:
        if enrollment_elem and enrollment_elem > 0:
            elem_valid = False
            notes.append("Elementary enrollment but no elementary teachers")

    if teachers_sec and teachers_sec > 0 and (not enrollment_sec or enrollment_sec == 0):
        sec_valid = False
        notes.append("Secondary teachers but no secondary enrollment")

    if not teachers_sec or teachers_sec == 0:
        if enrollment_sec and enrollment_sec > 0:
            sec_valid = False
            notes.append("Secondary enrollment but no secondary teachers")

    # Check for consistency: elem + sec teachers should roughly equal total
    if teachers_k12 and teachers_elem and teachers_sec:
        level_sum = float(teachers_elem or 0) + float(teachers_sec or 0)
        if level_sum > 0 and teachers_k12 > 0:
            ratio = level_sum / float(teachers_k12)
            if ratio < 0.8 or ratio > 1.2:
                notes.append(f"Teacher sum mismatch: elem+sec={level_sum:.1f} vs total={teachers_k12:.1f}")

    return elem_valid, sec_valid, notes


def get_most_recent_enrollment(session, target_year: Optional[str] = None) -> Dict[str, Any]:
    """
    Get enrollment data, preferring target_year if specified, else most recent.

    Args:
        session: Database session
        target_year: If specified, filter to this year (TARGET_YEAR mode)

    Returns:
        Dict mapping district_id to (enrollment_record, source_year)
    """
    from sqlalchemy import func

    if target_year:
        # TARGET_YEAR mode: enrollment anchored to specific year
        enrollments = session.query(EnrollmentByGrade).filter(
            EnrollmentByGrade.source_year == target_year
        ).all()
        return {e.district_id: (e, target_year) for e in enrollments}

    # BLENDED mode: get most recent enrollment per district
    # Subquery to find max year per district
    subq = session.query(
        EnrollmentByGrade.district_id,
        func.max(EnrollmentByGrade.source_year).label('max_year')
    ).filter(
        ~EnrollmentByGrade.source_year.in_(COVID_EXCLUDED_YEARS)   # Rule #2 (issue #12)
    ).group_by(EnrollmentByGrade.district_id).subquery()

    enrollments = session.query(EnrollmentByGrade).join(
        subq,
        (EnrollmentByGrade.district_id == subq.c.district_id) &
        (EnrollmentByGrade.source_year == subq.c.max_year)
    ).all()

    return {e.district_id: (e, e.source_year) for e in enrollments}


def get_most_recent_staff(session, target_year: Optional[str] = None) -> Dict[str, Any]:
    """
    Get StaffCountsEffective per district, preferring target_year if specified,
    else the most recent year that has usable data (scope_teachers_only > 0).

    staff_counts_effective is multi-year (migration 017): a district can have a
    row per effective_year, and a newer year's NCES report can come back 0/null
    (incomplete reporting) without the district actually losing its staff. Falling
    back to the next most recent non-zero year avoids silently zeroing out LCT
    for those districts (238 found on the 2024-25 import).

    Args:
        session: Database session
        target_year: If specified, filter to this year (TARGET_YEAR mode) with
            no fallback — TARGET_YEAR mode means "this year, as reported."

    Returns:
        Dict mapping district_id to (StaffCountsEffective record, effective_year)
    """
    if target_year:
        records = session.query(StaffCountsEffective).filter(
            StaffCountsEffective.effective_year == target_year
        ).all()
        return {r.district_id: (r, target_year) for r in records}

    # BLENDED mode: most recent year with scope_teachers_only > 0, else fall back
    all_records = session.query(StaffCountsEffective).all()
    by_district: Dict[str, List[StaffCountsEffective]] = {}
    for r in all_records:
        by_district.setdefault(r.district_id, []).append(r)

    result = {}
    for district_id, records in by_district.items():
        records = [r for r in records if r.effective_year not in COVID_EXCLUDED_YEARS]  # Rule #2
        if not records:
            continue
        records.sort(key=lambda r: r.effective_year, reverse=True)
        usable = next(
            (r for r in records if r.scope_teachers_only and r.scope_teachers_only > 0),
            None,
        )
        chosen = usable or records[0]
        result[district_id] = (chosen, chosen.effective_year)

    return result


def get_most_recent_sped(session, target_year: Optional[str] = None) -> Dict[str, Any]:
    """
    Get SPED estimates, preferring target_year if specified, else most recent.

    Args:
        session: Database session
        target_year: If specified, prefer this year but allow blending

    Returns:
        Dict mapping district_id to (sped_record, source_year)
    """
    from sqlalchemy import func

    if target_year:
        # First try target year
        sped_estimates = session.query(SpedEstimate).filter(
            SpedEstimate.estimate_year == target_year
        ).all()
        if sped_estimates:
            return {s.district_id: (s, target_year) for s in sped_estimates}

    # Get most recent SPED per district
    subq = session.query(
        SpedEstimate.district_id,
        func.max(SpedEstimate.estimate_year).label('max_year')
    ).filter(
        ~SpedEstimate.estimate_year.in_(COVID_EXCLUDED_YEARS)   # Rule #2 (issue #12)
    ).group_by(SpedEstimate.district_id).subquery()

    sped_estimates = session.query(SpedEstimate).join(
        subq,
        (SpedEstimate.district_id == subq.c.district_id) &
        (SpedEstimate.estimate_year == subq.c.max_year)
    ).all()

    return {s.district_id: (s, s.estimate_year) for s in sped_estimates}


def sped_scope_minutes(session, state: str, base: tuple, blend_years: Sequence[Optional[str]],
                       *, gm_map=None, enrollment=None, get_statutory=None) -> tuple:
    """The (minutes, source, year) triple the SPED scopes use (#1009). `base` is the K-12 triple the base
    scopes use, already windowed against staff/enrollment. The SPED scopes blend more years — the estimate
    year and the baseline's component years (component_years.sped_ratio, which migration 030 windows) —
    so a bell year the base scopes may keep can still put a SPED row out of the REQ-026 window. That was
    written invalid (ERR_SPAN_EXCEEDED) rather than prevented; prevent it here, the same way: fall back to
    the statutory high-band value, whose year is None and so cannot widen the span."""
    _minutes, _source, year = base
    if year and not within_blend_window([year, *blend_years]):
        return get_statutory_minutes(session, state, "high")
    if year and gm_map:
        # #1353: the modal year passed, but another band may still need statutory minutes.
        return weighted_scope_minutes(session, state, K12_GRADES, enrollment, gm_map,
                                      blend_years, get_statutory or get_statutory_minutes, sped=True) or base
    return base


def get_sped_ratio_years(session) -> Dict[str, List[str]]:
    """{baseline_year: sorted component data years} — the IDEA personnel / child count and CRDC / CCD
    years each SPED baseline vintage was built from (#999). They ride on every SPED row
    (component_years.sped_ratio) and enter the REQ-026 window like any other input (#1003)."""
    out: Dict[str, set] = {}
    for b, *years in session.query(SpedStateBaseline.baseline_year, SpedStateBaseline.personnel_year,
                                   SpedStateBaseline.child_count_year).distinct():
        out.setdefault(b, set()).update(y for y in years if y)
    for b, *years in session.query(SpedLeaBaseline.baseline_year, SpedLeaBaseline.crdc_year,
                                   SpedLeaBaseline.ccd_year, SpedLeaBaseline.idea_lea_year).distinct():
        out.setdefault(b, set()).update(y for y in years if y)
    return {b: sorted(v) for b, v in out.items()}


def get_most_recent_ca_sped(session, target_year: Optional[str] = None) -> Dict[str, Any]:
    """
    Get CA actual SPED data, preferring target_year if specified, else most recent.

    Args:
        session: Database session
        target_year: If specified, prefer this year but allow blending

    Returns:
        Dict mapping nces_id to (ca_sped_record, source_year)
    """
    from sqlalchemy import func

    if target_year:
        ca_sped = session.query(CASpedDistrictEnvironments).filter(
            CASpedDistrictEnvironments.year == target_year
        ).all()
        if ca_sped:
            return {ca.nces_id: (ca, target_year) for ca in ca_sped}

    # Get most recent CA SPED per district
    subq = session.query(
        CASpedDistrictEnvironments.nces_id,
        func.max(CASpedDistrictEnvironments.year).label('max_year')
    ).filter(
        ~CASpedDistrictEnvironments.year.in_(COVID_EXCLUDED_YEARS)   # CA SPED ships 2022-23 (issue #12)
    ).group_by(CASpedDistrictEnvironments.nces_id).subquery()

    ca_sped = session.query(CASpedDistrictEnvironments).join(
        subq,
        (CASpedDistrictEnvironments.nces_id == subq.c.nces_id) &
        (CASpedDistrictEnvironments.year == subq.c.max_year)
    ).all()

    return {ca.nces_id: (ca, ca.year) for ca in ca_sped}


def calculate_year_span(years: List[str]) -> int:
    """
    Calculate year span from a list of school year strings.

    Args:
        years: List of school year strings like '2023-24', '2024-25'

    Returns:
        Absolute difference between max and min start years
    """
    if not years:
        return 0

    def extract_start_year(year_str: str) -> int:
        return int(year_str.split('-')[0])

    numeric_years = [extract_start_year(y) for y in years if y]
    if len(numeric_years) < 2:
        return 0

    return max(numeric_years) - min(numeric_years)


_DISTRICT_ID_RE = re.compile(r"[A-Za-z0-9]{1,10}")  # districts.nces_id is VARCHAR(10); NCES ids are 7 digits


def parse_district_ids(raw: Iterable[str]) -> List[str]:
    """`--districts` values -> a de-duplicated id list (first-seen order). Space- and comma-separated
    forms are equivalent. An empty list is an error, never a silent fall-through to a FULL run."""
    ids: List[str] = []
    for token in raw:
        for part in token.split(","):
            part = part.strip()
            if not part:
                continue
            if not _DISTRICT_ID_RE.fullmatch(part):
                raise ValueError(f"{part!r} is not a valid district id")
            if part not in ids:
                ids.append(part)
    if not ids:
        raise ValueError("--districts needs at least one district id")
    return ids


def scope_staff_records(
    staff_with_years: Dict[str, Any],
    shared_service_ids: set,
    district_ids: Optional[Sequence[str]] = None,
) -> List[Any]:
    """The staff records a run computes: every district except shared-service entities, narrowed to
    `district_ids` when a scoped run (#628) names some. The scope is applied HERE, to the SAME list a full
    run iterates, so a scoped district goes through byte-for-byte the same per-district code — it can only
    ever get the rows a full run gives it (a shared-service id yields none, exactly as in a full run)."""
    wanted = None if district_ids is None else set(district_ids)
    return [
        r for did, (r, _) in staff_with_years.items()
        if did not in shared_service_ids and (wanted is None or did in wanted)
    ]


def calculate_all_variants(
    session,
    calculation_mode: CalculationMode = CalculationMode.BLENDED,
    target_year: Optional[str] = None,
    district_ids: Optional[Sequence[str]] = None,
) -> tuple[pd.DataFrame, str, str]:
    """
    Calculate all LCT variants for all districts with staff data.

    Args:
        session: Database session
        calculation_mode: BLENDED or TARGET_YEAR
        target_year: Required for TARGET_YEAR mode, optional for BLENDED
        district_ids: Scoped recompute (#628) — compute only these districts (None = all). Every
            per-district value depends on that district's own rows only, so the scoped result equals
            the full result restricted to these districts.

    Returns:
        Tuple of (DataFrame with LCT calculations, data_year_min, data_year_max)
    """
    print("Calculating LCT variants...")
    if target_year and is_covid_year(target_year):
        raise ValueError(f"target_year {target_year} is COVID-excluded (Rule #2) — refusing to calculate")
    mode_str = f"{calculation_mode.value}"
    if target_year:
        mode_str += f" (target: {target_year})"
    print(f"  Mode: {mode_str}")

    # Track all years used for data range reporting
    all_years_used = set()

    # Get staff counts (mode-aware; multi-year since migration 017 — see get_most_recent_staff)
    staff_with_years = get_most_recent_staff(
        session,
        target_year if calculation_mode == CalculationMode.TARGET_YEAR else None
    )

    # Exclude shared service entities (CTCs, BOCES, cooperatives, etc.) — they serve
    # students part-time from multiple districts, causing artificially inflated
    # teacher-to-student ratios
    shared_service_ids = {
        d.nces_id for d in session.query(District).filter(
            District.is_shared_service_entity == True
        ).all()
    }
    staff_records = scope_staff_records(staff_with_years, shared_service_ids, district_ids)
    if district_ids is None:
        print(f"  Found {len(staff_records):,} districts with staff data (excluding shared service entities)")
    else:
        print(f"  Scoped to {len(district_ids):,} requested districts: "
              f"{len(staff_records):,} have staff data (excluding shared service entities)")

    # Get enrollment (mode-aware)
    enrollment_with_years = get_most_recent_enrollment(
        session,
        target_year if calculation_mode == CalculationMode.TARGET_YEAR else None
    )
    enrollment_map = {k: v[0] for k, v in enrollment_with_years.items()}
    enrollment_years = {k: v[1] for k, v in enrollment_with_years.items()}
    print(f"  Found {len(enrollment_map):,} districts with grade-level enrollment")

    # Get SPED estimates (mode-aware - can blend in both modes)
    sped_with_years = get_most_recent_sped(session, target_year)
    sped_map = {k: v[0] for k, v in sped_with_years.items()}
    sped_years = {k: v[1] for k, v in sped_with_years.items()}
    print(f"  Found {len(sped_map):,} districts with SPED estimates")
    sped_ratio_years = get_sped_ratio_years(session)

    # Get CA actual SPED data (mode-aware - can blend in both modes)
    ca_sped_with_years = get_most_recent_ca_sped(session, target_year)
    ca_sped_map = {k: v[0] for k, v in ca_sped_with_years.items()}
    ca_sped_years = {k: v[1] for k, v in ca_sped_with_years.items()}
    print(f"  Found {len(ca_sped_map):,} CA districts with actual SPED data")

    # Get districts for state info
    district_map = {}
    districts = session.query(District).all()
    for d in districts:
        district_map[d.nces_id] = d

    # #606: Stage-9 per-grade projections, bulk-fetched ONCE like every sibling lookup above
    # (PR #607 review: the per-district variant inside the loop was an N+1 query pattern).
    dgm_by_district = get_all_district_grade_minutes(session)
    if dgm_by_district:
        print(f"  Found {len(dgm_by_district):,} districts with Stage-9 per-grade minutes")
    # One statutory-lookup memo for the whole run (key = state,band) — shared across every district
    # so a state's ≤3 band minutes are fetched once, not per district (PR #607 R2).
    _stat = cached_statutory(get_statutory_minutes)

    results = []
    processed = 0
    qa_issues = 0

    for staff in staff_records:
        district = district_map.get(staff.district_id)
        if not district:
            continue

        # Get instructional minutes PER BAND (issue #13 — one "high" fetch used to feed every
        # variant, systematically inflating elementary LCT wherever a real HS schedule existed).
        # Base K-12 scopes use the high-band value (the K-12-wide convention, documented);
        # the elementary variant uses elementary minutes; secondary (6-12) uses high.
        minutes, minutes_source, minutes_year = get_instructional_minutes(
            session, staff.district_id, district.state, "high"
        )
        elem_minutes, elem_minutes_source, elem_minutes_year = get_instructional_minutes(
            session, staff.district_id, district.state, "elementary"
        )

        # Blend-window enforcement (issue #12; REQ-026 semantics per Ian 2026-07-01: max 3
        # CONSECUTIVE school years). A bell year that can't form a coherent set with the
        # staff/enrollment years is dropped in favor of statutory — prefer the coherent set.
        _enroll_yr = enrollment_years.get(staff.district_id)
        if minutes_year and not within_blend_window(
                [minutes_year, staff.effective_year, _enroll_yr]):
            minutes, minutes_source, minutes_year = get_statutory_minutes(
                session, district.state, "high")
        if elem_minutes_year and not within_blend_window(
                [elem_minutes_year, staff.effective_year, _enroll_yr]):
            elem_minutes, elem_minutes_source, elem_minutes_year = get_statutory_minutes(
                session, district.state, "elementary")

        # Get enrollments from enrollment_by_grade table
        grade_enrollment = enrollment_map.get(staff.district_id)
        if not grade_enrollment:
            continue  # Skip districts without grade-level enrollment data

        # Track years used for this district (minutes years are added AFTER the #606 per-grade
        # override below, so a superseded legacy year never lands in all_years_used — PR #607 review)
        enroll_year = enrollment_years.get(staff.district_id)
        staff_eff_year = staff.effective_year
        if enroll_year:
            all_years_used.add(enroll_year)
        if staff_eff_year:
            all_years_used.add(staff_eff_year)

        # ALL scopes now use K-12 enrollment (exclude Pre-K)
        k12_enrollment = grade_enrollment.enrollment_k12 or 0
        elem_enrollment = grade_enrollment.enrollment_elementary or 0
        sec_enrollment = grade_enrollment.enrollment_secondary or 0

        if k12_enrollment <= 0:
            continue  # Skip districts with no K-12 enrollment

        # #606: when this district has a Stage-9 per-grade projection, derive each scope's minutes as
        # an enrollment-weighted sum over its grades — base K-12, elementary K-5, secondary 6-12. This
        # is what lets the pipeline's 3-band minutes flow into 2-band-staffing LCT (floating bands and
        # merged shapes handled at the grade grain). Non-incorporated districts keep the legacy band
        # cascade unchanged (minutes = high band, elem_minutes = elementary band). The secondary
        # variant no longer reuses the high-band value (issue #13-era stopgap) — it weights mid+high.
        # NOTE the SPED variants (core_sped/teachers_gened/instructional_sped) deliberately follow
        # `minutes` too, per the standing "base scopes use the K-12-wide value" convention — so an
        # incorporated district's SPED LCT uses the per-grade-weighted K-12 value (documented in
        # STAGE9_INCORPORATE_DESIGN.md §4; PR #607 review made this explicit rather than implicit).
        sec_minutes, sec_minutes_source, sec_minutes_year = minutes, minutes_source, minutes_year
        _gm_map = dgm_by_district.get(staff.district_id) or {}
        if _gm_map:
            _blend = [staff.effective_year, _enroll_yr]
            _wk = weighted_scope_minutes(session, district.state, K12_GRADES, grade_enrollment,
                                         _gm_map, _blend, _stat)
            _we = weighted_scope_minutes(session, district.state, ELEM_GRADES, grade_enrollment,
                                         _gm_map, _blend, _stat)
            _ws = weighted_scope_minutes(session, district.state, SEC_GRADES, grade_enrollment,
                                         _gm_map, _blend, _stat)
            if _wk:
                minutes, minutes_source, minutes_year = _wk
            if _we:
                elem_minutes, elem_minutes_source, elem_minutes_year = _we
            if _ws:
                # When _ws is None (no per-grade secondary enrollment), sec_minutes KEEPS the
                # legacy high-band value captured above — never the per-grade K12 blend, which
                # would be elementary-diluted (PR #607 review finding #1).
                sec_minutes, sec_minutes_source, sec_minutes_year = _ws

        # Minutes years enter all_years_used only in their FINAL (post-override) form, one add per
        # distinct scope-year actually used (PR #607 review: the legacy year used to be added before
        # the override and never purged; elem/sec years were never tracked at all).
        for _y in (minutes_year, elem_minutes_year, sec_minutes_year):
            if _y:
                all_years_used.add(_y)

        # Get teacher counts for level variants
        teachers_k12 = float(staff.teachers_k12) if staff.teachers_k12 else None
        teachers_elem = float(staff.teachers_elementary_k5) if staff.teachers_elementary_k5 else None
        teachers_sec = float(staff.teachers_secondary_6_12) if staff.teachers_secondary_6_12 else None

        # Calculate level LCT values for validation — each band uses ITS OWN minutes (issue #13)
        lct_elementary = calculate_lct(elem_minutes, teachers_elem, elem_enrollment) if teachers_elem and elem_enrollment else None
        lct_secondary = calculate_lct(sec_minutes, teachers_sec, sec_enrollment) if teachers_sec and sec_enrollment else None
        lct_teachers = calculate_lct(minutes, teachers_k12, k12_enrollment) if teachers_k12 else None

        # Validate level calculations
        elem_valid, sec_valid, notes = validate_level_lct(
            lct_teachers, lct_elementary, lct_secondary,
            teachers_k12, teachers_elem, teachers_sec,
            k12_enrollment, elem_enrollment, sec_enrollment
        )

        level_lct_notes = "; ".join(notes) if notes else ""
        if notes:
            qa_issues += 1

        # Calculate base scopes
        for scope in BASE_SCOPES:
            # Get the appropriate staff count - ALL use K-12 enrollment now
            if scope == "teachers_only":
                staff_count = float(staff.scope_teachers_only) if staff.scope_teachers_only else None
            elif scope == "teachers_core":
                staff_count = float(staff.scope_teachers_core) if staff.scope_teachers_core else None
            elif scope == "instructional":
                staff_count = float(staff.scope_instructional) if staff.scope_instructional else None
            elif scope == "instructional_plus_support":
                staff_count = float(staff.scope_instructional_plus_support) if staff.scope_instructional_plus_support else None
            elif scope == "all":
                staff_count = float(staff.scope_all) if staff.scope_all else None
            else:
                continue

            # Calculate LCT using K-12 enrollment for all scopes
            lct_value = calculate_lct(minutes, staff_count, k12_enrollment)

            if lct_value is not None:
                results.append({
                    "district_id": staff.district_id,
                    "district_name": district.name,
                    "state": district.state,
                    "staff_scope": scope,
                    "lct_value": lct_value,   # unrounded — rounding happens at export (REQ-001)
                    "instructional_minutes": minutes,
                    "instructional_minutes_source": minutes_source,
                    "instructional_minutes_year": minutes_year,
                    "staff_count": staff_count,
                    "staff_source": staff.primary_source,
                    "staff_year": staff.effective_year,
                    "enrollment": k12_enrollment,
                    "enrollment_type": "k12",
                    "enrollment_year": _enroll_yr,
                    "level_lct_notes": "",  # No level notes for base scopes
                })

        # Calculate teacher-level variants
        # LCT-Teachers-Elementary
        if elem_valid and lct_elementary is not None:
            results.append({
                "district_id": staff.district_id,
                "district_name": district.name,
                "state": district.state,
                "staff_scope": "teachers_elementary",
                "lct_value": lct_elementary,
                "instructional_minutes": elem_minutes,
                "instructional_minutes_source": elem_minutes_source,
                "instructional_minutes_year": elem_minutes_year,
                "staff_count": teachers_elem,
                "staff_source": staff.primary_source,
                "staff_year": staff.effective_year,
                "enrollment": elem_enrollment,
                "enrollment_type": "elementary_k5",
                "enrollment_year": _enroll_yr,
                "level_lct_notes": with_quarantine_token("teachers_elementary", level_lct_notes),
            })

        # LCT-Teachers-Secondary
        if sec_valid and lct_secondary is not None:
            results.append({
                "district_id": staff.district_id,
                "district_name": district.name,
                "state": district.state,
                "staff_scope": "teachers_secondary",
                "lct_value": lct_secondary,
                "instructional_minutes": sec_minutes,
                "instructional_minutes_source": sec_minutes_source,
                "instructional_minutes_year": sec_minutes_year,
                "staff_count": teachers_sec,
                "staff_source": staff.primary_source,
                "staff_year": staff.effective_year,
                "enrollment": sec_enrollment,
                "enrollment_type": "secondary_6_12",
                "enrollment_year": _enroll_yr,
                "level_lct_notes": with_quarantine_token("teachers_secondary", level_lct_notes),
            })

        # === SPED/GenEd Segmentation Variants (January 2026) ===
        # Three metrics:
        # - core_sped: SPED teachers / Self-Contained SPED students (for audit/reconciliation)
        # - teachers_gened: GenEd teachers / GenEd students (includes mainstreamed SPED)
        # - instructional_sped: (SPED teachers + paras) / Self-Contained SPED students

        # DATA PRECEDENCE: CA actual (year-matched) > Federal estimate
        ca_actual = ca_sped_map.get(staff.district_id)
        sped_estimate = sped_map.get(staff.district_id)

        # Determine enrollment source and values
        sped_enrollment = None
        gened_enrollment = None
        enrollment_source = None
        enrollment_confidence = None

        # The baseline vintage the estimate was built from, and that vintage's component years (#1003)
        sped_baseline = sped_estimate.baseline_year if sped_estimate else None
        sped_source = f"sped_estimate_{sped_baseline}"
        ratio_years = sped_ratio_years.get(sped_baseline, []) if sped_baseline else []
        sped_component_years = {"sped_ratio": ratio_years} if ratio_years else None
        # #1009: the SPED scopes blend MORE years than the base scopes (the estimate year + ratio_years,
        # which migration 030 windows), so a bell year the base scopes keep can still put a SPED row out
        # of the REQ-026 window. Prevent it at read time, as above for staff/enrollment.
        sped_est_year = sped_years.get(staff.district_id, SPED_BASELINE_YEAR) if sped_estimate else None
        sped_minutes, sped_minutes_source, sped_minutes_year = sped_scope_minutes(
            session, district.state, (minutes, minutes_source, minutes_year),
            [staff.effective_year, _enroll_yr, sped_est_year, *ratio_years],
            gm_map=_gm_map, enrollment=grade_enrollment, get_statutory=_stat)

        if ca_actual and ca_actual.confidence != "low":
            # Use CA actual self-contained SPED enrollment (2023-24 or later)
            sped_enrollment = ca_actual.sped_self_contained
            # Calculate GenEd as total K-12 minus self-contained SPED
            gened_enrollment = k12_enrollment - (sped_enrollment or 0) if sped_enrollment else None
            ca_sped_year = ca_sped_years.get(staff.district_id, "unknown")
            enrollment_source = f"ca_actual_{ca_sped_year}"
            enrollment_confidence = ca_actual.confidence
            all_years_used.add(ca_sped_year)
        elif sped_estimate and sped_estimate.confidence != "low":
            # Fallback to the federal estimate (the applied IDEA 618 / CRDC baseline)
            sped_enrollment = sped_estimate.estimated_self_contained_sped
            gened_enrollment = sped_estimate.estimated_gened_enrollment
            enrollment_source = sped_source
            enrollment_confidence = sped_estimate.confidence

        # Teacher estimates: always the federal baseline ratios (we don't have CA actual teacher splits)
        # When CA actual enrollment is paired with federal teacher ratios, the numerator and
        # denominator come from different SPED splits — flag it so the mismatch is visible in
        # QA output instead of silent (issue #419).
        mixed_sources_note = (
            f"; WARN_MIXED_SPED_SOURCES: CA actual enrollment paired with {sped_baseline} federal teacher ratios"
            if enrollment_source and enrollment_source.startswith("ca_actual") else ""
        )
        if sped_estimate and sped_estimate.confidence != "low":
            sped_teachers = float(sped_estimate.estimated_sped_teachers) if sped_estimate.estimated_sped_teachers else None
            sped_instructional = float(sped_estimate.estimated_sped_instructional) if sped_estimate.estimated_sped_instructional else None
            gened_teachers = float(sped_estimate.estimated_gened_teachers) if sped_estimate.estimated_gened_teachers else None

            # LCT-Core-SPED: teachers only (for audit/reconciliation with teachers_gened)
            if sped_teachers and sped_teachers > 0 and sped_enrollment and sped_enrollment > 0:
                lct_core_sped = calculate_lct(sped_minutes, sped_teachers, sped_enrollment)
                # Cap at 360 but flag if it would exceed (high SPED teacher ratio)
                sped_capped = False
                if lct_core_sped is not None and lct_core_sped > 360:
                    sped_capped = True
                    lct_core_sped = 360.0  # Cap at school day maximum
                if lct_core_sped is not None and lct_core_sped <= 360:
                    # Build notes, including cap flag if applicable
                    core_sped_notes = f"Self-contained SPED enrollment: {enrollment_source}, confidence: {enrollment_confidence}{mixed_sources_note}"
                    if sped_capped:
                        core_sped_notes += "; WARN_SPED_RATIO_CAP: LCT capped at 360 (high teacher-to-student ratio)"
                    sped_year = sped_years.get(staff.district_id, SPED_BASELINE_YEAR)
                    all_years_used.add(sped_year)
                    all_years_used.update(ratio_years)
                    results.append({
                        "district_id": staff.district_id,
                        "district_name": district.name,
                        "state": district.state,
                        "staff_scope": "core_sped",
                        "lct_value": lct_core_sped,
                        "instructional_minutes": sped_minutes,
                        "instructional_minutes_source": sped_minutes_source,
                        "instructional_minutes_year": sped_minutes_year,
                        "staff_count": sped_teachers,
                        "staff_source": sped_source,
                        "component_years": sped_component_years,
                        "staff_year": sped_year,
                        "enrollment": sped_enrollment,
                        "enrollment_type": "self_contained_sped",
                        "enrollment_source": enrollment_source,
                        "enrollment_year": _enroll_yr,
                        "level_lct_notes": core_sped_notes,
                    })

            # LCT-Teachers-GenEd
            if gened_teachers and gened_teachers > 0 and gened_enrollment and gened_enrollment > 0:
                lct_gened = calculate_lct(sped_minutes, gened_teachers, gened_enrollment)
                # Cap-and-flag, symmetric with the SPED scopes (issue #67 — rows > 360 were
                # silently DROPPED here while SPED rows were capped with a WARN)
                gened_capped = False
                if lct_gened is not None and lct_gened > 360:
                    gened_capped = True
                    lct_gened = 360.0
                if lct_gened is not None and lct_gened <= 360:
                    gened_sped_year = sped_years.get(staff.district_id, SPED_BASELINE_YEAR)
                    all_years_used.add(gened_sped_year)
                    all_years_used.update(ratio_years)
                    results.append({
                        "district_id": staff.district_id,
                        "district_name": district.name,
                        "state": district.state,
                        "staff_scope": "teachers_gened",
                        "lct_value": lct_gened,
                        "instructional_minutes": sped_minutes,
                        "instructional_minutes_source": sped_minutes_source,
                        "instructional_minutes_year": sped_minutes_year,
                        "staff_count": gened_teachers,
                        "staff_source": sped_source,
                        "component_years": sped_component_years,
                        "staff_year": gened_sped_year,
                        "enrollment": gened_enrollment,
                        "enrollment_type": "gened",
                        "enrollment_source": enrollment_source,
                        "enrollment_year": _enroll_yr,
                        "level_lct_notes": (f"GenEd enrollment: {enrollment_source}, confidence: {enrollment_confidence}{mixed_sources_note}"
                                            + ("; WARN_SPED_RATIO_CAP: LCT capped at 360 (high teacher-to-student ratio)" if gened_capped else "")),
                    })

            # LCT-Instructional-SPED: teachers + paras (fuller picture of SPED support)
            if sped_instructional and sped_instructional > 0 and sped_enrollment and sped_enrollment > 0:
                lct_instr_sped = calculate_lct(sped_minutes, sped_instructional, sped_enrollment)
                # Cap at 360 but flag if it would exceed (high SPED instructional ratio)
                instr_sped_capped = False
                if lct_instr_sped is not None and lct_instr_sped > 360:
                    instr_sped_capped = True
                    lct_instr_sped = 360.0  # Cap at school day maximum
                if lct_instr_sped is not None and lct_instr_sped <= 360:
                    # Build notes, including cap flag if applicable
                    instr_sped_notes = f"Self-contained SPED enrollment: {enrollment_source}, instructional staff confidence: {enrollment_confidence}{mixed_sources_note}"
                    if instr_sped_capped:
                        instr_sped_notes += "; WARN_SPED_RATIO_CAP: LCT capped at 360 (high instructional-to-student ratio)"
                    instr_sped_year = sped_years.get(staff.district_id, SPED_BASELINE_YEAR)
                    all_years_used.add(instr_sped_year)
                    all_years_used.update(ratio_years)
                    results.append({
                        "district_id": staff.district_id,
                        "district_name": district.name,
                        "state": district.state,
                        "staff_scope": "instructional_sped",
                        "lct_value": lct_instr_sped,
                        "instructional_minutes": sped_minutes,
                        "instructional_minutes_source": sped_minutes_source,
                        "instructional_minutes_year": sped_minutes_year,
                        "staff_count": sped_instructional,
                        "staff_source": sped_source,
                        "component_years": sped_component_years,
                        "staff_year": instr_sped_year,
                        "enrollment": sped_enrollment,
                        "enrollment_type": "self_contained_sped",
                        "enrollment_source": enrollment_source,
                        "enrollment_year": _enroll_yr,
                        "level_lct_notes": instr_sped_notes,
                    })

        processed += 1
        if processed % 1000 == 0:
            print(f"  Processed {processed:,} / {len(staff_records):,}")

    print(f"  Calculated {len(results):,} LCT values")
    print(f"  Districts with QA notes: {qa_issues:,}")

    # Compute data year range
    def extract_start_year(year_str: str) -> int:
        """Extract numeric start year from school year string."""
        try:
            return int(year_str.split('-')[0])
        except (ValueError, AttributeError):
            return 0

    valid_years = [y for y in all_years_used if y and extract_start_year(y) > 2000]
    if valid_years:
        year_nums = [extract_start_year(y) for y in valid_years]
        data_year_min = min(valid_years, key=extract_start_year)
        data_year_max = max(valid_years, key=extract_start_year)
        year_span = max(year_nums) - min(year_nums)
        print(f"  Data year range: {data_year_min} to {data_year_max} (span: {year_span} years)")
    else:
        data_year_min = None
        data_year_max = None

    return pd.DataFrame(results), data_year_min, data_year_max


def apply_data_safeguards(df: pd.DataFrame) -> pd.DataFrame:
    """
    Apply cross-scope data safeguards to flag questionable data.

    Safeguards (based on Gemini analysis, January 2026):
    - ERR_FLAT_STAFF: All 5 base scopes have identical staff counts
    - ERR_IMPOSSIBLE_SSR: Staff-to-student ratio > 0.5 (more than 1 staff per 2 students)
    - ERR_VOLATILE: K-12 enrollment < 50 (high statistical volatility)
    - ERR_RATIO_CEILING: Teachers = 100% of all staff (incomplete reporting)
    - WARN_LCT_LOW: LCT < 5 minutes (very high enrollment relative to staff)
    - WARN_LCT_HIGH: LCT > 120 minutes for teachers_only scope

    Flags are appended to level_lct_notes column, not used for filtering.
    This maintains transparency while identifying suspect data.

    Returns:
        DataFrame with safeguard flags added to level_lct_notes
    """
    print("\nApplying data safeguards...")

    # Make a copy to avoid modifying original during iteration
    df = df.copy()

    # Initialize counters
    safeguard_counts = {
        'ERR_FLAT_STAFF': 0,
        'ERR_IMPOSSIBLE_SSR': 0,
        'ERR_VOLATILE': 0,
        'ERR_RATIO_CEILING': 0,
        'WARN_LCT_LOW': 0,
        'WARN_LCT_HIGH': 0,
        'WARN_SPED_RATIO_CAP': 0,
    }

    # Group by district to check cross-scope conditions
    base_scopes = ['teachers_only', 'teachers_core', 'instructional',
                   'instructional_plus_support', 'all']

    # Build district-level lookup for cross-scope checks
    district_staff = {}  # district_id -> {scope: staff_count}
    district_flags = {}  # district_id -> set of flags

    for _, row in df.iterrows():
        did = row['district_id']
        scope = row['staff_scope']

        if did not in district_staff:
            district_staff[did] = {}
            district_flags[did] = set()

        if scope in base_scopes:
            district_staff[did][scope] = row['staff_count']

    # Check flat staffing and ratio ceiling per district
    for did, scopes in district_staff.items():
        if len(scopes) >= 5:  # Has all 5 base scopes
            staff_values = [scopes.get(s) for s in base_scopes if s in scopes]

            # Flat staffing: all values identical and not None
            if len(set(v for v in staff_values if v is not None)) == 1:
                district_flags[did].add('ERR_FLAT_STAFF')
                safeguard_counts['ERR_FLAT_STAFF'] += 1

            # Ratio ceiling: teachers_only = all (100% teachers)
            teachers = scopes.get('teachers_only')
            all_staff = scopes.get('all')
            if teachers and all_staff and teachers > 0 and all_staff > 0:
                if abs(teachers - all_staff) < 0.01:  # Effectively equal
                    district_flags[did].add('ERR_RATIO_CEILING')
                    safeguard_counts['ERR_RATIO_CEILING'] += 1

    # Apply flags to individual rows
    def add_safeguard_flags(row):
        flags = []
        did = row['district_id']
        scope = row['staff_scope']
        enrollment = float(row['enrollment']) if row['enrollment'] else 0
        staff_count = float(row['staff_count']) if row['staff_count'] else 0
        lct_value = float(row['lct_value']) if row['lct_value'] else 0
        enrollment_type = row['enrollment_type']

        # Add district-level flags (only to base scopes to avoid duplicates)
        if scope in base_scopes:
            flags.extend(district_flags.get(did, set()))

        # SSR check: staff/enrollment > 0.5 (only for base scopes, not SPED which has high ratios by design)
        if scope in base_scopes and staff_count and enrollment and enrollment > 0:
            ssr = staff_count / enrollment
            if ssr > 0.5:
                flags.append('ERR_IMPOSSIBLE_SSR')

        # Volatility check: k12 enrollment < 50
        if enrollment_type == 'k12' and enrollment and enrollment < 50:
            flags.append('ERR_VOLATILE')

        # LCT outlier checks
        if lct_value and lct_value < 5:
            flags.append('WARN_LCT_LOW')

        if scope == 'teachers_only' and lct_value and lct_value > 120:
            flags.append('WARN_LCT_HIGH')

        # Combine with existing notes
        existing = row['level_lct_notes'] or ''
        if flags:
            flag_str = '; '.join(sorted(set(flags)))
            if existing:
                return f"{existing}; {flag_str}"
            return flag_str
        return existing

    # Apply flags
    df['level_lct_notes'] = df.apply(add_safeguard_flags, axis=1)

    # Count safeguards in final data (convert to Python int for JSON serialization)
    for flag in safeguard_counts.keys():
        count = df['level_lct_notes'].str.contains(flag, na=False).sum()
        safeguard_counts[flag] = int(count)

    # Print summary
    print("  Safeguard flags applied:")
    for flag, count in safeguard_counts.items():
        if count > 0:
            print(f"    {flag}: {count:,} records")

    total_flagged = df[df['level_lct_notes'].map(data_quality_notes) != '']['district_id'].nunique()
    print(f"  Total districts with any flag: {total_flagged:,}")

    return df, safeguard_counts


def generate_summary_statistics(df: pd.DataFrame) -> pd.DataFrame:
    """Generate summary statistics by scope."""
    summary = df.groupby("staff_scope").agg({
        "lct_value": ["count", "mean", "median", "std", "min", "max"],
        "district_id": "nunique"
    }).round(2)

    summary.columns = ["count", "mean", "median", "std", "min", "max", "districts"]
    summary = summary.reset_index()

    return summary


def generate_state_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Generate summary statistics by state and scope."""
    summary = df.groupby(["state", "staff_scope"]).agg({
        "lct_value": ["count", "mean", "median", "std"],
    }).round(2)

    summary.columns = ["count", "mean", "median", "std"]
    summary = summary.reset_index()

    return summary


def generate_qa_report(
    df: pd.DataFrame,
    valid_df: pd.DataFrame,
    summary: pd.DataFrame,
    timestamp: str,
    year: str,
    safeguard_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """
    Generate comprehensive QA report for calculation run.

    Returns structured dict suitable for JSON export and database storage.
    """
    # Scope order for validation
    scope_order = [
        "teachers_only", "teachers_elementary", "teachers_secondary",
        "core_sped", "teachers_gened", "instructional_sped",  # SPED segmentation (January 2026)
        "teachers_core", "instructional", "instructional_plus_support", "all"
    ]

    # Data quality metrics
    total_calculations = len(df)
    valid_calculations = len(valid_df)
    invalid_calculations = total_calculations - valid_calculations
    pass_rate = round(valid_calculations / total_calculations * 100, 2) if total_calculations > 0 else 0

    # Districts with QA notes (the #1017 quarantine token is a scope-level caveat, not a QA note)
    qa_notes_df = df[df['level_lct_notes'].map(data_quality_notes) != '']
    districts_with_notes = qa_notes_df['district_id'].nunique() if len(qa_notes_df) > 0 else 0

    # Hierarchy validation (each broader scope should have higher LCT)
    hierarchy_checks = {}
    scope_means = {
        row['staff_scope']: row['mean']
        for _, row in summary.iterrows()
    }

    # Containment pairs only: each higher scope's staff is a superset of the lower's over the same K-12
    # students. The level scopes are not (a band is not a superset of K-12), and the direction the old
    # "Secondary < Overall" / "Teachers < Elementary" pairs expected was the #1017 artifact itself.
    hierarchy_pairs = [
        ("teachers_only", "teachers_core", "Teachers < Core"),
        ("teachers_core", "instructional", "Core < Instructional"),
        ("instructional", "instructional_plus_support", "Instructional < Support"),
        ("instructional_plus_support", "all", "Support < All"),
    ]

    for lower, higher, description in hierarchy_pairs:
        lower_val = scope_means.get(lower)
        higher_val = scope_means.get(higher)
        if lower_val is not None and higher_val is not None:
            hierarchy_checks[description] = {
                "passed": lower_val < higher_val,
                "lower": {"scope": lower, "mean": round(lower_val, 2)},
                "higher": {"scope": higher, "mean": round(higher_val, 2)},
            }

    # State coverage
    states_with_data = valid_df['state'].nunique()
    all_states = df['state'].unique().tolist()

    # Cap each direction per scope so earlier scopes cannot crowd out later ones.
    # Quarantined level extremes reflect the known #1017 artifact.
    outliers = []
    for scope in scope_order:
        if scope in QUARANTINED_SCOPES:
            continue
        scope_df = valid_df[valid_df['staff_scope'] == scope]
        if len(scope_df) == 0:
            continue

        # Extremely low LCT (< 5 min)
        keys = ['lct_value', 'district_id', 'district_name']
        low_lct = scope_df[scope_df['lct_value'] < 5].sort_values(keys)
        for _, row in low_lct.head(5).iterrows():
            outliers.append({
                "district_id": row['district_id'],
                "district_name": row['district_name'],
                "scope": scope,
                "issue": f"Very low LCT: {row['lct_value']:.1f} min",
                "severity": "warning",
            })

        # Extremely high LCT (> 200 min)
        high_lct = scope_df[scope_df['lct_value'] > 200].sort_values(keys, ascending=[False, True, True])
        for _, row in high_lct.head(5).iterrows():
            outliers.append({
                "district_id": row['district_id'],
                "district_name": row['district_name'],
                "scope": scope,
                "issue": f"Very high LCT: {row['lct_value']:.1f} min",
                "severity": "info",
            })

    # Build report
    report = {
        "metadata": {
            "timestamp": timestamp,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "year": year,
            "version": "3.0",  # Updated for safeguards
        },
        "data_quality": {
            "total_calculations": total_calculations,
            "valid_calculations": valid_calculations,
            "invalid_calculations": invalid_calculations,
            "pass_rate": pass_rate,
            "districts_with_qa_notes": districts_with_notes,
        },
        "safeguards": safeguard_counts or {},
        "safeguard_definitions": {
            "ERR_FLAT_STAFF": "All 5 base scopes have identical staff counts (incomplete reporting)",
            "ERR_IMPOSSIBLE_SSR": "Staff-to-student ratio > 0.5 (more than 1 staff per 2 students)",
            "ERR_VOLATILE": "K-12 enrollment < 50 (high statistical volatility)",
            "ERR_RATIO_CEILING": "Teachers = 100% of all staff (incomplete reporting)",
            "WARN_LCT_LOW": "LCT < 5 minutes (very high enrollment relative to staff)",
            "WARN_LCT_HIGH": "LCT > 120 minutes for teachers_only scope",
            "WARN_SPED_RATIO_CAP": "SPED LCT capped at 360 (high teacher-to-student ratio in self-contained SPED)",
        },
        "scope_summary": {
            row['staff_scope']: {
                "districts": int(row['districts']),
                "mean": round(row['mean'], 2),
                "median": round(row['median'], 2),
                "min": round(row['min'], 2),
                "max": round(row['max'], 2),
                # the caveat travels WITH the per-scope entry, not only in `quarantined_scopes` (#1027)
                **({"caveat": QUARANTINED_SCOPES[row['staff_scope']]}
                   if row['staff_scope'] in QUARANTINED_SCOPES else {}),
            }
            for _, row in summary.iterrows()
        },
        "hierarchy_validation": hierarchy_checks,
        "quarantined_scopes": dict(QUARANTINED_SCOPES),
        "state_coverage": {
            "states_with_data": states_with_data,
            "states": sorted(all_states),
        },
        "outliers": outliers,
        # #918: PASS needs BOTH a clean hierarchy and pass_rate >= QA_MIN_PASS_RATE (docs/METHODOLOGY.md).
        "overall_status": "PASS" if (
            pass_rate >= QA_MIN_PASS_RATE
            and all(check.get("passed", True) for check in hierarchy_checks.values())
        ) else "WARNING",
    }

    return report


def save_parquet(df: pd.DataFrame, filepath: Path) -> bool:
    """Save DataFrame to Parquet format if available."""
    if not PARQUET_AVAILABLE:
        return False

    try:
        parquet_path = filepath.with_suffix('.parquet')
        df.to_parquet(parquet_path, compression='snappy', index=False)
        return True
    except Exception as e:
        print(f"  Warning: Could not save Parquet: {e}")
        return False


def lct_clear_criteria(
    run_id: Optional[str] = None,
    year: Optional[str] = None,
    district_ids: Optional[Sequence[str]] = None,
) -> list:
    """The WHERE clauses of a clear. Kept pure so the scoping guarantee — what a scoped run may delete —
    is testable without a database. `[]` means "the whole table"."""
    if district_ids is not None and len(district_ids) == 0:
        # an empty scope must never widen into the whole-table delete that "no criteria" means
        raise ValueError("district_ids is empty — refusing to widen it to a full clear")
    if run_id:
        criteria = [LCTCalculation.run_id == run_id]
    elif year:
        criteria = [LCTCalculation.year == year]
    else:
        criteria = []
    if district_ids is not None:
        criteria.append(LCTCalculation.district_id.in_(list(district_ids)))
    return criteria


def clear_lct_calculations(
    session,
    run_id: Optional[str] = None,
    year: Optional[str] = None,
    district_ids: Optional[Sequence[str]] = None,
) -> int:
    """
    Clear existing LCT calculations.

    Args:
        session: Database session
        run_id: If provided, only clear calculations for this run.
        year: If provided (and no run_id), only clear calculations for this
              year — a target-year recalculation must not destroy other years'
              rows (issue #297). If both are None, clear ALL calculations
              (blended mode rewrites the whole table).
        district_ids: Scoped recompute (#628) — restrict the clear to these districts' rows
              (ANDed with run_id/year). Blended rows carry mixed staff_years, so a scoped blended
              clear keys on the district, not the year. Every other district's rows are untouched.

    Returns:
        Number of records deleted
    """
    query = session.query(LCTCalculation)
    criteria = lct_clear_criteria(run_id=run_id, year=year, district_ids=district_ids)
    if criteria:
        query = query.filter(*criteria)
    return query.delete(synchronize_session=False)


def find_unknown_districts(session, district_ids: Sequence[str]) -> List[str]:
    """Requested ids that are not in `districts` — a typo must abort a scoped run, not silently clear and
    recompute nothing."""
    found = {r[0] for r in session.query(District.nces_id).filter(District.nces_id.in_(list(district_ids))).all()}
    return [d for d in district_ids if d not in found]


def write_calculations_to_db(
    session,
    results: List[Dict[str, Any]],
    run_id: str,
    year: str,
) -> int:
    """
    Write LCT calculation results to the database.

    Args:
        session: Database session
        results: List of calculation result dicts from calculate_all_variants
        run_id: The calculation run ID
        year: The target year (or 'blended')

    Returns:
        Number of records inserted
    """
    print(f"\nWriting {len(results):,} calculations to database...")

    # Determine data tier based on minutes source
    def get_data_tier(minutes_source: str) -> int:
        if minutes_source == "bell_schedule":
            return 1
        elif minutes_source.startswith("bell_schedule_"):
            return 2
        # #606: a per-grade enrollment-weighted scope value derived from measured bell rows is
        # aggregated (not a single measured row) → tier 2; an all-statutory weighting → tier 3.
        elif minutes_source in ("per_grade_bell", "per_grade_mixed"):
            return 2
        else:
            return 3

    inserted = 0
    batch_size = 1000

    for i in range(0, len(results), batch_size):
        batch = results[i:i + batch_size]

        for result in batch:
            calc = LCTCalculation(
                district_id=result['district_id'],
                year=year if year != 'blended' else result['staff_year'],
                grade_level=None,  # Scope-based calculations don't have traditional grade levels
                staff_scope=result['staff_scope'],
                run_id=run_id,
                instructional_minutes=result['instructional_minutes'],
                instructional_minutes_source=result['instructional_minutes_source'],
                instructional_minutes_year=result['instructional_minutes_year'],
                enrollment=result['enrollment'],
                enrollment_type=result['enrollment_type'],
                instructional_staff=result['staff_count'],
                staff_source=result['staff_source'],
                staff_year=result['staff_year'],
                lct_value=result['lct_value'],
                data_tier=get_data_tier(result['instructional_minutes_source']),
                notes=result.get('level_lct_notes', ''),
                # SPED rows: the baseline's component years, windowed by the trigger (migration 030, #1003)
                component_years=result.get('component_years'),
                # Temporal-validation inputs (issue #11): the migration-008 trigger computes
                # year_span/within_3year_window/temporal_flags from THESE three — they were
                # never populated before, leaving the trigger inert. Statutory minutes carry
                # no year (bell_schedule_source_year stays None).
                enrollment_source_year=result.get('enrollment_year'),
                staff_source_year=result['staff_year'],
                bell_schedule_source_year=(
                    result['instructional_minutes_year']
                    # #606 sources carry a real measured bell year too — the migration-008 temporal
                    # trigger must see it (PR #607 review: the prefix test alone silently nulled it)
                    if (result['instructional_minutes_source'].startswith('bell_schedule')
                        or result['instructional_minutes_source'] in ('per_grade_bell',
                                                                      'per_grade_mixed'))
                    else None
                ),
            )
            session.add(calc)
            inserted += 1

        # Flush batch
        session.flush()
        if (i + batch_size) % 5000 == 0:
            print(f"  Inserted {i + batch_size:,} / {len(results):,}")

    print(f"  Inserted {inserted:,} LCT calculations")
    return inserted


def export_lct_from_db(
    session,
    run_id: str,
    output_dir: Path,
    timestamp: str,
    year_str: str = "",
) -> tuple[pd.DataFrame, List[str]]:
    """
    Export LCT calculations from database to CSV files.

    Args:
        session: Database session
        run_id: The calculation run ID to export
        output_dir: Directory for output files
        timestamp: Timestamp string for filenames
        year_str: Year prefix for filenames (empty for blended mode)

    Returns:
        Tuple of (DataFrame with all calculations, list of output file paths)
    """
    print(f"\nExporting LCT calculations from database (run_id: {run_id})...")

    # Query all calculations for this run, joining with districts for names
    calculations = session.query(
        LCTCalculation,
        District.name.label('district_name'),
        District.state
    ).join(
        District,
        LCTCalculation.district_id == District.nces_id
    ).filter(
        LCTCalculation.run_id == run_id
    ).all()

    print(f"  Found {len(calculations):,} calculations in database")

    # Convert to DataFrame
    records = []
    for calc, district_name, state in calculations:
        records.append({
            "district_id": calc.district_id,
            "district_name": district_name,
            "state": state,
            "staff_scope": calc.staff_scope,
            "lct_value": float(calc.lct_value),
            "instructional_minutes": calc.instructional_minutes,
            "instructional_minutes_source": calc.instructional_minutes_source,
            "instructional_minutes_year": calc.instructional_minutes_year,
            "staff_count": float(calc.instructional_staff),
            "staff_source": calc.staff_source,
            "staff_year": calc.staff_year,
            "enrollment": calc.enrollment,
            "enrollment_type": calc.enrollment_type,
            "level_lct_notes": calc.notes or "",
        })

    return _write_export_csvs(pd.DataFrame(records), output_dir, timestamp, year_str)


EXPORT_COLUMNS = [
    "district_id", "district_name", "state", "staff_scope", "lct_value", "instructional_minutes",
    "instructional_minutes_source", "instructional_minutes_year", "staff_count", "staff_source",
    "staff_year", "enrollment", "enrollment_type", "level_lct_notes",
]


def _stored_numeric(value, scale: int):
    """`value` as a NUMERIC(.., scale) column would hand it back (Postgres rounds half away from zero).
    NaN/None pass through (a NaN is storable in NUMERIC and is what the writer sends — #940)."""
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value):
        return value
    return float(Decimal(repr(value)).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP))


def export_frame_from_records(results: List[Dict[str, Any]]) -> pd.DataFrame:
    """The frame `export_lct_from_db` would read back after `write_calculations_to_db`, built from the
    in-memory records instead (the --dry-run path: nothing is written, so nothing can be read back). Each
    value passes through the column type it would be stored in, so the dry-run report is the report a real
    run produces — not an approximation of it. Equality with a real run is measured on a scratch DB."""
    records = [{
        "district_id": r["district_id"],
        "district_name": r["district_name"],
        "state": r["state"],
        "staff_scope": r["staff_scope"],
        "lct_value": _stored_numeric(r["lct_value"], 4),
        "instructional_minutes": r["instructional_minutes"],
        "instructional_minutes_source": r["instructional_minutes_source"],
        "instructional_minutes_year": r["instructional_minutes_year"],
        "staff_count": _stored_numeric(r["staff_count"], 2),
        "staff_source": r["staff_source"],
        "staff_year": r["staff_year"],
        "enrollment": r["enrollment"],
        "enrollment_type": r["enrollment_type"],
        "level_lct_notes": r.get("level_lct_notes") or "",
    } for r in results]
    return pd.DataFrame(records, columns=EXPORT_COLUMNS)


def _write_export_csvs(
    df: pd.DataFrame, output_dir: Path, timestamp: str, year_str: str
) -> tuple[pd.DataFrame, List[str]]:
    """Round for display (REQ-001), write the detail + valid CSVs — the ONE tail both the database
    export and the dry-run frame go through."""
    output_files = []

    if len(df) == 0:
        print("  No data to export")
        return df, output_files

    # Save detailed results
    detail_file = output_dir / f"lct_all_variants_{year_str}{timestamp}.csv"
    # Rounding-at-export (REQ-001): the DB holds unrounded values; display artifacts round here
    if 'lct_value' in df.columns:
        df['lct_value'] = pd.to_numeric(df['lct_value'], errors='coerce').round(2)
    df.to_csv(detail_file, index=False)
    print(f"  Saved detailed results to {detail_file}")
    output_files.append(str(detail_file))

    # Filter for valid LCT (0 < LCT <= 360)
    valid_df = df[(df['lct_value'] > 0) & (df['lct_value'] <= 360)]
    valid_file = output_dir / f"lct_all_variants_{year_str}valid_{timestamp}.csv"
    valid_df.to_csv(valid_file, index=False)
    print(f"  Saved valid results to {valid_file}")
    output_files.append(str(valid_file))

    return df, output_files


def resolve_output_dir(requested: Optional[Path], partial: bool) -> Path:
    """--output-dir, else the corpus directory. A scoped or dry run describes a PARTIAL / hypothetical
    corpus, so it never defaults into the directory whose lct_qa_report_*.json / lct_all_variants_*.csv
    ARE the corpus-wide "current" artifacts (README, METHODOLOGY) — it defaults to a `partial/` subdirectory
    (and its files carry a tag too, #628)."""
    if requested:
        return requested
    corpus_dir = project_root / "data" / "enriched" / "lct-calculations"
    return corpus_dir / "partial" if partial else corpus_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Calculate LCT variants",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Default: Blended mode - uses most recent data within REQ-026 3-year window
  # (FULL recompute: ~17k districts, a few minutes - run it backgrounded)
  python calculate_lct_variants.py

  # Target year mode: Enrollment anchored to target year, staff/bell blended
  python calculate_lct_variants.py --target-year 2023-24

  # Scoped recompute: rewrite ONLY these districts' rows (seconds); everything else is untouched
  python calculate_lct_variants.py --districts 0600153 3600049

  # Dry run: compute + write the report files, change NOTHING in the database
  python calculate_lct_variants.py --dry-run
        """
    )
    parser.add_argument(
        "--target-year",
        default=None,
        help="Anchor enrollment to specific year (TARGET_YEAR mode). Without this flag, uses most recent data (BLENDED mode)."
    )
    parser.add_argument("--output-dir", type=Path, default=None, help="Output directory")
    parser.add_argument("--parquet", action="store_true", help="Also save Parquet files")
    parser.add_argument("--no-track", action="store_true", help="Don't track run in database")
    parser.add_argument(
        "--districts", nargs="+", metavar="ID", default=None,
        help="Scoped recompute (#628): recompute and rewrite ONLY these districts' lct_calculations rows "
             "(delete + reinsert; every other district's rows are untouched). Space- or comma-separated "
             "NCES ids. The run is recorded as run_type='scoped' and its report/QA cover only these "
             "districts - it never replaces the corpus-wide report. Unknown ids abort the run."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Compute and emit the report/CSVs to --output-dir, but write NOTHING to the database "
             "(no lct_calculations rows, no calculation_runs row; the transaction is read-only). "
             "Combines with --districts and --target-year."
    )
    return parser


def main(argv: Optional[Sequence[str]] = None):
    parser = build_parser()
    args = parser.parse_args(argv)

    district_ids: Optional[List[str]] = None
    if args.districts is not None:
        try:
            district_ids = parse_district_ids(args.districts)
        except ValueError as e:
            parser.error(str(e))
    scoped = district_ids is not None
    dry_run = args.dry_run

    # Determine calculation mode
    if args.target_year:
        calculation_mode = CalculationMode.TARGET_YEAR
        mode_display = f"TARGET_YEAR (enrollment anchored to {args.target_year})"
    else:
        calculation_mode = CalculationMode.BLENDED
        mode_display = "BLENDED (most recent data within REQ-026 window)"

    output_dir = resolve_output_dir(args.output_dir, partial=scoped or dry_run)
    output_dir.mkdir(parents=True, exist_ok=True)
    file_tag = ("dryrun_" if dry_run else "") + ("scoped_" if scoped else "")

    print("=" * 60)
    print("LCT VARIANT CALCULATIONS")
    print("=" * 60)
    print(f"Mode: {mode_display}")
    if scoped:
        shown = ", ".join(district_ids[:10]) + (f", ... (+{len(district_ids) - 10})" if len(district_ids) > 10 else "")
        print(f"Scope: SCOPED to {len(district_ids):,} district(s): {shown}")
    else:
        print("Scope: FULL corpus - a multi-minute job; run it backgrounded, not in a foreground window "
              "that times out at 2 minutes")
    if dry_run:
        print("DRY RUN: nothing is written to the database")
    print(f"Output: {output_dir}")
    print()
    print("SCOPE DEFINITIONS (December 2025):")
    print("-" * 40)
    print("All scopes use K-12 enrollment (exclude Pre-K)")
    print("All scopes exclude Pre-K teachers")
    print()
    print("BASE SCOPES:")
    print("  teachers_only:    K-12 teachers (elem+sec+kinder, NO ungraded)")
    print("  teachers_core:    K-12 teachers + ungraded")
    print("  instructional:    core + coordinators + paras")
    print("  instructional_plus_support: above + counselors + psych + support")
    print("  all:              All staff except Pre-K teachers")
    print()
    print(f"TEACHER-LEVEL VARIANTS — QUARANTINED, {LEVEL_SPLIT_CAVEAT}:")
    print("  teachers_elementary: elem+kinder teachers / K-5 enrollment")
    print("  teachers_secondary:  secondary teachers / 6-12 enrollment")
    print()
    print("SPED SEGMENTATION (January 2026):")
    print("  core_sped:          SPED teachers / SPED enrollment (for audit)")
    print("  teachers_gened:     GenEd teachers / GenEd enrollment")
    print("  instructional_sped: (SPED teachers+paras) / SPED enrollment")
    print()

    # Generate timestamp for all output files
    timestamp = get_utc_timestamp()
    # File naming: include year only for TARGET_YEAR mode
    if args.target_year:
        year_str = args.target_year.replace('-', '_') + "_"
    else:
        year_str = ""  # No year in filename for BLENDED mode
    year_str = file_tag + year_str
    print(f"Timestamp: {timestamp}")
    print()

    with session_scope() as session:
        if dry_run:
            # Belt and braces: not only does this path issue no write, the transaction itself is
            # read-only, so a future edit that adds one fails loudly instead of writing.
            session.execute(text("SET TRANSACTION READ ONLY"))

        if scoped:
            unknown = find_unknown_districts(session, district_ids)
            if unknown:
                print(f"ERROR: unknown district id(s): {', '.join(unknown)} - nothing computed or written.")
                sys.exit(2)

        # Start calculation run tracking (do this early to get run_id). A scoped run is its own
        # calculation_runs row (run_type='scoped'): its rows carry ITS run_id, so lineage says which run
        # produced them, and the corpus-wide 'full' run row is never rewritten with a partial QA summary.
        # A dry run tracks nothing.
        run = None
        if not args.no_track and not dry_run:
            try:
                run = CalculationRun.start_run(
                    session,
                    calculation_mode=calculation_mode,
                    target_year=args.target_year,
                    run_type="scoped" if scoped else "full",
                )
                session.flush()
                print(f"Started calculation run: {run.run_id}")
            except Exception as e:
                print(f"Warning: Could not start run tracking: {e}")
                run = None

        run_id = run.run_id if run else timestamp

        # Calculate all variants
        df, data_year_min, data_year_max = calculate_all_variants(
            session,
            calculation_mode=calculation_mode,
            target_year=args.target_year,
            district_ids=district_ids,
        )

        if len(df) == 0:
            print("No LCT values calculated. Check data availability.")
            if scoped and not dry_run:
                # #1013: a full run would leave these districts no rows; the scoped run must too, or a
                # district re-flagged as shared-service keeps its stale rows forever.
                cleared_count = clear_lct_calculations(
                    session, year=args.target_year if args.target_year else None, district_ids=district_ids)
                session.commit()
                print(f"Cleared {cleared_count:,} stale lct_calculations rows for the requested districts "
                      f"(a full run would leave them none)")
            if run:
                run.fail("No LCT values calculated")
                session.commit()
            sys.exit(1)

        # Apply data safeguards (January 2026)
        df, safeguard_counts = apply_data_safeguards(df)

        # === DB-FIRST APPROACH (January 2026) ===
        # Write calculations to database first, then export CSVs from DB

        # Convert DataFrame to list of dicts for database insertion — through the ONE DataFrame->DB
        # function (#934): under pandas 3 a missing string is NaN, and to_dict() wrote the TEXT 'NaN'
        # into 160k instructional_minutes_year rows. keep_numeric_nan preserves pandas 2's numeric
        # behaviour until #940 decides what an uncomputable (NOT NULL) lct_value should become.
        results_list = db_records(df, keep_numeric_nan=True)

        # Clear existing calculations before writing (DB-first recalculation).
        # write_calculations_to_db appends, and the uq_lct_calculation_v2 unique
        # constraint (district_id, year, grade_level, staff_scope) makes a second run
        # fail unless the conflicting rows are cleared first. A target-year run
        # clears only that year's rows (issue #297 — a full clear destroyed other
        # years' calculations); blended mode writes rows across mixed staff_years,
        # so it still clears the whole table.
        #
        # Scoped (#628): the clear is narrowed to the named districts (delete + reinsert only their rows;
        # blended rows carry mixed staff_years, so the key is the district, not the year). Delete and insert
        # share this one transaction: a failure rolls the scope back to its previous rows.
        # Dry run: neither the clear nor the write happens; the export frame is built from the in-memory
        # records through the same column quantization the table applies.
        year_for_db = args.target_year if args.target_year else 'blended'
        if dry_run:
            inserted_count = 0
            print(f"\nDRY RUN: would clear + rewrite {len(results_list):,} calculations "
                  f"for {df['district_id'].nunique():,} districts - skipped")
            df_from_db, output_files = _write_export_csvs(
                export_frame_from_records(results_list), output_dir, timestamp, year_str
            )
        else:
            cleared_count = clear_lct_calculations(
                session,
                year=args.target_year if args.target_year else None,
                district_ids=district_ids,
            )
            if cleared_count:
                print(f"Cleared {cleared_count:,} existing calculations before recalculation")
            inserted_count = write_calculations_to_db(
                session, results_list, run_id, year_for_db
            )

            # Export CSVs from database
            df_from_db, output_files = export_lct_from_db(
                session, run_id, output_dir, timestamp, year_str
            )

        # Use the database export as our source of truth
        df = df_from_db

        # Filter for valid LCT (0 < LCT <= 360 for all scopes)
        # SPED scopes that would exceed 360 are capped with WARN_SPED_RATIO_CAP flag
        valid_df = df[(df['lct_value'] > 0) & (df['lct_value'] <= 360)]
        valid_file = output_dir / f"lct_all_variants_{year_str}valid_{timestamp}.csv"
        # Note: valid_file is already created by export_lct_from_db

        # Generate and save summary statistics
        summary = generate_summary_statistics(valid_df)
        summary_file = output_dir / f"lct_variants_summary_{year_str}{timestamp}.csv"
        summary.to_csv(summary_file, index=False)
        print(f"Saved summary to {summary_file}")

        # Generate state-level summary
        state_summary = generate_state_summary(valid_df)
        state_file = output_dir / f"lct_variants_by_state_{year_str}{timestamp}.csv"
        state_summary.to_csv(state_file, index=False)
        print(f"Saved state summary to {state_file}")

        # Print summary report
        print("\n" + "=" * 60)
        print("LCT VARIANTS SUMMARY (Valid: 0 < LCT <= 360)")
        print("=" * 60)
        print()

        # Order scopes for display
        scope_order = ["teachers_only", "teachers_elementary", "teachers_secondary",
                       "core_sped", "teachers_gened", "instructional_sped",
                       "teachers_core", "instructional", "instructional_plus_support", "all"]

        for scope in scope_order:
            row = summary[summary['staff_scope'] == scope]
            if len(row) == 0:
                continue
            row = row.iloc[0]
            print(f"{scope.upper()}:")
            if scope in QUARANTINED_SCOPES:
                print(f"  QUARANTINED — {QUARANTINED_SCOPES[scope]}")
            print(f"  Districts: {int(row['districts']):,}")
            print(f"  Mean LCT:  {row['mean']:.1f} minutes")
            print(f"  Median:   {row['median']:.1f} minutes")
            print(f"  Std Dev:   {row['std']:.1f} minutes")
            print(f"  Range:    {row['min']:.1f} - {row['max']:.1f} minutes")
            print()

        # Generate comparison text report
        report_file = output_dir / f"lct_variants_report_{year_str}{timestamp}.txt"
        utc_now = datetime.now(timezone.utc)
        with open(report_file, "w") as f:
            f.write("=" * 60 + "\n")
            f.write("LCT VARIANT COMPARISON REPORT\n")
            f.write("=" * 60 + "\n\n")
            f.write(f"Generated: {utc_now.strftime('%Y-%m-%dT%H:%M:%SZ')} (UTC)\n")
            f.write(f"Mode: {mode_display}\n")
            if data_year_min and data_year_max:
                f.write(f"Data Range: {data_year_min} to {data_year_max}\n")
            if args.target_year:
                f.write(f"Target Year: {args.target_year}\n")
            f.write("\n")

            f.write("KEY METHODOLOGY DECISIONS (December 2025):\n")
            f.write("-" * 40 + "\n")
            f.write("- ALL scopes use K-12 enrollment (Pre-K excluded)\n")
            f.write("- ALL scopes exclude Pre-K teachers\n")
            f.write("- Ungraded teachers EXCLUDED from teachers_only variants\n")
            f.write("- Ungraded teachers INCLUDED in other scopes\n\n")

            f.write("SCOPE DEFINITIONS:\n")
            f.write("-" * 40 + "\n")
            f.write("teachers_only:           K-12 teachers (elem+sec+kinder, NO ungraded)\n")
            f.write("teachers_elementary:     Elementary+Kinder teachers / K-5 enrollment [QUARANTINED]\n")
            f.write("teachers_secondary:      Secondary teachers / 6-12 enrollment [QUARANTINED]\n")
            f.write("core_sped:               SPED teachers / SPED enrollment (for audit)\n")
            f.write("teachers_gened:          GenEd teachers / GenEd enrollment\n")
            f.write("instructional_sped:      (SPED teachers+paras) / SPED enrollment\n")
            f.write("teachers_core:           K-12 teachers + ungraded\n")
            f.write("instructional:           core + coordinators + paraprofessionals\n")
            f.write("instructional_plus_support: above + counselors + psychologists + support\n")
            f.write("all:                     All staff except Pre-K teachers\n\n")

            f.write("SUMMARY STATISTICS:\n")
            f.write("-" * 40 + "\n")

            for scope in scope_order:
                row = summary[summary['staff_scope'] == scope]
                if len(row) == 0:
                    continue
                row = row.iloc[0]
                f.write(f"\n{scope.upper()}:\n")
                if scope in QUARANTINED_SCOPES:
                    f.write(f"  QUARANTINED — {QUARANTINED_SCOPES[scope]}\n")
                f.write(f"  Districts with valid LCT: {int(row['districts']):,}\n")
                f.write(f"  Mean LCT:   {row['mean']:.1f} minutes\n")
                f.write(f"  Median:    {row['median']:.1f} minutes\n")
                f.write(f"  Std Dev:   {row['std']:.1f} minutes\n")
                f.write(f"  Range:     {row['min']:.1f} - {row['max']:.1f} minutes\n")

            f.write("\n" + "=" * 60 + "\n")
            f.write("INTERPRETATION NOTES:\n")
            f.write("=" * 60 + "\n\n")
            f.write("- Higher LCT values indicate more theoretical one-on-one time\n")
            f.write("- 'teachers_only' is the most conservative K-12 measure\n")
            f.write("- 'teachers_elementary' / 'teachers_secondary' do NOT show level differences across states:\n")
            f.write(f"  {LEVEL_SPLIT_CAVEAT}\n")
            f.write("- 'instructional' is recommended for policy discussions\n")
            f.write("- 'all' shows maximum resource investment\n")
            f.write("- Compare across scopes to understand staffing mix impact\n")

        print(f"Saved report to {report_file}")

        # Summary of QA issues
        qa_df = df[df['level_lct_notes'].map(data_quality_notes) != '']
        if len(qa_df) > 0:
            print(f"\nDistricts with level LCT QA notes: {qa_df['district_id'].nunique()}")

        # Add summary files to output_files (detail and valid already added by export_lct_from_db)
        output_files.extend([
            str(summary_file),
            str(state_file),
            str(report_file),
        ])

        # Generate and save QA report (JSON)
        # Pass data range info instead of single year
        data_range_str = f"{data_year_min} to {data_year_max}" if data_year_min and data_year_max else "unknown"
        qa_report = generate_qa_report(df, valid_df, summary, timestamp, data_range_str, safeguard_counts)
        qa_report['calculation_mode'] = calculation_mode.value
        qa_report['target_year'] = args.target_year
        qa_report['data_year_min'] = data_year_min
        qa_report['data_year_max'] = data_year_max
        # A scoped / dry-run report describes a PARTIAL or hypothetical corpus: say so IN the artifact
        # (means, pass rate and hierarchy checks below are over the scope only).
        if scoped:
            qa_report['metadata']['scope'] = {"districts": district_ids}
        if dry_run:
            qa_report['metadata']['dry_run'] = True
        qa_file = output_dir / f"lct_qa_report_{year_str}{timestamp}.json"
        with open(qa_file, 'w') as f:
            json.dump(qa_report, f, indent=2)
        print(f"Saved QA report to {qa_file}")
        output_files.append(str(qa_file))

        # Print QA summary
        print("\n" + "=" * 60)
        print("QA DASHBOARD")
        print("=" * 60)
        print(f"Status: {qa_report['overall_status']}")
        print(f"Pass Rate: {qa_report['data_quality']['pass_rate']}%")
        print(f"Hierarchy Checks:")
        for check, result in qa_report['hierarchy_validation'].items():
            status = "✓" if result['passed'] else "✗"
            print(f"  {status} {check}")
        for scope, caveat in qa_report['quarantined_scopes'].items():
            print(f"  [Q] {scope}: QUARANTINED — {caveat}")
        if qa_report['outliers']:
            print(f"Outliers Detected: {len(qa_report['outliers'])}")

        # Print safeguard summary (January 2026)
        print("\nData Safeguards (flagged records):")
        safeguards = qa_report.get('safeguards', {})
        for flag, count in sorted(safeguards.items()):
            if count > 0:
                flag_type = "ERR" if flag.startswith("ERR") else "WARN"
                print(f"  [{flag_type}] {flag}: {count:,}")
        total_safeguard_flags = sum(safeguards.values())
        if total_safeguard_flags == 0:
            print("  No safeguard flags triggered")

        # Parquet export (optional)
        if args.parquet:
            print("\nSaving Parquet files...")
            if PARQUET_AVAILABLE:
                # Get file paths from output_files list
                detail_file_path = Path(output_files[0]) if output_files else None
                valid_file_path = Path(output_files[1]) if len(output_files) > 1 else None
                if detail_file_path and save_parquet(df, detail_file_path):
                    parquet_file = detail_file_path.with_suffix('.parquet')
                    print(f"  Saved {parquet_file}")
                    output_files.append(str(parquet_file))
                if valid_file_path and save_parquet(valid_df, valid_file_path):
                    parquet_file = valid_file_path.with_suffix('.parquet')
                    print(f"  Saved {parquet_file}")
                    output_files.append(str(parquet_file))
            else:
                print("  Parquet not available. Install pyarrow: pip install pyarrow")

        # Complete calculation run tracking
        if run:
            try:
                run.complete(
                    districts_processed=df['district_id'].nunique(),
                    calculations_created=len(df),
                    output_files=output_files,
                    qa_summary=qa_report,
                    data_year_min=data_year_min,
                    data_year_max=data_year_max,
                )
                session.commit()
                print(f"\nCalculation run completed: {run.run_id}")
                print(f"  Calculations in database: {inserted_count:,}")
            except Exception as e:
                print(f"\nWarning: Could not complete run tracking: {e}")

        if scoped:
            missing = sorted(set(district_ids) - set(df['district_id']))
            if missing:
                print(f"\nNOTE: no rows computed for {len(missing)} requested district(s): "
                      f"{', '.join(missing)} (shared-service entity, or no staff/K-12 enrollment data); "
                      f"{'a real run would leave' if dry_run else 'they now have'} no lct_calculations rows, "
                      f"exactly as a full run would give them")

        print("\n" + "=" * 60)
        print("DRY RUN COMPLETE - database unchanged" if dry_run else "CALCULATION COMPLETE")
        print("=" * 60)


if __name__ == "__main__":
    main()
