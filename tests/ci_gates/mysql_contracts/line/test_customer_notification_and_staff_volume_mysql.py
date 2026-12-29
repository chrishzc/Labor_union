"""Real MySQL recipient fallback and staff order agreed-volume contracts."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import runpy

import pymysql

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from infrastructure.mysql.customer_service_repository import MySqlCustomerServiceRepository
from infrastructure.mysql.line_notification_repository import MySqlLineNotificationRepository
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload

_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]


def test_customer_notification_fallback_reads_canonical_order_owner_and_exact_bound_role(disposable_database):
    scenarios = (
        ("cross-case", "customer", "bound", None, True),
        ("null-case", "customer", "bound", None, True),
        ("revoked", "customer", "revoked", None, False),
        ("pending-revocation", "customer", "revocation_pending", None, False),
        ("wrong-role", "staff", "bound", None, False),
        ("prefix-reference", "customer", "bound", "prefix", False),
        ("padded-reference", "customer", "bound", "padded", False),
        ("wrong-reference", "customer", "bound", "wrong", False),
        ("wrong-line-id", "customer", "bound", "line", False),
        ("case-sensitive-line-id", "customer", "bound", "case", False),
        ("raw-only", None, None, None, False),
    )
    with closing(pymysql.connect(**disposable_database)) as connection:
        repository = MySqlLineNotificationRepository(connection)
        expected = []
        with connection.cursor() as cursor:
            for index, (label, role, status, difference, allowed) in enumerate(scenarios):
                case_no = f"SYNTH-RECIPIENT-{index}"
                owner_user = f"U-fixture-canonical-{index}"
                # Both legacy case_no and canonical client_id foreign keys remain
                # valid. The lookup must choose the actual orders.client_id owner.
                if label in {"cross-case", "null-case"}:
                    cursor.execute("INSERT INTO clients(case_no,name,line_user_id) VALUES(%s,%s,%s)",
                                   (case_no, "Synthetic legacy decoy", f"U-fixture-decoy-{index}"))
                    decoy = cursor.lastrowid
                    cursor.execute("INSERT INTO line_platform_users(line_user_id) VALUES(%s)", (f"U-fixture-decoy-{index}",))
                    cursor.execute(
                        "INSERT INTO line_identity_role_bindings(line_user_id,subject_type,binding_status,subject_reference) "
                        "VALUES(%s,'customer','bound',%s)", (f"U-fixture-decoy-{index}", str(decoy)),
                    )
                    owner_case = f"SYNTH-OWNER-{index}" if label == "cross-case" else None
                else:
                    owner_case = case_no
                cursor.execute("INSERT INTO clients(case_no,name,line_user_id) VALUES(%s,'Synthetic owner',%s)",
                               (owner_case, owner_user))
                owner_id = cursor.lastrowid
                cursor.execute("INSERT INTO orders(case_no,client_id,status) VALUES(%s,%s,'訂單成立')",
                               (case_no, owner_id))
                if role is not None:
                    reference = str(owner_id)
                    if difference == "prefix":
                        reference += "abc"
                    elif difference == "padded":
                        reference += " "
                    elif difference == "wrong":
                        reference = str(owner_id + 100000)
                    binding_user = (
                        f"U-fixture-unrelated-{index}" if difference == "line"
                        else owner_user.upper() if difference == "case"
                        else owner_user
                    )
                    cursor.execute("INSERT INTO line_platform_users(line_user_id) VALUES(%s)", (binding_user,))
                    cursor.execute(
                        "INSERT INTO line_identity_role_bindings(line_user_id,subject_type,binding_status,subject_reference) "
                        "VALUES(%s,%s,%s,%s)", (binding_user, role, status, reference),
                    )
                if label in {"cross-case", "null-case", "revoked", "wrong-reference"}:
                    # Existing joined rows are retained as history even after
                    # the canonical customer changes. Current owner must win.
                    historical_user = (f"U-fixture-decoy-{index}" if label == "cross-case" else owner_user)
                    cursor.execute(
                        "INSERT INTO line_order_group_bindings(case_no,group_id,binding_status,aggregate_version) "
                        "VALUES(%s,%s,'bound',1)",
                        (case_no, f"C-synthetic-recipient-{index}"),
                    )
                    cursor.execute(
                        "INSERT INTO line_order_group_participants(case_no,participant_type,line_user_id,invitation_status) "
                        "VALUES(%s,'customer',%s,'joined')", (case_no, historical_user),
                    )
                expected.append((case_no, owner_user if allowed else None))
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("START TRANSACTION READ ONLY")
        for case_no, owner_user in expected:
            recipient = repository._resolve_recipient("client.bound_case", {"case_no": case_no})
            assert (recipient.identity.value if recipient else None) == owner_user, case_no
        connection.rollback()


def test_staff_order_query_reads_bound_segments_and_keeps_legacy_scalar(disposable_database):
    self_pay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0), HourlyRates(0, 350), HourlyRates(0, 320))
    entitlement = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120), HourlyRates(300, 350), HourlyRates(300, 320),
                                   daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(24, Decimal(13), self_pay), ServicePricingPlan(20, Decimal(8), entitlement))
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic staff volume','active')")
            staff_id = cursor.lastrowid
            for case_no, days, hours, segmented in (
                ("SYNTH-STAFF-SEGMENTS", 44, 13, True),
                ("SYNTH-STAFF-SCALAR", 20, 4, False),
            ):
                cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic client','補助市民')",
                               (case_no,))
                client_id = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO orders(case_no,client_id,status,service_days,service_hours_per_day) "
                    "VALUES(%s,%s,'訂單成立',%s,%s)", (case_no, client_id, days, hours),
                )
                cursor.execute(
                    "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) "
                    "VALUES(%s,%s,1,'planned')", (case_no, staff_id),
                )
                if segmented:
                    _append_case_pricing_event(cursor, case_no, 0, ordered_plans_payload(entitlement, plans),
                                               "synthetic", "ordered staff view fixture")
        connection.commit()
        with connection.cursor() as cursor:
            cursor.execute("START TRANSACTION READ ONLY")
        rows = {row["case_no"]: row for row in MySqlCustomerServiceRepository(connection).staff_orders(staff_id, "")}
        assert set(rows) == {"SYNTH-STAFF-SEGMENTS", "SYNTH-STAFF-SCALAR"}
        segmented = rows["SYNTH-STAFF-SEGMENTS"]
        assert segmented["service_days"] == 44 and segmented["service_hours_per_day"] == 13
        assert segmented["service_plan_segments"] == [
            {"service_days": 24, "daily_hours": 13},
            {"service_days": 20, "daily_hours": 8},
        ]
        assert segmented["total_service_hours"] == 472
        assert "pricing_override_event_id" not in segmented
        assert "service_plan_segments" not in rows["SYNTH-STAFF-SCALAR"]
        assert rows["SYNTH-STAFF-SCALAR"]["service_hours_per_day"] == 4
        connection.rollback()
