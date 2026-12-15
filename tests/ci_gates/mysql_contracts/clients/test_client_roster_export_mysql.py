"""Spec 33 §4.1: real cross-table binding, no case fan-out or stale staff."""

from argparse import Namespace
from contextlib import closing
from datetime import date
import json
import os
from uuid import uuid4

import pymysql

from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.client_registry_query_repository import MySqlClientRegistryQueryRepository
from scripts.bootstrap_disposable_mysql_schema import bootstrap


def test_only_unique_beclass_is_projected_with_direct_birthday_and_corrections():
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_HOST") in {"127.0.0.1", "localhost"}
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    config = mysql_adapter._database_config_from_environment()
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    schema = f"lu_test_roster_{uuid4().hex[:12]}"
    bootstrap(Namespace(**server, database=schema, confirm_database=schema))
    try:
        with closing(pymysql.connect(**{**config, "database": schema, "cursorclass": pymysql.cursors.DictCursor})) as conn, conn.cursor() as cursor:
            unique, absent, duplicate = ("115999001", "115999002", "115999003")
            for case in (absent, duplicate, unique):
                cursor.execute("INSERT INTO clients(case_no,name,phone) VALUES(%s,'Synthetic','0900000000')", (case,))
                cursor.execute("INSERT INTO orders(case_no,client_id,status) VALUES(%s,%s,'洽談中')", (case, cursor.lastrowid))
            cursor.execute(
                "INSERT INTO beclass_records(bound_case_no,query_no,birth_date,tel,zip_code,refund_bank_code,refund_account_no) "
                "VALUES(%s,'Synthetic A','1990-04-06','000001','030','0080001','0000000123')", (unique,),
            )
            cursor.execute(
                "INSERT INTO beclass_record_correction_states(beclass_record_id,effective_values_json,updated_by) "
                "VALUES(%s,%s,'synthetic')",
                (cursor.lastrowid, json.dumps({"birth_date": "1920-01-02", "tel": "000002", "multi_birth_count": "雙胞胎"})),
            )
            for query in ("Synthetic B", "Synthetic C"):
                cursor.execute(
                    "INSERT INTO beclass_records(bound_case_no,query_no,birth_date,tel) "
                    "VALUES(%s,%s,'2000-02-03','000009')", (duplicate, query),
                )
            for staff_name, assignment_state, index in (("Synthetic active", "active", 1), ("Synthetic cancelled", "cancelled", 2)):
                cursor.execute("INSERT INTO staff(name) VALUES(%s)", (staff_name,))
                cursor.execute(
                    "INSERT INTO case_staff_assignments(case_no,staff_id,assignment_sequence,status) VALUES(%s,%s,%s,%s)",
                    (unique, cursor.lastrowid, index, assignment_state),
                )
            projected = MySqlClientRegistryQueryRepository(conn).query_roster_personal_rows()
            assert list(projected) == [unique, absent, duplicate]
            assert projected[unique]["staff_names"] == "Synthetic active"
            assert projected[unique]["birth_date"] == date(1990, 4, 6)
            assert projected[unique]["tel"] == "000002"
            assert projected[unique]["multi_birth_count"] == "雙胞胎"
            assert projected[unique]["refund_bank_code"] == "0080001"
            assert projected[unique]["refund_account_no"] == "0000000123"
            for case in (absent, duplicate):
                assert projected[case]["birth_date"] is None
                assert projected[case]["tel"] is None
                assert projected[case]["phone"] == "0900000000"
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{schema}`")
