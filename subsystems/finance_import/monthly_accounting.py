"""Read-only month cohorts and unique, committed bank cash facts."""
import calendar
from dataclasses import dataclass, replace
from datetime import date, datetime
from shared_kernel.clock import TAIPEI_TIME_ZONE
from typing import Literal, Protocol

from domains.payroll.tiered_rates import funding_due_date
from subsystems.client_finance.case_accounting_query import ClientAccountingItem
from subsystems.finance_import.accounting_workspace import CaseAccounting, AccountingBankFact
from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffAccountingTransaction

PayoutAccount = Literal["sinopac", "taishin"]
FundingItem = ClientAccountingItem | StaffAccountingItem
_MYSQL_MIN_DATE = date(1000, 1, 1)
_PAYOUT_ACCOUNT: dict[str, PayoutAccount] = {"client": "sinopac", "subsidy": "taishin"}
_CANCELLED_EXCLUDED_STAGE_TYPES = frozenset({"deposit", "first", "second"})


@dataclass(frozen=True)
class MonthlyAccountingItem:
    case_no: str
    client_name: str
    identity: str
    direction: str
    label: str
    party: str
    due_date: str | None
    expected_ntd: int
    actual_ntd: int
    noncash_ntd: int
    remaining_ntd: int
    payout_account: PayoutAccount | None = None
    staff_id: int | None = None
    staff_union_no: str | None = None


@dataclass(frozen=True)
class AccountingRecognition:
    identity: str
    cases: tuple[str,...]
    action: str
    amount_ntd: int
    confirmed_on: str


@dataclass(frozen=True)
class MonthlyAccountingRow:
    month: str
    expected_in_ntd: int
    received_ntd: int
    remaining_in_ntd: int
    expected_out_ntd: int
    paid_ntd: int
    remaining_out_ntd: int
    cash_in_ntd: int | None
    cash_out_ntd: int | None
    items: tuple[MonthlyAccountingItem, ...]
    bank_facts: tuple[AccountingBankFact, ...]
    other_in_ntd: int = 0
    other_out_ntd: int = 0
    cash_by_flow: dict[str, int] | None = None
    sinopac_out_ntd: int = 0
    taishin_out_ntd: int = 0
    forecast_items: tuple[MonthlyAccountingItem, ...] = ()


@dataclass(frozen=True)
class MonthlyAccountingReport:
    start_month: str
    end_month: str
    category: str
    as_of: str
    rows: tuple[MonthlyAccountingRow, ...]
    excluded_cases: tuple[str, ...]
    undated_item_count: int
    cash_unavailable_reason: str | None = None
    recognitions: tuple[AccountingRecognition,...] = ()
    recognition_unavailable_reason: str | None = None
    undated_payable_ntd: int = 0
    undated_items: tuple[MonthlyAccountingItem, ...] = ()
    prior_overdue_receivable_count: int = 0
    prior_overdue_receivable_ntd: int = 0
    earliest_prior_overdue_month: str | None = None


@dataclass(frozen=True)
class ReceivableAccountingList:
    due_month: str | None
    category: str
    items: tuple[MonthlyAccountingItem, ...]
    undated_count: int


class MonthlyAccountingSource(Protocol):
    def case_categories(self) -> dict[str, str]: ...
    def bank_facts(self, start: date, end: date) -> tuple[AccountingBankFact, ...]: ...
    def historical_markers(self) -> tuple[str, ...]: ...
    def reporting_cases(self, start: date, end: date) -> tuple[str, ...]: ...
    def prior_receivable_cases(self, before: date) -> tuple[str, ...]: ...
    def recognitions(self, start: date, end: date) -> tuple[AccountingRecognition,...]: ...


class MonthlyAccountingUnavailable(ValueError):
    """The source cannot attribute a bank amount without inventing a split."""


def month_start(value: str) -> date:
    try:
        result = date.fromisoformat(value + "-01")
    except ValueError:
        raise ValueError("invalid_accounting_month") from None
    if result.strftime("%Y-%m") != value:
        raise ValueError("invalid_accounting_month")
    return result


def _uses_ordinary_forecast_timing(case: CaseAccounting, category: str) -> bool:
    return not case.full_subsidy and not case.scheme_conflict and (
        case.subsidy_ntd == 0
        or (category == "non_citizen" and case.subsidy_ntd is None)
        or case.scheme == "advance"
    )


def _settled_staff_payout_account(
    case: CaseAccounting, item: StaffAccountingItem,
) -> PayoutAccount | None:
    # Bank evidence describes the paid obligation, not another open balance.
    if not item.settled or item.actual_ntd <= 0 or item.remaining_ntd != 0:
        return None
    payouts = tuple(
        txn for txn in case.transactions
        if isinstance(txn, StaffAccountingTransaction) and txn.item_identity == item.identity
    )
    if any(
        txn.kind != "payout" or txn.amount_ntd <= 0
        or txn.bank_amount_ntd is None or txn.bank_amount_ntd <= 0
        for txn in payouts
    ) or sum(txn.amount_ntd for txn in payouts) != item.actual_ntd:
        return None
    banks = {txn.bank for txn in payouts}
    if banks == {"sinopac"}:
        return "sinopac"
    if banks == {"taishin"}:
        return "taishin"
    return None


def _project_items(
    case: CaseAccounting, item: FundingItem, *, category: str, advance_route_verified: bool = False, historically_marked: bool = False,
) -> tuple[MonthlyAccountingItem, ...]:
    case_no, client_name = case.case_no, case.client_name
    account: PayoutAccount | None = None
    if item.direction == "payable" and isinstance(item, StaffAccountingItem):
        # The reporting rows must reconcile to the unchanged formal obligation.
        portions = item.funding_portions
        projected = []
        for portion in portions:
            account = _PAYOUT_ACCOUNT.get(portion.funding_kind)
            settled, remaining = portion.settled_ntd, portion.remaining_ntd
            if account is None or settled is None or remaining is None or min(settled, remaining) < 0:
                break
            other = portion.amount_ntd - settled - remaining
            if other < 0:
                break
            projected.append(MonthlyAccountingItem(
                case_no, client_name, f"{item.identity}:portion:{portion.funding_kind}", item.direction,
                f"{item.label}・{'補助段' if account == 'taishin' else '自付段'}", item.party,
                portion.due_date.isoformat() if portion.due_date is not None else None,
                portion.amount_ntd, settled, other, remaining, account, item.staff_id, item.staff_union_no,
            ))
        # The marker settles the parent noncash without mutating the original
        # funding portions. Preserve their original cohort dates only if
        # each unpaid balance is covered and the resulting split reconciles.
        if (
            historically_marked and item.root_settled_ntd > 0 and item.remaining_ntd == 0
            and sum(row.remaining_ntd for row in projected) == item.root_settled_ntd
        ):
            projected = [
                replace(row, noncash_ntd=row.noncash_ntd + row.remaining_ntd, remaining_ntd=0)
                for row in projected
            ]
        if (
            portions and len(projected) == len(portions)
            and len({row.identity for row in projected}) == len(portions)
            and sum(row.expected_ntd for row in projected) == item.expected_ntd
            and sum(row.actual_ntd for row in projected) == item.actual_ntd
            and sum(row.noncash_ntd for row in projected) == item.noncash_ntd
            and sum(row.remaining_ntd for row in projected) == item.remaining_ntd
        ):
            return tuple(
                row for row in projected
                if row.expected_ntd or row.actual_ntd or row.noncash_ntd or row.remaining_ntd
            )
        # A positive-subsidy advance plan is not itself proof of a bank route.
        # Preserve the existing self-pay fallback, but never use it for a partial split.
        legacy_self_pay = not case.full_subsidy and not case.scheme_conflict and (
            case.subsidy_ntd == 0 or (category == "non_citizen" and case.subsidy_ntd is None)
        )
        account = "sinopac" if not portions and (legacy_self_pay or advance_route_verified) else None
        if account is None and portions:
            positive_kinds = {
                portion.funding_kind
                for portion in portions
                if portion.amount_ntd > 0
            }
            if len(positive_kinds) == 1:
                account = _PAYOUT_ACCOUNT.get(next(iter(positive_kinds)))
        if account is None and not portions:
            account = _settled_staff_payout_account(case, item)
        if account is None and not portions and not case.scheme_conflict:
            if case.full_subsidy and case.scheme == "split":
                account = "taishin"
            elif not case.full_subsidy and case.scheme == "direct":
                account = "sinopac"
    elif item.direction == "payable" and isinstance(item, ClientAccountingItem):
        if item.obligation_type == "subsidy_return":
            account = "taishin"
        elif item.obligation_type == "refund":
            account = "sinopac"
    return (MonthlyAccountingItem(
        case_no, client_name, item.identity, item.direction, item.label, item.party, item.due_date,
        item.expected_ntd, item.actual_ntd, item.noncash_ntd, item.remaining_ntd, account,
        item.staff_id if isinstance(item, StaffAccountingItem) else None,
        item.staff_union_no if isinstance(item, StaffAccountingItem) else None,
    ),)


class MonthlyAccountingQuery:
    def __init__(
        self,
        source: MonthlyAccountingSource,
        case_query,
        *,
        monthly_case_query=None,
        advance_route=None,
        monthly_cases_batch=None,
        advance_route_batch=None,
        payroll_estimates_batch=None,
    ):
        self.source, self.case_query = source, case_query
        self.monthly_case_query = monthly_case_query
        self.advance_route = advance_route
        self.monthly_cases_batch = monthly_cases_batch
        self.advance_route_batch = advance_route_batch
        self.payroll_estimates_batch = payroll_estimates_batch

    def _items(self, start: date, end: date, category: str, *, prior_before: date | None = None, include_forecasts: bool = False):
        if category not in {"all", "subsidy", "non_citizen"}:
            raise ValueError("invalid_accounting_category")
        categories = self.source.case_categories()
        excluded = frozenset(self.source.historical_markers())
        cancelled_getter = getattr(self.source, "cancelled_cases", None)
        cancelled_cases = frozenset(cancelled_getter()) if callable(cancelled_getter) else frozenset()
        in_category = {case for case, group in categories.items() if category == "all" or category == group}
        selected = in_category - excluded
        dated, undated, prior, forecasts = [], [], [], []
        # Historical formal payables are a monthly-report exception, not a receivables source.
        current_cases = (in_category if include_forecasts else selected) & set(self.source.reporting_cases(start, end))
        prior_cases = selected & set(self.source.prior_receivable_cases(prior_before)) if prior_before else set()
        forecast_loader = getattr(self.source, "in_service_forecast_ends", None) if include_forecasts else None
        forecast_ends: dict[str, date] = forecast_loader(start, end) if callable(forecast_loader) else {}
        estimate_payroll = getattr(self.source, "in_service_payroll_estimate", None) if forecast_ends else None
        estimate_payroll_batch = (
            self.payroll_estimates_batch
            if self.payroll_estimates_batch is not None
            else getattr(self.source, "in_service_payroll_estimates_batch", None)
        ) if forecast_ends else None
        end_date = date(end.year, end.month, calendar.monthrange(end.year, end.month)[1])
        case_query = self.case_query
        if include_forecasts and self.monthly_case_query is not None:
            case_query = self.monthly_case_query
        target_cases = tuple(sorted(current_cases | prior_cases | (selected & forecast_ends.keys())))
        preloaded_cases: dict[str, CaseAccounting] | None = None
        if include_forecasts and self.monthly_cases_batch is not None and target_cases:
            preloaded_cases = self.monthly_cases_batch(target_cases)
        cases_by_no: dict[str, CaseAccounting] = {
            case_no: (preloaded_cases[case_no] if preloaded_cases is not None else case_query(case_no))
            for case_no in target_cases
        }

        advance_candidates: list[str] = []
        if include_forecasts:
            for case_no in target_cases:
                case = cases_by_no[case_no]
                if case.scheme != "advance" or (case.subsidy_ntd or 0) <= 0 or case.full_subsidy or case.scheme_conflict:
                    continue
                for item in case.staff_items:
                    if not getattr(item, "summary_included", True):
                        continue
                    if (
                        isinstance(item, StaffAccountingItem) and item.direction == "payable"
                        and not item.funding_portions
                        and (item.expected_ntd > 0 or item.actual_ntd > 0 or item.noncash_ntd > 0)
                        and item.due_date is not None and start <= date.fromisoformat(item.due_date) <= end_date
                    ):
                        advance_candidates.append(case_no)
                        break

        advance_routes: dict[str, bool] = {}
        if advance_candidates:
            if self.advance_route_batch is not None:
                advance_routes = {
                    case_no: verified is True
                    for case_no, verified in self.advance_route_batch(tuple(advance_candidates)).items()
                }
            elif self.advance_route is not None:
                advance_routes = {
                    case_no: self.advance_route(case_no) is True
                    for case_no in advance_candidates
                }

        pending_forecasts: list[tuple[str, CaseAccounting, date, date, int | None]] = []
        for case_no in target_cases:
            case = cases_by_no[case_no]
            is_excluded = case_no in excluded
            projected_collection = {row.identity: row for row in getattr(case, "customer_collection", ())}
            has_effective_staff = False
            for item in (*case.client_items, *case.staff_items):
                if not getattr(item, "summary_included", True):
                    continue
                if (
                    case_no in cancelled_cases
                    and isinstance(item, ClientAccountingItem)
                    and item.direction == "receivable"
                    and item.obligation_type in _CANCELLED_EXCLUDED_STAGE_TYPES
                ):
                    continue
                if isinstance(item, StaffAccountingItem) and item.direction == "payable":
                    has_effective_staff = True
                if is_excluded and item.direction != "payable":
                    continue
                if not include_forecasts and item.direction != "receivable":
                    continue
                advance = (
                    isinstance(item, StaffAccountingItem) and item.direction == "payable"
                    and not item.funding_portions
                    and (item.expected_ntd > 0 or item.actual_ntd > 0 or item.noncash_ntd > 0)
                    and case.scheme == "advance" and (case.subsidy_ntd or 0) > 0
                    and not case.full_subsidy and not case.scheme_conflict
                    and item.due_date is not None and start <= date.fromisoformat(item.due_date) <= end_date
                )
                for projected in _project_items(
                    case, item, category=categories[case_no],
                    advance_route_verified=advance and advance_routes.get(case_no, False),
                    historically_marked=is_excluded,
                ):
                    if item.direction == "receivable" and (amount := projected_collection.get(item.identity)) is not None:
                        projected = replace(projected, expected_ntd=amount.expected_ntd, remaining_ntd=amount.remaining_ntd)
                    if include_forecasts and (
                        projected.expected_ntd == 0
                        and projected.actual_ntd == 0
                        and projected.noncash_ntd == 0
                        and projected.remaining_ntd == 0
                    ):
                        continue
                    due = projected.due_date
                    if not is_excluded and prior_before and due is not None and projected.direction == "receivable" and projected.remaining_ntd > 0:
                        if date.fromisoformat(due) < prior_before:
                            prior.append(projected)
                    if case_no in current_cases:
                        (undated if due is None else dated).append(projected)
            if (
                case_no in selected
                and not has_effective_staff
                and case.scheme not in {"direct", "split"}
                and _uses_ordinary_forecast_timing(case, categories[case_no])
                and (service_end := forecast_ends.get(case_no)) is not None
            ):
                forecast_due = funding_due_date(service_end, directly_subsidized=False)
                if start <= forecast_due <= end_date:
                    # A customer charge is not payroll evidence. A confirmed zero
                    # staff-side amount is not missing and must not be substituted.
                    pending_forecasts.append((case_no, case, service_end, forecast_due, case.staff_receivable_ntd))

        estimated_by_case: dict[str, int | None] = {}
        forecast_needed = {
            case_no: service_end
            for case_no, _case, service_end, _due, amount in pending_forecasts
            if amount is None
        }
        if forecast_needed:
            if callable(estimate_payroll_batch):
                estimated_by_case = estimate_payroll_batch(forecast_needed)
            elif callable(estimate_payroll):
                estimated_by_case = {
                    case_no: estimate_payroll(case_no, service_end)
                    for case_no, service_end in forecast_needed.items()
                }

        for case_no, case, _service_end, forecast_due, forecast_amount in pending_forecasts:
            if forecast_amount is None:
                forecast_amount = estimated_by_case.get(case_no)
            if forecast_amount is None or forecast_amount <= 0:
                continue
            # An estimate is not an obligation or an executable bank route.
            forecasts.append(MonthlyAccountingItem(
                case_no=case_no,
                client_name=case.client_name,
                identity=f"forecast-staff:{case_no}",
                direction="payable",
                label="月嫂付款（預估）",
                party="月嫂（預估）",
                due_date=forecast_due.isoformat(),
                expected_ntd=forecast_amount,
                actual_ntd=0,
                noncash_ntd=0,
                remaining_ntd=forecast_amount,
            ))
        return selected, excluded, dated, undated, prior, forecasts

    def receivables(self, due_month: str | None, category: str, *, undated_only: bool = False):
        month = month_start(due_month) if due_month else None
        _, _, dated, undated, _, _ = self._items(month or _MYSQL_MIN_DATE, month or date(9999, 12, 1), category)
        rows = undated if undated_only else [item for item in dated if not due_month or item.due_date[:7] == due_month]
        return ReceivableAccountingList(due_month, category,
            tuple(sorted((item for item in rows if item.direction == "receivable"), key=lambda item: (item.due_date or "", item.case_no, item.identity))),
            sum(item.direction == "receivable" for item in undated))

    def query(self, start_month: str, end_month: str, category: str, *, today: date | None = None):
        start, end = month_start(start_month), month_start(end_month)
        if start > end or category not in {"all", "subsidy", "non_citizen"}:
            raise ValueError("invalid_accounting_range")
        today = today or datetime.now(TAIPEI_TIME_ZONE).date()
        selected, excluded, items, undated, prior, forecasts = self._items(
            start, end, category, prior_before=min(start, today), include_forecasts=True,
        )
        banks = []
        seen: set[str] = set()
        mixed_cash_months: set[str] = set()
        for bank in self.source.bank_facts(start, end):
            if bank.identity in seen:
                raise MonthlyAccountingUnavailable("duplicate_accounting_bank_identity")
            seen.add(bank.identity)
            if date.fromisoformat(bank.occurred_on) > today:
                continue
            matching = set(bank.cases) & selected
            if not matching:
                continue
            # A bank amount is counted once. Never fabricate a per-case split.
            if set(bank.cases) - selected:
                mixed_cash_months.add(bank.occurred_on[:7])
                continue
            banks.append(bank)
        recognitions = []
        mixed_recognition_months: set[str] = set()
        for event in self.source.recognitions(start,end):
            if date.fromisoformat(event.confirmed_on)>today or not set(event.cases)&selected:
                continue
            if set(event.cases)-selected:
                mixed_recognition_months.add(event.confirmed_on[:7])
                continue
            recognitions.append(event)
        recognitions = [event for event in recognitions if event.confirmed_on[:7] not in mixed_recognition_months]
        months, current = [], start
        while current <= end:
            key = current.strftime("%Y-%m")
            cohort = tuple(item for item in items if item.due_date[:7] == key)
            cash_unavailable = key in mixed_cash_months
            cash = () if cash_unavailable else tuple(bank for bank in banks if bank.occurred_on[:7] == key)
            incoming = tuple(item for item in cohort if item.direction == "receivable")
            outgoing = tuple(item for item in cohort if item.direction == "payable")
            months.append(MonthlyAccountingRow(key,
                sum(i.expected_ntd for i in incoming), sum(i.actual_ntd for i in incoming),
                sum(i.remaining_ntd for i in incoming),
                sum(i.expected_ntd for i in outgoing), sum(i.actual_ntd for i in outgoing),
                sum(i.remaining_ntd for i in outgoing),
                None if cash_unavailable else sum(b.amount_ntd for b in cash if b.direction == "in"),
                None if cash_unavailable else sum(b.amount_ntd for b in cash if b.direction == "out"), cohort, cash,
                sum(i.noncash_ntd for i in incoming), sum(i.noncash_ntd for i in outgoing),
                None if cash_unavailable or any(bank.cash_flow is None for bank in cash) else
                {flow: sum(
                    bank.amount_ntd if (bank.direction == "in") == (flow in {"C", "G"}) else -bank.amount_ntd
                    for bank in cash if bank.cash_flow == flow
                ) for flow in ("C", "G", "PS", "PT", "RS", "RT")},
                sinopac_out_ntd=sum(item.remaining_ntd for item in outgoing if item.payout_account == "sinopac"),
                taishin_out_ntd=sum(item.remaining_ntd for item in outgoing if item.payout_account == "taishin"),
                forecast_items=tuple(item for item in forecasts if item.due_date[:7] == key)))
            if current == end:
                break
            current = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
        undated_payables = tuple(item for item in undated if item.direction == "payable" and item.remaining_ntd > 0)
        return MonthlyAccountingReport(start_month, end_month, category, today.isoformat(), tuple(months),
            tuple(sorted(excluded)), len(undated_payables),
            "mixed_accounting_bank_scope" if mixed_cash_months else None, tuple(recognitions),
            "mixed_accounting_recognition_scope" if mixed_recognition_months else None,
            undated_payable_ntd=sum(item.remaining_ntd for item in undated_payables),
            undated_items=undated_payables,
            prior_overdue_receivable_count=len(prior),
            prior_overdue_receivable_ntd=sum(item.remaining_ntd for item in prior),
            earliest_prior_overdue_month=min((item.due_date[:7] for item in prior if item.due_date is not None), default=None),
        )
