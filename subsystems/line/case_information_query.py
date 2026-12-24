"""Shared live case-information reply for authorized LINE entry points."""

from dataclasses import dataclass
from datetime import date
from typing import Any

from subsystems.line.service_start_messages import (
    customer_case_information_card,
    resolve_case_bank_account_info,
)
from subsystems.orders.order_information import CandidateInformationSection


@dataclass(frozen=True, slots=True)
class ClientVerificationProfile:
    client_name: str | None = None
    birth_date: str | None = None
    id_number: str | None = None
    refund_bank_code: str | None = None
    refund_account_no: str | None = None


@dataclass(frozen=True, slots=True)
class CustomerCaseInformation:
    staff_name: str
    client_name: str | None
    information_one: tuple[CandidateInformationSection, ...]
    information_two: tuple[CandidateInformationSection, ...]
    client_verification: ClientVerificationProfile | None = None
    contract_signing_date: date | None = None


def load_case_information_card(
    unit_of_work: Any,
    case_no: str,
    *,
    include_client_verification: bool = False,
    allow_manual_signing_date: bool = False,
) -> dict[str, Any] | None:
    """Build a reply after the caller has resolved an authorized case number."""
    view = unit_of_work.order_information.load_customer_case_information(case_no)
    if view is None:
        return None
    deposit_notifications = getattr(unit_of_work, "deposit_notifications", None)
    is_signed = (
        bool(deposit_notifications.contract_completed(case_no))
        if deposit_notifications is not None
        else False
    )
    signing_date = view.contract_signing_date if allow_manual_signing_date else None
    bank_account = None
    if is_signed or signing_date is not None:
        with unit_of_work._connection.cursor() as cursor:
            bank_account = resolve_case_bank_account_info(cursor, case_no)
    verification = (
        getattr(view, "client_verification", None)
        if include_client_verification
        else None
    )
    return customer_case_information_card(
        case_no,
        view.staff_name,
        view.information_one,
        view.information_two,
        client_name=view.client_name,
        bank_account_info=bank_account,
        contract_completed=is_signed,
        manual_signing_date=signing_date,
        client_verification=verification,
    )
