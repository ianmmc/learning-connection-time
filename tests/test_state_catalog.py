"""Fitness tests for docs/state-integrations/state_data_catalog.yaml — the
source of truth for the SEA data-collection campaign.

The catalog is written by probe/acquisition agents in structured records;
these tests keep the record shape honest so fleet edits can't silently drift
(same pattern as tests/test_arch_manifest.py for arch-manifest.json).
"""

import re
from pathlib import Path

import pytest
import yaml

CATALOG_PATH = Path(__file__).parent.parent / 'docs' / 'state-integrations' / 'state_data_catalog.yaml'

US_STATE_CODES = {
    'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'FL', 'GA', 'HI', 'ID',
    'IL', 'IN', 'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN', 'MS',
    'MO', 'MT', 'NE', 'NV', 'NH', 'NJ', 'NM', 'NY', 'NC', 'ND', 'OH', 'OK',
    'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT', 'VT', 'VA', 'WA', 'WV',
    'WI', 'WY',
}
TERRITORY_CODES = {'DC', 'PR', 'VI', 'GU', 'AS', 'MP'}

DATA_TYPES = {'enrollment', 'staffing', 'sped', 'crosswalk_ids', 'frpm_ell'}
INTEGRATION_STATUSES = {'none', 'crosswalk-only', 'partial', 'integrated'}


@pytest.fixture(scope='module')
def catalog():
    with open(CATALOG_PATH) as f:
        return yaml.safe_load(f)


def test_catalog_loads_and_has_top_level_shape(catalog):
    assert set(catalog) >= {'meta', 'consolidated_sources', 'states'}
    assert catalog['meta']['version']


def test_full_entity_coverage(catalog):
    codes = [s['code'] for s in catalog['states']]
    assert len(codes) == len(set(codes)), 'duplicate state records'
    assert set(codes) == US_STATE_CODES | TERRITORY_CODES


def test_every_state_record_has_required_fields(catalog):
    required = {'code', 'name', 'portals', 'integration', 'data',
                'probes', 'acquisitions', 'flags'}
    for s in catalog['states']:
        missing = required - set(s)
        assert not missing, f"{s.get('code', '?')}: missing {missing}"
        assert set(s['data']) == DATA_TYPES, f"{s['code']}: data types {set(s['data'])}"
        assert s['integration']['status'] in INTEGRATION_STATUSES, s['code']


def test_availability_and_flag_values_from_vocab(catalog):
    avail_vocab = set(catalog['meta']['availability_vocab'])
    flags_vocab = set(catalog['meta']['flags_vocab'])
    for s in catalog['states']:
        for dtype, rec in s['data'].items():
            assert rec['availability'] in avail_vocab, \
                f"{s['code']}.{dtype}: {rec['availability']!r}"
            assert isinstance(rec['urls'], list), f"{s['code']}.{dtype}: urls not a list"
        for flag in s['flags']:
            assert flag in flags_vocab, f"{s['code']}: unknown flag {flag!r}"


def test_years_are_quoted_strings_not_yaml_scalars(catalog):
    """YAML's loose typing can silently turn 2024 into an int or NO into a
    bool (the Norway problem). Years must survive as strings."""
    for s in catalog['states']:
        assert isinstance(s['code'], str) and re.fullmatch(r'[A-Z]{2}', s['code'])
        for dtype, rec in s['data'].items():
            year = rec.get('year')
            assert year is None or isinstance(year, str), \
                f"{s['code']}.{dtype}: year {year!r} is {type(year).__name__}, want str"


def test_probe_receipts_are_structured(catalog):
    """Probe agents must leave auditable receipts, not prose."""
    for s in catalog['states']:
        for probe in s['probes']:
            missing = {'date', 'urls_tried', 'outcome'} - set(probe)
            assert not missing, f"{s['code']} probe: missing {missing}"


@pytest.mark.parametrize(('code', 'urls'), [
    ('KS', {'https://datacentral.ksde.org/', 'https://datacentral.ksde.gov/'}),
    ('PA', {'https://data.pa.gov/resource/4i7t-z435.json'
            '?%24select=min%28school_year%29%2Cmax%28school_year%29%2Ccount%28%2A%29'}),
], ids=['KS', 'PA'])
def test_december_catalog_corrections_keep_their_probe_evidence(catalog, code, urls):
    state = next(s for s in catalog['states'] if s['code'] == code)
    assert any(p['date'] == '2026-12-29' and urls <= set(p['urls_tried'])
               for p in state['probes']), code


def test_acquisition_receipts_are_structured(catalog):
    """Every acquisition receipt must be well-formed: required fields, a
    valid-shaped sha256, and a path under data/raw/state/.

    Does NOT assert the file exists on disk: data/raw/ is entirely
    gitignored (718MB+ of regenerable government downloads has no business
    in git — see .gitignore and CLAUDE.md's DB-is-working-store/JSON-is-
    receipts principle), so a clean CI checkout will never have these files.
    The receipt itself (source_url + sha256 + size) IS the committed audit
    trail; the binary is a local-machine concern. See
    test_acquisition_receipts_that_exist_locally_match_their_sha256 for the
    integrity check that DOES run when the file happens to be present."""
    for s in catalog['states']:
        for acq in s['acquisitions']:
            missing = {'source_url', 'retrieved', 'path', 'sha256'} - set(acq)
            assert not missing, f"{s['code']} acquisition: missing {missing}"
            assert re.fullmatch(r'[0-9a-f]{64}', acq['sha256']), \
                f"{s['code']}: bad sha256 {acq['sha256']!r}"
            assert acq['path'].startswith('data/raw/state/'), \
                f"{s['code']}: acquisition path outside data/raw/state/: {acq['path']!r}"


def test_acquisition_receipts_that_exist_locally_match_their_sha256(catalog):
    """For whichever acquired files happen to be present in this checkout
    (a dev machine that ran the acquisition script, not CI), verify the
    on-disk content still matches the recorded hash — catches silent
    corruption or someone re-running acquisition against a changed source
    without updating the receipt."""
    import hashlib

    repo_root = CATALOG_PATH.parent.parent.parent
    checked = 0
    for s in catalog['states']:
        for acq in s['acquisitions']:
            fpath = repo_root / acq['path']
            if not fpath.exists():
                continue
            checked += 1
            actual = hashlib.sha256(fpath.read_bytes()).hexdigest()
            assert actual == acq['sha256'], \
                f"{s['code']} {acq['path']}: on-disk sha256 {actual} != receipt {acq['sha256']}"
    if checked == 0:
        pytest.skip('no acquired files present in this checkout (expected in CI — data/raw/ is gitignored)')


def test_generated_docs_are_not_stale(catalog):
    """STATE_DATA_AVAILABILITY_ASSESSMENT.md and ACQUISITION_PLAN.md are
    derived from the catalog by gen_state_assessment.py and must never be
    hand-edited — regenerating from the current catalog must reproduce the
    committed files byte-for-byte (modulo the 'Regenerated:'/'Generated:'
    date line, which legitimately changes on every run)."""
    import importlib.util

    repo_root = CATALOG_PATH.parent.parent.parent
    script_path = repo_root / 'infrastructure' / 'scripts' / 'utilities' / 'gen_state_assessment.py'
    spec = importlib.util.spec_from_file_location('gen_state_assessment', script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def normalize(text):
        return re.sub(r'\*\*(Regenerated|Generated):\*\*.*', '', text)

    committed_assessment = normalize(mod.ASSESSMENT_PATH.read_text())
    committed_plan = normalize(mod.PLAN_PATH.read_text())
    committed_queue_md = normalize(mod.QUEUE_MD_PATH.read_text())
    committed_queue_csv = mod.QUEUE_CSV_PATH.read_text()  # no date line to strip

    # Regenerate into the real paths (idempotent — a no-op if nothing drifted)
    # then read back and restore if this run happened to change anything.
    original_bytes = {p: p.read_bytes() for p in
                       (mod.ASSESSMENT_PATH, mod.PLAN_PATH, mod.QUEUE_MD_PATH, mod.QUEUE_CSV_PATH)}
    try:
        states = mod.gen_assessment(catalog, today='REGEN-DATE')
        mod.gen_acquisition_plan(states, today='REGEN-DATE')
        mod.gen_manual_work_queue(states, today='REGEN-DATE')
        regenerated_assessment = normalize(mod.ASSESSMENT_PATH.read_text())
        regenerated_plan = normalize(mod.PLAN_PATH.read_text())
        regenerated_queue_md = normalize(mod.QUEUE_MD_PATH.read_text())
        regenerated_queue_csv = mod.QUEUE_CSV_PATH.read_text()
    finally:
        for path, data in original_bytes.items():
            path.write_bytes(data)

    assert committed_assessment == regenerated_assessment, (
        'STATE_DATA_AVAILABILITY_ASSESSMENT.md is stale or was hand-edited — '
        're-run infrastructure/scripts/utilities/gen_state_assessment.py')
    assert committed_plan == regenerated_plan, (
        'ACQUISITION_PLAN.md is stale or was hand-edited — '
        're-run infrastructure/scripts/utilities/gen_state_assessment.py')
    assert committed_queue_md == regenerated_queue_md, (
        'MANUAL_WORK_QUEUE.md is stale or was hand-edited — '
        're-run infrastructure/scripts/utilities/gen_state_assessment.py')
    assert committed_queue_csv == regenerated_queue_csv, (
        'MANUAL_WORK_QUEUE.csv is stale or was hand-edited — '
        're-run infrastructure/scripts/utilities/gen_state_assessment.py')
