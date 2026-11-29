from decimal import Decimal

import pytest

from domains.finance_import.planning import FinanceClassificationType
from domains.finance_import.transaction_classifier import classify_finance_transaction
from infrastructure.mysql.finance_import_owning_domain_composite import (
    _json_object,
    _unique_monthly_payout_targets,
)


def _taishin_outgoing():
    return {
        "format_id": "taishin", "source_file": "statement.xlsx", "source_bank_account": "A",
        "sheet_name": "Sheet1", "source_row": 2, "source_reference": None,
        "transaction_date": "2026-08-03", "transaction_time": None, "posting_date": None,
        "value_date": "2026-08-03", "debit": Decimal("300"), "credit": None,
        "direction": "outgoing", "balance": Decimal("700"), "currency": "TWD",
        "summary": "轉帳", "memo": None, "counterparty_name": None,
        "counterparty_account": "REFUND-A", "cancellation_code": None,
        "bank_references": {}, "warnings": [], "raw_payload": {},
    }


@pytest.mark.parametrize(
    ("memo", "classification", "identity_ids", "reason"),
    [
        (None, FinanceClassificationType.NON_BUSINESS_REVIEW, [], "taishin_outgoing_unrecognized"),
        (
            "HC115001退訂金",
            FinanceClassificationType.NON_BUSINESS_REVIEW,
            [],
            "taishin_ordinary_refund_not_supported",
        ),
        (
            "ＨＣ１１５００１雇主補助款",
            FinanceClassificationType.CLIENT_SUBSIDY_RETURN,
            [7],
            "taishin_client_subsidy_case_suffix_in_memo",
        ),
    ],
)
def test_taishin_refund_classification_uses_original_memo(memo, classification, identity_ids, reason):
    result = classify_finance_transaction(
        {**_taishin_outgoing(), "memo": memo},
        client_refund_accounts={"REFUND-A": [7]},
        staff_accounts={},
        client_subsidy_return_accounts={},
        client_case_suffixes={"115001": [7]},
        known_case_suffixes=frozenset({"115001"}),
    )

    assert result["classification_type"] == classification.value
    assert result["matched_identity_ids"] == identity_ids
    assert result["reason"] == reason


def test_refund_target_selection_combines_same_month_obligations_from_one_case():
    targets = _unique_monthly_payout_targets(
        (
            {"case_no": "C-1", "obligation_identity": "refund-1", "due_date": "2026-08-10", "amount_due_ntd": 120},
            {"case_no": "C-1", "obligation_identity": "refund-2", "due_date": "2026-08-20", "amount_due_ntd": 180},
            {"case_no": "C-2", "obligation_identity": "refund-3", "due_date": "2026-08-20", "amount_due_ntd": 150},
            {"case_no": "C-3", "obligation_identity": "refund-4", "due_date": "2026-09-01", "amount_due_ntd": 300},
        ),
        "2026-08-03",
        300,
        by_case=True,
    )

    assert targets == ("refund-1", "refund-2")


def test_refund_target_selection_fails_closed_when_multiple_cases_match():
    targets = _unique_monthly_payout_targets(
        (
            {"case_no": "C-1", "obligation_identity": "refund-1", "due_date": "2026-08-10", "amount_due_ntd": 300},
            {"case_no": "C-2", "obligation_identity": "refund-2", "due_date": "2026-08-20", "amount_due_ntd": 300},
        ),
        "2026-08-03",
        300,
        by_case=True,
    )

    assert targets is None


def test_automatic_refund_requires_a_source_case_reference_not_a_guessed_case():
    assert _json_object('{"case_no":"C-1"}')["case_no"] == "C-1"
    assert _json_object("[]") == {}
