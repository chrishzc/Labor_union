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


class CollectionTermsConnection:
    """No transaction or write methods: the reader borrows this connection."""

    def __init__(self, rows=(), error=None):
        self.rows = rows
        self.error = error
        self.calls = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        assert sql.startswith('SELECT ')
        assert 'FOR UPDATE' not in sql
        self.calls.append((sql, params))
        if self.error is not None:
            raise self.error
        self.result = [dict(row, requested_case_no=case_no) for case_no in params
                       for row in self.rows if row['case_no'].casefold() == case_no.casefold()]

    def fetchall(self):
        return self.result


def collection_terms_row(case_no='NORMAL', **changes):
    from datetime import date

    return dict({
        'case_no': case_no, 'status': '服務中', 'end_date': date(2026, 10, 20),
        'actual_end_date': date(2026, 10, 18), 'aggregate_version': 0,
        'terms_case_no': case_no, 'policy_version': 'bound-v1',
        'client_hourly_rate_ntd': 350, 'deposit_service_days': 0,
        'deposit_due_date': date(2026, 9, 20), 'first_payment_due_date': date(2026, 10, 1),
        'second_payment_due_date': None, 'current_event_id': 17, 'terms_event_id': 17,
    }, **changes)


def test_recorded_collection_terms_preserve_dates_history_and_missing_sources_without_zero_inference():
    from datetime import date
    from infrastructure.mysql.client_payments_query_repository import query_recorded_collection_terms_batch
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms

    connection = CollectionTermsConnection((
        collection_terms_row(),
        collection_terms_row('HISTORY', status='歷史訂單－服務完成', actual_end_date=None),
        collection_terms_row('NO-ACCOUNT', aggregate_version=None),
        collection_terms_row('NO-TERMS', terms_case_no=None, terms_event_id=None),
        collection_terms_row('NO-EVENT', terms_event_id=None),
        collection_terms_row('NO-DATES', deposit_due_date=None, first_payment_due_date=None,
                             actual_end_date=None, end_date=None),
    ))
    requested = ('NO-DATES', 'HISTORY', 'NORMAL', 'NO-ACCOUNT', 'NO-TERMS', 'NO-EVENT', 'ABSENT')
    sources = query_recorded_collection_terms_batch(connection, requested)
    assert tuple(sources) == requested
    normal = sources['NORMAL']
    assert normal is not None and not normal.historical_stages
    assert normal.account_version == 0
    assert normal.service_end_date == date(2026, 10, 18)
    assert normal.recorded_terms is not None
    assert normal.recorded_terms.deposit_service_days == 0
    assert normal.recorded_terms.current_event_present
    assert normal.recorded_terms.first_payment_due_date == date(2026, 10, 1)
    assert normal.recorded_terms.second_payment_due_date is None
    # A zero deposit-day setting is only an input; it is not zero-stage proof.
    assert not isinstance(normal, ClientCasePaymentTerms)
    history = sources['HISTORY']
    assert history is not None and history.historical_stages
    assert history.service_end_date == date(2026, 10, 20)
    no_account = sources['NO-ACCOUNT']
    assert no_account is not None and no_account.account_version is None
    assert no_account.recorded_terms == normal.recorded_terms
    no_terms = sources['NO-TERMS']
    assert no_terms is not None and no_terms.recorded_terms is None
    no_event = sources['NO-EVENT']
    assert no_event is not None and no_event.recorded_terms is not None
    assert not no_event.recorded_terms.current_event_present
    no_dates = sources['NO-DATES']
    assert no_dates is not None and no_dates.service_end_date is None
    assert no_dates.recorded_terms is not None
    assert no_dates.recorded_terms.deposit_due_date is None
    assert no_dates.recorded_terms.first_payment_due_date is None
    assert sources['ABSENT'] is None
    assert len(connection.calls) == 1


def test_recorded_collection_terms_bounded_empty_hundred_over_limit_and_requested_order():
    import pytest
    from infrastructure.mysql.client_payments_query_repository import query_recorded_collection_terms_batch

    connection = CollectionTermsConnection()
    assert query_recorded_collection_terms_batch(connection, ()) == {}
    assert connection.calls == []
    cases = tuple(f'BOUND-{number:03}' for number in range(100))
    sources = query_recorded_collection_terms_batch(connection, cases)
    assert tuple(sources) == cases
    assert all(source is None for source in sources.values())
    sql, params = connection.calls[0]
    assert params == cases and sql.count('%s') == 100
    assert len(connection.calls) == 1
    with pytest.raises(ValueError, match='collection_terms_batch_too_large'):
        query_recorded_collection_terms_batch(connection, (*cases, 'EXCESS'))
    for invalid in ('', '   ', 'x' * 51, None):
        with pytest.raises(ValueError, match='client_finance_case_not_found'):
            query_recorded_collection_terms_batch(connection, (invalid,))
    assert len(connection.calls) == 1
    assert tuple(query_recorded_collection_terms_batch(connection, (' B ', 'A', 'B'))) == ('B', 'A')
    assert connection.calls[-1][1] == ('B', 'A')


def test_recorded_collection_terms_source_failure_propagates():
    import pytest
    from infrastructure.mysql.client_payments_query_repository import query_recorded_collection_terms_batch

    error = RuntimeError('source unavailable')
    with pytest.raises(RuntimeError) as caught:
        query_recorded_collection_terms_batch(CollectionTermsConnection(error=error), ('NORMAL',))
    assert caught.value is error



def test_recorded_collection_terms_keep_each_requested_alias_and_canonical_case_identity():
    from infrastructure.mysql.client_payments_query_repository import query_recorded_collection_terms_batch

    connection = CollectionTermsConnection((collection_terms_row('NORMAL'),))
    sources = query_recorded_collection_terms_batch(connection, ('normal', 'ABSENT', 'NORMAL'))
    assert tuple(sources) == ('normal', 'ABSENT', 'NORMAL')
    assert sources['normal'] is not None
    assert sources['normal'].case_no == 'NORMAL'
    assert sources['NORMAL'] == sources['normal']
    assert sources['ABSENT'] is None
    assert len(connection.calls) == 1
