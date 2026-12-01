"""Original deposit provenance is independent of the received bank amount."""
from types import SimpleNamespace

import pytest

from domains.client_finance.reconciliation import PaymentStage
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql import client_payments_query_repository as payments
from infrastructure.mysql.original_deposit_read_model import (
    confirm_zero_deposit_before_cancellation,
    query_original_terminal_deposit,
)


class Cursor:
    def __init__(self, *results):
        self.results = iter(results)
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchone(self):
        return next(self.results)


def test_terminal_reads_same_case_immutable_signing_amount_without_reading_current_amount():
    cursor = Cursor({"after_amount_ntd": 8137})
    assert query_original_terminal_deposit(cursor, "CASE-1", 42) == 8137
    sql, args = cursor.calls[0]
    assert "c.case_no=e.case_no" in sql
    assert "precontract-commitment:" in sql
    assert "event_type='established'" in sql
    assert "current_event_id" not in sql
    assert args == ("CASE-1",)
    assert len(cursor.calls) == 1


def test_terminal_reads_intake_established_deposit_reused_by_signing():
    cursor = Cursor(None, {"after_amount_ntd": 12600})
    assert query_original_terminal_deposit(cursor, "CASE-1", 42) == 12600
    sql, args = cursor.calls[1]
    assert "client-obligation:" in sql
    assert "order_contract_completion_apply_receipts" in sql
    assert "r.contract_identity=o.contract_identity" in sql
    assert "expected_account_version<JSON_EXTRACT(r.result_snapshot,'$.client_finance_version')" in sql
    assert "current_event_id" not in sql
    assert "client_ledger" not in sql
    assert args == ("CASE-1", "CASE-1")
    assert "after_amount_ntd>0" not in sql
    assert "ORDER BY e.expected_account_version DESC,e.id DESC" in sql
    assert len(cursor.calls) == 2


def test_terminal_signing_time_zero_supersedes_older_positive_amount():
    # Latest signing-time formal event is 0: the older 12600 must not
    # resurface, and zero display still requires the formal-zero snapshot.
    # A correction to 0 after signing is outside the signing boundary and
    # cannot change the signing-time amount returned above.
    cursor = Cursor(None, {"after_amount_ntd": 0}, {"formal_zero": "false"})
    assert query_original_terminal_deposit(cursor, "CASE-1", 42) is None
    assert len(cursor.calls) == 3
    cursor = Cursor(None, {"after_amount_ntd": 0}, {"formal_zero": "true"})
    assert query_original_terminal_deposit(cursor, "CASE-1", 42) == 0
    assert len(cursor.calls) == 3


@pytest.mark.parametrize("snapshot,expected", [
    ({"formal_zero": "true"}, 0),
    ({"formal_zero": b"true"}, 0),
    ({"formal_zero": None}, None),
    ({"formal_zero": "false"}, None),
    ({"formal_zero": "0"}, None),
    (None, None),
])
def test_terminal_requires_exact_original_cancellation_for_zero(snapshot, expected):
    cursor = Cursor(None, None, snapshot)
    assert query_original_terminal_deposit(cursor, "CASE-1", 42) == expected
    sql, args = cursor.calls[2]
    assert "l.case_no=r.case_no" in sql
    assert "r.cancellation_event_id=%s" in sql
    assert args == ("CASE-1", 42)


@pytest.mark.parametrize("status,prior_event,formal_zero,expected,reads_terms", [
    (OrderLifecycleStatus.ESTABLISHED, None, True, True, True),
    (OrderLifecycleStatus.ESTABLISHED, None, False, False, True),
    (OrderLifecycleStatus.ESTABLISHED, {"id": 1}, True, False, False),
    (OrderLifecycleStatus.HISTORICAL_UNSERVED, None, True, False, False),
    (OrderLifecycleStatus.ESTABLISHED_UNSERVED, None, True, False, False),
])
def test_cancellation_captures_zero_only_from_complete_live_finance_facts(
    monkeypatch, status, prior_event, formal_zero, expected, reads_terms,
):
    reads = []
    order = {"case_no": "CASE-1", "status": status}

    def formal_terms(cursor, read_order, *, lock):
        reads.append((read_order, lock))
        return SimpleNamespace(zero_stages={PaymentStage.DEPOSIT} if formal_zero else set())

    monkeypatch.setattr(payments, "_query_current_case_payment_terms", formal_terms)
    assert confirm_zero_deposit_before_cancellation(Cursor(prior_event), order, lock=True) is expected
    assert reads == ([(order, True)] if reads_terms else [])
