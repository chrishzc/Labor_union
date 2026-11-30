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
        elif "FROM client_over_refund_recoveries recovery" in sql:
            self._result = [row for row in self.overages[1:] if row["case_no"] in requested_cases]
        elif "SELECT r.*,e.after_amount_ntd original" in sql:
            self._result = []
        elif "FROM client_over_refund_recovery_events e JOIN client_over_refund_recoveries r" in sql:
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


def normal_payment_terms_source(case_no='ZERO'):
    from datetime import date, timedelta
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    )
    from shared_kernel.money import MoneyNTD
    from subsystems.client_finance.case_accounting_query import ClientZeroPaymentStageSource

    start = date(2026, 10, 1)
    facts = ClientFinanceTermsFacts(
        case_no, 4, 8, MoneyNTD(0),
        tuple(ClientChargeDay(start + timedelta(days=i), False) for i in range(10)),
        ClientPaymentTerms(5, MoneyNTD(300), date(2026, 9, 20), start, None),
        (), identity_status='一般市民',
    )
    return ClientZeroPaymentStageSource(case_no, '服務中', 10, facts)


def test_normal_terms_batch_uses_formal_zero_proof_and_preserves_obligation_dates():
    from dataclasses import replace
    from datetime import date
    from domains.client_finance.obligation_planning import ExistingClientStageObligation
    from domains.client_finance.reconciliation import PaymentStage
    from shared_kernel.money import MoneyNTD
    from subsystems.client_finance.case_accounting_query import confirm_normal_zero_payment_stages_batch

    source = normal_payment_terms_source()
    recorded = ExistingClientStageObligation(
        'deposit:ZERO', PaymentStage.DEPOSIT, MoneyNTD(12000), MoneyNTD(0), date(2026, 9, 15), False,
    )
    source = replace(source, finance_facts=replace(source.finance_facts, existing_obligations=(recorded,)))
    result = confirm_normal_zero_payment_stages_batch((source,))['ZERO']
    assert result == {PaymentStage.SECOND}
    assert source.finance_facts.existing_obligations == (recorded,)
    assert recorded.due_date == date(2026, 9, 15)

    conflict = replace(recorded, contracted_amount=MoneyNTD(100))
    result = confirm_normal_zero_payment_stages_batch((replace(
        source, finance_facts=replace(source.finance_facts, existing_obligations=(conflict,)),
    ),))['ZERO']
    assert not result


def test_normal_terms_batch_zero_deposit_does_not_waive_positive_floor_fee():
    from dataclasses import replace
    from domains.client_finance.reconciliation import PaymentStage
    from shared_kernel.money import MoneyNTD
    from subsystems.client_finance.case_accounting_query import confirm_normal_zero_payment_stages_batch

    source = normal_payment_terms_source()
    facts = replace(source.finance_facts, payment_terms=replace(
        source.finance_facts.payment_terms, deposit_service_days=0,
    ))
    result = confirm_normal_zero_payment_stages_batch((replace(source, finance_facts=facts),))['ZERO']
    assert result == {PaymentStage.DEPOSIT, PaymentStage.SECOND}
    result = confirm_normal_zero_payment_stages_batch((replace(
        source, finance_facts=replace(facts, floor_fee=MoneyNTD(900)),
    ),))['ZERO']
    assert result == {PaymentStage.SECOND}


def test_normal_terms_batch_full_subsidy_uses_bound_limit_and_keeps_conflict():
    from dataclasses import replace
    from datetime import date
    from decimal import Decimal
    from domains.client_finance.obligation_planning import ExistingClientStageObligation
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from domains.client_finance.reconciliation import PaymentStage
    from shared_kernel.money import MoneyNTD
    from subsystems.client_finance.case_accounting_query import confirm_normal_zero_payment_stages_batch

    source = normal_payment_terms_source()
    pricing = CasePricingTerms('補助市民', IdentityRule.SOCIAL, Decimal(80),
                               HourlyRates(350, 350), HourlyRates(350, 350))
    facts = replace(source.finance_facts, identity_status='補助市民', pricing=pricing, floor_fee=MoneyNTD(900))
    result = confirm_normal_zero_payment_stages_batch((replace(source, finance_facts=facts),))['ZERO']
    assert result == {PaymentStage.DEPOSIT, PaymentStage.FIRST, PaymentStage.SECOND}
    conflict = ExistingClientStageObligation(
        'deposit:ZERO', PaymentStage.DEPOSIT, MoneyNTD(100), MoneyNTD(0), date(2026, 9, 15), False,
    )
    result = confirm_normal_zero_payment_stages_batch((replace(
        source, finance_facts=replace(facts, existing_obligations=(conflict,)),
    ),))['ZERO']
    assert not result
    assert conflict.contracted_amount == MoneyNTD(100)
    result = confirm_normal_zero_payment_stages_batch((replace(
        source, finance_facts=replace(facts, pricing=replace(pricing, subsidy_hours=Decimal(40))),
    ),))['ZERO']
    assert result == {PaymentStage.SECOND}


def test_normal_terms_batch_missing_incomplete_and_cancelled_sources_do_not_prove_zero():
    from dataclasses import replace
    from subsystems.client_finance.case_accounting_query import confirm_normal_zero_payment_stages_batch

    source = normal_payment_terms_source()
    for incomplete in (
        replace(source, finance_facts=None),
        replace(source, finance_facts=replace(source.finance_facts, charge_days=())),
        replace(source, service_days=11),
        replace(source, status='訂單取消'),
        replace(source, status='成立後未服務'),
    ):
        assert confirm_normal_zero_payment_stages_batch((incomplete,))['ZERO'] is None


def test_normal_terms_batch_historical_source_never_enters_normal_evaluator(monkeypatch):
    from dataclasses import replace
    from unittest.mock import Mock
    from subsystems.client_finance import case_accounting_query as terms

    evaluate = Mock(side_effect=AssertionError('historical terms must retain their owner'))
    monkeypatch.setattr(terms, 'confirmed_zero_payment_stages', evaluate)
    source = replace(normal_payment_terms_source(), status='歷史訂單－服務完成')
    assert terms.confirm_normal_zero_payment_stages_batch((source,)) == {'ZERO': None}
    evaluate.assert_not_called()


def test_normal_terms_batch_empty_100_101_and_no_per_case_reads(monkeypatch):
    from unittest.mock import Mock
    import pytest
    from infrastructure.mysql import client_payments_query_repository as reader
    from infrastructure.mysql import order_terms_read_model as owner_reader
    from subsystems.client_finance.case_accounting_query import confirm_normal_zero_payment_stages_batch

    read = Mock(side_effect=AssertionError('batch projection must not perform per-case I/O'))
    monkeypatch.setattr(reader, 'query_case_payment_terms', read)
    monkeypatch.setattr(owner_reader, 'load_calculable_client_finance_facts', read)
    assert confirm_normal_zero_payment_stages_batch(()) == {}
    sources = tuple(normal_payment_terms_source(f'CASE-{i:03}') for i in range(100, 0, -1))
    result = confirm_normal_zero_payment_stages_batch(sources)
    assert tuple(result) == tuple(source.case_no for source in sources)
    assert all(value for value in result.values())
    with pytest.raises(ValueError, match='zero_payment_stage_batch_too_large'):
        confirm_normal_zero_payment_stages_batch((*sources, normal_payment_terms_source('EXCESS')))
    read.assert_not_called()


def test_normal_terms_batch_rejects_cross_case_facts_duplicates_and_propagates_failure(monkeypatch):
    from dataclasses import replace
    import pytest
    from subsystems.client_finance import case_accounting_query as terms

    source = normal_payment_terms_source()
    with pytest.raises(ValueError, match='zero_payment_stage_case_mismatch'):
        terms.confirm_normal_zero_payment_stages_batch((replace(source, case_no='OTHER'),))
    with pytest.raises(ValueError, match='duplicate_zero_payment_stage_case'):
        terms.confirm_normal_zero_payment_stages_batch((source, source))

    def failed(_facts):
        raise RuntimeError('formal evaluator failed')

    monkeypatch.setattr(terms, 'confirmed_zero_payment_stages', failed)
    with pytest.raises(RuntimeError, match='formal evaluator failed'):
        terms.confirm_normal_zero_payment_stages_batch((source,))


def test_single_case_terms_reuses_normal_batch_producer_and_propagates_read_failure(monkeypatch):
    from datetime import date
    from unittest.mock import MagicMock, Mock
    import pytest
    from infrastructure.mysql import client_payments_query_repository as reader
    from infrastructure.mysql import order_terms_read_model as owner_reader
    from subsystems.client_finance import case_accounting_query as terms

    source = normal_payment_terms_source()
    order = dict(case_no=source.case_no, status=source.status, start_date=date(2026, 10, 1),
                 service_days=10, service_hours_per_day=8, floor_fee=0, client_identity_status='一般市民',
                 pricing_policy_id=None, pricing_override_event_id=None, actual_end_date=None,
                 end_date=date(2026, 10, 10))
    monkeypatch.setattr(owner_reader, 'select_order', lambda *_args, **_kwargs: order)
    load = Mock(return_value=(source.finance_facts, None))
    monkeypatch.setattr(owner_reader, 'load_calculable_client_finance_facts', load)
    expected = terms.confirm_normal_zero_payment_stages_batch((source,))[source.case_no]
    project = Mock(wraps=terms.confirm_normal_zero_payment_stages_batch)
    monkeypatch.setattr(terms, 'confirm_normal_zero_payment_stages_batch', project)
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    connection = Mock()
    connection.cursor.return_value = cursor
    result = reader.query_case_payment_terms(connection, source.case_no)
    assert result.zero_stages == expected
    assert result.service_end_date == date(2026, 10, 10)
    project.assert_called_once_with((source,))
    load.assert_called_once()
    cursor.execute.assert_called_once()

    load.side_effect = RuntimeError('formal facts read failed')
    with pytest.raises(RuntimeError, match='formal facts read failed'):
        reader.query_case_payment_terms(connection, source.case_no)

    load.side_effect = None
    load.reset_mock()
    cursor.fetchone.return_value = None
    assert not reader.query_case_payment_terms(connection, source.case_no).zero_stages
    load.assert_not_called()
    order['service_hours_per_day'] = None
    assert not reader.query_case_payment_terms(connection, source.case_no).zero_stages
    load.assert_not_called()

    order['status'] = '歷史訂單－服務完成'
    historical = Mock(return_value=terms.ClientCasePaymentTerms(historical_stages=True))
    monkeypatch.setattr(reader, '_historical_payment_terms', historical)
    project.reset_mock()
    result = reader.query_case_payment_terms(connection, source.case_no)
    assert result.historical_stages and not result.zero_stages
    historical.assert_called_once_with(cursor, order, date(2026, 10, 10))
    project.assert_not_called()
    load.assert_not_called()


class EffectiveDatesConnection(CollectionTermsConnection):
    def execute(self, sql, params):
        super().execute(sql, params)
        assert 's.generation_id=g.id' in sql and 's.case_no=o.case_no' in sql
        assert "g.status='effective'" in sql and 's.effective_marker=1' in sql
        assert 'LIMIT' not in sql and 'GROUP_CONCAT' not in sql


def effective_dates_rows(case_no='NORMAL', count=10, **changes):
    from datetime import date, timedelta
    base = dict(
        case_no=case_no, status='服務中', identity_status='原住民', service_days=10,
        service_hours_per_day=8, aggregate_version=4, generation_counter=2,
        effective_generation_id=19, generation_id=19, generation_number=2,
        schedule_id=1, work_date=date(2026, 10, 1), staff_id=20, assignment_id=21,
        verified_assignment_id=21, service_hours_override=None,
    )
    return [dict(base, schedule_id=i + 1, work_date=date(2026, 10, 1) + timedelta(days=i), **changes)
            for i in range(count)] if count else [dict(base, **dict(
                dict(schedule_id=None, work_date=None, staff_id=None, assignment_id=None,
                     verified_assignment_id=None), **changes))]


def test_effective_service_dates_require_whole_volume_before_eligibility(monkeypatch):
    from decimal import Decimal
    from domains.client_finance.subsidy_coverage import is_full_subsidy_case
    from infrastructure.mysql import order_terms_read_model as single
    from infrastructure.mysql.client_payments_query_repository import query_effective_service_dates_batch

    def forbidden(*args, **kwargs):
        raise AssertionError('batch must not call single-case reader')

    monkeypatch.setattr(single, 'load_calculable_client_finance_facts', forbidden)
    monkeypatch.setattr(single, 'load_client_pricing_charge_days', forbidden)
    rows = (*effective_dates_rows('PARTIAL', service_days=11), *effective_dates_rows('WHOLE'),
            *effective_dates_rows('OVER', count=11),
            *effective_dates_rows('WHOLE-ELEVEN', count=11, service_days=11),
            *effective_dates_rows('SPLIT', count=20, service_hours_override=4),
            *effective_dates_rows('MERGED', count=5, service_hours_per_day=4, service_hours_override=8))
    result = query_effective_service_dates_batch(EffectiveDatesConnection(rows),
                                               ('PARTIAL', 'WHOLE', 'OVER', 'WHOLE-ELEVEN', 'SPLIT', 'MERGED'))
    partial, whole = result['PARTIAL'], result['WHOLE']
    assert partial.observed_service_hours == whole.observed_service_hours == Decimal(80)
    assert partial.complete_service_hours is None
    assert partial.unknown_reasons == ('effective_service_volume_incomplete',)
    assert is_full_subsidy_case(partial.identity_status, partial.complete_service_hours, Decimal(80)) is None
    assert whole.complete_service_hours == Decimal(80) and not whole.unknown_reasons
    assert is_full_subsidy_case(whole.identity_status, whole.complete_service_hours, Decimal(80)) is True
    assert is_full_subsidy_case(whole.identity_status, whole.complete_service_hours, None) is None
    assert result['WHOLE-ELEVEN'].complete_service_hours == Decimal(88)
    assert is_full_subsidy_case(result['WHOLE-ELEVEN'].identity_status,
                                result['WHOLE-ELEVEN'].complete_service_hours, Decimal(80)) is False
    assert result['OVER'].complete_service_hours is None
    assert result['SPLIT'].complete_service_hours == Decimal(80)
    assert len(result['SPLIT'].effective_days) == 20
    assert result['MERGED'].complete_service_hours == Decimal(40)


def test_effective_service_dates_keep_missing_cancelled_history_and_assignment_unknown():
    from infrastructure.mysql.client_payments_query_repository import query_effective_service_dates_batch
    rows = (*effective_dates_rows('MISSING', count=0, aggregate_version=None, generation_counter=None,
                                 effective_generation_id=None, generation_id=None, generation_number=None),
            *effective_dates_rows('COMPLETED', count=0, status='訂單完成'),
            *effective_dates_rows('CANCELLED', status='訂單取消'),
            *effective_dates_rows('HISTORY', status='歷史訂單－服務完成'),
            *effective_dates_rows('BAD-ASSIGNMENT', verified_assignment_id=None),
            *effective_dates_rows('NO-VOLUME', service_hours_per_day=None),
            *effective_dates_rows('NO-IDENTITY', identity_status=None))
    connection = EffectiveDatesConnection(rows)
    cases = ('MISSING', 'COMPLETED', 'CANCELLED', 'HISTORY', 'BAD-ASSIGNMENT', 'NO-VOLUME', 'NO-IDENTITY', 'ABSENT')
    result = query_effective_service_dates_batch(connection, cases)
    assert result['ABSENT'] is None
    for key in cases[:6]:
        assert result[key].complete_service_hours is None
    assert result['MISSING'].scheduling_version is None
    assert 'committed_confirmed_or_planned_dates_not_loaded' in result['MISSING'].unknown_reasons
    assert not result['COMPLETED'].allow_planned
    assert 'committed_confirmed_or_planned_dates_not_loaded' not in result['COMPLETED'].unknown_reasons
    assert result['CANCELLED'].unknown_reasons == ('cancelled_service_source_required',)
    assert result['HISTORY'].unknown_reasons == ('historical_actual_service_source_required',)
    assert not result['HISTORY'].allow_planned
    assert result['BAD-ASSIGNMENT'].unknown_reasons == ('effective_service_assignment_unverified',)
    assert result['NO-IDENTITY'].identity_status is None
    assert result['NO-IDENTITY'].complete_service_hours == 80
    assert len(connection.calls) == 1


def test_effective_service_dates_bound_aliases_no_day_truncation_and_errors():
    import pytest
    from infrastructure.mysql.client_payments_query_repository import query_effective_service_dates_batch
    connection = EffectiveDatesConnection(effective_dates_rows(count=365, service_days=365))
    assert query_effective_service_dates_batch(connection, ()) == {} and not connection.calls
    cases = ('normal', 'NORMAL', *(f'ABSENT-{i}' for i in range(98)))
    result = query_effective_service_dates_batch(connection, cases)
    assert tuple(result) == cases and result['normal'] == result['NORMAL']
    assert result['normal'].case_no == 'NORMAL'
    assert len(result['NORMAL'].effective_days) == 365
    assert result['NORMAL'].complete_service_hours == 365 * 8
    assert len(connection.calls) == 1 and connection.calls[0][1] == cases
    with pytest.raises(ValueError, match='effective_service_dates_batch_too_large'):
        query_effective_service_dates_batch(connection, (*cases, 'EXCESS'))
    for invalid in ('', ' ', 'x' * 51, None):
        with pytest.raises(ValueError, match='client_finance_case_not_found'):
            query_effective_service_dates_batch(connection, (invalid,))
    assert len(connection.calls) == 1
    for changes, error in ((dict(generation_id=None), 'scheduling_effective_generation_invalid'),
                           (dict(effective_generation_id=None), 'scheduling_generation_conflict')):
        with pytest.raises(ValueError, match=error):
            query_effective_service_dates_batch(EffectiveDatesConnection(effective_dates_rows(**changes)), ('NORMAL',))
    failure = RuntimeError('source unavailable')
    with pytest.raises(RuntimeError) as caught:
        query_effective_service_dates_batch(EffectiveDatesConnection(error=failure), ('NORMAL',))
    assert caught.value is failure
