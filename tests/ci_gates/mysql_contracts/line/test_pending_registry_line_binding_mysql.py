"""The pending registry must verify the effective customer binding on real MySQL."""
from contextlib import closing
from pathlib import Path
import runpy

import pymysql

from infrastructure.mysql.client_registry_query_repository import MySqlClientRegistryQueryRepository


_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]


def test_real_mysql_pending_registry_binding_requires_both_projections(disposable_database):
    scenarios = (
        ("valid", True, "customer", "bound", True, True),
        ("raw-only", True, None, None, False, False),
        ("binding-only", False, "customer", "bound", True, False),
        ("different-line-id", True, "customer", "bound", False, False),
        ("different-role", True, "staff", "bound", True, False),
        ("different-reference", True, "customer", "bound", True, False),
        ("revoked", True, "customer", "revoked", True, False),
        ("pending-review", True, "customer", "pending_review", True, False),
        ("revocation-pending", True, "customer", "revocation_pending", True, False),
    )
    with closing(pymysql.connect(**disposable_database)) as connection:
        repository = MySqlClientRegistryQueryRepository(connection)
        for index, (name, has_owner, role, status, same_user, expected) in enumerate(scenarios):
            owner_user = f"U-registry-owner-{index}"
            binding_user = owner_user if same_user else f"U-registry-different-{index}"
            client_name = f"Synthetic pending registry {name}"
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO clients (name,created_at,identity_status,line_user_id) "
                    "VALUES (%s,'2026-12-29 00:00:00','一般市民',%s)",
                    (client_name, owner_user if has_owner else None),
                )
                client_id = cursor.lastrowid
                if role:
                    cursor.execute("INSERT INTO line_platform_users (line_user_id) VALUES (%s)", (binding_user,))
                    cursor.execute(
                        "INSERT INTO line_identity_role_bindings "
                        "(line_user_id,subject_type,binding_status,subject_reference) VALUES (%s,%s,%s,%s)",
                        (binding_user, role, status, str(client_id if name != "different-reference" else client_id + 100000)),
                    )
            result = repository.list_approved_pending_case_citizens(query=client_name)
            assert result["total"] == 1
            assert result["items"][0]["line_bound"] is expected
            assert "line_user_id" not in result["items"][0]
