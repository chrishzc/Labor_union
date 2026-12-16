"""Client Finance §4 and DIFF-CORRECT-01: keep cash history on its original detail."""

from datetime import date
from pathlib import Path
import runpy

from infrastructure.mysql.accounting_due_date import _sync_general_refunds
from infrastructure.mysql.client_obligation_writer import classify_client_obligation_mutability

_DETAIL = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
case_connection = _DETAIL["case_connection"]
disposable_database = _DETAIL["disposable_database"]
historical_seed = _DETAIL["historical_seed"]
_seed_case = _DETAIL["_seed_case"]


def test_fully_reversed_old_refund_cannot_block_independent_unpaid_refund(case_connection, historical_seed):
    case_no, *_ = _seed_case(case_connection, historical_seed, "paid")
    old, peer = (f"{case_no}:{tag}" for tag in ("paid-refund", "unpaid-refund"))
    with case_connection.cursor() as cursor:
        cursor.execute("INSERT IGNORE INTO client_finance_accounts(case_no) VALUES(%s)", (case_no,))
        for identity in (old, peer):
            cursor.execute(
                "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
                "event_type,before_amount_ntd,after_amount_ntd,source_event_identity,expected_account_version,"
                "idempotency_key,actor,reason) "
                "VALUES(%s,%s,'refund','payable_to_client','established',0,1000,%s,0,%s,'synthetic','fixture')",
                (identity, case_no, identity, f"event:{identity}"),
            )
            cursor.execute(
                "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
                "amount_due_ntd,status,current_event_id,projection_version) "
                "VALUES(%s,%s,'refund','payable_to_client',1000,'open',%s,0)",
                (identity, case_no, cursor.lastrowid),
            )
        original = None
        for kind in ("refund", "refund_reversal"):
            ledger_key = f"ledger:{case_no}:{kind}"
            cursor.execute(
                "INSERT INTO client_ledger_entries(case_no,entry_type,amount_ntd,occurred_on,"
                "reconciliation_reference,reversal_of_entry_id,idempotency_key,actor,reason) "
                "VALUES(%s,%s,1000,'2026-08-04',%s,%s,%s,'synthetic','fixture')",
                (case_no, kind, ledger_key, original, ledger_key),
            )
            event = cursor.lastrowid
            if original is None:
                original = event
            cursor.execute(
                "INSERT INTO client_ledger_obligation_allocations"
                "(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) VALUES(%s,%s,1000,1)",
                (event, old),
            )
        facts = classify_client_obligation_mutability(cursor, case_no, lock=True)
        assert facts.reasons[old] == "posted_cash_history"
        assert not facts.permits_repricing(old)
        assert facts.permits_repricing(peer)
        assert _sync_general_refunds(
            cursor, case_no, date(2026, 11, 21), cancelled=False, only_missing=True,
            actor="synthetic", dry_run=False, include_subsidy_refunds=True,
        ) == 1
        cursor.execute(
            "SELECT obligation_identity,due_date,amount_due_ntd FROM client_obligations "
            "WHERE obligation_identity IN (%s,%s)", (old, peer),
        )
        assert {row["obligation_identity"]: (row["due_date"], row["amount_due_ntd"])
                for row in cursor.fetchall()} == {old: (None, 1000), peer: (date(2026, 12, 15), 1000)}
        cursor.execute("SELECT COUNT(*) AS n FROM client_ledger_entries WHERE case_no=%s", (case_no,))
        assert cursor.fetchone()["n"] == 2
    case_connection.commit()


def test_formal_correction_net_is_selected_by_single_and_batch_mysql_queries(case_connection, historical_seed):
    from infrastructure.mysql.order_terms_read_model import _select_client_payment_terms
    from infrastructure.mysql.pricing_configuration_repository import load_case_list_pricing_facts

    case_no, *_ = _seed_case(case_connection, historical_seed, "open")
    first = f"first:{case_no}"
    key = f"correction-query-terms:{case_no}"
    with case_connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,"
            "deposit_service_days,deposit_due_date,first_payment_due_date,expected_account_version,"
            "source_event_identity,idempotency_key,actor,reason) "
            "VALUES(%s,'fixture',300,5,'2026-08-01','2026-08-03',0,%s,%s,'synthetic','fixture')",
            (case_no, key, key),
        )
        cursor.execute(
            "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,"
            "deposit_service_days,deposit_due_date,first_payment_due_date,current_event_id) "
            "VALUES(%s,'fixture',300,5,'2026-08-01','2026-08-03',%s)",
            (case_no, cursor.lastrowid),
        )
        for identity, kind, direction, source, status, nominal, unpaid in (
            (first, "first", "receivable_from_client", None, "settled", 24000, 0),
            (f"client-correction:{case_no}:refund", "refund", "payable_to_client", first, "open", 18000, 4000),
            (f"client-correction:{case_no}:adjustment", "adjustment", "receivable_from_client", first, "settled", 1200, 0),
            (f"client-correction:{case_no}:cancelled", "refund", "payable_to_client", first, "cancelled", 3000, 0),
            (f"regular-refund:{case_no}", "refund", "payable_to_client", first, "open", 200, 200),
        ):
            cursor.execute(
                "INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,"
                "event_type,before_amount_ntd,after_amount_ntd,source_event_identity,source_obligation_identity,"
                "expected_account_version,idempotency_key,actor,reason) "
                "VALUES(%s,%s,%s,%s,'established',0,%s,%s,%s,0,%s,'synthetic','fixture')",
                (identity, case_no, kind, direction, nominal, identity, source, f"event:{identity}"),
            )
            cursor.execute(
                "INSERT INTO client_obligations(obligation_identity,case_no,obligation_type,direction,"
                "source_obligation_identity,amount_due_ntd,status,current_event_id,projection_version) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,0)",
                (identity, case_no, kind, direction, source, unpaid, status, cursor.lastrowid),
            )
        terms = _select_client_payment_terms(cursor, case_no, lock=False)

    batch = load_case_list_pricing_facts(case_connection, (case_no,))[case_no]
    # Test the actual projection queries, including PyMySQL escaping of the LIKE pattern.
    assert terms["formal_correction_net_ntd"] == batch.order["formal_correction_net_ntd"] == -16800
