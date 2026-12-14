"""Client Finance § entries: scope reversals to the case and typed original evidence."""
import os
from contextlib import closing

import pymysql

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.client_ledger_allocation_sql import (
    ALLOCATION_REVERSAL_TYPES_SQL,
    valid_allocation_entry_sql,
)


def test_balance_ignores_foreign_and_mistyped_reversals():
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_HOST") in {"localhost", "127.0.0.1"}
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    cfg = mysql_adapter._database_config_from_environment()
    server = {key: cfg[key] for key in ("host", "port", "user", "password")}
    with closing(pymysql.connect(**server)) as connection, connection.cursor() as cursor:
        # Each scenario uses the query's real MySQL predicate with independently specified outcomes.
        cursor.execute(
            "WITH ledger AS (SELECT 1 id,'a' case_no,'receipt' entry_type,NULL reversal_of_entry_id, "
            "500 amount UNION ALL SELECT 2,'a','reversal',1,200 "
            "UNION ALL SELECT 3,'b','reversal',1,500 "
            "UNION ALL SELECT 4,'a','refund_reversal',1,500 "
            "UNION ALL SELECT 5,'a','reversal',2,500 "
            "UNION ALL SELECT 6,'a','subsidy_return',NULL,400 "
            "UNION ALL SELECT 7,'a','subsidy_return_reversal',6,100) "
            f"SELECT l.id,l.case_no,CASE WHEN l.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
            "THEN -l.amount ELSE l.amount END FROM ledger l "
            "LEFT JOIN ledger base ON base.id=l.reversal_of_entry_id "
            f"WHERE {valid_allocation_entry_sql('l', 'base')} ORDER BY l.id"
        )
        assert cursor.fetchall() == ((1, "a", 500), (2, "a", -200), (6, "a", 400), (7, "a", -100))
