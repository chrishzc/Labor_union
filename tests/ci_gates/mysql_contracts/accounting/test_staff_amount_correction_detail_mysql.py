"""Payroll §3.3: adjust an unpaid detail in place, never overwrite settled evidence."""

from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy

import pymysql
import pytest

from domains.payroll.amount_correction import PayrollAmountConflict
from domains.staff_payables.reconciliation import StaffPayoutEventType
from infrastructure.mysql.payroll_amount_correction_repository import MySqlPayrollAmountRepository
from infrastructure.mysql.staff_payout_repository import query_staff_funding_portions
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.payroll.amount_correction import PayrollAmountApplication, PayrollAmountCommand
from subsystems.staff_payables.payout_reconciliation import StaffPayoutApplyRequest, StaffPayoutSelection

_DETAIL = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
_DECOUPLING_PATH = str(
    Path(__file__).resolve().parents[3]
    / "domains/staff-payables/subsystems/staff-payables/integration/test_historical_payroll_reconciliation_decoupling_mysql.py"
)
_DECOUPLING = runpy.run_path(_DECOUPLING_PATH)
case_connection = _DETAIL["case_connection"]
disposable_database = _DETAIL["disposable_database"]
historical_seed = _DETAIL["historical_seed"]
_seed_case = _DETAIL["_seed_case"]
_readback = _DETAIL["_readback"]
_DUE = date(2026, 9, 15)


def _seed_partial_split_case(
    connection,
    seed_historical_case,
    *,
    case_no: str,
    identity_card_a: str,
    identity_card_b: str,
    with_taishin_row: bool,
):
    start = date(2026, 8, 3)
    with connection.cursor() as cursor:
        _, staff = seed_historical_case(
            cursor,
            case_no=case_no,
            client_name="Synthetic partial split",
            service_days=10,
            start_day=start,
            end_day=start + timedelta(days=9),
            staff_specs=(
                {
                    "name": f"Partial Caregiver A {case_no}",
                    "identity_card": identity_card_a,
                    "schedule_days": 8,
                    "end_date": start + timedelta(days=7),
                },
                {
                    "name": f"Partial Caregiver B {case_no}",
                    "identity_card": identity_card_b,
                    "schedule_days": 2,
                    "start_date": start + timedelta(days=8),
                },
            ),
        )
        a, _b = staff
        cursor.execute(
            "UPDATE case_staff_assignments a JOIN scheduling_aggregates s ON s.case_no=a.case_no "
            "SET a.generation_id=s.effective_generation_id WHERE a.case_no=%s",
            (case_no,),
        )
        cursor.execute("INSERT INTO payroll_case_accounts(case_no,aggregate_version) VALUES(%s,1)", (case_no,))
        cursor.execute("UPDATE orders SET staff_payment_due_date=%s WHERE case_no=%s", (_DUE, case_no))
        rates = {"covered": 300, "excess": 300}
        cursor.execute(
            "INSERT INTO case_pricing_events(case_no,resulting_revision,pricing_json,actor,reason,created_at_utc) "
            "VALUES(%s,1,%s,'synthetic','partial split test',UTC_TIMESTAMP(6))",
            (
                case_no,
                json.dumps(
                    {
                        "identity_name": "一般市民",
                        "rule": "citizen",
                        "subsidy_hours": 40,
                        "daily_subsidy_hours": 4,
                        "client": rates,
                        "payroll": rates,
                    }
                ),
            ),
        )
        cursor.execute(
            "UPDATE orders SET pricing_override_event_id=%s,pricing_revision=1 WHERE case_no=%s",
            (cursor.lastrowid, case_no),
        )
        cursor.execute(
            "INSERT INTO finance_case_subsidy_plan_events(case_no,version,scheme,actor,operation_key) "
            "VALUES(%s,1,'split','synthetic',%s)",
            (case_no, f"{case_no}:split"),
        )
        identity = f"staff-obligation:assignment:{a['assignment_id']}"
        cursor.execute(
            "INSERT INTO staff_obligation_events("
            "obligation_identity,assignment_id,case_no,staff_id,obligation_kind,direction,event_type,"
            "before_amount_ntd,after_amount_ntd,due_date,payroll_fingerprint,expected_payroll_version,"
            "resulting_payroll_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff','established',"
            "0,72000,%s,%s,0,1,%s,'synthetic','initial split')",
            (identity, a["assignment_id"], case_no, a["staff_id"], _DUE, sha256(identity.encode()).hexdigest(), f"{case_no}:est"),
        )
        cursor.execute(
            "INSERT INTO staff_obligations(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
            "direction,amount_due_ntd,due_date,status,current_event_id,payroll_version,payout_history_exists) "
            "VALUES(%s,%s,%s,%s,'service_pay','payable_to_staff',72000,%s,'open',%s,1,1)",
            (identity, a["assignment_id"], case_no, a["staff_id"], _DUE, cursor.lastrowid),
        )
        cursor.executemany(
            "INSERT INTO staff_obligation_installments(obligation_identity,funding_kind,amount_ntd,due_date) "
            "VALUES(%s,%s,%s,%s)",
            ((identity, "client", 60000, _DUE), (identity, "subsidy", 12000, date(2026, 9, 25))),
        )
        bank_row_id = None
        if with_taishin_row:
            batch_id = _DECOUPLING["_seed_bank_batch"](cursor, format_id="taishin")
            bank_row_id = _DECOUPLING["_seed_bank_row"](
                cursor,
                batch_id=batch_id,
                format_id="taishin",
                direction="outgoing",
                amount_ntd=12000,
                tx_date=date(2026, 8, 25),
                counterparty_name=f"Partial Caregiver A {case_no}",
                memo=f"補助款 {case_no}",
                classification_type="staff_payout",
                disposition="create",
                reason="taishin subsidy payout",
                matched_staff_id=a["staff_id"],
                target_identities=[identity],
                reconciliation_status="reconciled",
            )
        cursor.execute(
            "INSERT INTO staff_payout_events("
            "staff_id,finance_import_row_id,event_type,amount_ntd,occurred_on,bank_account_identity_hash,"
            "reconciliation_reference,idempotency_key,actor,reason) "
            "VALUES(%s,%s,'payout',12000,%s,%s,%s,%s,'synthetic','partial subsidy paid')",
            (a["staff_id"], bank_row_id, _DUE, sha256(identity.encode()).hexdigest(), f"{case_no}:sub-wire", f"{case_no}:sub-paid"),
        )
        payout_id = int(cursor.lastrowid)
        cursor.execute(
            "INSERT INTO staff_payout_obligation_links("
            "payout_event_id,obligation_identity,allocated_amount_ntd,allocation_ordinal"
            ") VALUES(%s,%s,12000,1)",
            (payout_id, identity),
        )
        cursor.execute(
            "INSERT INTO staff_payable_projections("
            "obligation_identity,staff_id,obligation_amount_ntd,net_paid_ntd,balance_ntd,status,aggregate_version,current_event_id"
            ") VALUES(%s,%s,72000,12000,60000,'partially_paid',1,%s)",
            (identity, a["staff_id"], payout_id),
        )
    connection.commit()
    return identity, a


def _read_partial_split_state(config, identity: str):
    with closing(pymysql.connect(**config)) as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT amount_mode,computed_ntd,effective_ntd,settlement_base_ntd FROM payroll_amount_controls WHERE obligation_identity=%s",
            (identity,),
        )
        control = cursor.fetchone()
        cursor.execute(
            "SELECT obligation_amount_ntd,net_paid_ntd,balance_ntd,status FROM staff_payable_projections WHERE obligation_identity=%s",
            (identity,),
        )
        projection = cursor.fetchone()
        cursor.execute(
            "SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments WHERE obligation_identity=%s ORDER BY funding_kind",
            (identity,),
        )
        installments = tuple((row["funding_kind"], int(row["amount_ntd"]), row["due_date"]) for row in cursor.fetchall())
    return control, projection, installments


def test_partial_paid_split_manual_correction_updates_unique_unpaid_installment_and_reconciles(
    case_connection, disposable_database, historical_seed,
):
    case_no = "1159904901"
    identity, a = _seed_partial_split_case(
        case_connection, historical_seed, case_no=case_no, identity_card_a="G123456781", identity_card_b="G123456782", with_taishin_row=True,
    )
    application = PayrollAmountApplication(
        MySqlPayrollAmountRepository(case_connection), lambda: MySqlUnitOfWork(case_connection),
    )
    before = application.query(case_no)
    cmd = PayrollAmountCommand(
        case_no, identity, "manual_amount", 67200, "人工調額至 67200",
        before.version, f"{case_no}:manual-67200", "synthetic",
    )
    first = application.apply(cmd)
    assert application.apply(cmd) == first
    control, projection, installments = _read_partial_split_state(disposable_database, identity)
    assert control["effective_ntd"] == 67200
    assert (projection["obligation_amount_ntd"], projection["net_paid_ntd"], projection["balance_ntd"], projection["status"]) == (
        67200, 12000, 55200, "partially_paid",
    )
    assert installments == (
        ("client", 55200, _DUE),
        ("subsidy", 12000, date(2026, 9, 25)),
    )

    # Follow-up adjustment on an already-controlled partially paid split updates client to 54000.
    second = application.apply(
        PayrollAmountCommand(
            case_no, identity, "manual_amount", 66000, "再次調額至 66000",
            first.version, f"{case_no}:manual-66000", "synthetic",
        )
    )
    assert next(i for i in second.items if i.identity == identity).effective_ntd == 66000
    control2, projection2, installments2 = _read_partial_split_state(disposable_database, identity)
    assert control2["effective_ntd"] == 66000
    assert (projection2["obligation_amount_ntd"], projection2["net_paid_ntd"], projection2["balance_ntd"], projection2["status"]) == (
        66000, 12000, 54000, "partially_paid",
    )
    assert installments2 == (
        ("client", 54000, _DUE),
        ("subsidy", 12000, date(2026, 9, 25)),
    )

    with case_connection.cursor() as cursor:
        portions = query_staff_funding_portions(
            cursor, identity, settled_total=12000, amount_total=66000,
        )
        assert [(p.funding_kind, p.amount_ntd, p.settled_ntd, p.remaining_ntd) for p in portions] == [
            ("client", 54000, 0, 54000),
            ("subsidy", 12000, 12000, 0),
        ]
        batch_id = _DECOUPLING["_seed_bank_batch"](cursor, format_id="sinopac")
        sinopac_row_id = _DECOUPLING["_seed_bank_row"](
            cursor,
            batch_id=batch_id,
            format_id="sinopac",
            direction="outgoing",
            amount_ntd=54000,
            tx_date=date(2026, 9, 16),
            counterparty_name=f"Partial Caregiver A {case_no}",
            memo=f"薪資 {case_no[-6:]}",
            classification_type="staff_payout",
            disposition="create",
            reason="sinopac client payout",
            matched_staff_id=a["staff_id"],
            target_identities=[identity],
            reconciliation_status="pending",
        )
    case_connection.commit()

    payout_app = _DECOUPLING["build_staff_payout_application"](case_connection)
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, (str(sinopac_row_id),), (identity,))
    preview = payout_app.preview(selection, CorrelationId(f"{case_no}-client-preview"))
    receipt = payout_app.apply(
        StaffPayoutApplyRequest(
            selection=selection,
            expected_staff_payables_version=ExpectedVersion(preview.staff_payables_version),
            expected_bank_facts_version=ExpectedVersion(preview.bank_facts_version),
            preview_fingerprint=preview.fingerprint,
            idempotency_key=IdempotencyKey(f"{case_no}:client-apply"),
            actor=ActorContext("synthetic"),
            reason="核銷調整後自備款段",
            correlation_id=CorrelationId(f"{case_no}-client-apply"),
        )
    )
    assert receipt.resulting_status.value == "completed"
    _, settled_proj, settled_inst = _read_partial_split_state(disposable_database, identity)
    assert (settled_proj["obligation_amount_ntd"], settled_proj["net_paid_ntd"], settled_proj["balance_ntd"], settled_proj["status"]) == (
        66000, 66000, 0, "completed",
    )
    assert settled_inst == (
        ("client", 54000, _DUE),
        ("subsidy", 12000, date(2026, 9, 25)),
    )


def test_partial_paid_split_manual_correction_fails_closed_without_drift(
    case_connection, disposable_database, historical_seed,
):
    case_below = "1159904902"
    id_below, _ = _seed_partial_split_case(
        case_connection, historical_seed, case_no=case_below, identity_card_a="G223456781", identity_card_b="G223456782", with_taishin_row=True,
    )
    app = PayrollAmountApplication(
        MySqlPayrollAmountRepository(case_connection), lambda: MySqlUnitOfWork(case_connection),
    )
    before_below = _read_partial_split_state(disposable_database, id_below)
    view_below = app.query(case_below)
    with pytest.raises(PayrollAmountConflict, match="^staff_subsidy_split_amount_conflict$"):
        app.apply(
            PayrollAmountCommand(
                case_below, id_below, "manual_amount", 11000, "低於已付補助款應失敗",
                view_below.version, f"{case_below}:below-paid", "synthetic",
            )
        )
    assert _read_partial_split_state(disposable_database, id_below) == before_below

    case_unverified = "1159904903"
    id_unverified, _ = _seed_partial_split_case(
        case_connection, historical_seed, case_no=case_unverified, identity_card_a="G323456781", identity_card_b="G323456782", with_taishin_row=False,
    )
    before_unverified = _read_partial_split_state(disposable_database, id_unverified)
    view_unverified = app.query(case_unverified)
    with pytest.raises(PayrollAmountConflict, match="^staff_subsidy_split_amount_conflict$"):
        app.apply(
            PayrollAmountCommand(
                case_unverified, id_unverified, "manual_amount", 67200, "未辨識來源已付不得寫入",
                view_unverified.version, f"{case_unverified}:unverified", "synthetic",
            )
        )
    assert _read_partial_split_state(disposable_database, id_unverified) == before_unverified
case_connection = _DETAIL["case_connection"]
disposable_database = _DETAIL["disposable_database"]
historical_seed = _DETAIL["historical_seed"]
_seed_case = _DETAIL["_seed_case"]
_readback = _DETAIL["_readback"]


@pytest.mark.parametrize("paid", [False, True], ids=["unreconciled", "reconciled"])
def test_12000_to_11000_only_creates_a_difference_when_already_reconciled(
    case_connection, disposable_database, historical_seed, paid,
):
    mode = "amount_correction_paid" if paid else "amount_correction_open"
    case_no, identity, owner, _ = _seed_case(case_connection, historical_seed, mode)
    before = _readback(disposable_database, case_no, identity)
    assert before[0][owner["assignment_id"]]["amount_due_ntd"] == 12000
    assert bool(before[2]) is paid
    repository = MySqlPayrollAmountRepository(case_connection)
    application = PayrollAmountApplication(repository, lambda: MySqlUnitOfWork(case_connection))
    view = application.query(case_no)
    command = PayrollAmountCommand(
        case_no, identity, "manual_amount", 11000, "synthetic correction",
        view.version, f"{case_no}:correct-1000", "synthetic",
    )
    result = application.apply(command)
    assert next(item for item in result.items if item.identity == identity).effective_ntd == 11000
    assert application.apply(command) == result
    after = _readback(disposable_database, case_no, identity)
    with case_connection.cursor() as cursor:
        cursor.execute(
            "SELECT direction,amount_due_ntd FROM staff_obligations "
            "WHERE case_no=%s AND source_obligation_identity=%s",
            (case_no, identity),
        )
        adjustments = tuple(cursor.fetchall())
    if paid:
        assert after == before
        assert adjustments == ({"direction": "receivable_from_staff", "amount_due_ntd": 1000},)
    else:
        assert after[0][owner["assignment_id"]]["obligation_identity"] == identity
        assert after[0][owner["assignment_id"]]["amount_due_ntd"] == 11000
        assert after[2:] == before[2:]
        assert [(item["funding_kind"], item["amount_ntd"]) for item in after[1]] == [
            ("client", 5000), ("subsidy", 6000),
        ]
        assert adjustments == ()
