"""The deployed MySQL owner adapter resolves completion from both BeClass links."""
from contextlib import closing
from pathlib import Path
import runpy

import pymysql

from infrastructure.mysql.line_identity_owner_adapters import MySqlCustomerIdentityOwnerAdapter
from subsystems.line.identity_contracts import CustomerIdentityProof


_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]


def test_real_mysql_customer_survey_projection(disposable_database):
    scenarios = (
        ("HCM only", "SURVEY-101", "HCM notes", None, "none", False),
        ("Client link", "SURVEY-102", None, None, "client", True),
        ("Case link", "SURVEY-103", None, None, "case", True),
        ("Unbound import", "SURVEY-104", "HCM notes", None, "query", False),
        ("Explicit unfilled", "SURVEY-105", "HCM notes", "STATE_B_UNFILLED_SURVEY", "both", False),
        ("No case number", None, "HCM notes", None, "empty", False),
        ("Empty case number", "", "HCM notes", None, "empty", False),
    )
    with closing(pymysql.connect(**disposable_database)) as connection:
        adapter = MySqlCustomerIdentityOwnerAdapter(connection)
        for name, case_no, notes, admin_notes, link, expected in scenarios:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO clients (name,phone,case_no,notes,admin_notes) VALUES (%s,%s,%s,%s,%s)",
                    (name, "0900-000-000", case_no, notes, admin_notes),
                )
                client_id = cursor.lastrowid
                if link != "none":
                    cursor.execute(
                        "INSERT INTO beclass_records (client_id,bound_case_no,query_no) VALUES (%s,%s,%s)",
                        (client_id if link in {"client", "both"} else None,
                         case_no if link in {"case", "both", "empty"} else None,
                         case_no if link == "query" else None),
                    )
            candidate = adapter.resolve_customer(CustomerIdentityProof(name, "0900000000"))
            assert candidate is not None
            assert candidate.subject_reference == str(client_id)
            assert candidate.has_completed_survey is expected
