from datetime import date
import sqlite3

import pytest

from infrastructure.mysql import staff_case_due_evidence_repository as repository


def test_authority_preserves_funding_source_and_reversals_in_3_reads(monkeypatch):
    conn = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE staff_obligations(case_no TEXT,obligation_identity TEXT);
        CREATE TABLE staff_obligation_installments(obligation_identity TEXT,funding_kind TEXT,amount_ntd INTEGER,due_date DATE);
        CREATE TABLE staff_payout_obligation_links(payout_event_id INTEGER,obligation_identity TEXT,allocated_amount_ntd INTEGER);
        CREATE TABLE staff_payout_events(id INTEGER PRIMARY KEY,event_type TEXT,finance_import_row_id INTEGER,reversal_of_event_id INTEGER);
        CREATE TABLE finance_import_rows(id INTEGER PRIMARY KEY,format_id TEXT);
        INSERT INTO finance_import_rows VALUES (1,'taishin');
        INSERT INTO staff_payout_events VALUES (1,'payout',1,NULL),(2,'reversal',NULL,1),(3,'payout',NULL,NULL);
        INSERT INTO staff_obligations VALUES ('A','late'),('B','reversed'),('C','unknown'),('D','today'),('E','unscheduled'),('F','recovery');
        INSERT INTO staff_payout_obligation_links VALUES (1,'late',2000),(1,'reversed',2000),(2,'reversed',2000),(3,'unknown',2000);
        INSERT INTO staff_obligation_installments
            SELECT obligation_identity,'client',1000,'2026-12-09' FROM staff_obligations WHERE case_no IN ('A','B','C')
            UNION ALL SELECT obligation_identity,'subsidy',2000,'2026-12-10' FROM staff_obligations WHERE case_no IN ('A','B','C');
    """)
    # SQLite fixture replaces only MySQL-specific owner root/recovery projections.
    # The bounded installments and grouped payout/reversal queries are unmodified.
    monkeypatch.setattr(repository, "_ROOTS", "SELECT * FROM staff_obligations WHERE case_no IN ({cases})")
    monkeypatch.setattr(repository, "_RECOVERIES", "SELECT case_no FROM staff_obligations WHERE case_no IN ({cases}) AND case_no='F'")
    statements = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def execute(self, sql, values):
            statements.append(values)
            self.rows = [dict(row) for row in conn.execute(sql.replace("%s", "?"), values)]

        def fetchall(self):
            if len(statements) == 1:
                for row in self.rows:
                    case = row["case_no"]
                    net = 2000 if case in ("A", "C") else 0
                    row.update(expected_ntd=3000, actual_ntd=net, assignment_id=1, staff_id=1,
                               confirmation_kind=None, amount_snapshot_ntd=0, foreign_payout=False,
                               stale_history=False, payout_status="payable", funding_not_held=True,
                               projected_ntd=net, has_installments=case in ("A", "B", "C"),
                               funding_total=3000, disposed_overpayment_ntd=0, obligation_kind="service_pay",
                               due_date=date(2026, 12, 10) if case == "D" else None)
            return self.rows

    class Connection:
        def cursor(self):
            return Cursor()

    try:
        assert repository.read_staff_case_due_evidence(Connection(), (), today=date(2026,12,10)) == {}
        assert statements == []
        cases = ("A", "B", "C", "D", "E", "F", "MISSING")
        assert repository.read_staff_case_due_evidence(Connection(), cases, today=date(2026,12,10)) == {
            "A": "overdue", "B": "overdue", "C": "review", "D": "not_due",
            "E": "not_scheduled", "F": "review", "MISSING": "review",
        }
        assert statements == [cases * 2, cases, cases]
    finally:
        conn.close()


@pytest.mark.parametrize("cases", [("dup", "dup"), tuple(map(str, range(201)))])
def test_bad_page_prevents_opening_cursor(cases):
    with pytest.raises(ValueError, match="invalid staff due evidence page"):
        repository.read_staff_case_due_evidence(None, cases, today=date(2026, 12, 10))



@pytest.mark.parametrize(("net", "expected"), [(0, "review"), (1000, "clear")])
def test_completed_status_needs_matching_owner_balance(net, expected):
    row = dict(obligation_identity="synth-completed", actual_ntd=net, expected_ntd=1000,
               projected_ntd=net, staff_id=1, assignment_id=1, foreign_payout=False,
               stale_history=False, confirmation_kind=None, amount_snapshot_ntd=0,
               obligation_kind="service_pay", funding_not_held=True, payout_status="completed",
               recovery_open=False, has_installments=False, disposed_overpayment_ntd=0,
               due_date=date(2026, 12, 9))
    assert repository._classify([row], {}, {}, date(2026, 12, 10)) == expected


def test_classify_detail_distinguishes_subsidy_only_client_pending_settled_and_overdue():
    today = date(2026, 12, 19)
    subsidy_only_row = dict(
        obligation_identity="obl-scheme1", actual_ntd=24000, expected_ntd=36000, funding_total=36000,
        projected_ntd=24000, staff_id=1, assignment_id=1, foreign_payout=False,
        stale_history=False, confirmation_kind=None, amount_snapshot_ntd=0,
        obligation_kind="service_pay", funding_not_held=True, payout_status="payable",
        recovery_open=False, has_installments=True, disposed_overpayment_ntd=0,
        due_date=date(2027, 1, 15),
    )
    installments = {
        "obl-scheme1": [
            {"funding_kind": "client", "amount_ntd": 24000, "due_date": date(2026, 12, 15)},
            {"funding_kind": "subsidy", "amount_ntd": 12000, "due_date": date(2027, 1, 15)},
        ],
    }
    settlements = {
        "obl-scheme1": [
            {"format_id": "sinopac", "settled_ntd": 24000},
        ],
    }
    assert repository._classify_detail([subsidy_only_row], installments, settlements, today) == repository.StaffCaseDueSummary(
        evidence="not_due",
        subsidy_only_pending=True,
        earliest_due_date=date(2027, 1, 15),
    )

    client_pending_row = dict(
        subsidy_only_row,
        obligation_identity="obl-client-not-due",
        actual_ntd=0,
        projected_ntd=0,
        has_installments=False,
        due_date=date(2027, 1, 15),
    )
    assert repository._classify_detail([client_pending_row], {}, {}, today) == repository.StaffCaseDueSummary(
        evidence="not_due",
        subsidy_only_pending=False,
        earliest_due_date=date(2027, 1, 15),
    )

    settled_row = dict(subsidy_only_row, actual_ntd=36000, projected_ntd=36000, payout_status="completed")
    assert repository._classify_detail([settled_row], installments, settlements, today) == repository.StaffCaseDueSummary(
        evidence="clear",
        subsidy_only_pending=False,
        earliest_due_date=None,
    )

    overdue_row = dict(client_pending_row, due_date=date(2026, 12, 15))
    assert repository._classify_detail([overdue_row], {}, {}, today) == repository.StaffCaseDueSummary(
        evidence="overdue",
        subsidy_only_pending=False,
        earliest_due_date=None,
    )
