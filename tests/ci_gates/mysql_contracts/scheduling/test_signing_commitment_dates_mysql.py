"""Disposable native-MySQL proof of signature date and customer authority."""

from contextlib import closing
from datetime import date
from hashlib import sha256
from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import uuid4

import pymysql
import pytest

from infrastructure.db.external_staff_completion_port import MySqlExternalStaffCompletionPort
from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
from infrastructure.mysql.order_contract_completion_repository import _select_order
from shared_kernel.identities import ActorContext
from subsystems.contract_signing.client_contract_application import _client_template_facts
from subsystems.contract_signing.staff_contract_application import _staff_template_facts


_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]


def _seed_case(connection, *, manual_rest, incomplete=False, owner_case_is_null=False):
    case = "SIGN-" + uuid4().hex[:18]
    first = date(2031, 10, 9)
    holiday = date(2031, 10, 10)
    second = date(2031, 10, 11) if manual_rest else holiday
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clients(case_no,name,service_type,identity_status) "
            "VALUES(%s,'Synthetic canonical customer','連續服務','一般市民')",
            (None if owner_case_is_null else case + "-OLD",),
        )
        customer_id = int(cursor.lastrowid)
        # The legacy FK still references clients.case_no. It is not owner
        # authority: a different row may exist solely for that old relation.
        cursor.execute(
            "INSERT INTO clients(case_no,name,service_type,identity_status) "
            "VALUES(%s,'Synthetic unrelated row','週休2日','非市民')",
            (case,),
        )
        cursor.execute(
            "INSERT INTO orders(case_no,client_id,status,start_date,end_date,service_days,"
            "service_hours_per_day,service_start_time,service_end_time,service_end_day_offset,requires_cooking) "
            "VALUES(%s,%s,'洽談中',%s,%s,2,8,'09:00:00','17:00:00',0,0)",
            (case, customer_id, first, second),
        )
        cursor.execute(
            "INSERT INTO caregiver_matching_plans(case_no,version,status,is_active,start_date,end_date,created_by) "
            "VALUES(%s,1,'accepted',1,%s,%s,'synthetic')",
            (case, first, second),
        )
        plan_id = int(cursor.lastrowid)
        segments = []
        for index, day in enumerate((first, second), start=1):
            cursor.execute("INSERT INTO staff(name) VALUES(%s)", (f"Synthetic caregiver {index}",))
            staff_id = int(cursor.lastrowid)
            cursor.execute(
                "INSERT INTO caregiver_matching_plan_segments(plan_id,segment_order,staff_id,assigned_start_date,assigned_end_date) "
                "VALUES(%s,%s,%s,%s,%s)",
                (plan_id, index, staff_id, day, day),
            )
            segments.append((int(cursor.lastrowid), staff_id, day))
        if not manual_rest:
            cursor.execute(
                "INSERT INTO holidays(holiday_date,holiday_name) VALUES(%s,'Synthetic holiday') "
                "ON DUPLICATE KEY UPDATE holiday_name=holiday_name",
                (holiday,),
            )
        cursor.execute(
            "INSERT INTO confirmed_service_date_versions(case_no,version,order_version,scheduling_version,"
            "service_day_count,service_date_fingerprint,is_current,confirmed_by_actor_id) "
            "VALUES(%s,1,0,0,2,%s,1,'synthetic')",
            (case, sha256(case.encode()).hexdigest()),
        )
        version_id = int(cursor.lastrowid)
        for index, (_, _, day) in enumerate(segments[:1] if incomplete else segments, start=1):
            cursor.execute(
                "INSERT INTO confirmed_service_date_days(confirmed_version_id,ordinal,service_date) "
                "VALUES(%s,%s,%s)",
                (version_id, index, day),
            )
    connection.commit()
    command = SimpleNamespace(case_no=case, matching_plan_id=plan_id, actor=ActorContext("synthetic"))
    return command, segments, customer_id


@pytest.mark.parametrize("manual_rest", [True, False])
def test_native_signature_uses_confirmed_days_and_canonical_customer(disposable_database, manual_rest):
    with closing(pymysql.connect(**disposable_database)) as connection:
        command, segments, customer_id = _seed_case(
            connection, manual_rest=manual_rest, owner_case_is_null=manual_rest,
        )
        port = MySqlExternalStaffCompletionPort(connection)
        commitment = port._ensure_commitment(command)
        assert port._ensure_commitment(command) == commitment
        assert _client_template_facts(connection, command.case_no, {"commitment_id": commitment})[
            "client_name"
        ] == "Synthetic canonical customer"
        _, staff_id, day = segments[0]
        assert _staff_template_facts(connection, command.case_no, {
            "staff_id": staff_id, "assigned_start_date": day, "assigned_end_date": day,
        })["client_name"] == "Synthetic canonical customer"
        assert MySqlContractContextRepository(connection).load_case_facts(command.case_no)[
            "client_id"
        ] == customer_id
        with connection.cursor() as cursor:
            assert _select_order(cursor, command.case_no, lock=True)["client_identity_status"] == "一般市民"
        connection.commit()

    with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
        cursor.execute(
            "SELECT matching_segment_id,staff_id,service_date FROM precontract_service_commitment_days "
            "WHERE commitment_id=%s ORDER BY service_date",
            (commitment,),
        )
        assert [(row["matching_segment_id"], row["staff_id"], row["service_date"])
                for row in cursor.fetchall()] == segments
        cursor.execute("SELECT COUNT(*) AS total FROM precontract_service_commitments WHERE case_no=%s",
                       (command.case_no,))
        assert cursor.fetchone()["total"] == 1


def test_native_invalid_current_confirmation_creates_no_commitment(disposable_database):
    with closing(pymysql.connect(**disposable_database)) as connection:
        command, _, _ = _seed_case(connection, manual_rest=True, incomplete=True)
        with pytest.raises(ValueError, match="precontract_service_days_mismatch"):
            MySqlExternalStaffCompletionPort(connection)._ensure_commitment(command)
        connection.rollback()
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS total FROM precontract_service_commitments WHERE case_no=%s",
                           (command.case_no,))
            assert cursor.fetchone()["total"] == 0
