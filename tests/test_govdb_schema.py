"""#1391: run this file alone on an empty governance DB to exercise first use."""
import pytest
from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb


@pytest.mark.govdb
def test_marker_alone_provides_governance_schema():
    # No fixture argument: the marker alone must have prepared the schema.
    try:
        gdb.get_engine().connect().close()
    except Exception as e:
        pytest.skip(f"governance Postgres unavailable: {type(e).__name__}: {e}")
    # Some tests open their own connections, so setup cannot depend on gov_session.
    with gdb.session_scope() as con:
        for name in ("batch_district", "label", "dispatch_draft", "extraction_request",
                     "stage8_approval", "capture", "district", "current_state"):
            assert con.scalar(text("SELECT to_regclass(:name)"), {"name": name}) is not None, name
