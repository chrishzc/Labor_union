"""03 Payroll §3.2: one caregiver's posted pay or client control cannot lock another caregiver."""

from pathlib import Path
import runpy

from infrastructure.mysql.payroll_rebuild_repository import fill_completed_payroll_gaps
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey

_DETAIL = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
case_connection = _DETAIL["case_connection"]
disposable_database = _DETAIL["disposable_database"]
historical_seed = _DETAIL["historical_seed"]
_seed_case = _DETAIL["_seed_case"]
_readback = _DETAIL["_readback"]


def test_completed_standard_backfill_keeps_posted_caregiver_and_client_manual_control(
    case_connection, disposable_database, historical_seed,
):
    case_no, identity, a, b = _seed_case(case_connection, historical_seed, "completed_backfill_paid")
    client_identity = f"client:{case_no}:deposit"
    with case_connection.cursor() as cursor:
        cursor.execute("UPDATE orders SET status='訂單完成' WHERE case_no=%s", (case_no,))
        cursor.execute(
            "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
            "event_type,before_amount_ntd,after_amount_ntd,after_due_date,source_event_identity,"
            "expected_account_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,'deposit','receivable_from_client','established',0,6000,'2026-08-03',%s,"
            "0,%s,'synthetic','independent client account')",
            (client_identity, case_no, client_identity, f"event:{client_identity}"),
        )
        cursor.execute(
            "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
            "amount_due_ntd,due_date,status,current_event_id,projection_version) "
            "VALUES(%s,%s,'deposit','receivable_from_client',6000,'2026-08-03','open',%s,0)",
            (client_identity, case_no, cursor.lastrowid),
        )
        cursor.execute(
            "INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,"
            "effective_ntd) VALUES(%s,%s,'manual',6000,6100)", (client_identity, case_no),
        )
    case_connection.commit()

    def client_control():
        with case_connection.cursor() as cursor:
            cursor.execute("SELECT * FROM client_finance_amount_controls WHERE obligation_identity=%s", (client_identity,))
            return cursor.fetchone()

    before = _readback(disposable_database, case_no, identity)
    original_client = client_control()
    assert original_client["amount_mode"] == "manual"
    assert set(before[0]) == {a["assignment_id"]}
    assert before[2][0]["allocated_amount_ntd"] == 19200

    def complete(attempt):
        key = f"{case_no}:standard-completion:{attempt}"
        result = fill_completed_payroll_gaps(
            case_connection, case_no, actor=ActorContext("synthetic-backfill"),
            key=IdempotencyKey(key), correlation_id=CorrelationId(key),
        )
        case_connection.commit()
        return result

    result = complete(1)
    assert result.action == "created", result
    assert result.created_assignment_ids == (b["assignment_id"],)
    after = _readback(disposable_database, case_no, identity)
    assert set(after[0]) == {a["assignment_id"], b["assignment_id"]}
    assert after[0][a["assignment_id"]] == before[0][a["assignment_id"]]
    new_payable = after[0][b["assignment_id"]]
    assert new_payable["amount_due_ntd"] == 2 * 8 * 300
    assert tuple(row for row in after[1] if row["obligation_identity"] == identity) == before[1]
    new_installments = [row for row in after[1] if row["obligation_identity"] == new_payable["obligation_identity"]]
    # Confirmed split does not justify guessing a new bank; any schedule that is written must conserve principal.
    assert not new_installments or sum(row["amount_ntd"] for row in new_installments) == new_payable["amount_due_ntd"]
    assert after[2:] == before[2:]
    assert client_control() == original_client
    rerun = complete(2)
    assert rerun.action == "unchanged", rerun
    assert _readback(disposable_database, case_no, identity) == after
