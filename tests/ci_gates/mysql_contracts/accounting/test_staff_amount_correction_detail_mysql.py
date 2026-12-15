"""Payroll §3.3: adjust an unpaid detail in place, never overwrite settled evidence."""

from pathlib import Path
import runpy

import pytest

from infrastructure.mysql.payroll_amount_correction_repository import MySqlPayrollAmountRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from subsystems.payroll.amount_correction import PayrollAmountApplication, PayrollAmountCommand

_DETAIL = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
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
