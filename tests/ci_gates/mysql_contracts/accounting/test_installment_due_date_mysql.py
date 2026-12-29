"""P1-4: real transactional HTTP Apply of an individually unpaid installment."""
from contextlib import closing
from datetime import date
from pathlib import Path
from hashlib import sha256
import runpy

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pymysql

from api.dependencies.admin_auth import require_admin
from api.dependencies.client_payments import get_installment_due_date_application
from api.routes.client_payments import router
from infrastructure.mysql.client_installment_due_date_repository import MySqlInstallmentDueDateRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_finance.installment_due_date_workflow import InstallmentDueDateApplication


signing_database = runpy.run_path(str(Path(__file__).with_name("test_signing_date_reminder_baseline_mysql.py")))["signing_database"]


def _seed(cursor, case_no, *, blocked=None):
    cursor.execute("INSERT INTO clients(case_no,name,identity_status,created_at) VALUES(%s,'Synthetic','一般市民','2026-12-01')", (case_no,))
    client_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO orders(case_no,client_id,status,start_date,end_date,actual_start_date,service_days,service_hours_per_day) "
        "VALUES(%s,%s,'訂單成立','2027-01-18','2027-02-15','2027-01-11',29,8)", (case_no, client_id),
    )
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,12)", (case_no,))
    cursor.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,expected_account_version,source_event_identity,"
        "idempotency_key,actor,reason) VALUES(%s,'synthetic',300,3,'2027-01-02','2027-01-18','2027-02-02',11,%s,%s,'synthetic','seed')",
        (case_no, case_no + ":terms", case_no + ":terms"),
    )
    cursor.execute(
        "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) "
        "VALUES(%s,'synthetic',300,3,'2027-01-02','2027-01-18','2027-02-02',%s)", (case_no, cursor.lastrowid),
    )
    for stage, nominal, remaining, due, status in (
        ("deposit", 1000, 0, "2027-01-02", "settled"),
        ("first", 3000, 2500 if blocked == "cash" else 3000, "2027-01-18", "open"),
        ("second", 2000, 2000, "2027-02-02", "open"),
    ):
        identity = f"{case_no}:{stage}"
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,expected_account_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,%s,'receivable_from_client','established',0,%s,%s,%s,11,%s,'synthetic','seed')",
            (identity, case_no, stage, nominal, due, identity + ":event", identity + ":event"),
        )
        cursor.execute(
            "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,amount_due_ntd,"
            "due_date,status,current_event_id,projection_version) VALUES(%s,%s,%s,'receivable_from_client',%s,%s,%s,%s,12)",
            (identity, case_no, stage, remaining, due, status, cursor.lastrowid),
        )
    _receipt(cursor, case_no, "deposit", 1000)
    first = case_no + ":first"
    if blocked in ("cash", "reversed"):
        receipt_id = _receipt(cursor, case_no, "first", 500)
        if blocked == "reversed":
            _receipt(cursor, case_no, "first", 500, reversal_of=receipt_id)
    if blocked == "manual":
        cursor.execute(
            "INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
            "VALUES(%s,%s,'manual',3000,3000)", (first, case_no),
        )
    if blocked == "noncash":
        cursor.execute(
            "INSERT INTO client_finance_noncash_events(case_no,target_identity,target_kind,action,original_ntd,amount_ntd,"
            "before_remaining_ntd,after_remaining_ntd,operation_key,command_digest,actor,reason,confirmed_on) "
            "VALUES(%s,%s,'obligation','loss',3000,500,3000,2500,%s,%s,'synthetic','seed','2027-01-02')",
            (case_no, first, first + ":loss", "a" * 64),
        )
    if blocked == "closed":
        cursor.execute(
            "INSERT INTO finance_case_accounting_markers(case_no,reason,actor,source_versions,accounting_snapshot,operation_key) "
            "VALUES(%s,'seed','synthetic','{}','{}',%s)", (case_no, first + ":closed"),
        )
    for name, stage, state, attempts in (
        ("unsent", "first", "pending", 0), ("retryable", "first", "retryable_failed", 0),
        ("sent", "first", "sent", 1), ("attempted", "first", "retryable_failed", 1),
        ("peer", "second", "pending", 0), ("deposit", "deposit", "pending", 0),
        ("processing", "first", "processing", 0),
    ):
        cursor.execute(
            "INSERT INTO line_delivery_tasks(recipient_type,recipient_identity,message_kind,payload_snapshot,payload_fingerprint,"
            "scheduled_at_utc,source_aggregate_type,source_aggregate_identity,idempotency_key,correlation_id,processing_status,completed_attempts) "
            "VALUES('user','synthetic','text','{}',%s,'2027-01-18','client_payment_initial_reminder',%s,%s,%s,%s,%s)",
            ("a" * 64, case_no + ":" + stage, case_no + ":task:" + name, case_no + ":task:" + name, state, attempts),
        )

    for name, payment_key in (("greeting-linked", sha256(first.encode()).hexdigest()), ("greeting-only", "none")):
        cursor.execute(
            "INSERT INTO line_delivery_tasks(recipient_type,recipient_identity,message_kind,payload_snapshot,payload_fingerprint,"
            "scheduled_at_utc,source_aggregate_type,source_aggregate_identity,idempotency_key,correlation_id) "
            "VALUES('group','synthetic','text','{}',%s,'2027-01-18','order_service_start_greeting',%s,%s,%s)",
            ("a" * 64, case_no, case_no + ":task:" + name,
             f"opening-greeting:2027-01-11:{payment_key}:synthetic"),
        )


def _receipt(cursor, case_no, stage, amount, *, reversal_of=None):
    key = f"{case_no}:{stage}:{'reversal' if reversal_of else 'receipt'}"
    cursor.execute(
        "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,reconciliation_reference,"
        "reversal_of_entry_id,idempotency_key,actor,reason) VALUES(%s,%s,%s,'2027-01-02',%s,%s,%s,'synthetic','seed')",
        (case_no, "reversal" if reversal_of else "receipt", amount, key, reversal_of, key),
    )
    ledger_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO client_ledger_obligation_allocations(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
        "VALUES(%s,%s,%s,1)", (ledger_id, case_no + ":" + stage, amount),
    )
    return ledger_id


def _snapshot(owned, case_no):
    with closing(pymysql.connect(**owned)) as reader, reader.cursor() as cursor:
        facts = {}
        for table in (
            "orders", "client_finance_accounts", "client_payment_terms", "client_payment_terms_events",
            "client_obligations", "client_obligation_events", "client_ledger_entries", "client_finance_outbox",
        ):
            cursor.execute(f"SELECT * FROM {table} WHERE case_no=%s", (case_no,))
            facts[table] = sorted(cursor.fetchall(), key=str)
        cursor.execute("SELECT a.* FROM client_ledger_obligation_allocations a JOIN client_ledger_entries l ON l.id=a.ledger_entry_id "
                       "WHERE l.case_no=%s ORDER BY a.ledger_entry_id,a.allocation_ordinal", (case_no,))
        facts["allocations"] = cursor.fetchall()
        cursor.execute("SELECT * FROM line_delivery_tasks WHERE idempotency_key LIKE %s ORDER BY id", (case_no + ":task:%",))
        facts["reminders"] = cursor.fetchall()
        cursor.execute("SELECT * FROM admin_command_receipts WHERE command_family='client-installment-due-date' AND idempotency_key LIKE %s",
                       (case_no + ":%",))
        facts["receipts"] = cursor.fetchall()
        cursor.execute("SELECT * FROM application_command_claims WHERE command_family='client-installment-due-date' AND idempotency_key LIKE %s",
                       (case_no + ":%",))
        facts["claims"] = cursor.fetchall()
        return facts


def test_real_installment_due_date_apply_replay_and_protected_cases(signing_database):
    conn, owned = signing_database
    good = "126000121"
    protected = dict(zip(("cash", "reversed", "noncash", "manual", "closed"),
                         ("126000122", "126000123", "126000124", "126000125", "126000126")))
    with conn.cursor() as cursor:
        _seed(cursor, good)
        for blocker, case_no in protected.items():
            _seed(cursor, case_no, blocked=blocker)
    conn.commit()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(1, "synthetic", "Synthetic", "system_admin")

    def application():
        with closing(pymysql.connect(**owned)) as request_conn:
            yield InstallmentDueDateApplication(
                MySqlInstallmentDueDateRepository(request_conn), lambda: MySqlUnitOfWork(request_conn),
            )
    app.dependency_overrides[get_installment_due_date_application] = application

    def url(case_no):
        return f"/api/v1/client-payments/{case_no}/due-date-adjustments"

    def apply(client, case_no, stage, *, due="2027-01-11", version=12, key="apply", reason="實際提早開工"):
        return client.post(url(case_no), headers={
            "Idempotency-Key": f"{case_no}:{key}", "X-Correlation-ID": f"{case_no}:{key}",
        }, json={
            "obligation_identity": f"{case_no}:{stage}", "expected_account_version": version,
            "new_due_date": due, "reason": reason,
        })

    before = _snapshot(owned, good)
    with TestClient(app) as client:
        facts = client.get(url(good)).json()["data"]
        assert facts["service_start_date"] == "2027-01-11"
        assert {candidate["obligation_type"] for candidate in facts["candidates"]} == {"first", "second"}
        response = apply(client, good, "first")
        assert response.status_code == 200, response.text
        receipt = response.json()["data"]
        assert receipt == {
            "case_no": good, "obligation_identity": good + ":first", "old_due_date": "2027-01-18",
            "new_due_date": "2027-01-11", "resulting_account_version": 13, "changed": True, "cancelled_reminders": 3,
        }
        after = _snapshot(owned, good)
        assert before["orders"] == after["orders"]
        for table in ("client_ledger_entries", "allocations"):
            assert before[table] == after[table]
        assert after["client_finance_accounts"][0]["aggregate_version"] == 13
        terms = after["client_payment_terms"][0]
        assert terms["first_payment_due_date"] == date(2027, 1, 11)
        assert terms["second_payment_due_date"] == date(2027, 2, 2)
        assert terms["deposit_due_date"] == date(2027, 1, 2)
        old_obligations = {row["obligation_type"]: row for row in before["client_obligations"]}
        new_obligations = {row["obligation_type"]: row for row in after["client_obligations"]}
        assert new_obligations["deposit"] == old_obligations["deposit"]
        assert new_obligations["second"] == old_obligations["second"]
        assert new_obligations["first"]["amount_due_ntd"] == old_obligations["first"]["amount_due_ntd"] == 3000
        assert new_obligations["first"]["status"] == "open"
        assert new_obligations["first"]["due_date"] == date(2027, 1, 11)
        for table in ("client_payment_terms_events", "client_obligation_events", "client_finance_outbox"):
            assert len(after[table]) == len(before[table]) + 1
        event = next(row for row in after["client_obligation_events"] if row["id"] == new_obligations["first"]["current_event_id"])
        assert (event["event_type"], event["before_amount_ntd"], event["after_amount_ntd"],
                event["expected_account_version"]) == ("adjusted", 3000, 3000, 12)
        assert event["source_event_identity"].startswith("manual-installment-due-date:")
        for previous, current in zip(before["reminders"], after["reminders"]):
            if previous["idempotency_key"].endswith((":unsent", ":retryable", ":greeting-linked")):
                assert current["processing_status"] == "cancelled"
            else:
                assert previous == current
        assert apply(client, good, "first").json()["data"] == receipt
        assert apply(client, good, "first", version=12, key="stale").status_code == 409
        assert apply(client, good, "first", reason="不同原因").status_code == 409
        assert _snapshot(owned, good) == after
        secondary = apply(client, good, "second", due="2027-01-26", version=13, key="second")
        assert secondary.status_code == 200, secondary.text
        assert secondary.json()["data"]["resulting_account_version"] == 14
        assert secondary.json()["data"]["cancelled_reminders"] == 1
        for blocker, case_no in protected.items():
            snapshot = _snapshot(owned, case_no)
            candidates = client.get(url(case_no)).json()["data"]["candidates"]
            assert all(row["obligation_type"] != "first" for row in candidates), blocker
            denied = apply(client, case_no, "first")
            assert denied.status_code == 409, (blocker, denied.text)
            assert _snapshot(owned, case_no) == snapshot
