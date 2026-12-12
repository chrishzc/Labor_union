from datetime import date, datetime
import inspect

import pytest

from api.routes import client_payments
from infrastructure.mysql.client_payments_query_repository import (
    ClientFinanceCaseNotFound,
    MySqlClientFinanceQueryRepository,
)


class _Cursor:
    def __init__(self, rows_by_query):
        self.rows_by_query = rows_by_query
        self.calls = []
        self._rows = ()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        for marker, rows in self.rows_by_query:
            if marker in sql:
                self._rows = rows
                return
        raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return tuple(self._rows)


class _Connection:
    def __init__(self, rows_by_query):
        self.cursor_instance = _Cursor(rows_by_query)

    def cursor(self):
        return self.cursor_instance


def test_case_query_reads_canonical_roots_and_groups_allocations():
    connection = _Connection(
        [
            ("FROM client_finance_accounts WHERE", [{"case_no": "C-1", "aggregate_version": 3}]),
            (
                "FROM client_obligations",
                [
                    {
                        "obligation_identity": "obligation:C-1:deposit",
                        "obligation_type": "deposit",
                        "direction": "receivable_from_client",
                        "amount_due_ntd": 0,
                        "due_date": date(2026, 8, 1),
                        "status": "settled",
                        "projection_version": 3,
                    }
                ],
            ),
            (
                "FROM client_ledger_entries",
                [
                    {
                        "entry_id": 7,
                        "entry_type": "receipt",
                        "amount_ntd": 1000,
                        "occurred_on": date(2026, 7, 1),
                        "reconciliation_reference": "client-finance:receipt-7",
                        "reversal_of_entry_id": None,
                        "created_at": datetime(2026, 7, 1, 12, 0),
                        "allocation_obligation_identity": "obligation:C-1:deposit",
                        "allocation_amount_ntd": 1000,
                    },
                    {
                        "entry_id": 7,
                        "entry_type": "receipt",
                        "amount_ntd": 1000,
                        "occurred_on": date(2026, 7, 1),
                        "reconciliation_reference": "client-finance:receipt-7",
                        "reversal_of_entry_id": None,
                        "created_at": datetime(2026, 7, 1, 12, 0),
                        "allocation_obligation_identity": "obligation:C-1:second",
                        "allocation_amount_ntd": 200,
                    },
                ],
            ),
        ]
    )

    result = MySqlClientFinanceQueryRepository(connection).query_case(" C-1 ")

    assert result.case_no == "C-1"
    assert result.account_version == "3"
    assert len(result.ledger_entries) == 1
    assert [item.amount_ntd for item in result.ledger_entries[0].allocations] == [1000, 200]
    assert all("SELECT *" not in sql for sql, _ in connection.cursor_instance.calls)
    assert all("client_payments" not in sql for sql, _ in connection.cursor_instance.calls)


def test_case_query_fails_closed_when_canonical_account_is_missing():
    connection = _Connection([("FROM client_finance_accounts WHERE", [])])

    with pytest.raises(ClientFinanceCaseNotFound, match="client_finance_case_not_found"):
        MySqlClientFinanceQueryRepository(connection).query_case("C-404")


def test_client_payments_routes_are_authenticated_and_not_connection_owners():
    source = inspect.getsource(client_payments)
    assert "get_connection" not in source
    assert "SELECT *" not in source
    assert "response_model=BaseResponse[ClientFinancePageView]" in source
    assert "response_model=BaseResponse[ClientFinanceCaseView]" in source
    assert "Dict[str, Any]" not in source
    assert "List[Dict" not in source
    assert "Depends(require_admin)" in source


def test_payment_terms_load_full_subsidy_cash_for_policy_aliases(monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import (
        client_payments_query_repository as repository, effective_case_service_rate, order_terms_read_model,
    )

    identities = (
        ("補助市民", True), ("原住民", True), ("社福", True), ("低收入戶", True),
        ("中低收入戶", True), ("原民", True), ("原住民市民", True),
        ("一般市民", True), (None, True), ("社福", False),
    )
    sources = {
        str(index): SimpleNamespace(order={
            "status": "歷史訂單－服務完成", "client_account_case_no": f"C-{index}",
            "client_identity_status": identity, "has_client_ledger": has_ledger,
            "end_date": date(2026, 11, 1), "actual_end_date": None,
        }, pricing=lambda: None, volume=None, adopted=None, legacy_pricing=None)
        for index, (identity, has_ledger) in enumerate(identities)
    }
    sentinel = object()
    monkeypatch.setattr(repository, "_historical_evidence_batch", lambda *_args: ({}, {}))
    monkeypatch.setattr(order_terms_read_model, "load_client_stage_obligations_batch", lambda *_args: {})
    monkeypatch.setattr(effective_case_service_rate, "load_explicit_case_service_rates_batch", lambda *_args: {})
    monkeypatch.setattr(repository, "load_full_subsidy_client_cash", lambda _cursor, ids: dict.fromkeys(ids, sentinel))
    monkeypatch.setattr(repository, "_historical_terms_from_facts", lambda *args: args[-1])
    actual = repository.query_case_payment_terms_batch(_Connection([]), tuple(sources), preloaded=sources)
    assert [actual[key] for key in sources] == [sentinel] * 7 + [None] * 3


@pytest.mark.parametrize(
    ("original", "reversal"),
    [("refund", "refund_reversal"), ("subsidy_return", "subsidy_return_reversal"),
     ("subsidy_advance", "subsidy_advance_reversal")],
)
def test_case_history_keeps_named_reversal_and_original_link(original, reversal):
    from types import SimpleNamespace

    paid = {
        "entry_id": 7, "entry_type": original, "amount_ntd": 1000,
        "occurred_on": date(2026, 7, 1), "reconciliation_reference": "payment-7",
        "reversal_of_entry_id": None, "created_at": datetime(2026, 7, 1, 12),
        "allocation_obligation_identity": "refund-C-1", "allocation_amount_ntd": 1000,
    }
    undone = {**paid, "entry_id": 8, "entry_type": reversal, "reversal_of_entry_id": 7,
              "reconciliation_reference": "payment-reversal-8"}
    connection = _Connection([
        ("FROM client_finance_accounts WHERE", [{"case_no": "C-1", "aggregate_version": 3}]),
        ("FROM client_obligations", []),
        ("FROM client_ledger_entries", [paid, undone]),
    ])
    repository = MySqlClientFinanceQueryRepository(connection)
    result = client_payments.get_client_payment_by_case_no("C-1", SimpleNamespace(), repository).data
    assert [(row.entry_id, row.entry_type, row.reversal_of_entry_id) for row in result.ledger_entries] == [
        (7, original, None), (8, reversal, 7),
    ]
    assert [row.allocations[0].amount_ntd for row in result.ledger_entries] == [1000, 1000]


def test_client_ledger_view_does_not_accept_unknown_entry_type():
    from pydantic import ValidationError
    from api.schemas.client_payments import ClientFinanceLedgerEntryView

    with pytest.raises(ValidationError, match="entry_type"):
        ClientFinanceLedgerEntryView(
            entry_id=1, entry_type="unrecognized", amount_ntd=1000,
            occurred_on=date(2026, 7, 1), reconciliation_reference="unknown",
            reversal_of_entry_id=None, created_at=datetime(2026, 7, 1, 12), allocations=[],
        )
