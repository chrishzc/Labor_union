"""MySQL adapter for the bounded Client Finance read model.

This adapter only reads canonical Client Finance roots.  It borrows the
request connection and never commits, rolls back, or opens a nested unit of
work.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Iterator, Mapping, TYPE_CHECKING

from pymysql.err import OperationalError
from pymysql.cursors import DictCursor
from infrastructure.mysql.client_ledger_allocation_sql import valid_allocation_entry_sql
from infrastructure.mysql.deposit_gate_override_sql import deposit_gate_override_active_sql
from domains.client_finance.ledger_entry_types import (
    CLIENT_ALLOCATION_REVERSAL_TYPES,
    CLIENT_LEDGER_ENTRY_TYPES,
)
from domains.client_finance.subsidy_coverage import FullSubsidyClientCash, normalize_subsidy_policy_identity
from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash
from infrastructure.mysql.case_category_query import CASE_CATEGORY_SQL
from subsystems.client_finance.client_payments_query import FinanceCaseCategory
from subsystems.client_finance.case_accounting_query import (
    ClientAccountingItem, ClientAccountingTransaction, ClientCasePaymentTerms,
)

from subsystems.client_finance.client_payments_query import (
    ClientFinanceAllocationFact,
    ClientFinanceCaseQuery,
    ClientFinanceCaseSummary,
    ClientFinanceLedgerEntryFact,
    ClientFinanceObligationFact,
    ClientFinancePageQuery,
)

if TYPE_CHECKING:
    from domains.client_finance.obligation_planning import ClientFinanceTermsFacts
    from domains.client_finance.pricing_policy import CasePricingTerms
    from infrastructure.mysql.pricing_configuration_repository import CaseListPricingFacts


class ClientFinanceCaseNotFound(ValueError):
    """The requested case has no canonical Client Finance account."""


def query_case_payment_terms(connection, case_no: str) -> ClientCasePaymentTerms:
    """Use formal terms to prove zero stages without creating ledger or obligation rows."""
    from infrastructure.mysql.order_terms_read_model import select_order
    with connection.cursor() as cursor:
        order = select_order(cursor, case_no, lock=False)
        return _query_current_case_payment_terms(cursor, order, lock=False)


def query_case_payment_terms_batch(
    connection: Any, case_nos: tuple[str, ...], *,
    preloaded: Mapping[str, CaseListPricingFacts] | None = None,
) -> dict[str, ClientCasePaymentTerms | LookupError | ValueError]:
    from infrastructure.mysql.effective_case_service_rate import load_explicit_case_service_rates_batch
    from infrastructure.mysql.pricing_configuration_repository import load_case_list_pricing_facts
    from infrastructure.mysql.order_terms_read_model import (
        _calculable_client_finance_facts, _client_finance_source, _with_client_pricing,
        client_pricing_charge_days_from_batch, load_client_stage_obligations_batch,
    )

    sources = load_case_list_pricing_facts(connection, case_nos) if preloaded is None else preloaded
    historical = tuple(case_no for case_no, source in sources.items() if str(source.order["status"]).startswith("歷史"))
    current = {
        case_no: source.order for case_no, source in sources.items()
        if not str(source.order["status"]).startswith("歷史") and _can_price_current_terms(source.order)
        and source.order["client_account_case_no"] is not None and source.order["terms_event_id"] is not None
    }
    evidence, candidates = _historical_evidence_batch(connection, historical)
    cash_cases = tuple(case_no for case_no in (*historical, *current)
        if sources[case_no].order["has_client_ledger"]
        and normalize_subsidy_policy_identity(sources[case_no].order["client_identity_status"] or "") in {"補助市民", "原住民"})
    with connection.cursor() as cursor:
        full_subsidy_cash = load_full_subsidy_client_cash(cursor, cash_cases)
    obligations = load_client_stage_obligations_batch(connection, tuple(current))
    rates = load_explicit_case_service_rates_batch(connection, current)

    results: dict[str, ClientCasePaymentTerms | LookupError | ValueError] = {}
    for case_no in case_nos:
        try:
            source = sources.get(case_no)
            if source is None:
                raise ValueError("order_not_found")
            order = source.order
            status = str(order["status"])
            service_end_date = order.get("effective_end_date", order["actual_end_date"] or order["end_date"])
            if status.startswith("歷史"):
                terms = _historical_terms_from_facts(
                    order, service_end_date, source.pricing(), source.volume, source.adopted, source.legacy_pricing,
                    order["client_account_case_no"] is not None, bool(order["has_client_ledger"]),
                    tuple(evidence.get(case_no, ())), tuple(candidates.get(case_no, ())),
                    full_subsidy_cash.get(case_no),
                )
            elif case_no not in current:
                terms = ClientCasePaymentTerms(service_end_date=service_end_date)
            else:
                assert source.service is not None
                allow_planned = status not in ("訂單完成", "訂單取消", "成立後未服務")
                days = client_pricing_charge_days_from_batch(order, source.service, allow_planned=allow_planned)
                if not days and not allow_planned:
                    results[case_no] = ClientCasePaymentTerms(service_end_date=service_end_date)
                    continue
                rate = rates[case_no]
                if isinstance(rate, ValueError):
                    raise rate
                finance_source = _client_finance_source(
                    {**order, "aggregate_version": order["client_account_version"],
                     "identity_status": order["client_identity_status"]},
                    obligations.get(case_no, ()), rate,
                )
                facts, _ = _calculable_client_finance_facts(
                    order, days, _with_client_pricing(finance_source, source.pricing()), False,
                )
                terms = _current_terms_from_facts(order, service_end_date, facts, full_subsidy_cash.get(case_no))
                if finance_source.deposit_gate_override_active:
                    terms = replace(terms, deposit_gate_override_active=True)
            results[case_no] = terms
        except (LookupError, ValueError) as error:
            results[case_no] = error
    return results


def _historical_evidence_batch(
    connection: Any, case_nos: tuple[str, ...],
) -> tuple[dict[str, list[Mapping[str, Any]]], dict[str, list[str]]]:
    from infrastructure.mysql.historical_client_payment_repository import _CLIENT_BANK_CANDIDATES_SQL

    evidence: dict[str, list[Mapping[str, Any]]] = {}
    candidates: dict[str, list[str]] = {}
    if not case_nos:
        return evidence, candidates
    marks = ",".join("%s" for _ in case_nos)
    evidence_sql = _HISTORICAL_EVIDENCE_SELECT.replace("SELECT ", "SELECT p.case_no,NULL AS bank_row_id,", 1)
    bank_sql = _CLIENT_BANK_CANDIDATES_SQL.removesuffix(" ORDER BY fir.id").replace(
        "SELECT fir.id,", "SELECT selected_order.case_no,fir.id,NULL AS obligation_identity,", 1,
    ).replace("selected_order.case_no=%s", f"selected_order.case_no IN ({marks})", 1)
    with connection.cursor() as cursor:
        cursor.execute(
            evidence_sql + f" WHERE p.case_no IN ({marks}) UNION ALL " + bank_sql
            + " ORDER BY obligation_identity,bank_row_id",
            (*case_nos, *case_nos),
        )
        for row in cursor.fetchall():
            case_no = str(row["case_no"])
            if row["bank_row_id"] is None:
                evidence.setdefault(case_no, []).append(row)
            elif row["is_current"]:
                candidates.setdefault(case_no, []).append(str(row["bank_row_id"]))
    return evidence, candidates


def first_schedule_deposit_satisfied(
    cursor: Any, order_row: Mapping[str, Any], *, lock: bool,
) -> bool:
    """Read paid or formally zero deposit facts in the caller's transaction."""
    from domains.client_finance.reconciliation import PaymentStage

    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(
        "SELECT settlement_state FROM client_deposit_settlement_projection "
        "WHERE case_no=%s" + suffix, (str(order_row["case_no"]),),
    )
    settlement = cursor.fetchone()
    if isinstance(settlement, Mapping) and settlement["settlement_state"] == "settled":
        return True
    terms = _query_current_case_payment_terms(cursor, order_row, lock=lock)
    return PaymentStage.DEPOSIT in terms.zero_stages or terms.deposit_gate_override_active


def _query_current_case_payment_terms(
    cursor: Any, order: Mapping[str, Any], *, lock: bool,
) -> ClientCasePaymentTerms:
    from infrastructure.mysql.order_terms_read_model import load_calculable_client_finance_facts
    case_no = str(order["case_no"])
    status = str(order['status'])
    service_end_date = order.get("effective_end_date", order["actual_end_date"] or order["end_date"])
    if status.startswith('歷史'):
        # Historical obligations retain their original legal period grain.
        return _historical_payment_terms(cursor, order, service_end_date)
    if not _can_price_current_terms(order):
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    cursor.execute(
        f"SELECT {deposit_gate_override_active_sql('e')} AS deposit_gate_override_active "
        'FROM client_finance_accounts a JOIN client_payment_terms t ON t.case_no=a.case_no '
        'JOIN client_payment_terms_events e ON e.id=t.current_event_id WHERE a.case_no=%s'
        + (' FOR UPDATE' if lock else ''), (case_no,))
    row = cursor.fetchone()
    if row is None:
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    override_active = bool(row.get('deposit_gate_override_active'))
    facts, _ = load_calculable_client_finance_facts(cursor, order, lock=lock,
        allow_planned=status not in ('訂單完成', '訂單取消', '成立後未服務'))
    terms = _current_terms_from_facts(order, service_end_date, facts)
    if override_active:
        return replace(terms, deposit_gate_override_active=True)
    return terms


def _can_price_current_terms(order: Mapping[str, Any]) -> bool:
    return all(order.get(key) is not None for key in (
        "start_date", "service_days", "service_hours_per_day", "floor_fee", "client_identity_status",
    )) and (order["pricing_policy_id"] is not None or order["pricing_override_event_id"] is not None
            or order["client_identity_status"] in {"一般市民", "非市民"})


def _current_terms_from_facts(
    order: Mapping[str, Any], service_end_date: date | None, facts: ClientFinanceTermsFacts | None,
    cash: FullSubsidyClientCash | None = None,
) -> ClientCasePaymentTerms:
    from domains.client_finance.obligation_planning import confirmed_zero_payment_stages
    from domains.client_finance.pricing_policy import calculate_case_total_amount, whole_ntd
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding

    if facts is None or not facts.charge_days:
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    pricing = facts.pricing
    funding = None
    eligibility = None
    # Both the individual and batch readers materialize the bound event's
    # ordered plans on these facts. Never infer the agreed quantity from the
    # actual schedule (including formally shortened service).
    plans = facts.ordered_pricing_plans
    if pricing is not None:
        if plans:
            # Use the same plan membership, explicit hours and remaining
            # subsidy budget as the stage planner. The existing funding total
            # is a base charge (holiday premiums remain separate).
            allocated = facts.ordered_allocations
            total_hours = sum((row.hours for row in allocated), Decimal(0))
            total_ntd = whole_ntd(Decimal(facts.floor_fee.amount) + sum(
                (row.covered_hours * row.terms.client.covered + row.excess_hours * row.terms.client.excess
                 for row in allocated), Decimal(0),
            ))
            eligibility = pricing.is_full_subsidy(
                total_hours, floor_fee=facts.floor_fee.amount,
                customer_self_pay_ntd=int(any(row.excess_hours > 0 for row in allocated)),
            )
            funding = ClientCaseFunding(str(order["case_no"]), facts.identity_status, total_hours,
                pricing.subsidy_hours, total_ntd, facts.existing_subsidy_return_count > 0, facts.floor_fee.amount,
                schedule_full_subsidy=eligibility)
        else:
            funding = ClientCaseFunding(str(order["case_no"]), facts.identity_status, facts.total_charge_hours,
                pricing.subsidy_hours, calculate_case_total_amount(pricing,
                    tuple((day.hours(facts.service_hours_per_day), False) for day in facts.charge_days), facts.floor_fee.amount),
                facts.existing_subsidy_return_count > 0, facts.floor_fee.amount)
            if any(day.service_hours is not None for day in facts.charge_days):
                eligibility = pricing.is_full_subsidy_for_schedule(facts.charge_volume, floor_fee=facts.floor_fee.amount)
            else:
                eligibility = pricing.is_full_subsidy(funding.service_hours, floor_fee=facts.floor_fee.amount)

    cash = cash if cash is not None else facts.full_subsidy_client_cash

    # Only completed orders use actual-only schedule facts to prove an hours mismatch.
    # Cancellation and unserved termination keep their own settlement rules.
    agreed_hours = (
        sum((plan.service_days * plan.daily_hours for plan in plans), Decimal(0))
        if plans else Decimal(str(order["service_hours_per_day"])) * int(order["service_days"])
    )
    status = str(order["status"])
    different_hours = facts.total_charge_hours != agreed_hours
    if status in ('訂單取消', '成立後未服務') or (different_hours and status != '訂單完成'):
        return ClientCasePaymentTerms(funding, service_end_date=service_end_date, full_subsidy_eligibility=eligibility,
                                      full_subsidy_client_cash=cash)
    zero_stages = confirmed_zero_payment_stages(facts, require_correction=different_hours)
    return ClientCasePaymentTerms(funding, zero_stages, service_end_date=service_end_date,
                                  full_subsidy_eligibility=eligibility, full_subsidy_client_cash=cash)


def _historical_payment_terms(cursor: Any, order: Mapping[str, Any], service_end_date: date | None) -> ClientCasePaymentTerms:
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, load_legacy_case_pricing
    from infrastructure.mysql.historical_client_payment_repository import _CLIENT_BANK_CANDIDATES_SQL

    case_no = str(order['case_no'])
    pricing = load_case_pricing(cursor, order, lock=False)
    cursor.execute(
        'SELECT p.total_actual_service_hours,p.total_actual_service_days,e.historical_floor_fee_ntd '
        'FROM historical_service_day_projections p '
        'JOIN historical_service_day_events e ON e.id=p.current_event_id AND e.case_no=p.case_no '
        'WHERE p.case_no=%s', (case_no,),
    )
    adopted_volume = cursor.fetchone()
    cursor.execute(
        "SELECT id FROM historical_order_adoption_receipts WHERE case_no=%s AND outcome='adopted' "
        'ORDER BY id DESC LIMIT 1', (case_no,),
    )
    adopted = cursor.fetchone() is not None
    cursor.execute('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s', (case_no,))
    has_account = cursor.fetchone() is not None
    cursor.execute(
        'SELECT COUNT(*) AS entry_count FROM client_ledger_entries WHERE case_no=%s', (case_no,),
    )
    has_entries = bool(int(cursor.fetchone()['entry_count']))
    cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no) if has_entries else None
    cursor.execute(_HISTORICAL_EVIDENCE_SELECT + ' WHERE p.case_no=%s ORDER BY p.obligation_identity', (case_no,))
    evidence = tuple(cursor.fetchall())
    cursor.execute(_CLIENT_BANK_CANDIDATES_SQL, (case_no,))
    bank_candidates = tuple(str(row['id']) for row in cursor.fetchall() if row['matches_selected_case'])
    return _historical_terms_from_facts(
        order, service_end_date, pricing, adopted_volume, adopted,
        lambda identity: load_legacy_case_pricing(cursor, case_no, identity),
        has_account, has_entries, evidence, bank_candidates, cash,
    )


_HISTORICAL_EVIDENCE_SELECT = (
    'SELECT p.obligation_identity,COALESCE(o.case_no=p.case_no '
    "AND o.status<>'cancelled' AND o.projection_version=p.obligation_projection_version "
    'AND o.amount_due_ntd=p.amount_snapshot_ntd AND p.account_version=a.aggregate_version,0) AS is_current '
    'FROM historical_client_payment_projections p '
    'LEFT JOIN client_obligations o ON o.obligation_identity=p.obligation_identity '
    'LEFT JOIN client_finance_accounts a ON a.case_no=p.case_no'
)


def _historical_terms_from_facts(
    order: Mapping[str, Any], service_end_date: date | None, pricing: CasePricingTerms | None,
    adopted_volume: Mapping[str, Any] | None, adopted: bool,
    load_legacy_pricing: Callable[[str], CasePricingTerms | None],
    has_account: bool, has_entries: bool,
    evidence: tuple[Mapping[str, Any], ...], bank_candidates: tuple[str, ...],
    cash: FullSubsidyClientCash | None = None,
) -> ClientCasePaymentTerms:
    from domains.client_finance.subsidy_coverage import (
        HistoricalAggregateVolume, default_subsidy_hour_cap, is_full_subsidy_case, normalize_subsidy_policy_identity,
    )
    from domains.orders.floor_fee import historical_pricing_floor_fee
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding

    case_no = str(order["case_no"])
    pending: list[str] = []
    identity = pricing.identity_name if pricing is not None else order.get("client_identity_status")
    limit = pricing.subsidy_hours if pricing is not None else None
    hours = None
    floor = None
    if adopted_volume is not None:
        hours = Decimal(str(adopted_volume['total_actual_service_hours']))
        floor = int(adopted_volume['historical_floor_fee_ntd'])
    elif adopted and order.get('service_days') is not None and order.get('service_hours_per_day') is not None:
        hours = Decimal(str(order['service_days'])) * Decimal(str(order['service_hours_per_day']))
        floor = int(order['floor_fee']) if order.get('floor_fee') is not None else None
    if identity is None or normalize_subsidy_policy_identity(str(identity)) not in {'一般市民', '補助市民', '原住民', '非市民'}:
        identity = None
        pending.append('historical_client_identity_missing')
    legacy = pricing is None and order.get('pricing_policy_id') is None and identity is not None
    legacy_pricing = None
    if legacy and identity is not None:
        legacy_pricing = load_legacy_pricing(identity)
        limit = default_subsidy_hour_cap(identity)
    if hours is None:
        pending.append('historical_service_hours_missing')
    if limit is None:
        pending.append('historical_subsidy_limit_missing')
    if adopted_volume is not None:
        floor = historical_pricing_floor_fee(
            str(order["status"]), int(order["floor_fee"]) if order.get("floor_fee") is not None else None,
            int(order["service_days"]) if order.get("service_days") is not None else None,
            int(adopted_volume["total_actual_service_days"]), floor,
        )
    eligibility = (pricing.is_full_subsidy(hours, floor_fee=floor) if pricing is not None
                   else is_full_subsidy_case(identity, hours, limit, floor_fee=floor))
    if not has_account:
        pending.append('historical_client_finance_source_missing')
    if has_entries and eligibility is True and not (cash and cash.reconciled):
        pending.append('historical_client_cash_requires_review')
    stale_evidence = tuple(str(row['obligation_identity']) for row in evidence if not row['is_current'])
    if any(row['is_current'] for row in evidence):
        pending.append('historical_client_payment_evidence_requires_review')
    if stale_evidence:
        pending.append('historical_client_payment_evidence_stale')
    if bank_candidates:
        pending.append('historical_client_bank_reconciliation_required')
    funding = None
    if pricing is not None and hours is not None and floor is not None and identity is not None:
        total = pricing.calculate_total_for_volume(HistoricalAggregateVolume(hours), floor)
        funding = ClientCaseFunding(case_no, identity, hours, pricing.subsidy_hours, total, floor_fee_ntd=floor)
    elif legacy and eligibility is True and hours is not None and floor is not None and identity is not None:
        if legacy_pricing is not None:
            total = legacy_pricing.calculate_total_for_volume(HistoricalAggregateVolume(hours), floor)
            funding = ClientCaseFunding(
                case_no, identity, hours, legacy_pricing.subsidy_hours, total, floor_fee_ntd=floor,
            )
    if funding is None and eligibility is True:
        pending.append('historical_total_amount_missing')
    return ClientCasePaymentTerms(
        funding, historical_stages=True, service_end_date=service_end_date,
        full_subsidy_eligibility=eligibility, pending_reasons=tuple(pending),
        stale_payment_evidence_identities=stale_evidence, pending_bank_row_identities=bank_candidates,
        full_subsidy_client_cash=cash,
    )


class MySqlClientFinanceQueryRepository:
    def __init__(self, connection) -> None:
        self._connection = connection

    def query_all(self) -> ClientFinancePageQuery:
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(_CASE_SUMMARY_SQL)
            rows = cursor.fetchall()
        return ClientFinancePageQuery(
            tuple(_summary(row) for row in rows)
        )

    def query_categories(self) -> tuple[FinanceCaseCategory, ...]:
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute("SELECT o.case_no," + CASE_CATEGORY_SQL + " AS category "
                           "FROM orders o JOIN clients c ON c.id=o.client_id ORDER BY o.case_no")
            return tuple(FinanceCaseCategory(str(row["case_no"]), row["category"]) for row in cursor.fetchall())

    def query_case(self, case_no: str) -> ClientFinanceCaseQuery:
        normalized = _case_no(case_no)
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(_ACCOUNT_SQL, (normalized,))
            account = cursor.fetchone()
            if account is None:
                raise ClientFinanceCaseNotFound("client_finance_case_not_found")
            cursor.execute(_OBLIGATIONS_SQL, (normalized,))
            obligation_rows = cursor.fetchall()
            cursor.execute(_LEDGER_SQL, (normalized,))
            ledger_rows = cursor.fetchall()
        return ClientFinanceCaseQuery(
            normalized,
            str(_nonnegative(account["aggregate_version"], "aggregate_version")),
            tuple(_obligation(row) for row in obligation_rows),
            _ledger_entries(ledger_rows),
        )


def _case_no(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("client_finance_case_not_found")
    normalized = value.strip()
    if not normalized or len(normalized) > 50:
        raise ValueError("client_finance_case_not_found")
    return normalized


def _summary(row) -> ClientFinanceCaseSummary:
    outstanding = _nonnegative(row["open_receivable_amount_ntd"], "open_receivable_amount_ntd")
    has_receipts = int(row["net_receipt_amount_ntd"]) > 0 or int(row["historical_paid_count"]) > 0
    receipt_status = (
        "partially_received" if outstanding > 0 and has_receipts else
        "unpaid" if outstanding > 0 else
        "received" if has_receipts else
        "settled" if int(row["receivable_count"]) > 0 else "pending"
    )
    return ClientFinanceCaseSummary(
        str(row["case_no"]),
        str(_nonnegative(row["aggregate_version"], "aggregate_version")),
        _nonnegative(row["open_receivable_amount_ntd"], "open_receivable_amount_ntd"),
        _nonnegative(row["open_payable_amount_ntd"], "open_payable_amount_ntd"),
        _nonnegative(row["obligation_count"], "obligation_count"),
        _nonnegative(row["ledger_entry_count"], "ledger_entry_count"),
        _nonnegative(row["receipt_entry_count"], "receipt_entry_count"),
        receipt_status,
    )


def _obligation(row) -> ClientFinanceObligationFact:
    obligation_type = str(row["obligation_type"])
    direction = str(row["direction"])
    if obligation_type not in {
        "deposit", "first", "second", "refund", "subsidy_return", "adjustment"
    } or direction not in {"receivable_from_client", "payable_to_client"}:
        raise ValueError("client_finance_obligation_invalid")
    status = str(row["status"])
    if status not in {"open", "settled", "cancelled"}:
        raise ValueError("client_finance_obligation_invalid")
    return ClientFinanceObligationFact(
        str(row["obligation_identity"]),
        obligation_type,
        direction,
        _nonnegative(row["amount_due_ntd"], "amount_due_ntd"),
        _date_value(row["due_date"]),
        status,
        str(_nonnegative(row["projection_version"], "projection_version")),
    )


def _ledger_entries(rows) -> tuple[ClientFinanceLedgerEntryFact, ...]:
    entries: dict[int, ClientFinanceLedgerEntryFact] = {}
    allocations: dict[int, list[ClientFinanceAllocationFact]] = {}
    for row in rows:
        entry_id = _positive(row["entry_id"], "entry_id")
        entry_type = str(row["entry_type"])
        if entry_type not in CLIENT_LEDGER_ENTRY_TYPES:
            raise ValueError("client_finance_ledger_entry_invalid")
        if entry_id not in entries:
            entries[entry_id] = ClientFinanceLedgerEntryFact(
                entry_id,
                entry_type,
                _positive(row["amount_ntd"], "amount_ntd"),
                _required_date(row["occurred_on"], "occurred_on"),
                str(row["reconciliation_reference"]),
                _optional_positive(row["reversal_of_entry_id"]),
                _datetime_value(row["created_at"]),
                (),
            )
        identity = row.get("allocation_obligation_identity")
        if identity is not None:
            allocations.setdefault(entry_id, []).append(
                ClientFinanceAllocationFact(
                    str(identity),
                    _positive(row["allocation_amount_ntd"], "allocation_amount_ntd"),
                )
            )
    return tuple(
        ClientFinanceLedgerEntryFact(
            entry.entry_id,
            entry.entry_type,
            entry.amount_ntd,
            entry.occurred_on,
            entry.reconciliation_reference,
            entry.reversal_of_entry_id,
            entry.created_at,
            tuple(allocations.get(entry_id, ())),
        )
        for entry_id, entry in entries.items()
    )


def _nonnegative(value, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"client_finance_{field}_invalid")
    result = int(value)
    if result < 0:
        raise ValueError(f"client_finance_{field}_invalid")
    return result


def _positive(value, field: str) -> int:
    result = _nonnegative(value, field)
    if result <= 0:
        raise ValueError(f"client_finance_{field}_invalid")
    return result


def _optional_positive(value):
    return None if value is None else _positive(value, "reversal_of_entry_id")


def _date_value(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _required_date(value, field: str) -> date:
    result = _date_value(value)
    if result is None:
        raise ValueError(f"client_finance_{field}_invalid")
    return result


def _datetime_value(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


@contextmanager
def _mysql_cursor(connection) -> Iterator[DictCursor]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except OperationalError:
        raise


_CASE_SUMMARY_SQL = """
SELECT account.case_no, account.aggregate_version,
       COALESCE(SUM(CASE WHEN obligation.direction='receivable_from_client'
                         AND obligation.status='open'
                         AND historical.obligation_identity IS NULL
                        THEN obligation.amount_due_ntd ELSE 0 END), 0)
           AS open_receivable_amount_ntd,
       COALESCE(SUM(CASE WHEN obligation.direction='payable_to_client'
                         AND obligation.status='open'
                         AND historical.obligation_identity IS NULL
                        THEN obligation.amount_due_ntd ELSE 0 END), 0)
           AS open_payable_amount_ntd,
       COUNT(DISTINCT obligation.obligation_identity) AS obligation_count,
       (SELECT COUNT(*) FROM client_ledger_entries ledger
         WHERE ledger.case_no=account.case_no) AS ledger_entry_count,
       (SELECT COUNT(*) FROM client_ledger_entries receipt
         WHERE receipt.case_no=account.case_no
           AND receipt.entry_type='receipt') AS receipt_entry_count,
       COUNT(CASE WHEN obligation.direction='receivable_from_client'
                   AND obligation.status<>'cancelled' THEN 1 END) AS receivable_count,
       COUNT(CASE WHEN obligation.direction='receivable_from_client'
                   AND obligation.status<>'cancelled'
                   AND historical.confirmation_kind='paid' THEN 1 END) AS historical_paid_count,
       COALESCE((SELECT SUM(CASE WHEN ledger.entry_type='receipt' THEN ledger.amount_ntd
                                WHEN ledger.entry_type='reversal' AND target.entry_type='receipt' THEN -ledger.amount_ntd
                                ELSE 0 END)
          FROM client_ledger_entries ledger
          LEFT JOIN client_ledger_entries target ON target.id=ledger.reversal_of_entry_id AND target.case_no=ledger.case_no
         WHERE ledger.case_no=account.case_no),0) AS net_receipt_amount_ntd
FROM client_finance_accounts account
LEFT JOIN client_obligations obligation
       ON obligation.case_no=account.case_no
LEFT JOIN historical_client_payment_projections historical
       ON historical.obligation_identity=obligation.obligation_identity
      AND historical.amount_snapshot_ntd=obligation.amount_due_ntd
      AND historical.obligation_projection_version=obligation.projection_version
GROUP BY account.case_no, account.aggregate_version
ORDER BY account.case_no
"""

_ACCOUNT_SQL = (
    "SELECT case_no,aggregate_version FROM client_finance_accounts WHERE case_no=%s"
)
_OBLIGATIONS_SQL = (
    "SELECT obligation_identity,obligation_type,direction,amount_due_ntd,due_date,"
    "status,projection_version FROM client_obligations "
    "WHERE case_no=%s ORDER BY obligation_identity"
)
_LEDGER_SQL = (
    "SELECT ledger.id AS entry_id,ledger.entry_type,ledger.amount_ntd,"
    "ledger.occurred_on,ledger.reconciliation_reference,"
    "ledger.reversal_of_entry_id,ledger.created_at,"
    "allocation.obligation_identity AS allocation_obligation_identity,"
    "allocation.amount_ntd AS allocation_amount_ntd "
    "FROM client_ledger_entries ledger LEFT JOIN "
    "client_ledger_obligation_allocations allocation "
    "ON allocation.ledger_entry_id=ledger.id WHERE ledger.case_no=%s "
    "ORDER BY ledger.occurred_on,ledger.id,allocation.allocation_ordinal"
)


__all__ = [
    "ClientFinanceCaseNotFound",
    "MySqlClientFinanceQueryRepository",
]


def query_case_net_cash(cursor, case_no):
    # A settled refund may allocate a recognized transfer fee in addition to
    # the bank amount. A return reverses both parts of that settled obligation.
    refund_principal = (
        "GREATEST(entry.amount_ntd,COALESCE((SELECT SUM(allocation.amount_ntd) "
        "FROM client_ledger_obligation_allocations allocation "
        "WHERE allocation.ledger_entry_id=entry.id),0))"
    )
    cursor.execute(
        "SELECT COALESCE(SUM(CASE "
        "WHEN entry.entry_type='receipt' THEN entry.amount_ntd "
        f"WHEN entry.entry_type='refund' THEN -{refund_principal} "
        "WHEN entry.entry_type='reversal' AND original.entry_type='receipt' THEN -entry.amount_ntd "
        "WHEN entry.entry_type IN ('reversal','refund_reversal') AND original.entry_type='refund' "
        f"THEN {refund_principal} ELSE 0 END),0) AS amount "
        "FROM client_ledger_entries entry LEFT JOIN client_ledger_entries original "
        "ON original.id=entry.reversal_of_entry_id AND original.case_no=entry.case_no WHERE entry.case_no=%s",
        (case_no,),
    )
    return int(cursor.fetchone()["amount"])


_LATE_RECEIPT_PATH = "$.late_service_end_receipt"
_CANCEL_SETTLEMENT_PATH = "$.cancellation_settlement"

# Late receipts can contain cash beyond the old cancellation receivable, including cases
# without any receivable. Attribute only that residual to the same immutable cancellation.
# Late refund allocations have their own identity and do not match the old receivable join.
CANCELLATION_ALLOCATED_CASH_SQL = (
    "SELECT entry.case_no,entry.id,entry.created_at,a.obligation_identity,original.id AS original_id,"
    "NULL AS linked_settlement_id,"
    "CASE WHEN entry.entry_type='receipt' OR original.entry_type='refund' THEN a.amount_ntd "
    "WHEN entry.entry_type='refund' OR original.entry_type='receipt' THEN -a.amount_ntd "
    "ELSE 0 END AS cash_delta "
    "FROM client_ledger_obligation_allocations a JOIN client_ledger_entries entry ON entry.id=a.ledger_entry_id "
    "LEFT JOIN client_ledger_entries original ON original.id=entry.reversal_of_entry_id "
    "AND original.case_no=entry.case_no AND entry.entry_type IN ('reversal','refund_reversal') "
    "WHERE entry.entry_type IN ('receipt','refund','reversal','refund_reversal') "
    "UNION ALL SELECT entry.case_no,entry.id,entry.created_at,NULL,original.id,NULL,"
    "CASE WHEN original.entry_type='receipt' THEN -entry.amount_ntd ELSE entry.amount_ntd END "
    "FROM client_ledger_entries entry JOIN client_ledger_entries original ON original.id=entry.reversal_of_entry_id "
    "AND original.case_no=entry.case_no "
    "WHERE entry.entry_type IN ('reversal','refund_reversal') AND original.entry_type IN ('receipt','refund') "
    "UNION ALL SELECT entry.case_no,entry.id,entry.created_at,NULL,NULL,baseline.id,"
    "(CASE WHEN entry.entry_type='receipt' THEN 1 ELSE -1 END) * "
    "(entry.amount_ntd-COALESCE((SELECT SUM(a.amount_ntd) FROM client_ledger_obligation_allocations a "
    "WHERE a.ledger_entry_id=entry.id AND a.obligation_identity="
    f"JSON_UNQUOTE(JSON_EXTRACT(baseline.result_snapshot,'{_CANCEL_SETTLEMENT_PATH}.obligation_identity'))),0)) "
    "FROM client_finance_apply_receipts late JOIN client_finance_apply_receipts baseline "
    "ON baseline.case_no=late.case_no "
    f"AND JSON_EXTRACT(baseline.result_snapshot,'{_CANCEL_SETTLEMENT_PATH}.cancellation_event_id')="
    f"JSON_EXTRACT(late.result_snapshot,'{_LATE_RECEIPT_PATH}.cancellation_event_id') "
    "JOIN client_ledger_entries entry ON entry.case_no=late.case_no AND "
    f"((entry.entry_type='receipt' AND entry.id=JSON_EXTRACT(late.result_snapshot,'{_LATE_RECEIPT_PATH}.ledger_entry_id')) "
    "OR (entry.entry_type='reversal' AND entry.reversal_of_entry_id="
    f"JSON_EXTRACT(late.result_snapshot,'{_LATE_RECEIPT_PATH}.ledger_entry_id'))) "
    "UNION ALL SELECT entry.case_no,entry.id,entry.created_at,NULL,NULL,baseline.id,"
    "CASE WHEN entry.entry_type='refund' THEN -a.amount_ntd ELSE a.amount_ntd END "
    "FROM client_finance_apply_receipts late JOIN client_finance_apply_receipts baseline "
    "ON baseline.case_no=late.case_no "
    f"AND JSON_EXTRACT(baseline.result_snapshot,'{_CANCEL_SETTLEMENT_PATH}.cancellation_event_id')="
    f"JSON_EXTRACT(late.result_snapshot,'{_LATE_RECEIPT_PATH}.cancellation_event_id') "
    "JOIN client_ledger_obligation_allocations a ON a.obligation_identity="
    f"JSON_UNQUOTE(JSON_EXTRACT(late.result_snapshot,'{_LATE_RECEIPT_PATH}.refund_identity')) "
    "JOIN client_ledger_entries entry ON entry.id=a.ledger_entry_id AND entry.case_no=late.case_no "
    "LEFT JOIN client_ledger_entries original ON original.id=entry.reversal_of_entry_id AND original.case_no=entry.case_no "
    "WHERE entry.entry_type='refund' "
    "OR (entry.entry_type IN ('reversal','refund_reversal') AND original.entry_type='refund')"
)
_CANCELLATION_CASH_CUTOFF = "CAST(JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.cash_entry_id')) AS UNSIGNED)"
CANCELLATION_CASH_JOIN = (
    f"entry.case_no=receipt.case_no AND entry.id>{_CANCELLATION_CASH_CUTOFF} AND ("
    "entry.linked_settlement_id=receipt.id OR "
    "(entry.obligation_identity=JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.obligation_identity')) "
    f"AND (entry.original_id IS NULL OR entry.original_id>{_CANCELLATION_CASH_CUTOFF})) OR "
    # A reversal of an original cash entry adjusts the latest baseline that included it.
    f"(entry.linked_settlement_id IS NULL AND entry.obligation_identity IS NULL "
    f"AND entry.original_id<={_CANCELLATION_CASH_CUTOFF} AND NOT EXISTS ("
    "SELECT 1 FROM client_finance_apply_receipts later WHERE later.case_no=receipt.case_no AND later.id>receipt.id "
    "AND CAST(JSON_UNQUOTE(JSON_EXTRACT(later.result_snapshot,'$.cancellation_settlement.cash_entry_id')) AS UNSIGNED)<entry.id)))"
)


def query_cancellation_accounting(connection, case_no, *, cancellation_event_id=None):
    from subsystems.client_finance.case_accounting_query import ClientCancellationAccounting
    from domains.client_finance.obligation_planning import cancellation_fee_collected
    from datetime import date
    import json

    event_filter = (
        "AND EXISTS (SELECT 1 FROM order_lifecycle_control_state state "
        "JOIN order_cancellation_apply_receipts receipt ON receipt.case_no=state.case_no "
        "AND receipt.cancellation_control_event_id=state.current_event_id "
        "WHERE state.case_no=finance.case_no AND state.control_type='cancellation' "
        "AND state.control_key='order_cancelled' AND state.state='active' "
        "AND receipt.cancellation_event_id=JSON_EXTRACT(finance.result_snapshot,'$.cancellation_settlement.cancellation_event_id')) "
    )
    params = (case_no,)
    if cancellation_event_id is not None:
        event_filter = "AND JSON_EXTRACT(result_snapshot, '$.cancellation_settlement.cancellation_event_id')=%s "
        params = (case_no, cancellation_event_id)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id, JSON_EXTRACT(result_snapshot, '$.cancellation_settlement') AS settlement "
            "FROM client_finance_apply_receipts finance WHERE case_no=%s "
            "AND JSON_CONTAINS_PATH(result_snapshot, 'one', '$.cancellation_settlement') "
            + event_filter + "ORDER BY resulting_account_version DESC, id DESC LIMIT 1",
            params,
        )
        row = cursor.fetchone()
    if row is None:
        return None
    payload = row["settlement"]
    facts = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COALESCE(SUM(entry.cash_delta),0) AS amount FROM client_finance_apply_receipts receipt "
            f"LEFT JOIN ({CANCELLATION_ALLOCATED_CASH_SQL}) entry ON {CANCELLATION_CASH_JOIN} "
            "WHERE receipt.id=%s", (row["id"],),
        )
        current_cash = facts["net_received_ntd"] + int(cursor.fetchone()["amount"])
        cursor.execute(
            "SELECT JSON_EXTRACT(result_snapshot,'$.late_service_end_receipt') AS settlement "
            "FROM client_finance_apply_receipts WHERE case_no=%s "
            "AND JSON_EXTRACT(result_snapshot,'$.late_service_end_receipt.cancellation_event_id')=%s "
            "ORDER BY resulting_account_version,id",
            (case_no, facts.get("cancellation_event_id")),
        )
        late_receipts = tuple(row["settlement"] for row in cursor.fetchall())
        late_receipts = tuple(json.loads(value) if isinstance(value, (str, bytes)) else value for value in late_receipts)
    refund_due = facts["refund_due_ntd"] + sum(item["new_refund_ntd"] for item in late_receipts)
    refund_ids = tuple(dict.fromkeys(item for item in (
        facts["obligation_identity"] if facts["refund_due_ntd"] else None,
        *(item["refund_identity"] for item in late_receipts),
    ) if item is not None))
    current_fee_received = cancellation_fee_collected(facts["fee_ntd"], facts["service_due_ntd"], current_cash)
    bank_refunded = transfer_fee = None
    if refund_ids:
        with connection.cursor() as cursor:
            refund_placeholders = ",".join("%s" for _ in refund_ids)
            cursor.execute(
                "SELECT a.amount_ntd AS allocated, entry.amount_ntd AS bank_amount, entry.entry_type, "
                "(SELECT SUM(other.amount_ntd) FROM client_ledger_obligation_allocations other "
                "WHERE other.ledger_entry_id=entry.id) AS total_allocated "
                "FROM client_ledger_obligation_allocations a JOIN client_ledger_entries entry ON entry.id=a.ledger_entry_id "
                "LEFT JOIN client_ledger_entries original ON original.id=entry.reversal_of_entry_id "
                f"WHERE a.obligation_identity IN ({refund_placeholders}) AND (entry.entry_type='refund' "
                "OR (entry.entry_type IN ('reversal','refund_reversal') AND original.entry_type='refund'))",
                refund_ids,
            )
            bank_refunded = transfer_fee = 0
            for entry in cursor.fetchall():
                gross = int(entry["allocated"])
                total = int(entry["total_allocated"])
                fee = max(0, total - int(entry["bank_amount"]))
                if fee and total != gross:
                    bank_refunded = transfer_fee = None
                    break
                sign = -1 if entry["entry_type"] in {"reversal", "refund_reversal"} else 1
                bank_refunded += sign * (gross - fee)
                transfer_fee += sign * fee
    return ClientCancellationAccounting(
        date.fromisoformat(facts["processed_on"]), facts["service_due_ntd"], facts["fee_ntd"],
        current_cash if late_receipts else facts["net_received_ntd"], current_fee_received, refund_due,
        (max(0, facts["service_due_ntd"] + facts["fee_ntd"] - current_cash)
         if late_receipts else facts["additional_charge_due_ntd"]),
        (refund_ids[0] if len(refund_ids) == 1 else facts["obligation_identity"]), bank_refunded, transfer_fee,
        max(0, facts["service_due_ntd"] - current_cash), facts["fee_ntd"] - current_fee_received,
    )


class ClientCoverageReconciliationRequired(ValueError):
    """Do not present corrupt or inconsistent stored coverage as settled."""


def query_case_accounting(
    connection, case_no: str, *, for_update: bool = False,
) -> tuple[tuple[ClientAccountingItem, ...], tuple[ClientAccountingTransaction, ...]]:
    """Project original obligation amounts and effective cash allocations only."""
    from subsystems.client_finance.case_accounting_query import (
        ClientAccountingItem, ClientAccountingTransaction, client_adjustment_label,
    )
    lock = " FOR UPDATE" if for_update else ""
    with connection.cursor() as cursor:
        if for_update:
            cursor.execute("SELECT case_no FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchall()
            cursor.execute("SELECT obligation_identity FROM client_obligations WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchall()
        cursor.execute(
            "SELECT o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
            "o.amount_due_ntd,o.projection_version,e.after_amount_ntd,e.source_event_identity,"
            "COALESCE(a.aggregate_version,0) AS account_version,c.name AS client_name,"
            "h.confirmation_kind,h.amount_snapshot_ntd,"
            "h.current_event_id AS historical_event,he.payment_date AS historical_payment_date,"
            "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n WHERE n.target_identity=o.obligation_identity),0) AS recognized_ntd "
            "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
            "JOIN orders r ON r.case_no=o.case_no JOIN clients c ON c.id=r.client_id "
            "LEFT JOIN client_finance_accounts a ON a.case_no=o.case_no "
            "LEFT JOIN historical_client_payment_projections h ON h.obligation_identity=o.obligation_identity "
            "AND h.case_no=o.case_no AND h.amount_snapshot_ntd=o.amount_due_ntd "
            "AND h.obligation_projection_version=o.projection_version AND h.account_version=COALESCE(a.aggregate_version,0) "
            "LEFT JOIN historical_client_payment_events he ON he.id=h.current_event_id AND he.case_no=o.case_no "
            "WHERE o.case_no=%s AND o.status<>'cancelled' ORDER BY o.obligation_identity" + lock, (case_no,),
        )
        obligations = cursor.fetchall()
        cursor.execute(
            "SELECT l.id,l.entry_type,l.occurred_on,l.reversal_of_entry_id,"
            "base.entry_type AS reversed_type,x.obligation_identity,x.amount_ntd,b.format_id,l.reconciliation_reference,b.summary,"
            "CASE WHEN l.entry_type IN ('refund','subsidy_return','subsidy_advance') THEN l.amount_ntd ELSE NULL END AS bank_amount_ntd,"
            "CASE WHEN l.entry_type IN ('refund','subsidy_return','subsidy_advance') THEN GREATEST(0,"
            "(SELECT SUM(all_allocations.amount_ntd) FROM client_ledger_obligation_allocations all_allocations "
            "WHERE all_allocations.ledger_entry_id=l.id)-l.amount_ntd) ELSE NULL END AS transfer_fee_ntd "
            "FROM client_ledger_entries l JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
            "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
            "LEFT JOIN finance_import_rows b ON b.id=l.finance_import_row_id "
            f"WHERE l.case_no=%s AND {valid_allocation_entry_sql('l', 'base')} "
            "ORDER BY l.id,x.allocation_ordinal" + lock, (case_no,),
        )
        allocations = cursor.fetchall()
        cursor.execute(
            'SELECT l.id,l.entry_type,l.occurred_on,l.amount_ntd-COALESCE('
            '(SELECT SUM(x.amount_ntd) FROM client_ledger_obligation_allocations x WHERE x.ledger_entry_id=l.id),0) '
            '-COALESCE((SELECT SUM(d.overage_amount_ntd) FROM client_receipt_overage_dispositions d '
            'WHERE d.case_no=l.case_no AND d.receipt_ledger_entry_id=l.id AND NOT EXISTS('
            'SELECT 1 FROM client_ledger_entries reversal WHERE reversal.reversal_of_entry_id=d.receipt_ledger_entry_id)),0) '
            '-COALESCE((SELECT SUM(event.after_amount_ntd) FROM client_over_refund_recoveries recovery '
            "JOIN client_over_refund_recovery_events event ON event.recovery_identity=recovery.recovery_identity AND event.event_type='established' "
            'WHERE recovery.case_no=l.case_no AND recovery.refund_ledger_entry_id=l.id AND NOT EXISTS('
            'SELECT 1 FROM client_ledger_entries reversal WHERE reversal.reversal_of_entry_id=recovery.refund_ledger_entry_id)),0) '
            '-COALESCE((SELECT SUM(collected.before_amount_ntd-collected.after_amount_ntd) '
            'FROM client_over_refund_recovery_events collected '
            "WHERE collected.receipt_ledger_entry_id=l.id AND collected.event_type='collected'),0) AS unallocated_ntd,"
            'base.entry_type AS reversed_type,b.format_id,l.reconciliation_reference,b.summary '
            'FROM client_ledger_entries l '
            'LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id '
            'LEFT JOIN finance_import_rows b ON b.id=l.finance_import_row_id '
            "WHERE l.case_no=%s AND l.entry_type IN ('receipt','refund','reversal','refund_reversal') "
            'HAVING unallocated_ntd>0 ORDER BY l.id' + lock, (case_no,),
        )
        unallocated_rows = cursor.fetchall()
        cursor.execute(
            "SELECT d.receivable_obligation_identity,d.overage_amount_ntd "
            "FROM client_receipt_overage_dispositions d WHERE d.case_no=%s "
            "AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r WHERE r.reversal_of_entry_id=d.receipt_ledger_entry_id)" + lock,
            (case_no,),
        )
        overages = cursor.fetchall()
        cursor.execute(
            "SELECT recovery.refund_obligation_identity AS receivable_obligation_identity,"
            "event.after_amount_ntd AS overage_amount_ntd "
            "FROM client_over_refund_recoveries recovery "
            "JOIN client_over_refund_recovery_events event ON event.recovery_identity=recovery.recovery_identity "
            "AND event.event_type='established' WHERE recovery.case_no=%s "
            "AND NOT EXISTS (SELECT 1 FROM client_ledger_entries reversal "
            "WHERE reversal.reversal_of_entry_id=recovery.refund_ledger_entry_id)" + lock,
            (case_no,),
        )
        refund_overages = cursor.fetchall()
        cursor.execute('SELECT r.*,e.after_amount_ntd original,c.name client_name,COALESCE((SELECT SUM(x.before_amount_ntd-x.after_amount_ntd) FROM client_over_refund_recovery_events x WHERE x.recovery_identity=r.recovery_identity AND x.event_type=%s),0) collected,'
            'COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n WHERE n.target_identity=r.recovery_identity),0) recognized '
            'FROM client_over_refund_recoveries r JOIN client_over_refund_recovery_events e ON e.recovery_identity=r.recovery_identity AND e.event_type=%s '
            'JOIN orders o ON o.case_no=r.case_no JOIN clients c ON c.id=o.client_id WHERE r.case_no=%s ORDER BY r.recovery_identity',('collected','established',case_no))
        recovery_rows=cursor.fetchall()
        cursor.execute('SELECT e.id,e.recovery_identity,e.before_amount_ntd-e.after_amount_ntd amount,l.occurred_on,b.format_id '
            'FROM client_over_refund_recovery_events e JOIN client_over_refund_recoveries r ON r.recovery_identity=e.recovery_identity '
            'JOIN client_ledger_entries l ON l.id=e.receipt_ledger_entry_id LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id '
            "WHERE r.case_no=%s AND e.event_type='collected' ORDER BY e.id",(case_no,))
        recovery_transactions=cursor.fetchall()
    sums, transactions = {}, []
    for row in unallocated_rows:
        kind = row['entry_type']
        amount = int(row['unallocated_ntd']) * (-1 if kind in {'reversal', 'refund_reversal'} else 1)
        bank = 'manual' if ((row.get('reconciliation_reference') or '').startswith('manual')
                            or row.get('summary') == '人工補登') else row['format_id']
        transactions.append(ClientAccountingTransaction(
            f"client-entry:{row['id']}:unallocated", 'unallocated', str(row['occurred_on']), kind, amount, bank,
        ))
    for row in allocations:
        kind = row["entry_type"]
        identity = row["obligation_identity"]
        amount = int(row["amount_ntd"]) * (-1 if kind in CLIENT_ALLOCATION_REVERSAL_TYPES else 1)
        sums[identity] = sums.get(identity, 0) + amount
        bank = "manual" if ((row.get("reconciliation_reference") or "").startswith("manual") or row.get("summary") == "人工補登") else row["format_id"]
        transactions.append(ClientAccountingTransaction(
            f"client-entry:{row['id']}:{identity}", identity, str(row["occurred_on"]), kind,
            amount, bank,
            None if row.get('bank_amount_ntd') is None else int(row['bank_amount_ntd']),
            None if row.get('transfer_fee_ntd') is None else int(row['transfer_fee_ntd']),
        ))
    allocated = dict(sums)
    for row in (*overages, *refund_overages):
        identity = row["receivable_obligation_identity"]
        sums[identity] = sums.get(identity, 0) + int(row["overage_amount_ntd"])
    from domains.client_finance.obligation_balance_projection import (
        BalanceReconciliationNeeded, ObligationBalanceFacts, effective_obligation_nominal_ntd,
    )
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import MySqlClientSubsidyCoverageReceipts
    from infrastructure.mysql.client_subsidy_obligation_balance import load_case_obligation_balances
    from shared_kernel.money import MoneyNTD

    facts = tuple(
        ObligationBalanceFacts(case_no, row["obligation_identity"], "gross",
                               MoneyNTD(int(row["after_amount_ntd"])),
                               MoneyNTD(allocated.get(row["obligation_identity"], 0)),
                               MoneyNTD(int(row.get("recognized_ntd") or 0)))
        for row in obligations
        if row["direction"] == "receivable_from_client"
        and row["obligation_type"] in {"deposit", "first", "second"}
        and row["status"] in {"open", "settled"}
        and not row.get("historical_event")
        and min(int(row["after_amount_ntd"]), allocated.get(row["obligation_identity"], 0),
                int(row.get("recognized_ntd") or 0)) >= 0
    )
    projected = load_case_obligation_balances(
        MySqlClientSubsidyCoverageReceipts(connection), case_no, facts, lock=for_update,
    )
    if isinstance(projected, BalanceReconciliationNeeded):
        raise ClientCoverageReconciliationRequired(projected.reason.value)
    covered = {item.facts.identity: item for item in projected if not item.subsidy_coverage.is_zero}

    labels = {"deposit": "訂金", "first": "第一期", "second": "第二期", "refund": "客戶退款", "subsidy_return": "補助退款／工會代墊", "adjustment": "帳務調整"}
    items = []
    for row in obligations:
        identity = row["obligation_identity"]
        # Client obligations are remaining-balance projections, including after
        # date-only owner events. Nominal amount is remaining plus effective
        # allocated cash; explicit surplus is displayed only in actual cash.
        recognized = int(row.get('recognized_ntd') or 0)
        expected = effective_obligation_nominal_ntd(
            remaining_ntd=int(row["amount_due_ntd"]), allocated_cash_ntd=allocated.get(identity, 0),
            noncash_ntd=recognized, last_event_amount_ntd=int(row["after_amount_ntd"]),
            settled=row["status"] == "settled",
        )
        coverage_balance = covered.get(identity)
        coverage = 0
        if coverage_balance is not None:
            if (coverage_balance.due.amount != int(row["amount_due_ntd"])
                    or coverage_balance.settled != (row["status"] == "settled")):
                raise ClientCoverageReconciliationRequired("subsidy_coverage_projection_stale")
            expected = coverage_balance.facts.nominal.amount
            coverage = coverage_balance.subsidy_coverage.amount
        paid = sums.get(identity, 0)
        if row["confirmation_kind"] == "paid":
            paid += int(row["amount_snapshot_ntd"])
        label = labels.get(row["obligation_type"], "帳務款項")
        if identity.startswith("client-cancellation:") and row["direction"] == "payable_to_client":
            label = "取消結算退款"
        elif row["obligation_type"] == "adjustment":
            label = client_adjustment_label(identity)
        elif identity.startswith("client-cancellation:"):
            label = "取消結算補收"
        items.append(ClientAccountingItem(
            identity, "receivable" if row["direction"] == "receivable_from_client" else "payable",
            label, str(row["client_name"]), expected,
            paid, identity in sums or row["confirmation_kind"] == "paid",
            f"{row['account_version']}:{row['projection_version']}:{row['historical_event'] or 0}",
            None if row["due_date"] is None else str(row["due_date"]),
            settled=row["confirmation_kind"] == "settled" or row["status"] == "settled",
            recognized_ntd=recognized,
            subsidy_covered_ntd=coverage,
            payment_stage=row["obligation_type"] if row["obligation_type"] in {"deposit", "first", "second"} else None,
            obligation_type=row["obligation_type"],
            source_event_identity=row.get('source_event_identity'),
            payment_evidence=('historical_' + row['confirmation_kind']) if row.get('confirmation_kind') else None,
            payment_date=str(row['historical_payment_date']) if row.get('historical_payment_date') else None,
        ))
    valid = {item.identity for item in items}
    for row in recovery_rows:
        items.append(ClientAccountingItem(row['recovery_identity'],'receivable','客戶退款超付追償',row['client_name'],int(row['original']),int(row['collected']),int(row['collected'])>0,
            f"recovery:{row['projection_version']}",None,settled=row['status'] in ('recovered','adjusted','settled','cancelled'),recognized_ntd=int(row['recognized'])))
    transactions.extend(ClientAccountingTransaction(f"client-recovery:{r['id']}",r['recovery_identity'],str(r['occurred_on']),'receipt',int(r['amount']),r['format_id']) for r in recovery_transactions)
    valid.update(row['recovery_identity'] for row in recovery_rows)
    return tuple(items), tuple(row for row in transactions if row.item_identity in valid or row.item_identity == 'unallocated')
