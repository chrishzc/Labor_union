from __future__ import annotations

import sqlite3
from datetime import date

from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.accounting_due_date import effective_end_date_sql, staff_payout_evidence_sql


def test_effective_end_prioritizes_actual_then_effective_workday_then_agreed():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE orders (case_no TEXT, actual_end_date TEXT, end_date TEXT);
            CREATE TABLE staff_schedule (case_no TEXT, work_date TEXT, effective_marker INT, is_work_day INT);
            INSERT INTO orders VALUES ('scheduled',NULL,'2026-10-30'),
                ('ended','2026-10-25','2026-10-30'),('agreed',NULL,'2026-10-30'),('unknown',NULL,NULL);
            INSERT INTO staff_schedule VALUES ('scheduled','2026-11-02',1,1),
                ('scheduled','2026-12-01',0,1),('scheduled','2026-12-02',1,0),
                ('ended','2026-11-02',1,1),('other','2030-12-01',1,1);
        """)
        values = dict(db.execute(f"SELECT o.case_no,{effective_end_date_sql('o')} FROM orders o"))
        old = dict(db.execute("SELECT o.case_no,COALESCE(o.actual_end_date,o.end_date) FROM orders o"))
        assert old["scheduled"] == "2026-10-30"
        assert values == {"scheduled": "2026-11-02", "ended": "2026-10-25",
                          "agreed": "2026-10-30", "unknown": None}
        assert funding_due_date(date.fromisoformat(values["scheduled"]), directly_subsidized=False) == date(2026, 12, 15)
        assert funding_due_date(date.fromisoformat(values["scheduled"]), directly_subsidized=True) == date(2027, 1, 15)


def test_paid_evidence_covers_all_independent_sources():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE staff_obligations (obligation_identity TEXT,status TEXT,payout_history_exists INT);
            CREATE TABLE staff_payout_obligation_links (obligation_identity TEXT);
            CREATE TABLE historical_staff_payout_projections (obligation_identity TEXT);
            CREATE TABLE payroll_amount_controls (obligation_identity TEXT,settlement_base_ntd INT);
            INSERT INTO staff_obligations VALUES ('unpaid','open',0),('settled','settled',0),
                ('flagged','open',1),('linked','open',0),('historical','open',0),('frozen','open',0);
            INSERT INTO staff_payout_obligation_links VALUES ('linked');
            INSERT INTO historical_staff_payout_projections VALUES ('historical');
            INSERT INTO payroll_amount_controls VALUES ('frozen',123),('unpaid',NULL);
        """)
        rows = dict(db.execute(f"SELECT p.obligation_identity,{staff_payout_evidence_sql('p')} FROM staff_obligations p"))
        assert rows == {"unpaid": 0, "settled": 1, "flagged": 1, "linked": 1, "historical": 1, "frozen": 1}
