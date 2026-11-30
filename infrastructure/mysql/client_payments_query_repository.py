"""MySQL adapter for the bounded Client Finance read model.

This adapter only reads canonical Client Finance roots.  It borrows the
request connection and never commits, rolls back, or opens a nested unit of
work.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator, Mapping, Sequence

from pymysql.err import OperationalError
from infrastructure.mysql.case_category_query import CASE_CATEGORY_SQL
from subsystems.client_finance.client_payments_query import FinanceCaseCategory
from subsystems.client_finance.case_accounting_query import (
    ClientAccountingItem, ClientAccountingTransaction, ClientCasePaymentTerms,
    ClientCollectionTermsSource, RecordedClientPaymentTerms,
    ClientEffectiveServiceDay, ClientEffectiveServiceDatesSource,
    ClientZeroPaymentStageSource, collection_terms_allow_planned_days, resolve_normal_collection_terms,
)

from subsystems.client_finance.client_payments_query import (
    ClientFinanceAllocationFact,
    ClientFinanceCaseQuery,
    ClientFinanceCaseSummary,
    ClientFinanceLedgerEntryFact,
    ClientFinanceObligationFact,
    ClientFinancePageQuery,
)


class ClientFinanceCaseNotFound(ValueError):
    """The requested case has no canonical Client Finance account."""


def query_case_payment_terms(connection, case_no: str) -> ClientCasePaymentTerms:
    """Use formal terms to prove zero stages without creating ledger or obligation rows."""
    from infrastructure.mysql.order_terms_read_model import select_order
    with connection.cursor() as cursor:
        order = select_order(cursor, case_no, lock=False)
        return _query_current_case_payment_terms(cursor, order, lock=False)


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
    return PaymentStage.DEPOSIT in terms.zero_stages


def _query_current_case_payment_terms(
    cursor: Any, order: Mapping[str, Any], *, lock: bool,
) -> ClientCasePaymentTerms:
    from infrastructure.mysql.order_terms_read_model import load_calculable_client_finance_facts

    case_no = str(order["case_no"])
    status = str(order['status'])
    service_end_date = order["actual_end_date"] or order["end_date"]
    if status.startswith('歷史'):
        # Historical obligations retain their original legal period grain.
        return _historical_payment_terms(cursor, order, service_end_date)
    if any(order.get(key) is None for key in
            ('start_date', 'service_days', 'service_hours_per_day', 'floor_fee', 'client_identity_status')):
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    if (order['pricing_policy_id'] is None and order['pricing_override_event_id'] is None
            and order['client_identity_status'] not in {'一般市民', '非市民'}):
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    cursor.execute('SELECT 1 FROM client_finance_accounts a JOIN client_payment_terms t ON t.case_no=a.case_no '
        'JOIN client_payment_terms_events e ON e.id=t.current_event_id WHERE a.case_no=%s'
        + (' FOR UPDATE' if lock else ''), (case_no,))
    if cursor.fetchone() is None:
        return ClientCasePaymentTerms(service_end_date=service_end_date)
    facts, _ = load_calculable_client_finance_facts(cursor, order, lock=lock,
        allow_planned=collection_terms_allow_planned_days(status))
    return resolve_normal_collection_terms(ClientZeroPaymentStageSource(
        case_no, status, int(order["service_days"]), facts,
    ), service_end_date)


def query_current_collection_terms_batch(
    connection: Any, case_nos: tuple[str, ...],
) -> dict[str, ClientCasePaymentTerms | None]:
    """Read normal terms from case-bounded owner sources, retaining missing reads."""
    from infrastructure.mysql.current_case_financial_days import query_current_case_financial_days_batch
    from infrastructure.mysql.current_case_pricing_terms import query_current_case_pricing_terms
    from infrastructure.mysql.effective_case_service_rate import query_explicit_collection_rates_batch
    from infrastructure.mysql.order_terms_read_model import (
        load_client_finance_sources_batch,
        materialize_contract_client_finance_facts,
    )
    from shared_kernel.money import MoneyNTD

    if len(case_nos) > 100:
        raise ValueError("current_collection_terms_batch_too_large")
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, ClientCasePaymentTerms | None] = dict.fromkeys(cases)
    if not cases:
        return result

    placeholders = ",".join("%s" for _ in cases)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.case_no,o.status,o.start_date,o.actual_start_date,o.end_date,o.actual_end_date,"
            "o.service_days,o.service_hours_per_day,o.floor_fee,o.pricing_policy_id,o.pricing_override_event_id,"
            "c.identity_status AS client_identity_status FROM orders o JOIN clients c ON c.case_no=o.case_no "
            f"WHERE o.case_no IN ({placeholders})", cases,
        )
        orders = {str(row["case_no"]): row for row in cursor.fetchall()}
        eligible: list[str] = []
        for case_no, order in orders.items():
            if str(order["status"]).startswith("歷史"):
                continue
            result[case_no] = ClientCasePaymentTerms(service_end_date=order["actual_end_date"] or order["end_date"])
            if any(order[key] is None for key in (
                "start_date", "service_days", "service_hours_per_day", "floor_fee", "client_identity_status",
            )):
                continue
            if (order["pricing_policy_id"] is None and order["pricing_override_event_id"] is None
                    and order["client_identity_status"] not in {"一般市民", "非市民"}):
                continue
            eligible.append(case_no)
        if not eligible:
            return result
        headers = query_recorded_collection_terms_batch(connection, eligible)
        eligible_cases = tuple(case_no for case_no in eligible if (
            (root := headers[case_no]) is not None and root.account_version is not None
            and root.recorded_terms is not None and root.recorded_terms.current_event_present
        ))
        if not eligible_cases:
            return result
        explicit_rates, invalid_rates = query_explicit_collection_rates_batch(cursor, eligible_cases)
        sources = load_client_finance_sources_batch(cursor, eligible_cases, explicit_rates)

    pricing = query_current_case_pricing_terms(connection, eligible_cases, include_legacy_rate=False)
    charge_days = query_current_case_financial_days_batch(connection, eligible_cases, for_collection_terms=True)
    for case_no in eligible_cases:
        order = orders[case_no]
        source, days, terms = sources.get(case_no), charge_days.get(case_no), pricing[case_no]
        if case_no in invalid_rates or source is None or terms.invalid or days is None:
            result[case_no] = None
            continue
        if days.missing:
            if days.missing != ("formal_effective_days_required",):
                result[case_no] = None
            continue
        if terms.pricing is not None:
            approved = terms.pricing
            rate = approved.client.covered if approved.subsidy_hours > 0 else approved.client.excess
            source = replace(source, payment_terms=replace(source.payment_terms, client_hourly_rate=MoneyNTD(rate)),
                             pricing=approved)
        if order["actual_start_date"] is not None:
            source = replace(source, effective_start_date=order["actual_start_date"],
                             payment_terms=replace(source.payment_terms, first_payment_due_date=order["actual_start_date"]))
        try:
            facts = materialize_contract_client_finance_facts(order, days.charge_days, source)
            result[case_no] = resolve_normal_collection_terms(ClientZeroPaymentStageSource(
                case_no, str(order["status"]), int(order["service_days"]), facts,
            ), order["actual_end_date"] or order["end_date"])
        except ValueError:
            result[case_no] = None
    return result


def query_recorded_collection_terms_batch(
    connection: Any, case_nos: Sequence[str],
) -> dict[str, ClientCollectionTermsSource | None]:
    """Read at most 100 cases' scalar terms roots without calculating terms.

    None means the Orders/client source is absent, not an ordinary case with
    zero obligations. Account, terms and current-event absence remain separate.
    The caller owns the read snapshot, as for the existing stage batch reader.
    """
    if len(case_nos) > 100:
        raise ValueError("collection_terms_batch_too_large")
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, ClientCollectionTermsSource | None] = {case_no: None for case_no in cases}
    if not cases:
        return result
    requested_sql = " UNION ALL ".join(
        "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS requested_case_no"
        for _ in cases
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT requested.requested_case_no,o.case_no,o.status,o.end_date,o.actual_end_date,a.aggregate_version,"
            "t.case_no AS terms_case_no,t.policy_version,t.client_hourly_rate_ntd,"
            "t.deposit_service_days,t.deposit_due_date,t.first_payment_due_date,"
            "t.second_payment_due_date,t.current_event_id,e.id AS terms_event_id "
            f"FROM ({requested_sql}) requested "
            "JOIN orders o ON o.case_no=requested.requested_case_no "
            "JOIN clients c ON c.case_no=o.case_no "
            "LEFT JOIN client_finance_accounts a ON a.case_no=o.case_no "
            "LEFT JOIN client_payment_terms t ON t.case_no=o.case_no "
            "LEFT JOIN client_payment_terms_events e ON e.id=t.current_event_id "
            "ORDER BY requested.requested_case_no", cases,
        )
        for row in cursor.fetchall():
            terms = None
            if row["terms_case_no"] is not None:
                terms = RecordedClientPaymentTerms(
                    str(row["policy_version"]), int(row["client_hourly_rate_ntd"]),
                    int(row["deposit_service_days"]), row["deposit_due_date"],
                    row["first_payment_due_date"], row["second_payment_due_date"],
                    int(row["current_event_id"]), row["terms_event_id"] is not None,
                )
            case_no = str(row["case_no"])
            result[str(row["requested_case_no"])] = ClientCollectionTermsSource(
                case_no, str(row["status"]).startswith("歷史"),
                row["actual_end_date"] or row["end_date"],
                int(row["aggregate_version"]) if row["aggregate_version"] is not None else None,
                terms,
            )
    return result


def query_effective_service_dates_batch(
    connection: Any, case_nos: Sequence[str],
) -> dict[str, ClientEffectiveServiceDatesSource | None]:
    """Read effective daily service facts for at most 100 requested cases.

    One indexed read follows each case's effective generation without a day
    limit or per-case helper. The caller owns the snapshot. Earlier commitment,
    current confirmation and allowed planned fallbacks are deliberately unknown
    here; raw dates cannot substitute for original financial attribution.
    """
    if len(case_nos) > 100:
        raise ValueError("effective_service_dates_batch_too_large")
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, ClientEffectiveServiceDatesSource | None] = {case_no: None for case_no in cases}
    if not cases:
        return result
    requested_sql = " UNION ALL ".join(
        "SELECT CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS requested_case_no"
        for _ in cases
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT requested.requested_case_no,o.case_no,o.status,c.identity_status,"
            "o.service_days,o.service_hours_per_day,aggregate.aggregate_version,"
            "aggregate.generation_counter,aggregate.effective_generation_id,"
            "g.id AS generation_id,g.generation_number,s.id AS schedule_id,"
            "s.work_date,s.staff_id,s.assignment_id,s.service_hours_override,"
            "a.id AS verified_assignment_id "
            f"FROM ({requested_sql}) requested "
            "JOIN orders o ON o.case_no=requested.requested_case_no "
            "JOIN clients c ON c.case_no=o.case_no "
            "LEFT JOIN scheduling_aggregates aggregate ON aggregate.case_no=o.case_no "
            "LEFT JOIN scheduling_generations g ON g.id=aggregate.effective_generation_id "
            "AND g.case_no=o.case_no AND g.status='effective' "
            "LEFT JOIN staff_schedule s FORCE INDEX (uq_staff_schedule_effective_generation_day) "
            "ON s.generation_id=g.id AND s.case_no=o.case_no AND s.effective_marker=1 AND s.is_work_day=1 "
            "LEFT JOIN case_staff_assignments a ON a.id=s.assignment_id "
            "AND a.case_no=o.case_no AND a.generation_id=g.id AND a.staff_id=s.staff_id "
            "AND a.status NOT IN ('cancelled','replaced') "
            "ORDER BY requested.requested_case_no,s.work_date,s.id", cases,
        )
        rows = cursor.fetchall()
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row['requested_case_no']), []).append(row)
    for requested_case, case_rows in grouped.items():
        row = case_rows[0]
        pointer = row['effective_generation_id']
        if pointer is not None and row['generation_id'] is None:
            raise ValueError('scheduling_effective_generation_invalid')
        if pointer is None and (int(row['aggregate_version'] or 0) != 0
                                or int(row['generation_counter'] or 0) != 0):
            raise ValueError('scheduling_generation_conflict')
        days = tuple(ClientEffectiveServiceDay(
            int(item['schedule_id']), item['work_date'], int(item['staff_id']),
            int(item['assignment_id']) if item['assignment_id'] is not None else None,
            item['verified_assignment_id'] is not None,
            int(item['service_hours_override']) if item['service_hours_override'] is not None else None,
        ) for item in case_rows if item['schedule_id'] is not None)
        source = ClientEffectiveServiceDatesSource(
            str(row['case_no']), str(row['status']), row['identity_status'],
            int(row['service_days']) if row['service_days'] is not None else None,
            Decimal(str(row['service_hours_per_day'])) if row['service_hours_per_day'] is not None else None,
            int(row['aggregate_version']) if row['aggregate_version'] is not None else None,
            int(row['generation_counter']) if row['generation_counter'] is not None else None,
            int(pointer) if pointer is not None else None,
            int(row['generation_number']) if row['generation_number'] is not None else None,
            days, (),
        )
        unknown: list[str] = []
        if source.status.startswith('歷史'):
            unknown.append('historical_actual_service_source_required')
        if source.status in ('訂單取消', '成立後未服務'):
            unknown.append('cancelled_service_source_required')
        hours = source.service_hours_per_day
        if source.service_days is None or source.service_days <= 0 or hours is None or not hours.is_finite() or hours <= 0:
            unknown.append('order_service_volume_missing')
        elif source.observed_service_hours != Decimal(source.service_days) * hours:
            unknown.append('effective_service_volume_incomplete')
        if not days:
            unknown.append('effective_service_dates_missing')
            if source.allow_planned:
                unknown.append('committed_confirmed_or_planned_dates_not_loaded')
        if any(not day.assignment_verified for day in days):
            unknown.append('effective_service_assignment_unverified')
        if len({day.service_date for day in days}) != len(days):
            unknown.append('effective_service_date_not_unique')
        result[requested_case] = replace(source, unknown_reasons=tuple(unknown))
    return result


@dataclass(frozen=True, slots=True)
class HistoricalClientPaymentEvidence:
    account_exists: bool
    has_cash_entries: bool
    has_current_evidence: bool = False
    stale_identities: tuple[str, ...] = ()
    pending_bank_ids: tuple[str, ...] = ()


def query_historical_client_payment_evidence_batch(
    cursor: Any, case_nos: Sequence[str],
) -> dict[str, HistoricalClientPaymentEvidence | None]:
    """Read the original evidence qualifiers without treating a pending bank row as paid."""
    if len(case_nos) > 100:
        raise ValueError("historical_payment_evidence_batch_too_large")
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, HistoricalClientPaymentEvidence | None] = dict.fromkeys(cases)
    if not cases:
        return result

    placeholders = ",".join("%s" for _ in cases)
    cursor.execute(
        "SELECT r.case_no,a.aggregate_version,EXISTS(SELECT 1 FROM client_ledger_entries l "
        "WHERE l.case_no=r.case_no) AS has_cash_entries "
        "FROM orders r LEFT JOIN client_finance_accounts a ON a.case_no=r.case_no "
        f"WHERE r.case_no IN ({placeholders})", cases,
    )
    roots = {str(row["case_no"]): row for row in cursor.fetchall()}
    cursor.execute(
        "SELECT p.case_no,p.obligation_identity,COALESCE(o.case_no=p.case_no "
        "AND o.status<>'cancelled' AND o.projection_version=p.obligation_projection_version "
        "AND o.amount_due_ntd=p.amount_snapshot_ntd AND p.account_version=a.aggregate_version,0) AS is_current "
        "FROM historical_client_payment_projections p "
        "LEFT JOIN client_obligations o ON o.obligation_identity=p.obligation_identity "
        "LEFT JOIN client_finance_accounts a ON a.case_no=p.case_no "
        f"WHERE p.case_no IN ({placeholders}) ORDER BY p.case_no,p.obligation_identity", cases,
    )
    stale: dict[str, list[str]] = {}
    current: set[str] = set()
    for row in cursor.fetchall():
        case_no = str(row["case_no"])
        if row["is_current"]:
            current.add(case_no)
        else:
            stale.setdefault(case_no, []).append(str(row["obligation_identity"]))

    cursor.execute(
        "SELECT r.case_no,fir.id FROM finance_import_rows fir "
        "JOIN finance_import_classification_events classification ON classification.id=("
        "SELECT MAX(latest.id) FROM finance_import_classification_events latest "
        "WHERE latest.finance_import_row_id=fir.id) "
        "JOIN orders r ON JSON_CONTAINS(classification.target_identities,JSON_QUOTE(r.case_no)) "
        "LEFT JOIN client_ledger_entries ledger ON ledger.finance_import_row_id=fir.id "
        f"WHERE r.case_no IN ({placeholders}) "
        "AND COALESCE(classification.classification_type,fir.classification_type) "
        "IN ('client_receipt','client_refund','client_subsidy_return') "
        "AND fir.reconciliation_status='pending' AND fir.transaction_date IS NOT NULL "
        "AND ledger.id IS NULL ORDER BY r.case_no,fir.id", cases,
    )
    bank: dict[str, list[str]] = {}
    for row in cursor.fetchall():
        bank.setdefault(str(row["case_no"]), []).append(str(row["id"]))
    for case_no, root in roots.items():
        result[case_no] = HistoricalClientPaymentEvidence(
            account_exists=root["aggregate_version"] is not None,
            has_cash_entries=bool(root["has_cash_entries"]),
            has_current_evidence=case_no in current,
            stale_identities=tuple(stale.get(case_no, ())),
            pending_bank_ids=tuple(bank.get(case_no, ())),
        )
    return result


def _historical_payment_terms(cursor: Any, order: Mapping[str, Any], service_end_date: date | None) -> ClientCasePaymentTerms:
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing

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
    adoption = cursor.fetchone()
    evidence = query_historical_client_payment_evidence_batch(cursor, (case_no,))[case_no]
    if evidence is None:
        raise ClientFinanceCaseNotFound(case_no)
    return _resolve_historical_collection_terms(
        order, service_end_date, pricing, adopted_volume, adoption is not None, evidence,
    )


def _resolve_historical_collection_terms(
    order: Mapping[str, Any], service_end_date: date | None, pricing: Any,
    adopted_volume: Mapping[str, Any] | None, has_adoption: bool, evidence: HistoricalClientPaymentEvidence,
) -> ClientCasePaymentTerms:
    from domains.client_finance.pricing_policy import calculate_case_total_amount
    from domains.client_finance.subsidy_coverage import is_full_subsidy_case, normalize_subsidy_policy_identity
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding

    case_no = str(order['case_no'])
    pending: list[str] = []
    identity = pricing.identity_name if pricing is not None else order.get('client_identity_status')
    limit = pricing.subsidy_hours if pricing is not None else None
    hours = None
    floor = None
    if adopted_volume is not None:
        hours = Decimal(str(adopted_volume['total_actual_service_hours']))
        floor = int(adopted_volume['historical_floor_fee_ntd'])
    elif has_adoption and order.get('service_days') is not None and order.get('service_hours_per_day') is not None:
        hours = Decimal(str(order['service_days'])) * Decimal(str(order['service_hours_per_day']))
        floor = int(order['floor_fee']) if order.get('floor_fee') is not None else None
    if identity is None or normalize_subsidy_policy_identity(str(identity)) not in {'一般市民', '補助市民', '原住民', '非市民'}:
        identity = None
        pending.append('historical_client_identity_missing')
    if hours is None:
        pending.append('historical_service_hours_missing')
    if limit is None:
        pending.append('historical_subsidy_limit_missing')
    eligibility = pricing.is_full_subsidy(hours) if pricing is not None else is_full_subsidy_case(identity, hours, limit)
    if not evidence.account_exists:
        pending.append('historical_client_finance_source_missing')
    if evidence.has_cash_entries:
        pending.append('historical_client_cash_requires_review')
    if evidence.has_current_evidence:
        pending.append('historical_client_payment_evidence_requires_review')
    if evidence.stale_identities:
        pending.append('historical_client_payment_evidence_stale')
    if evidence.pending_bank_ids:
        pending.append('historical_client_bank_reconciliation_required')
    funding = None
    if pricing is not None and hours is not None and floor is not None and identity is not None:
        total = calculate_case_total_amount(pricing, ((hours, False),), floor)
        funding = ClientCaseFunding(case_no, identity, hours, pricing.subsidy_hours, total)
    elif eligibility is True:
        pending.append('historical_total_amount_missing')
    return ClientCasePaymentTerms(
        funding, historical_stages=True, service_end_date=service_end_date,
        full_subsidy_eligibility=eligibility, pending_reasons=tuple(pending),
        stale_payment_evidence_identities=evidence.stale_identities, pending_bank_row_identities=evidence.pending_bank_ids,
    )


def query_historical_collection_terms_batch(
    connection: Any, case_nos: tuple[str, ...],
) -> dict[str, ClientCasePaymentTerms | None]:
    """Project historical terms at their original obligation grain, never three periods."""
    from infrastructure.mysql.current_case_pricing_terms import query_current_case_pricing_terms

    if len(case_nos) > 100:
        raise ValueError("historical_collection_terms_batch_too_large")
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, ClientCasePaymentTerms | None] = dict.fromkeys(cases)
    if not cases:
        return result

    placeholders = ",".join("%s" for _ in cases)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.case_no,o.actual_end_date,o.end_date,o.service_days,o.service_hours_per_day,o.floor_fee,"
            "c.identity_status AS client_identity_status,e.id AS volume_event_id,d.total_actual_service_hours,"
            "e.historical_floor_fee_ntd,EXISTS(SELECT 1 FROM historical_order_adoption_receipts a "
            "WHERE a.case_no=o.case_no AND a.outcome='adopted') AS has_adoption "
            "FROM orders o JOIN clients c ON c.case_no=o.case_no "
            "LEFT JOIN (historical_service_day_projections d JOIN historical_service_day_events e "
            "ON e.id=d.current_event_id AND e.case_no=d.case_no) ON d.case_no=o.case_no "
            f"WHERE o.case_no IN ({placeholders}) AND o.status LIKE '歷史%%'", cases,
        )
        orders = {str(row["case_no"]): row for row in cursor.fetchall()}
        if not orders:
            return result
        evidence = query_historical_client_payment_evidence_batch(cursor, tuple(orders))

    pricing = query_current_case_pricing_terms(
        connection, tuple(orders), include_legacy_rate=False, include_historical=True,
    )
    for case_no, order in orders.items():
        source = evidence[case_no]
        if source is None or pricing[case_no].invalid:
            continue
        try:
            result[case_no] = _resolve_historical_collection_terms(
                order, order["actual_end_date"] or order["end_date"], pricing[case_no].pricing,
                order if order["volume_event_id"] is not None else None, bool(order["has_adoption"]), source,
            )
        except ValueError:
            continue
    return result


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
        if entry_type not in {"receipt", "refund", "adjustment", "reversal", "subsidy_return", "subsidy_advance"}:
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
def _mysql_cursor(connection) -> Iterator[object]:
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


def query_case_accounting(
    connection, case_no: str, *, for_update: bool = False,
) -> tuple[tuple[ClientAccountingItem, ...], tuple[ClientAccountingTransaction, ...]]:
    """Project original obligation amounts and effective cash allocations only."""
    lock = " FOR UPDATE" if for_update else ""
    with connection.cursor() as cursor:
        if for_update:
            cursor.execute("SELECT case_no FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchall()
            cursor.execute("SELECT obligation_identity FROM client_obligations WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchall()
        rows = _load_client_accounting_rows(cursor, (case_no,), lock)
    return _compose_client_accounting(*rows)


def _load_client_accounting_rows(cursor, case_nos: tuple[str, ...], lock: str):
    placeholders = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT o.case_no,o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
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
        f"WHERE o.case_no IN ({placeholders}) AND o.status<>'cancelled' ORDER BY o.obligation_identity" + lock, case_nos,
    )
    obligations = cursor.fetchall()
    cursor.execute(
        "SELECT l.case_no,l.id,l.entry_type,l.occurred_on,l.reversal_of_entry_id,"
        "base.entry_type AS reversed_type,x.obligation_identity,x.amount_ntd,b.format_id,l.reconciliation_reference,b.summary,"
        "CASE WHEN l.entry_type IN ('refund','subsidy_return','subsidy_advance') THEN l.amount_ntd ELSE NULL END AS bank_amount_ntd,"
        "CASE WHEN l.entry_type IN ('refund','subsidy_return','subsidy_advance') THEN GREATEST(0,"
        "(SELECT SUM(all_allocations.amount_ntd) FROM client_ledger_obligation_allocations all_allocations "
        "WHERE all_allocations.ledger_entry_id=l.id)-l.amount_ntd) ELSE NULL END AS transfer_fee_ntd "
        "FROM client_ledger_entries l JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
        "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
        "LEFT JOIN finance_import_rows b ON b.id=l.finance_import_row_id "
        f"WHERE l.case_no IN ({placeholders}) ORDER BY l.id,x.allocation_ordinal" + lock, case_nos,
    )
    allocations = cursor.fetchall()
    cursor.execute(
        'SELECT l.case_no,l.id,l.entry_type,l.occurred_on,l.amount_ntd-COALESCE('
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
        f"WHERE l.case_no IN ({placeholders}) AND l.entry_type IN ('receipt','refund','reversal','refund_reversal') "
        'HAVING unallocated_ntd>0 ORDER BY l.id' + lock, case_nos,
    )
    unallocated_rows = cursor.fetchall()
    cursor.execute(
        "SELECT d.case_no,d.receivable_obligation_identity,d.overage_amount_ntd "
        f"FROM client_receipt_overage_dispositions d WHERE d.case_no IN ({placeholders}) "
        "AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r WHERE r.reversal_of_entry_id=d.receipt_ledger_entry_id)" + lock,
        case_nos,
    )
    overages = cursor.fetchall()
    cursor.execute(
        "SELECT recovery.case_no,recovery.refund_obligation_identity AS receivable_obligation_identity,"
        "event.after_amount_ntd AS overage_amount_ntd "
        "FROM client_over_refund_recoveries recovery "
        "JOIN client_over_refund_recovery_events event ON event.recovery_identity=recovery.recovery_identity "
        f"AND event.event_type='established' WHERE recovery.case_no IN ({placeholders}) "
        "AND NOT EXISTS (SELECT 1 FROM client_ledger_entries reversal "
        "WHERE reversal.reversal_of_entry_id=recovery.refund_ledger_entry_id)" + lock,
        case_nos,
    )
    refund_overages = cursor.fetchall()
    cursor.execute('SELECT r.*,e.after_amount_ntd original,c.name client_name,COALESCE((SELECT SUM(x.before_amount_ntd-x.after_amount_ntd) FROM client_over_refund_recovery_events x WHERE x.recovery_identity=r.recovery_identity AND x.event_type=%s),0) collected,'
        'COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n WHERE n.target_identity=r.recovery_identity),0) recognized '
        'FROM client_over_refund_recoveries r JOIN client_over_refund_recovery_events e ON e.recovery_identity=r.recovery_identity AND e.event_type=%s '
        f'JOIN orders o ON o.case_no=r.case_no JOIN clients c ON c.id=o.client_id WHERE r.case_no IN ({placeholders}) ORDER BY r.recovery_identity',('collected','established',*case_nos))
    recovery_rows=cursor.fetchall()
    cursor.execute( 'SELECT r.case_no,e.id,e.recovery_identity,e.before_amount_ntd-e.after_amount_ntd amount,l.occurred_on,b.format_id '
        'FROM client_over_refund_recovery_events e JOIN client_over_refund_recoveries r ON r.recovery_identity=e.recovery_identity '
        'JOIN client_ledger_entries l ON l.id=e.receipt_ledger_entry_id LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id '
        f"WHERE r.case_no IN ({placeholders}) AND e.event_type='collected' ORDER BY e.id",case_nos)
    recovery_transactions=cursor.fetchall()
    return obligations, allocations, unallocated_rows, overages, refund_overages, recovery_rows, recovery_transactions


def query_case_client_accounting_batch(
    connection: Any, case_nos: Sequence[str],
) -> dict[str, tuple[tuple[ClientAccountingItem, ...], tuple[ClientAccountingTransaction, ...]]]:
    """Read original client obligations and transactions without per-case queries."""
    if len(case_nos) > 100:
        raise ValueError("client_accounting_batch_too_large")
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    if not cases:
        return {}
    with connection.cursor() as cursor:
        sources = _load_client_accounting_rows(cursor, cases, "")
    grouped = []
    for rows in sources:
        by_case: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            by_case.setdefault(str(row["case_no"]), []).append(row)
        grouped.append(by_case)
    return {case_no: _compose_client_accounting(*(source.get(case_no, ()) for source in grouped))
            for case_no in cases}


def _compose_client_accounting(
    obligations, allocations, unallocated_rows, overages, refund_overages, recovery_rows, recovery_transactions,
) -> tuple[tuple[ClientAccountingItem, ...], tuple[ClientAccountingTransaction, ...]]:
    transactions = []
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
        if kind not in {"receipt", "refund", "subsidy_return", "subsidy_advance", "reversal", "refund_reversal", "subsidy_return_reversal"}:
            continue
        if kind in {"reversal", "refund_reversal", "subsidy_return_reversal"} and row["reversed_type"] not in {"receipt", "refund", "subsidy_return", "subsidy_advance"}:
            continue
        identity = row["obligation_identity"]
        amount = int(row["amount_ntd"]) * (-1 if kind in {"reversal", "refund_reversal", "subsidy_return_reversal"} else 1)
        bank = "manual" if ((row.get("reconciliation_reference") or "").startswith("manual") or row.get("summary") == "人工補登") else row["format_id"]
        transactions.append(ClientAccountingTransaction(
            f"client-entry:{row['id']}:{identity}", identity, str(row["occurred_on"]), kind,
            amount, bank,
            None if row.get('bank_amount_ntd') is None else int(row['bank_amount_ntd']),
            None if row.get('transfer_fee_ntd') is None else int(row['transfer_fee_ntd']),
        ))
    items = list(_project_accounting_items(obligations, allocations, overages, refund_overages))
    valid = {item.identity for item in items}
    items.extend(_project_recovery_items(recovery_rows))
    transactions.extend(ClientAccountingTransaction(f"client-recovery:{r['id']}",r['recovery_identity'],str(r['occurred_on']),'receipt',int(r['amount']),r['format_id']) for r in recovery_transactions)
    valid.update(row['recovery_identity'] for row in recovery_rows)
    return tuple(items), tuple(row for row in transactions if row.item_identity in valid or row.item_identity == 'unallocated')


def query_recorded_collection_stage_items_batch(
    connection: Any, case_nos: Sequence[str],
) -> dict[str, tuple[ClientAccountingItem, ...]]:
    """Read recorded collection-stage obligations in chunks of at most 100 cases."""
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, tuple[ClientAccountingItem, ...]] = {case_no: () for case_no in cases}
    for offset in range(0, len(cases), 100):
        chunk = cases[offset:offset + 100]
        placeholders = ",".join("%s" for _ in chunk)
        params = tuple(chunk)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
                "o.amount_due_ntd,o.projection_version,e.after_amount_ntd,e.source_event_identity,"
                "COALESCE(a.aggregate_version,0) AS account_version,c.name AS client_name,"
                "h.confirmation_kind,h.amount_snapshot_ntd,h.current_event_id AS historical_event,"
                "he.payment_date AS historical_payment_date,"
                "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
                "WHERE n.target_identity=o.obligation_identity),0) AS recognized_ntd "
                "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
                "JOIN orders r ON r.case_no=o.case_no JOIN clients c ON c.id=r.client_id "
                "LEFT JOIN client_finance_accounts a ON a.case_no=o.case_no "
                "LEFT JOIN historical_client_payment_projections h ON h.obligation_identity=o.obligation_identity "
                "AND h.case_no=o.case_no AND h.amount_snapshot_ntd=o.amount_due_ntd "
                "AND h.obligation_projection_version=o.projection_version "
                "AND h.account_version=COALESCE(a.aggregate_version,0) "
                "LEFT JOIN historical_client_payment_events he ON he.id=h.current_event_id AND he.case_no=o.case_no "
                f"WHERE o.case_no IN ({placeholders}) AND o.obligation_type IN ('deposit','first','second') "
                "AND o.status<>'cancelled' ORDER BY o.case_no,o.obligation_identity",
                params,
            )
            obligations = cursor.fetchall()
            cursor.execute(
                "SELECT o.case_no,l.id,l.entry_type,base.entry_type AS reversed_type,"
                "x.obligation_identity,x.amount_ntd FROM client_obligations o "
                "JOIN client_ledger_entries l ON l.case_no=o.case_no "
                "JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
                "AND x.obligation_identity=o.obligation_identity "
                "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
                f"WHERE o.case_no IN ({placeholders}) AND o.obligation_type IN ('deposit','first','second') "
                "AND o.status<>'cancelled' ORDER BY o.case_no,l.id,x.allocation_ordinal",
                params,
            )
            allocations = cursor.fetchall()
            cursor.execute(
                "SELECT o.case_no,d.receivable_obligation_identity,d.overage_amount_ntd "
                "FROM client_receipt_overage_dispositions d JOIN client_obligations o "
                "ON o.case_no=d.case_no AND o.obligation_identity=d.receivable_obligation_identity "
                f"WHERE o.case_no IN ({placeholders}) AND o.obligation_type IN ('deposit','first','second') "
                "AND o.status<>'cancelled' AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r "
                "WHERE r.reversal_of_entry_id=d.receipt_ledger_entry_id) "
                "UNION ALL "
                "SELECT o.case_no,recovery.refund_obligation_identity,event.after_amount_ntd AS overage_amount_ntd "
                "FROM client_over_refund_recoveries recovery "
                "JOIN client_over_refund_recovery_events event "
                "ON event.recovery_identity=recovery.recovery_identity AND event.event_type='established' "
                "JOIN client_obligations o ON o.case_no=recovery.case_no "
                "AND o.obligation_identity=recovery.refund_obligation_identity "
                f"WHERE o.case_no IN ({placeholders}) AND o.obligation_type IN ('deposit','first','second') "
                "AND o.status<>'cancelled' AND NOT EXISTS(SELECT 1 FROM client_ledger_entries reversal "
                "WHERE reversal.reversal_of_entry_id=recovery.refund_ledger_entry_id)",
                (*params, *params),
            )
            overages = cursor.fetchall()
        obligations_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        allocations_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        overages_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        for row in obligations:
            obligations_by_case[str(row["case_no"])].append(row)
        for row in allocations:
            allocations_by_case[str(row["case_no"])].append(row)
        for row in overages:
            overages_by_case[str(row["case_no"])].append(row)
        for case_no in chunk:
            result[case_no] = _project_accounting_items(
                obligations_by_case[case_no], allocations_by_case[case_no], overages_by_case[case_no], (),
            )
    return result


def query_case_accounting_receivable_items_batch(
    connection: Any, case_nos: Sequence[str],
) -> dict[str, tuple[ClientAccountingItem, ...]]:
    """Read canonical nonstage receivables and recovery items for bounded cases."""
    cases = tuple(dict.fromkeys(_case_no(case_no) for case_no in case_nos))
    result: dict[str, tuple[ClientAccountingItem, ...]] = {case_no: () for case_no in cases}
    for offset in range(0, len(cases), 100):
        chunk = cases[offset:offset + 100]
        placeholders = ",".join("%s" for _ in chunk)
        params = tuple(chunk)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT o.case_no,o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
                "o.amount_due_ntd,o.projection_version,e.after_amount_ntd,e.source_event_identity,"
                "COALESCE(a.aggregate_version,0) AS account_version,c.name AS client_name,"
                "h.confirmation_kind,h.amount_snapshot_ntd,h.current_event_id AS historical_event,"
                "he.payment_date AS historical_payment_date,"
                "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
                "WHERE n.target_identity=o.obligation_identity),0) AS recognized_ntd "
                "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
                "JOIN orders r ON r.case_no=o.case_no JOIN clients c ON c.id=r.client_id "
                "LEFT JOIN client_finance_accounts a ON a.case_no=o.case_no "
                "LEFT JOIN historical_client_payment_projections h ON h.obligation_identity=o.obligation_identity "
                "AND h.case_no=o.case_no AND h.amount_snapshot_ntd=o.amount_due_ntd "
                "AND h.obligation_projection_version=o.projection_version "
                "AND h.account_version=COALESCE(a.aggregate_version,0) "
                "LEFT JOIN historical_client_payment_events he ON he.id=h.current_event_id AND he.case_no=o.case_no "
                f"WHERE o.case_no IN ({placeholders}) AND o.direction='receivable_from_client' "
                "AND o.obligation_type NOT IN ('deposit','first','second') "
                "AND o.status<>'cancelled' ORDER BY o.case_no,o.obligation_identity",
                params,
            )
            obligations = cursor.fetchall()
            cursor.execute(
                "SELECT o.case_no,l.id,l.entry_type,base.entry_type AS reversed_type,"
                "x.obligation_identity,x.amount_ntd FROM client_obligations o "
                "JOIN client_ledger_entries l ON l.case_no=o.case_no "
                "JOIN client_ledger_obligation_allocations x ON x.ledger_entry_id=l.id "
                "AND x.obligation_identity=o.obligation_identity "
                "LEFT JOIN client_ledger_entries base ON base.id=l.reversal_of_entry_id "
                f"WHERE o.case_no IN ({placeholders}) AND o.direction='receivable_from_client' "
                "AND o.obligation_type NOT IN ('deposit','first','second') "
                "AND o.status<>'cancelled' ORDER BY o.case_no,l.id,x.allocation_ordinal",
                params,
            )
            allocations = cursor.fetchall()
            cursor.execute(
                "SELECT o.case_no,d.receivable_obligation_identity,d.overage_amount_ntd "
                "FROM client_receipt_overage_dispositions d JOIN client_obligations o "
                "ON o.case_no=d.case_no AND o.obligation_identity=d.receivable_obligation_identity "
                f"WHERE o.case_no IN ({placeholders}) AND o.direction='receivable_from_client' "
                "AND o.obligation_type NOT IN ('deposit','first','second') "
                "AND o.status<>'cancelled' AND NOT EXISTS(SELECT 1 FROM client_ledger_entries r "
                "WHERE r.reversal_of_entry_id=d.receipt_ledger_entry_id) "
                "UNION ALL "
                "SELECT o.case_no,recovery.refund_obligation_identity,event.after_amount_ntd AS overage_amount_ntd "
                "FROM client_over_refund_recoveries recovery "
                "JOIN client_over_refund_recovery_events event "
                "ON event.recovery_identity=recovery.recovery_identity AND event.event_type='established' "
                "JOIN client_obligations o ON o.case_no=recovery.case_no "
                "AND o.obligation_identity=recovery.refund_obligation_identity "
                f"WHERE o.case_no IN ({placeholders}) AND o.direction='receivable_from_client' "
                "AND o.obligation_type NOT IN ('deposit','first','second') "
                "AND o.status<>'cancelled' AND NOT EXISTS(SELECT 1 FROM client_ledger_entries reversal "
                "WHERE reversal.reversal_of_entry_id=recovery.refund_ledger_entry_id)",
                (*params, *params),
            )
            overages = cursor.fetchall()
            cursor.execute(
                "SELECT recovery.case_no,recovery.recovery_identity,recovery.projection_version,recovery.status,"
                "established.after_amount_ntd AS original,c.name AS client_name,"
                "COALESCE((SELECT SUM(collected.before_amount_ntd-collected.after_amount_ntd) "
                "FROM client_over_refund_recovery_events collected "
                "WHERE collected.recovery_identity=recovery.recovery_identity "
                "AND collected.event_type='collected'),0) AS collected,"
                "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
                "WHERE n.target_identity=recovery.recovery_identity),0) AS recognized "
                "FROM client_over_refund_recoveries recovery "
                "JOIN client_over_refund_recovery_events established "
                "ON established.recovery_identity=recovery.recovery_identity "
                "AND established.event_type='established' "
                "JOIN orders r ON r.case_no=recovery.case_no JOIN clients c ON c.id=r.client_id "
                f"WHERE recovery.case_no IN ({placeholders}) ORDER BY recovery.case_no,recovery.recovery_identity",
                params,
            )
            recovery_rows = cursor.fetchall()
        obligations_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        allocations_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        overages_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        recoveries_by_case: dict[str, list[Mapping[str, Any]]] = {case_no: [] for case_no in chunk}
        for row in obligations:
            obligations_by_case[str(row["case_no"])].append(row)
        for row in allocations:
            allocations_by_case[str(row["case_no"])].append(row)
        for row in overages:
            overages_by_case[str(row["case_no"])].append(row)
        for row in recovery_rows:
            recoveries_by_case[str(row["case_no"])].append(row)
        for case_no in chunk:
            projected = _project_accounting_items(
                obligations_by_case[case_no], allocations_by_case[case_no], overages_by_case[case_no], (),
            )
            result[case_no] = tuple(
                item for item in (*projected, *_project_recovery_items(recoveries_by_case[case_no]))
                if item.direction == "receivable"
            )
    return result


def _allocation_deltas(
    allocations: Sequence[Mapping[str, Any]],
    overages: Sequence[Mapping[str, Any]],
    refund_overages: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], dict[str, int]]:
    allocated: dict[str, int] = {}
    for row in allocations:
        kind = row["entry_type"]
        if kind not in {"receipt", "refund", "subsidy_return", "subsidy_advance", "reversal", "refund_reversal", "subsidy_return_reversal"}:
            continue
        if kind in {"reversal", "refund_reversal", "subsidy_return_reversal"} and row["reversed_type"] not in {"receipt", "refund", "subsidy_return", "subsidy_advance"}:
            continue
        identity = str(row["obligation_identity"])
        amount = int(row["amount_ntd"]) * (-1 if kind in {"reversal", "refund_reversal", "subsidy_return_reversal"} else 1)
        allocated[identity] = allocated.get(identity, 0) + amount
    actual = dict(allocated)
    for row in (*overages, *refund_overages):
        identity = str(row["receivable_obligation_identity"])
        actual[identity] = actual.get(identity, 0) + int(row["overage_amount_ntd"])
    return allocated, actual


def _project_accounting_items(
    obligations: Sequence[Mapping[str, Any]],
    allocations: Sequence[Mapping[str, Any]],
    overages: Sequence[Mapping[str, Any]],
    refund_overages: Sequence[Mapping[str, Any]],
) -> tuple[ClientAccountingItem, ...]:
    allocated, actual = _allocation_deltas(allocations, overages, refund_overages)
    labels = {"deposit": "訂金", "first": "第一期", "second": "第二期", "refund": "客戶退款", "subsidy_return": "補助退款／工會代墊", "adjustment": "帳務調整"}
    items: list[ClientAccountingItem] = []
    for row in obligations:
        identity = str(row["obligation_identity"])
        recognized = int(row.get("recognized_ntd") or 0)
        expected = int(row["amount_due_ntd"]) + allocated.get(identity, 0) + recognized
        if row["status"] == "settled":
            expected = max(expected, int(row["after_amount_ntd"]))
        paid = actual.get(identity, 0)
        confirmation = row["confirmation_kind"]
        if confirmation == "paid":
            paid += int(row["amount_snapshot_ntd"])
        label = labels.get(str(row["obligation_type"]), "帳務款項")
        if identity.startswith("client-cancellation:"):
            label = "取消結算退款" if row["direction"] == "payable_to_client" else "取消結算補收"
        items.append(ClientAccountingItem(
            identity, "receivable" if row["direction"] == "receivable_from_client" else "payable",
            label, str(row["client_name"]), expected,
            paid, identity in actual or confirmation == "paid",
            f"{row['account_version']}:{row['projection_version']}:{row['historical_event'] or 0}",
            None if row["due_date"] is None else str(row["due_date"]),
            settled=confirmation == "settled" or row["status"] == "settled",
            recognized_ntd=recognized,
            payment_stage=str(row["obligation_type"]) if row["obligation_type"] in {"deposit", "first", "second"} else None,
            obligation_type=str(row["obligation_type"]),
            source_event_identity=row.get("source_event_identity"),
            payment_evidence=("historical_" + str(confirmation)) if confirmation else None,
            payment_date=str(row["historical_payment_date"]) if row.get("historical_payment_date") else None,
        ))
    return tuple(items)


def _project_recovery_items(
    recovery_rows: Sequence[Mapping[str, Any]],
) -> tuple[ClientAccountingItem, ...]:
    """Project recovery receivables from canonical recovery rows."""
    return tuple(
        ClientAccountingItem(
            row["recovery_identity"], "receivable", "客戶退款超付追償", row["client_name"],
            int(row["original"]), int(row["collected"]), int(row["collected"]) > 0,
            f"recovery:{row['projection_version']}", None,
            settled=row["status"] in ("recovered", "adjusted", "settled", "cancelled"),
            recognized_ntd=int(row["recognized"]),
        )
        for row in recovery_rows
    )
