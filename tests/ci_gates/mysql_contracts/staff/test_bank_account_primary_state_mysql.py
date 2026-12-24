"""Staff bank primary-account Preview/Apply persistence must match the owner candidate."""

from contextlib import closing
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from infrastructure.mysql.staff_bank_account_repository import MySqlStaffBankAccountRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.staff.bank_account_workflow import StaffBankAccountConflict, StaffBankAccountWorkflow

# Reuse the existing canonical fresh-schema localhost-only bootstrap and cleanup.
_DISPOSABLE = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "accounting" / "test_historical_detail_payroll_mysql.py")
)
disposable_database = _DISPOSABLE["disposable_database"]


@pytest.mark.parametrize(("flags", "operation", "primary_index"), [
    ((1, 0, 0), "deactivate_nonprimary", 0),
    ((1, 0, 0), "deactivate_with_successor", 2),
    ((0, 0, 0), "add", 3),
    ((1, 1, 0), "add_explicit_primary", 3),
    ((1, 1, 0), "add_requires_explicit_primary", None),
    ((1, 0, 0), "add", 0),
])
def test_bank_account_apply_preserves_exactly_one_active_primary_in_real_mysql(
    disposable_database, flags, operation, primary_index,
):
    token = uuid4().hex
    prefix = str(int(token[:12], 16))
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO staff(name) VALUES(%s)", ("Synthetic bank state",))
            staff_id = cursor.lastrowid
            account_ids = []
            for index, flag in enumerate(flags):
                cursor.execute(
                    "INSERT INTO staff_bank_accounts(staff_id,bank_code,branch_code,account_no,is_primary,is_active) "
                    "VALUES(%s,'004','0001',%s,%s,1)",
                    (staff_id, prefix + str(index), flag),
                )
                account_ids.append(cursor.lastrowid)
            # The primary-state reset must only affect the selected staff aggregate.
            cursor.execute("INSERT INTO staff(name) VALUES(%s)", ("Synthetic independent staff",))
            other_staff = cursor.lastrowid
            cursor.execute(
                "INSERT INTO staff_bank_accounts(staff_id,bank_code,branch_code,account_no,is_primary,is_active) "
                "VALUES(%s,'004','0001',%s,1,1)",
                (other_staff, prefix + "9"),
            )
            other_account = cursor.lastrowid
        connection.commit()

        workflow = StaffBankAccountWorkflow(
            MySqlStaffBankAccountRepository(connection), lambda: MySqlUnitOfWork(connection)
        )
        if operation.startswith("add"):
            command = {"operation": "add", "bank_code": "004", "branch_code": "0001",
                       "account_no": prefix + "3", "is_primary": operation == "add_explicit_primary"}
        else:
            command = {"operation": "deactivate", "account_id": account_ids[1]}
            if operation == "deactivate_with_successor":
                command["successor_account_id"] = account_ids[2]
        if operation == "add_requires_explicit_primary":
            with pytest.raises(StaffBankAccountConflict, match="staff_bank_single_primary_required"):
                workflow.preview(staff_id, command, ExpectedVersion(0))
            with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
                cursor.execute("SELECT id,is_primary,is_active FROM staff_bank_accounts WHERE staff_id=%s", (staff_id,))
                assert {row["id"]: (row["is_primary"], row["is_active"]) for row in cursor.fetchall()} == {
                    account: (flag, 1) for account, flag in zip(account_ids, flags)
                }
                cursor.execute("SELECT COUNT(*) AS n FROM staff_bank_account_events WHERE staff_id=%s", (staff_id,))
                assert cursor.fetchone()["n"] == 0
            return
        preview = workflow.preview(staff_id, command, ExpectedVersion(0))
        receipt = workflow.apply(
            staff_id, command, ExpectedVersion(0), preview.preview_fingerprint,
            IdempotencyKey("synthetic-bank-state-" + token), ActorContext("synthetic-bank-admin"),
            "", CorrelationId("synthetic-" + token),
        )
        if operation.startswith("add"):
            account_ids.append(receipt.account_id)
            inactive_ids = set()
        else:
            inactive_ids = {account_ids[1]}

        primary = account_ids[primary_index]
        expected = {account: (int(account == primary), int(account not in inactive_ids))
                    for account in account_ids}
        assert receipt.resulting_version == 1
        assert receipt.readback.version == 1
        assert {item.account_id: (int(item.is_primary), int(item.is_active))
                for item in receipt.readback.accounts} == expected

        # Read independently after commit, not just the in-memory candidate.
        with closing(pymysql.connect(**disposable_database)) as readback, readback.cursor() as cursor:
            cursor.execute("SELECT id,is_primary,is_active FROM staff_bank_accounts WHERE staff_id=%s", (staff_id,))
            assert {row["id"]: (row["is_primary"], row["is_active"]) for row in cursor.fetchall()} == expected
            cursor.execute("SELECT is_primary,is_active FROM staff_bank_accounts WHERE id=%s", (other_account,))
            assert cursor.fetchone() == {"is_primary": 1, "is_active": 1}
            cursor.execute("SELECT COUNT(*) AS n FROM staff_bank_account_events WHERE staff_id=%s", (staff_id,))
            assert cursor.fetchone()["n"] == 1
