"""Survey completion must be based on an attached BeClass row, not HCM metadata."""
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace

import pytest

from domains.line.identities import LineIdentityFlowId, LineUserId
from domains.line.identity_binding import LineBindingSubjectType
from domains.line.identity_flow import (
    LineIdentityFlowPurpose,
    LineIdentityFlowSnapshot,
    LineIdentityFlowStatus,
)
from infrastructure.mysql.line_identity_owner_adapters import (
    MySqlCustomerIdentityOwnerAdapter,
    _candidate,
)
from subsystems.line.identity_application import LineIdentityApplication
from subsystems.line.identity_contracts import CustomerIdentityProof, LineIdentityPreviewStatus


class _SQLiteReadAdapter:
    """Run the portable SELECT against actual relations, translating placeholders only."""

    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def cursor(self):
        with closing(self.connection.cursor()) as cursor:
            def execute(sql, params):
                cursor.execute(sql.replace("%s", "?"), params)

            yield SimpleNamespace(execute=execute, fetchall=lambda: [dict(row) for row in cursor.fetchall()])


@pytest.mark.parametrize(
    "case_no,notes,baby_info,residence_type,admin_notes,records,bound,completed",
    [
        ("S1", "HCM notes", "HCM baby info", "HCM residence", "", [], False, False),
        ("S1", "HCM notes", "", "", "", [], True, False),
        ("S1", "", "", "", "", [(1, None, None)], False, True),
        ("S1", "", "", "", "", [(None, "S1", None)], True, True),
        ("S1", "", "", "", "STATE_B_UNFILLED_SURVEY", [(1, "S1", None)], False, False),
        ("S1", "HCM notes", "", "", "", [(None, "OTHER", "S1")], False, False),
        (None, "HCM notes", "", "", "", [(None, None, None)], False, False),
        ("", "HCM notes", "", "", "", [(None, "", None)], False, False),
        (None, "", "", "", "", [(1, None, None)], True, True),
    ],
)
def test_preview_customer_resolves_real_survey_relation(
    case_no, notes, baby_info, residence_type, admin_notes, records, bound, completed,
):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE clients(
                id INTEGER, name TEXT, phone TEXT, case_no TEXT, line_user_id TEXT,
                notes TEXT, baby_info TEXT, residence_type TEXT, admin_notes TEXT
            );
            CREATE TABLE beclass_records(client_id INTEGER, bound_case_no TEXT, query_no TEXT);
            """
        )
        user = LineUserId("synthetic-line-user")
        connection.execute(
            "INSERT INTO clients VALUES (1,?,?,?,?,?,?,?,?)",
            ("Synthetic", "0900-000-000", case_no, user.value if bound else None,
             notes, baby_info, residence_type, admin_notes),
        )
        connection.executemany("INSERT INTO beclass_records VALUES (?,?,?)", records)
        flow_id = LineIdentityFlowId("synthetic-customer-flow")
        now = datetime(2026, 12, 28, tzinfo=timezone.utc)
        flow = LineIdentityFlowSnapshot(
            flow_id, LineIdentityFlowPurpose.CUSTOMER_BINDING, user,
            LineIdentityFlowStatus.ACTIVE, now + timedelta(minutes=5), "synthetic-key",
        )
        unit = SimpleNamespace(
            identity_flows={flow_id: flow},
            identities=SimpleNamespace(get=lambda *_: None),
            customers=MySqlCustomerIdentityOwnerAdapter(_SQLiteReadAdapter(connection)),
        )
        application = LineIdentityApplication(lambda: nullcontext(unit), lambda: now)
        preview = application.preview_customer(flow_id, user, CustomerIdentityProof("Synthetic", "0900000000"))
        assert preview.status is (
            LineIdentityPreviewStatus.ALREADY_BOUND if bound else LineIdentityPreviewStatus.MATCHED
        )
        assert preview.candidate is not None
        assert preview.candidate.has_completed_survey is completed


def test_legacy_injected_rows_without_new_column_preserve_existing_semantics():
    base = {"id": 1, "case_no": "S1", "line_user_id": None}
    assert not _candidate(LineBindingSubjectType.CUSTOMER, base).has_completed_survey
    assert _candidate(
        LineBindingSubjectType.CUSTOMER, {**base, "notes": "old projection"}
    ).has_completed_survey
    assert not _candidate(
        LineBindingSubjectType.CUSTOMER,
        {**base, "notes": "old projection", "admin_notes": "STATE_B_UNFILLED_SURVEY"},
    ).has_completed_survey
    assert _candidate(LineBindingSubjectType.STAFF, {**base, "has_beclass_record": 0}).has_completed_survey
