"""#1391: run this file alone on an empty governance DB to exercise first use."""
import pytest
from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb


@pytest.mark.govdb
def test_marker_alone_provides_governance_schema(_govdb_schema):
    if not _govdb_schema:
        pytest.skip("governance Postgres unavailable")
    # Some tests open their own connections, so setup cannot depend on gov_session.
    with gdb.session_scope() as con:
        for name in ("batch_district", "label", "dispatch_draft", "extraction_request",
                     "stage8_approval", "capture", "district", "current_state"):
            assert con.scalar(text("SELECT to_regclass(:name)"), {"name": name}) is not None, name
