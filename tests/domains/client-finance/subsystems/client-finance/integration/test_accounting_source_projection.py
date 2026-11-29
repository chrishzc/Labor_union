from subsystems.client_finance import accounting_source_query as projection
from infrastructure.mysql.client_payments_query_repository import (
    query_case_accounting,
    query_recorded_collection_stage_items_batch,
)


class FakeCursor:
    def __init__(self):
        self.calls = []
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if "FROM orders o" in sql:
            self._result = {
                "status": "服務中", "service_days": 20, "service_hours_per_day": 9,
                "floor_fee": 900,
                "start_date": "2026-05-01", "end_date": "2026-05-20",
                "actual_start_date": "2026-05-01", "actual_end_date": "2026-05-20",
                "deposit_service_days": 5, "deposit_due_date": "2026-04-26",
                "client_id": 3, "client_name": "王小明", "identity_status": "一般市民",
                "client_phone": "0912", "client_city": "台中市", "client_address": "中區",
                "service_time": "9小時", "service_type": "週日休", "beclass_query_no": "115000001",
                "refund_bank_code": "812", "refund_account_no": "00123", "survey_details": {"身分證字號": "A123"},
            }
        elif "FROM case_staff_assignments" in sql:
            self._result = [{
                "assignment_id": 9, "case_no": "115000001", "staff_id": 7,
                "assignment_sequence": 1, "planned_hours": 180, "actual_hours": 175,
                "hourly_rate": 350, "floor_fee_allocated": 900, "status": "completed",
                "staff_name": "林月嫂", "staff_identity_card": "B234", "staff_phone": "0922",
                "staff_city": "台中市", "staff_address": "西區",
            }]
        else:
            self._result = [{"staff_id": 7, "bank_code": "807", "branch_code": "001", "account_no": "12345"}]

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._result


class FakeConnection:
    def __init__(self):
        self.cursor_instance = FakeCursor()
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


class FakeAccountingCursor:
    def __init__(self):
        self.calls = []
        self._result = []
        self.obligation = {
            "case_no": "115000001", "obligation_identity": "first:115000001",
            "obligation_type": "first", "direction": "receivable_from_client",
            "due_date": "2026-05-10", "status": "open", "amount_due_ntd": 10000,
            "projection_version": 3, "after_amount_ntd": 10000, "source_event_identity": "event-3",
            "account_version": 5, "client_name": "Client", "confirmation_kind": "paid",
            "amount_snapshot_ntd": 500, "historical_event": 12,
            "historical_payment_date": "2026-05-11", "recognized_ntd": 200,
        }
        self.allocations = [
            {"case_no": "115000001", "id": 1, "entry_type": "receipt", "reversed_type": None,
             "obligation_identity": "first:115000001", "amount_ntd": 3000,
             "occurred_on": "2026-05-11", "allocation_ordinal": 1,
             "format_id": "bank", "reconciliation_reference": None, "summary": None,
             "bank_amount_ntd": 3000, "transfer_fee_ntd": 0},
            {"case_no": "115000001", "id": 2, "entry_type": "reversal", "reversed_type": "receipt",
             "obligation_identity": "first:115000001", "amount_ntd": 500,
             "occurred_on": "2026-05-12", "allocation_ordinal": 1,
             "format_id": "bank", "reconciliation_reference": None, "summary": None,
             "bank_amount_ntd": None, "transfer_fee_ntd": None},
        ]
        self.overages = [
            {"case_no": "115000001", "receivable_obligation_identity": "first:115000001",
             "overage_amount_ntd": 400},
            {"case_no": "115000001", "receivable_obligation_identity": "first:115000001",
             "overage_amount_ntd": 250},
        ]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))
        requested_cases = set(params if isinstance(params, tuple) else (params,))
        if "FROM client_obligations o JOIN client_obligation_events e" in sql:
            self._result = [self.obligation] if self.obligation["case_no"] in requested_cases else []
        elif "UNION ALL" in sql and "client_over_refund_recoveries recovery" in sql:
            self._result = [row for row in self.overages if row["case_no"] in requested_cases]
        elif "AS unallocated_ntd" in sql:
            self._result = []
        elif "FROM client_ledger_entries l JOIN client_ledger_obligation_allocations x" in sql:
            self._result = [row for row in self.allocations if row["case_no"] in requested_cases]
        elif "FROM client_obligations o JOIN client_ledger_entries l" in sql:
            self._result = [row for row in self.allocations if row["case_no"] in requested_cases]
        elif "FROM client_receipt_overage_dispositions d" in sql:
            self._result = [row for row in self.overages[:1] if row["case_no"] in requested_cases]
        elif "SELECT recovery.refund_obligation_identity" in sql:
            self._result = [row for row in self.overages[1:] if row["case_no"] in requested_cases]
        elif "SELECT r.*,e.after_amount_ntd original" in sql:
            self._result = []
        elif "SELECT e.id,e.recovery_identity" in sql:
            self._result = []
        else:
            raise AssertionError(f"unexpected accounting query: {sql}")

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return self._result


class FakeAccountingConnection:
    def __init__(self):
        self.cursor_instance = FakeAccountingCursor()

    def cursor(self):
        return self.cursor_instance


def test_recorded_collection_stage_batch_matches_single_case_accounting():
    connection = FakeAccountingConnection()

    single_items, _transactions = query_case_accounting(connection, "115000001")
    batch = query_recorded_collection_stage_items_batch(connection, ("115000001", "115000002"))

    assert set(batch) == {"115000001", "115000002"}
    assert batch["115000001"] == single_items
    assert batch["115000002"] == ()
    item = batch["115000001"][0]
    assert item.expected_ntd == 12700
    assert item.actual_ntd == 3650
    assert item.recognized_ntd == 200
    assert item.has_payment is True
    assert item.payment_evidence == "historical_paid"
    assert item.payment_date == "2026-05-11"
    batch_sql = "\n".join(sql for sql, _params in connection.cursor_instance.calls if "IN (%s,%s)" in sql)
    assert "o.obligation_type IN ('deposit','first','second')" in batch_sql
    assert "h.obligation_projection_version=o.projection_version" in batch_sql
    assert "n.target_identity=o.obligation_identity" in batch_sql
    assert "x.obligation_identity=o.obligation_identity" in batch_sql
    assert "JOIN client_ledger_entries l ON l.case_no=o.case_no" in batch_sql
    assert "ON o.case_no=recovery.case_no" in batch_sql
    assert "UNION ALL" in batch_sql


def test_recorded_collection_stage_batch_chunks_at_one_hundred_cases():
    connection = FakeAccountingConnection()
    cases = tuple(f"case-{index:03}" for index in range(101))

    result = query_recorded_collection_stage_items_batch(connection, cases)

    assert tuple(result) == cases
    obligation_queries = [
        (sql, params) for sql, params in connection.cursor_instance.calls
        if "FROM client_obligations o JOIN client_obligation_events e" in sql
    ]
    assert [len(params) for _sql, params in obligation_queries] == [100, 1]


def test_projects_raw_source_tables_and_explicit_gaps():
    connection = FakeConnection()

    result = projection.load_case_accounting_source("115000001", lambda: connection)

    assert result["case_no"] == "115000001"
    assert result["client"]["client_name"] == "王小明"
    assert result["client"]["identity_status"] == "一般市民"
    assert "clients.identity_status" not in result["order"]
    assert result["beclass"]["refund_account_no"] == "00123"
    assert result["staff_assignments"][0]["actual_hours"] == 175
    assert result["staff_primary_bank_accounts"][0]["account_no"] == "12345"
    assert result["collection_schedule"] == {
        "deposit_service_days": 5,
        "deposit_due_date": "2026-04-26",
    }
    assert result["missing_terms"] == []
    queries = "\n".join(sql for sql, _params in connection.cursor_instance.calls)
    assert "terms.deposit_service_days" in queries
    assert "terms.deposit_due_date" in queries
    assert "LEFT JOIN client_payment_terms terms ON terms.case_no = o.case_no" in queries
    assert "client_payments" not in queries
    assert "v_order_details" not in queries.lower()
    assert "order_id" not in queries.lower()
    assert "o.clients.identity_status" not in queries
    assert "c.identity_status" in queries
    assert connection.closed is True


def test_missing_assignment_rate_is_reported():
    connection = FakeConnection()
    original_execute = connection.cursor_instance.execute

    def execute_without_rate(sql, params):
        original_execute(sql, params)
        if "FROM case_staff_assignments" in sql:
            connection.cursor_instance._result[0]["hourly_rate"] = None

    connection.cursor_instance.execute = execute_without_rate

    result = projection.load_case_accounting_source("115000001", lambda: connection)

    assert "assignment:9:hourly_rate" in result["missing_terms"]


def test_missing_collection_terms_are_reported_without_defaults():
    connection = FakeConnection()
    original_execute = connection.cursor_instance.execute

    def execute_without_schedule_terms(sql, params):
        original_execute(sql, params)
        if "FROM orders o" in sql:
            connection.cursor_instance._result["deposit_service_days"] = None
            connection.cursor_instance._result["deposit_due_date"] = None
            connection.cursor_instance._result["actual_start_date"] = None

    connection.cursor_instance.execute = execute_without_schedule_terms

    result = projection.load_case_accounting_source("115000001", lambda: connection)

    assert result["collection_schedule"] == {
        "deposit_service_days": None,
        "deposit_due_date": None,
    }
    assert result["missing_terms"] == [
        "client_payment_terms.deposit_service_days",
        "client_payment_terms.deposit_due_date",
        "orders.actual_start_date",
    ]


def test_cursor_core_reuses_caller_transaction_without_owning_lifecycle(monkeypatch):
    cursor = FakeCursor()
    result = projection.load_case_accounting_source_with_cursor(cursor, "115000001")

    assert result["case_no"] == "115000001"
    assert len(cursor.calls) == 3
