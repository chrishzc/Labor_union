"""Client Finance §3.2: only a formal balancing correction can prove the waived stage."""
from dataclasses import replace
from datetime import date, timedelta
import sqlite3

import pytest

from domains.client_finance.obligation_planning import (
    ClientChargeDay,
    ClientFinanceTermsFacts,
    ClientPaymentTerms,
    ExistingClientStageObligation,
    confirmed_zero_payment_stages,
)
from domains.client_finance.reconciliation import PaymentStage
from infrastructure.mysql.client_payments_query_repository import _current_terms_from_facts
from shared_kernel.money import MoneyNTD


def _shortened():
    start = date(2026, 11, 4)
    return ClientFinanceTermsFacts(
        "synthetic-shortened", 1, 8, MoneyNTD(0),
        tuple(ClientChargeDay(start + timedelta(days=i), False) for i in range(8)),
        ClientPaymentTerms(5, MoneyNTD(300), start, start, None),
        (
            ExistingClientStageObligation("deposit", PaymentStage.DEPOSIT, MoneyNTD(12000), MoneyNTD(12000), start, True),
            ExistingClientStageObligation("first", PaymentStage.FIRST, MoneyNTD(24000), MoneyNTD(24000), start, True),
            ExistingClientStageObligation("second", PaymentStage.SECOND, MoneyNTD(0), MoneyNTD(0), None, False,
                                          is_cancelled=True),
        ),
    )


@pytest.mark.parametrize(("net", "expected"), [(-16800, {PaymentStage.SECOND}), (None, set()), (-10000, set())])
def test_zero_stage_requires_exact_frozen_schedule_balance(net, expected):
    facts = replace(_shortened(), formal_correction_net=MoneyNTD(net) if net is not None else None)
    assert confirmed_zero_payment_stages(facts) == expected


def test_balancing_correction_cannot_hide_a_positive_period_or_create_a_missing_positive_stage():
    source = _shortened()
    deposit, first, second = source.existing_obligations
    live_second = replace(second, is_cancelled=False, contracted_amount=MoneyNTD(1000),
                          net_settled_amount=MoneyNTD(1000), formal_history_exists=True)
    assert not confirmed_zero_payment_stages(replace(
        source, existing_obligations=(deposit, first, live_second), formal_correction_net=MoneyNTD(-17800),
    ))
    assert not confirmed_zero_payment_stages(replace(
        source, existing_obligations=(first, second), formal_correction_net=MoneyNTD(-4800),
    ))


@pytest.mark.parametrize("status", ["訂單取消", "成立後未服務", "服務中"])
def test_hours_mismatch_keeps_previous_terminal_and_incomplete_schedule_rules(status):
    facts = replace(_shortened(), formal_correction_net=MoneyNTD(-16800))
    assert not _current_terms_from_facts(
        {"case_no": facts.case_no, "status": status, "service_days": 30, "service_hours_per_day": 8},
        None, facts,
    ).zero_stages


def test_correction_read_projection_counts_nominal_not_unpaid_and_ignores_unrelated_rows():
    from infrastructure.mysql.order_terms_read_model import _FORMAL_CLIENT_CORRECTION_NET_SQL

    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE accounts(case_no TEXT);
            INSERT INTO accounts VALUES ('A'), ('B'), ('C');
            CREATE TABLE client_obligations(
              current_event_id INTEGER, case_no TEXT, obligation_identity TEXT,
              source_obligation_identity TEXT, status TEXT, obligation_type TEXT,
              direction TEXT, amount_due_ntd INTEGER
            );
            CREATE TABLE client_obligation_events(id INTEGER, case_no TEXT, obligation_identity TEXT, after_amount_ntd INTEGER);
            CREATE TABLE client_receipt_overage_dispositions(refund_obligation_identity TEXT);
            INSERT INTO client_obligations VALUES
              (90, 'A', 'first-A', NULL, 'settled', 'first', 'receivable_from_client', 0),
              (91, 'B', 'first-B', NULL, 'settled', 'first', 'receivable_from_client', 0);
        """)
        entries = [
            (1, "A", "client-correction:refund", "first-A", "open", "refund", "payable_to_client", 4000, 18000),
            (2, "A", "client-correction:add", "first-A", "settled", "adjustment", "receivable_from_client", 0, 1200),
            (3, "A", "client-correction:cancelled", "first-A", "cancelled", "refund", "payable_to_client", 0, 3000),
            (4, "A", "ordinary-refund", "first-A", "open", "refund", "payable_to_client", 200, 200),
            (5, "A", "client-correction:cross-case", "first-B", "open", "refund", "payable_to_client", 100, 100),
            (6, "B", "client-correction:other-case", "first-B", "settled", "refund", "payable_to_client", 0, 10),
            (7, "A", "client-correction:overage", "first-A", "open", "refund", "payable_to_client", 99, 99),
        ]
        db.executemany("INSERT INTO client_obligations VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [row[:-1] for row in entries])
        db.executemany("INSERT INTO client_obligation_events VALUES (?, ?, ?, ?)",
                       [(*row[:3], row[-1]) for row in entries])
        db.execute("INSERT INTO client_receipt_overage_dispositions VALUES ('client-correction:overage')")
        sql = _FORMAL_CLIENT_CORRECTION_NET_SQL.replace("%%", "%")
        assert db.execute(f"SELECT a.case_no,{sql} FROM accounts a ORDER BY a.case_no").fetchall() == [
            ("A", -16800), ("B", -10), ("C", None),
        ]


def test_single_case_terms_sql_selects_the_formal_correction_net():
    from infrastructure.mysql.order_terms_read_model import (
        _CLIENT_PAYMENT_TERMS_SQL,
        _FORMAL_CLIENT_CORRECTION_NET_SQL,
    )

    projection = f"{_FORMAL_CLIENT_CORRECTION_NET_SQL} AS formal_correction_net_ntd"
    assert _CLIENT_PAYMENT_TERMS_SQL.count(projection) == 1


def test_case_list_pricing_query_selects_the_formal_correction_net():
    from unittest.mock import MagicMock

    from infrastructure.mysql.order_terms_read_model import _FORMAL_CLIENT_CORRECTION_NET_SQL
    from infrastructure.mysql.pricing_configuration_repository import load_case_list_pricing_facts

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = ()
    assert load_case_list_pricing_facts(connection, ("synthetic-case",)) == {}
    sql, parameters = cursor.execute.call_args_list[0].args
    projection = f"{_FORMAL_CLIENT_CORRECTION_NET_SQL} AS formal_correction_net_ntd"
    assert sql.count(projection) == 1
    assert parameters == ("synthetic-case",)
