"""Exercise the formal approval transaction against the canonical fresh MySQL schema."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from uuid import uuid4

import pymysql
import pytest

from domains.staff.onboarding_application import normalize_staff_onboarding_application
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from infrastructure.mysql.staff_onboarding_application_repository import (
    MySqlStaffOnboardingApplicationRepository,
)
from subsystems.staff.onboarding_application_workflow import StaffApprovalConflict

nc_database = import_module(
    "tests.domains.case-import.subsystems.case-import.integration.test_non_citizen_registration_mysql"
).nc_database
pytestmark = pytest.mark.skipif(os.getenv("NON_CITIZEN_MYSQL") != "1", reason="explicit isolated localhost MySQL opt-in")


@pytest.fixture(scope="module")
def onboarding_database(nc_database):
    # Production installs these canonical routines separately from the table schema.
    with pymysql.connect(**nc_database) as connection:
        ensure_nas_procedures(connection)
    return nc_database


def _facts(**overrides):
    unique = uuid4().hex
    return {
        "profile": {
            "name": "測試月嫂", "identity_card": unique[:12].upper(), "birthday": "1985-01-01",
            "phone": "0900000000", "email": "candidate@example.test", "city": "新竹縣", "address": "測試地址",
        },
        "bank": {
            "bank_code": "000", "branch_code": "0000",
            "account_no": "00" + str(int(unique[:11], 16)), "account_holder": "測試月嫂",
        },
        "preferences": {
            "service_regions": ["竹北市"], "service_hours": [4, 8], "preferred_start_times": ["08:30"],
            "min_days": 10, "max_days": 21, "rest_schedule": ["周休一日"], "baby_types": ["單胞胎", "雙胞胎"],
            "holiday_availability": ["農曆春節"], "transportation": ["機車"], "notes": "測試備註",
        },
    } | overrides


def _approve(repository, facts, *, ids=None, union=None):
    application_id, claim_id, user = ids or (uuid4().hex, uuid4().hex, "U-test-" + uuid4().hex)
    union_no = union or ("onboarding-test-" + uuid4().hex[:20])
    return repository.approve(
        application_id, claim_id, user, union_no, normalize_staff_onboarding_application(facts),
        "synthetic-staff-reviewer", "synthetic-staff-approval",
    )


def test_concurrent_same_claim_commits_staff_identity_preferences_and_notification_once(onboarding_database):
    repository = MySqlStaffOnboardingApplicationRepository(lambda: pymysql.connect(**onboarding_database))
    facts = _facts()
    application_id, claim_id, user = uuid4().hex, uuid4().hex, "U-test-" + uuid4().hex
    ids = application_id, claim_id, user
    union_no = "onboarding-test-" + uuid4().hex[:20]
    assert not repository.is_staff_bound(user)
    assert repository.union_no_available(union_no)
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(lambda _: _approve(repository, facts, ids=ids, union=union_no), range(2))) == [union_no] * 2
    assert repository.is_staff_bound(user)
    assert not repository.union_no_available(union_no)

    with pymysql.connect(**onboarding_database) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id,status,line_user_id,care_babies FROM staff WHERE union_no=%s", (union_no,))
        staff = cursor.fetchone()
        staff_id = staff["id"]
        assert (staff["status"], staff["line_user_id"], staff["care_babies"]) == ("active", user, 2)
        cursor.execute("SELECT binding_status,subject_reference FROM line_identity_role_bindings "
                       "WHERE line_user_id=%s AND subject_type='staff'", (user,))
        assert cursor.fetchone() == {"binding_status": "bound", "subject_reference": str(staff_id)}
        cursor.execute("SELECT bank_code,branch_code,account_no,is_primary,is_active FROM staff_bank_accounts "
                       "WHERE staff_id=%s", (staff_id,))
        bank = cursor.fetchone()
        assert bank["account_no"] == facts["bank"]["account_no"]
        assert (bank["bank_code"], bank["branch_code"], bank["is_primary"], bank["is_active"]) == ("000", "0000", 1, 1)
        cursor.execute("SELECT holiday_name FROM staff_holiday_availability WHERE staff_id=%s", (staff_id,))
        assert cursor.fetchone()["holiday_name"] == "農曆春節"
        cursor.execute("SELECT rest_type FROM staff_weekly_rest WHERE staff_id=%s", (staff_id,))
        assert cursor.fetchone()["rest_type"] == "週休一日"
        cursor.execute("SELECT slot_name FROM staff_time_slots WHERE staff_id=%s ORDER BY slot_name", (staff_id,))
        assert [item["slot_name"] for item in cursor.fetchall()] == ["4小時(08:30-12:30)", "8小時(08:30-17:00)"]
        cursor.execute("SELECT d.preference_key,v.value_json FROM staff_matching_preference_values v "
                       "JOIN staff_matching_preference_definitions d ON d.id=v.definition_id WHERE v.staff_id=%s", (staff_id,))
        assert {r["preference_key"]: json.loads(r["value_json"]) for r in cursor.fetchall()} == {
            "preferred_service_days": {"minimum": 10, "maximum": 21}, "daily_service_hours": {"values": [4, 8]},
        }
        cursor.execute("SELECT result_snapshot FROM admin_command_receipts WHERE command_family='staff_onboarding_approval/v1' "
                       "AND idempotency_key=%s", (f"staff-onboarding:{application_id}",))
        assert json.loads(cursor.fetchone()["result_snapshot"]) == {"staff_id": staff_id, "union_no": union_no}
        cursor.execute("SELECT COUNT(*) AS n FROM line_delivery_tasks WHERE source_aggregate_type='staff_onboarding_application' "
                       "AND source_aggregate_identity=%s", (application_id,))
        assert cursor.fetchone()["n"] == 1


@pytest.mark.parametrize("duplicate,code", [
    ("union", "staff_application_union_no_conflict"),
    ("identity", "staff_application_identity_conflict"),
    ("bank", "staff_application_account_conflict"),
])
def test_duplicate_aborts_before_binding_and_approval_notification(onboarding_database, duplicate, code):
    repository = MySqlStaffOnboardingApplicationRepository(lambda: pymysql.connect(**onboarding_database))
    base = _facts()
    union_no = _approve(repository, base)
    new = _facts()
    attempted_union_no = "onboarding-test-" + uuid4().hex[:20]
    if duplicate == "union":
        # An inactive or retired record still owns its number.
        with pymysql.connect(**onboarding_database) as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE staff SET status='inactive' WHERE union_no=%s", (union_no,))
            connection.commit()
        attempted_union_no = union_no
    elif duplicate == "identity":
        new["profile"]["identity_card"] = base["profile"]["identity_card"]
    else:
        new["bank"]["account_no"] = base["bank"]["account_no"]
    ids = uuid4().hex, uuid4().hex, "U-test-" + uuid4().hex
    with pytest.raises(StaffApprovalConflict) as raised:
        _approve(repository, new, ids=ids, union=attempted_union_no)
    assert raised.value.code == code
    assert not repository.is_staff_bound(ids[2])
    with pymysql.connect(**onboarding_database) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS n FROM application_command_claims WHERE idempotency_key=%s", (f"staff-onboarding:{ids[0]}",))
        assert cursor.fetchone()["n"] == 0
        cursor.execute("SELECT COUNT(*) AS n FROM line_delivery_tasks WHERE source_aggregate_identity=%s", (ids[0],))
        assert cursor.fetchone()["n"] == 0


def test_manual_apply_preserves_unchanged_legacy_holiday_in_real_mysql(onboarding_database):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.admin_auth import AdminPrincipal, require_admin
    from api.dependencies.staff_case_preference_manual import (
        StaffCasePreferenceManualApplication,
        get_staff_case_preference_manual_application,
    )
    from api.routes.staff_case_preference_manual import router
    from infrastructure.mysql.staff_case_preference_manual_repository import MySqlStaffCasePreferenceManualRepository
    from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
    from subsystems.staff.case_preference_manual_workflow import StaffCasePreferenceManualWorkflow

    # These bytes represent a saved pre-standardization choice. Only the test
    # fixture writes the old label directly; all edits go through preview/apply.
    legacy = "端午節"
    with pymysql.connect(**onboarding_database) as seed, seed.cursor() as cursor:
        repository = MySqlStaffOnboardingApplicationRepository(lambda: pymysql.connect(**onboarding_database))
        union_no = _approve(repository, _facts())
        cursor.execute("SELECT id FROM staff WHERE union_no=%s", (union_no,))
        staff_id = cursor.fetchone()["id"]
        cursor.execute(
            "UPDATE staff_holiday_availability SET holiday_name=%s "
            "WHERE staff_id=%s AND holiday_name='農曆春節'", (legacy, staff_id),
        )
        assert cursor.rowcount == 1
        seed.commit()

    def preferences():
        with pymysql.connect(**onboarding_database) as connection:
            yield StaffCasePreferenceManualApplication(
                StaffCasePreferenceManualWorkflow(
                    MySqlStaffCasePreferenceManualRepository(connection),
                    lambda: MySqlUnitOfWork(connection),
                )
            )

    def database_holidays():
        with pymysql.connect(**onboarding_database) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT BINARY holiday_name AS label,custom_holiday_detail "
                "FROM staff_holiday_availability WHERE staff_id=%s ORDER BY holiday_name", (staff_id,),
            )
            return cursor.fetchall()

    original = database_holidays()
    assert list(original) == [{"label": legacy.encode(), "custom_holiday_detail": None}]
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(7, "test", "測試管理員", "admin")
    app.dependency_overrides[get_staff_case_preference_manual_application] = preferences
    path = f"/api/v1/staff/case-preference-manual/{staff_id}"
    key = "legacy-holiday-" + uuid4().hex
    with TestClient(app) as client:
        options = client.get("/api/v1/staff/case-preference-manual/options").json()["data"]["options"]
        assert legacy not in options["holiday_availability"]
        before_response = client.get(path)
        assert before_response.status_code == 200
        before = before_response.json()["data"]
        proposed = {
            **before["after"],
            "service_regions": [*before["after"]["service_regions"], {"value": "東區", "detail": None}],
        }
        preview = client.post(path + "/preview", json=proposed)
        assert preview.status_code == 200, preview.text
        command = {
            **proposed,
            "expected_snapshot_fingerprint": before["snapshot_fingerprint"],
            "preview_fingerprint": preview.json()["data"]["preview_fingerprint"],
            "reason": "只新增服務區域",
        }
        result = client.post(path + "/apply", json=command, headers={"Idempotency-Key": key, "X-Correlation-ID": key})
        assert result.status_code == 200, result.text
        assert result.json()["data"]["replayed"] is False
        latest = client.get(path)
        assert latest.status_code == 200
        assert {"value": "東區", "detail": None} in latest.json()["data"]["after"]["service_regions"]
        assert latest.json()["data"]["after"]["holiday_availability"] == before["after"]["holiday_availability"]
        invalid = client.post(path + "/preview", json={
            **latest.json()["data"]["after"],
            "holiday_availability": [{"value": legacy}, {"value": "中秋節"}],
        })
        assert invalid.status_code == 422
        assert invalid.json()["detail"]["error"]["code"] == "staff_case_preference_option_invalid"

    assert database_holidays() == original
