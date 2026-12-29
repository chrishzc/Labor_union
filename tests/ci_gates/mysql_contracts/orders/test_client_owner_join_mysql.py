"""Native SQL/locking contract for canonical Orders→Client ownership."""
from contextlib import closing
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest


_ROOT = Path(__file__).resolve().parents[3]
_DISPOSABLE = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "accounting/test_historical_detail_payroll_mysql.py"
))
disposable_database = _DISPOSABLE["disposable_database"]
_READERS = runpy.run_path(str(
    _ROOT / "domains/orders/subsystems/orders/modules/order-terms/unit/test_client_owner_join.py"
))


@pytest.mark.parametrize("null_owner_case", (False, True))
def test_native_client_owner_join(disposable_database, null_owner_case):
    case = "SYNTH-OWNER-" + uuid4().hex[:12]
    owner_case = None if null_owner_case else case + "-older"
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            _READERS["seed_owner_join"](cursor, case, owner_case)
        connection.commit()
        for reader in _READERS["_READERS"]:
            for lock in (False, True):
                _READERS["assert_owner_reader"](connection, case, reader, lock=lock)
        connection.rollback()
