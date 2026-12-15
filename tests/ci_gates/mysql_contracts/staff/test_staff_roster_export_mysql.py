"""Registry §4.2: a full roster never stops at the UI/page-query capacity."""

import os
from argparse import Namespace
from contextlib import closing
from datetime import date
from io import BytesIO
from uuid import uuid4

import pymysql
from openpyxl import load_workbook

from infrastructure.mysql import mysql_adapter, staff_roster_export_repository
from infrastructure.mysql.staff_roster_export_repository import MySqlStaffRosterExportRepository
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from subsystems.staff.staff_roster_export import build_staff_roster_workbook


def test_staff_roster_mysql_crosses_batch_and_keeps_lifecycle_and_bank(monkeypatch):
    assert os.environ.get("APP_ENV") == "test"
    assert os.environ.get("DB_HOST") == "127.0.0.1"
    assert os.environ.get("DB_DATABASE", "").startswith("lu_test_")
    config = mysql_adapter._database_config_from_environment()
    server = {key: config[key] for key in ("host", "port", "user", "password")}
    database = f"lu_test_staff_roster_{uuid4().hex[:10]}"
    bootstrap(Namespace(**server, database=database, confirm_database=database))
    monkeypatch.setattr(staff_roster_export_repository, "MAXIMUM_PAGE_SIZE", 2)
    try:
        with closing(pymysql.connect(**server, database=database, cursorclass=pymysql.cursors.DictCursor)) as conn:
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO staff (id,name,union_no,birthday,has_massage_cert) VALUES (%s,%s,%s,%s,%s)",
                    [(1, '合成甲', '0001', '2000-12-15', 1), (2, '合成乙', '0002', None, 0),
                     (3, '合成丙', '0003', None, 0), (4, '合成丁', '0004', None, 0), (5, '合成戊', '0005', None, 0)],
                )
                cursor.execute("INSERT INTO staff_lifecycle_states (staff_id,lifecycle_state) VALUES (2,'retired'),(4,'retired')")
                cursor.execute(
                    "INSERT INTO staff_bank_accounts (staff_id,bank_code,branch_code,account_no,is_primary,is_active) VALUES "
                    "(1,'004','0001','000000001',1,1),(1,'005','0020','000000002',0,1),"
                    "(1,'006','0001','000000003',1,0),(2,'004','0011','000000004',0,1)"
                )
                cursor.execute("INSERT INTO staff_regions (staff_id,region_name) VALUES (1,'東區'),(1,'北區')")
                cursor.execute("INSERT INTO staff_transportation (staff_id,vehicle_type) VALUES (1,'機車')")
                cursor.execute("INSERT INTO staff_certifications (staff_id,certification_type) VALUES (1,'合成證明')")
            rows = MySqlStaffRosterExportRepository(conn).fetch_export_rows()
            workbook = load_workbook(BytesIO(build_staff_roster_workbook(rows, today=date(2026, 12, 15))))
            active, retired = workbook.worksheets
            assert [row[0] for row in list(active.values)[1:]] == ['0001', '0003', '0005']
            assert [row[0] for row in list(retired.values)[1:]] == ['0002', '0004']
            assert active['R2'].value == '0040001' and active['S2'].value == '000000001'
            assert retired['S2'].value is None and retired['F2'].value is None
            assert active['F2'].value == 26 and active['AA2'].value == '機車'
            assert set(active['T2'].value.split('、')) == {'東區', '北區'}
            assert active['AB2'].value == '合成證明、嬰幼兒按摩證書'
    finally:
        with closing(pymysql.connect(**server, autocommit=True)) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
