"""Report only committed bank sources; do not expose statement payloads or accounts."""
import calendar
from datetime import date, datetime
from shared_kernel.clock import TAIPEI_TIME_ZONE
from domains.client_finance.obligation_planning import cancellation_fee_collected

from infrastructure.mysql.accounting_due_date import effective_end_date_sql
from infrastructure.mysql.case_category_query import CASE_CATEGORY_SQL
from subsystems.finance_import.query import BANK_CASE_PROOFS_SQL
from infrastructure.mysql.finance_import_repository import _integer_bank_amount
from subsystems.finance_import.monthly_accounting import AccountingBankFact
from subsystems.finance_import.monthly_accounting import MonthlyAccountingUnavailable
from subsystems.finance_import.monthly_accounting import AccountingRecognition


_CANCELLED_ORDER_STATUSES_SQL = "('訂單取消','成立後未服務','歷史訂單－已取消')"
_STAGE_OBLIGATION_TYPES_SQL = "('deposit','first','second')"


_CASH_FACT_COLUMNS = """b.id,b.transaction_date,b.direction,b.credit,b.debit,b.format_id,p.case_no,
 EXISTS(SELECT 1 FROM client_ledger_entries e WHERE e.finance_import_row_id=b.id AND e.entry_type='receipt') receipt_proof,
 EXISTS(SELECT 1 FROM client_ledger_entries e WHERE e.finance_import_row_id=b.id AND e.entry_type='refund') refund_proof,
 EXISTS(SELECT 1 FROM client_ledger_entries e WHERE e.finance_import_row_id=b.id AND e.entry_type IN ('subsidy_return','subsidy_advance')) subsidy_return_proof,
 EXISTS(SELECT 1 FROM staff_payout_events e WHERE e.finance_import_row_id=b.id) staff_proof,
 (EXISTS(SELECT 1 FROM government_subsidy_transactions t WHERE t.finance_import_row_id=b.id AND t.transaction_status='succeeded')
 OR EXISTS(SELECT 1 FROM government_subsidy_period_entries e WHERE e.finance_import_row_id=b.id)) government_proof
"""

def _reversal_proof_sql(predicates: str, alias: str) -> str:
    return (
        "EXISTS(SELECT 1 FROM client_ledger_entries e JOIN client_ledger_entries original "
        "ON original.id=e.reversal_of_entry_id AND original.case_no=e.case_no "
        "WHERE e.finance_import_row_id=b.id "
        "AND (original.finance_import_row_id IS NULL OR original.finance_import_row_id<>b.id) "
        f"AND ({predicates})) {alias}"
    )


_MONTHLY_REVERSAL_COLUMNS = ", " + ", ".join((
    _reversal_proof_sql("e.entry_type='reversal' AND original.entry_type='receipt'", "receipt_reversal_proof"),
    _reversal_proof_sql("e.entry_type='refund_reversal' AND original.entry_type='refund'", "refund_reversal_proof"),
    _reversal_proof_sql(
        "(e.entry_type='subsidy_return_reversal' AND original.entry_type='subsidy_return') OR "
        "(e.entry_type='subsidy_advance_reversal' AND original.entry_type='subsidy_advance')",
        "subsidy_return_reversal_proof",
    ),
))


def _cash_flow(row, *, allow_reversals=False):
    bank = row.get("format_id") if row.get("format_id") in {"sinopac", "taishin"} else None
    proofs = [(name, False) for name in ("receipt", "refund", "subsidy_return", "staff", "government") if row.get(name + "_proof")]
    if allow_reversals:
        proofs.extend((name, True) for name in ("receipt", "refund", "subsidy_return") if row.get(name + "_reversal_proof"))
    if bank is None or len(proofs) != 1:
        return bank, None
    owner, reversed_payment = proofs[0]
    incoming = row["direction"] == "incoming"
    flow = {("sinopac", True, "receipt"): "C", ("taishin", True, "government"): "G",
            ("sinopac", False, "staff"): "PS", ("taishin", False, "staff"): "PT",
            ("sinopac", False, "refund"): "RS", ("taishin", False, "subsidy_return"): "RT"}
    return bank, flow.get((bank, incoming != reversed_payment, owner))


def _cancellation_fee_recognitions(rows, start, end):
    events = []
    last = None
    net_cash = collected = 0
    for row in rows:
        settlement_id = row["settlement_id"]
        cases = (row["case_no"],)
        fee = int(row["fee_ntd"])
        service_due = int(row["service_due_ntd"])
        if settlement_id != last:
            last = settlement_id
            net_cash = int(row["net_received_ntd"])
            collected = cancellation_fee_collected(fee, service_due, net_cash)
            processed_on = date.fromisoformat(row["processed_on"])
            if collected and start <= processed_on <= end:
                events.append(AccountingRecognition(f"cancellation-fee:{settlement_id}", cases,
                    "cancellation_fee_revenue", collected, processed_on.isoformat()))
        if row["entry_id"] is None:
            continue
        processed_on = datetime.fromtimestamp(int(row["entry_epoch"]), TAIPEI_TIME_ZONE).date()
        net_cash += int(row["cash_delta"])
        next_collected = cancellation_fee_collected(fee, service_due, net_cash)
        delta = next_collected - collected
        collected = next_collected
        if delta and start <= processed_on <= end:
            events.append(AccountingRecognition(f"cancellation-fee:{settlement_id}:{row['entry_id']}", cases,
                "cancellation_fee_revenue" if delta > 0 else "cancellation_fee_reversal",
                abs(delta), processed_on.isoformat()))
    return tuple(events)


class MySqlMonthlyAccountingSource:
    def __init__(self, connection):
        self.connection = connection

    def case_categories(self):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT o.case_no," + CASE_CATEGORY_SQL + " AS category FROM orders o JOIN clients c ON c.id=o.client_id ORDER BY o.case_no")
            return {row["case_no"]: row["category"] for row in cursor.fetchall()}

    def historical_markers(self):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT case_no FROM finance_case_accounting_markers ORDER BY case_no")
            return tuple(row["case_no"] for row in cursor.fetchall())

    def recognitions(self,start,end):
        from infrastructure.mysql.client_payments_query_repository import CANCELLATION_ALLOCATED_CASH_SQL, CANCELLATION_CASH_JOIN

        end_date=date(end.year,end.month,calendar.monthrange(end.year,end.month)[1])
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT CONCAT('client:',id) identity,case_no,action,amount_ntd,confirmed_on FROM client_finance_noncash_events WHERE confirmed_on BETWEEN %s AND %s "
                "UNION ALL SELECT CONCAT('staff:',n.id),o.case_no,n.action,n.amount_ntd,n.confirmed_on FROM staff_recovery_noncash_events n "
                "JOIN staff_overpayment_recoveries r ON r.recovery_identity=n.recovery_identity JOIN staff_obligations o ON JSON_CONTAINS(r.source_obligation_identities,JSON_QUOTE(o.obligation_identity)) "
                "WHERE n.confirmed_on BETWEEN %s AND %s UNION ALL SELECT CONCAT('government:',op.id),COALESCE(b.case_no,m.case_no),op.action,op.amount_ntd,op.confirmed_on "
                "FROM government_subsidy_period_operations op JOIN government_subsidy_period_balances b ON b.balance_identity=op.balance_identity "
                "JOIN government_subsidy_period_members m ON m.receipt_id=b.root_receipt_id WHERE op.action='loss' AND op.confirmed_on BETWEEN %s AND %s "
                "ORDER BY confirmed_on,identity,case_no",(start,end_date,start,end_date,start,end_date))
            grouped={}
            for row in cursor.fetchall():
                grouped.setdefault(row['identity'],{'row':row,'cases':set()})['cases'].add(row['case_no'])
            cursor.execute(
                "SELECT receipt.id AS settlement_id,receipt.case_no, "
                "JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.processed_on')) AS processed_on, "
                "JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.fee_ntd') AS fee_ntd, "
                "JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.service_due_ntd') AS service_due_ntd, "
                "JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.net_received_ntd') AS net_received_ntd, "
                "entry.id AS entry_id, UNIX_TIMESTAMP(entry.created_at) AS entry_epoch, SUM(entry.cash_delta) AS cash_delta "
                "FROM client_finance_apply_receipts receipt "
                f"LEFT JOIN ({CANCELLATION_ALLOCATED_CASH_SQL}) entry ON {CANCELLATION_CASH_JOIN} "
                "WHERE JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.fee_ntd') > 0 "
                "AND JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.cancellation_settlement.processed_on')) <= %s "
                "GROUP BY receipt.id,entry.id,entry.created_at "
                "ORDER BY receipt.id,entry.id",
                (end_date.isoformat(),),
            )
            fees = _cancellation_fee_recognitions(cursor.fetchall(), start, end_date)
        return (*tuple(AccountingRecognition(identity,tuple(sorted(value['cases'])),value['row']['action'],int(value['row']['amount_ntd']),str(value['row']['confirmed_on'])) for identity,value in grouped.items()), *fees)

    def cancelled_cases(self) -> frozenset[str]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT case_no FROM orders WHERE status IN {_CANCELLED_ORDER_STATUSES_SQL}"
            )
            return frozenset(row["case_no"] for row in cursor.fetchall())

    def reporting_cases(self, start: date, end: date):
        end_date = date(end.year, end.month, calendar.monthrange(end.year, end.month)[1])
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.case_no FROM client_obligations c "
                "JOIN orders ord ON ord.case_no=c.case_no "
                "WHERE c.status<>'cancelled' "
                "AND (c.due_date BETWEEN %s AND %s OR c.due_date IS NULL) "
                f"AND NOT (ord.status IN {_CANCELLED_ORDER_STATUSES_SQL} "
                "AND c.direction='receivable_from_client' "
                f"AND c.obligation_type IN {_STAGE_OBLIGATION_TYPES_SQL}) "
                "UNION SELECT case_no FROM staff_obligations WHERE status<>'cancelled' "
                "AND (due_date BETWEEN %s AND %s OR due_date IS NULL) "
                "UNION SELECT o.case_no FROM staff_obligation_installments part "
                "JOIN staff_obligations o ON o.obligation_identity=part.obligation_identity "
                "WHERE o.status<>'cancelled' AND part.amount_ntd>0 "
                "AND (part.due_date BETWEEN %s AND %s OR part.due_date IS NULL) "
                "UNION SELECT case_no FROM client_over_refund_recoveries WHERE status<>'cancelled' "
                "UNION SELECT o.case_no FROM staff_overpayment_recoveries r JOIN staff_obligations o ON JSON_CONTAINS(r.source_obligation_identities,JSON_QUOTE(o.obligation_identity))",
                (start, end_date, start, end_date, start, end_date))
            return tuple(row["case_no"] for row in cursor.fetchall())

    def in_service_forecast_ends(self, start: date, end: date) -> dict[str, date]:
        # Self-pay and advance estimates use the next month's 15th.
        mysql_minimum = date(1000, 1, 1)
        if end <= mysql_minimum:
            return {}
        start = max(start, mysql_minimum)
        first = date(start.year - (start.month == 1), 12 if start.month == 1 else start.month - 1, 1)
        last_year, last_month = end.year - (end.month == 1), 12 if end.month == 1 else end.month - 1
        last = date(last_year, last_month, calendar.monthrange(last_year, last_month)[1])
        first = max(first, mysql_minimum)
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT candidate.case_no,candidate.service_end FROM ("
                f"SELECT o.case_no,{effective_end_date_sql()} AS service_end "
                "FROM orders o WHERE o.status IN ('訂單成立','服務中') "
                "AND NOT EXISTS (SELECT 1 FROM staff_obligations s "
                "WHERE s.case_no=o.case_no AND s.status<>'cancelled')"
                ") candidate WHERE candidate.service_end BETWEEN %s AND %s",
                (first, last),
            )
            result: dict[str, date] = {}
            for row in cursor.fetchall():
                raw = row["service_end"]
                if isinstance(raw, datetime):
                    raw = raw.date()
                elif isinstance(raw, str):
                    raw = date.fromisoformat(raw)
                if isinstance(raw, date):
                    result[str(row["case_no"])] = raw
            return result

    def in_service_payroll_estimate(self, case_no: str, service_end: date) -> int | None:
        """Read a confirmed regular service basis; never substitute the client charge."""
        from decimal import Decimal, InvalidOperation

        from domains.payroll.estimate import estimate_service_pay
        from infrastructure.mysql.order_terms_read_model import load_client_pricing_charge_days, select_order
        from infrastructure.mysql.pricing_configuration_repository import load_case_pricing, payroll_tiers
        from shared_kernel.money import MoneyNTD

        try:
            with self.connection.cursor() as cursor:
                order = select_order(cursor, case_no, lock=False)
                if (
                    order["status"] not in ("訂單成立", "服務中")
                    or order["effective_end_date"] != service_end
                    or type(days := order["service_days"]) is not int or days <= 0
                    or order["floor_fee"] is None or order["service_hours_per_day"] is None
                ):
                    return None
                daily_hours = Decimal(str(order["service_hours_per_day"]))
                floor = Decimal(str(order["floor_fee"]))
                if (
                    not daily_hours.is_finite() or not 0 < daily_hours <= 24
                    or not floor.is_finite() or floor < 0 or floor != floor.to_integral_value()
                ):
                    return None
                pricing = load_case_pricing(cursor, order)
                if pricing is None or (rate := payroll_tiers(pricing)).directly_subsidized:
                    return None
                # Adjusted or already formal cases are not this simple estimate.
                cursor.execute(
                    "SELECT EXISTS(SELECT 1 FROM staff_obligations "
                    "WHERE case_no=%s AND status<>'cancelled') formal "
                    ",EXISTS(SELECT 1 FROM payroll_adjustment_events WHERE case_no=%s) adjusted",
                    (case_no, case_no),
                )
                state = cursor.fetchone()
                if state is None or state["formal"] or state["adjusted"]:
                    return None
                schedule = load_client_pricing_charge_days(cursor, order, lock=False, allow_planned=False)
                if (
                    len(schedule) != days
                    or len({day.service_date for day in schedule}) != days
                    or max(day.service_date for day in schedule) != service_end
                    or any(day.hours(daily_hours) != daily_hours or day.is_double_pay or day.holiday_hours
                           or day.holiday_hour_segments for day in schedule)
                ):
                    return None
                return estimate_service_pay(rate, days, daily_hours, MoneyNTD(int(floor)), service_end).total.amount
        except (InvalidOperation, ValueError):
            return None

    def in_service_payroll_estimates_batch(
        self,
        forecast_ends: dict[str, date],
        *,
        preloaded_pricing: dict[str, object] | None = None,
    ) -> dict[str, int | None]:
        """Batch-compute confirmed regular service estimates without per-case N+1 SQL."""
        from decimal import Decimal, InvalidOperation

        from domains.payroll.estimate import estimate_service_pay
        from infrastructure.mysql.order_terms_read_model import client_pricing_charge_days_from_batch
        from infrastructure.mysql.pricing_configuration_repository import (
            load_case_list_pricing_facts,
            payroll_tiers,
        )
        from shared_kernel.money import MoneyNTD

        if not forecast_ends:
            return {}
        if preloaded_pricing is None and len(forecast_ends) == 1:
            case_no, service_end = next(iter(forecast_ends.items()))
            return {case_no: self.in_service_payroll_estimate(case_no, service_end)}

        case_nos = tuple(forecast_ends.keys())
        pricing_sources: dict[str, object] = {}
        missing: list[str] = []
        for case_no in case_nos:
            if preloaded_pricing is not None and case_no in preloaded_pricing:
                pricing_sources[case_no] = preloaded_pricing[case_no]
            else:
                missing.append(case_no)
        if missing:
            for offset in range(0, len(missing), 200):
                chunk = tuple(missing[offset:offset + 200])
                pricing_sources.update(load_case_list_pricing_facts(self.connection, chunk))

        blocked_cases: set[str] = set()
        with self.connection.cursor() as cursor:
            for offset in range(0, len(case_nos), 200):
                chunk = case_nos[offset:offset + 200]
                marks = ",".join("%s" for _ in chunk)
                cursor.execute(
                    f"SELECT case_no FROM staff_obligations WHERE case_no IN ({marks}) AND status<>'cancelled' "
                    f"UNION SELECT case_no FROM payroll_adjustment_events WHERE case_no IN ({marks})",
                    chunk + chunk,
                )
                blocked_cases.update(str(row["case_no"]) for row in cursor.fetchall())

        results: dict[str, int | None] = {}
        for case_no, service_end in forecast_ends.items():
            if case_no in blocked_cases:
                results[case_no] = None
                continue
            source_facts = pricing_sources.get(case_no)
            if source_facts is None or getattr(source_facts, "service", None) is None:
                results[case_no] = None
                continue
            try:
                order = source_facts.order
                if (
                    order["status"] not in ("訂單成立", "服務中")
                    or order["effective_end_date"] != service_end
                    or type(days := order["service_days"]) is not int or days <= 0
                    or order["floor_fee"] is None or order["service_hours_per_day"] is None
                ):
                    results[case_no] = None
                    continue
                daily_hours = Decimal(str(order["service_hours_per_day"]))
                floor = Decimal(str(order["floor_fee"]))
                if (
                    not daily_hours.is_finite() or not 0 < daily_hours <= 24
                    or not floor.is_finite() or floor < 0 or floor != floor.to_integral_value()
                ):
                    results[case_no] = None
                    continue
                pricing = source_facts.pricing()
                if pricing is None or (rate := payroll_tiers(pricing)).directly_subsidized:
                    results[case_no] = None
                    continue
                schedule = client_pricing_charge_days_from_batch(order, source_facts.service, allow_planned=False)
                if (
                    len(schedule) != days
                    or len({day.service_date for day in schedule}) != days
                    or max(day.service_date for day in schedule) != service_end
                    or any(
                        day.hours(daily_hours) != daily_hours
                        or day.is_double_pay
                        or day.holiday_hours
                        or day.holiday_hour_segments
                        for day in schedule
                    )
                ):
                    results[case_no] = None
                    continue
                results[case_no] = estimate_service_pay(
                    rate, days, daily_hours, MoneyNTD(int(floor)), service_end
                ).total.amount
            except (InvalidOperation, ValueError, LookupError):
                results[case_no] = None
        return results

    def prior_receivable_cases(self, before: date) -> tuple[str, ...]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT c.case_no FROM client_obligations c "
                "JOIN orders ord ON ord.case_no=c.case_no "
                "WHERE c.status='open' "
                "AND c.direction='receivable_from_client' AND c.due_date<%s "
                f"AND NOT (ord.status IN {_CANCELLED_ORDER_STATUSES_SQL} "
                f"AND c.obligation_type IN {_STAGE_OBLIGATION_TYPES_SQL}) "
                "ORDER BY c.case_no",
                (before,),
            )
            return tuple(row["case_no"] for row in cursor.fetchall())

    def bank_facts(self, start: date, end: date):
        end_date = date(end.year, end.month, calendar.monthrange(end.year, end.month)[1])
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT " + _CASH_FACT_COLUMNS + _MONTHLY_REVERSAL_COLUMNS + " FROM finance_import_rows b JOIN (" + BANK_CASE_PROOFS_SQL + ") p ON p.row_id=b.id "
                "WHERE b.transaction_date BETWEEN %s AND %s "
                "ORDER BY b.id,p.case_no", (start, end_date))
            rows = cursor.fetchall()
        return self._facts(rows, allow_reversals=True)

    def case_bank_facts(self, case_no):
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT " + _CASH_FACT_COLUMNS + " FROM finance_import_rows b JOIN (" + BANK_CASE_PROOFS_SQL + ") p ON p.row_id=b.id "
                "WHERE b.id IN (SELECT q.row_id FROM (" + BANK_CASE_PROOFS_SQL + ") q WHERE q.case_no=%s) "
                "ORDER BY b.id,p.case_no", (case_no,))
            return self._facts(cursor.fetchall())

    def case_bank_facts_batch(self, case_nos: tuple[str, ...]) -> dict[str, tuple[AccountingBankFact, ...]]:
        unique_cases = tuple(dict.fromkeys(case_nos))
        if not unique_cases:
            return {}
        grouped: dict[str, list[AccountingBankFact]] = {case_no: [] for case_no in unique_cases}
        with self.connection.cursor() as cursor:
            for offset in range(0, len(unique_cases), 200):
                chunk = unique_cases[offset:offset + 200]
                chunk_set = set(chunk)
                marks = ",".join("%s" for _ in chunk)
                cursor.execute(
                    "SELECT " + _CASH_FACT_COLUMNS + " FROM finance_import_rows b JOIN (" + BANK_CASE_PROOFS_SQL + ") p ON p.row_id=b.id "
                    "WHERE b.id IN (SELECT q.row_id FROM (" + BANK_CASE_PROOFS_SQL + f") q WHERE q.case_no IN ({marks})) "
                    "ORDER BY b.id,p.case_no",
                    chunk,
                )
                for fact in self._facts(cursor.fetchall()):
                    for case_no in fact.cases:
                        if case_no in chunk_set:
                            grouped[case_no].append(fact)
        return {case_no: tuple(facts) for case_no, facts in grouped.items()}

    @staticmethod
    def _facts(rows, *, allow_reversals=False):
        grouped = {}
        for row in rows:
            if row["direction"] not in {"incoming", "outgoing"} or row["transaction_date"] is None:
                raise MonthlyAccountingUnavailable("accounting_bank_source_incomplete")
            grouped.setdefault(row["id"], {"row": row, "cases": set()})["cases"].add(row["case_no"])
        return tuple(AccountingBankFact(f"bank:{identity}", str(entry["row"]["transaction_date"]),
            "in" if entry["row"]["direction"] == "incoming" else "out", _integer_bank_amount(entry["row"]["credit"], entry["row"]["debit"]),
            tuple(sorted(entry["cases"])), *_cash_flow(entry["row"], allow_reversals=allow_reversals)) for identity, entry in grouped.items())


def _unwrap_batch_value(value):
    if isinstance(value, (LookupError, ValueError)):
        raise value
    return value


def build_monthly_batch_loaders(connection, application, source: MySqlMonthlyAccountingSource):
    """Build request-scoped batch loaders to eliminate per-case N+1 SQL in monthly accounting."""
    from infrastructure.mysql.accounting_workspace_repository import query_reconciled_subsidy_evidence_batch
    from infrastructure.mysql.accounts_payable_export_sources import query_verified_unsplit_advance_bank_batch
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms_batch
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount_batch
    from infrastructure.mysql.pricing_configuration_repository import (
        load_case_list_pricing_facts,
        query_case_pricing_total_batch,
    )
    from infrastructure.mysql.staff_case_settlement_repository import query_staff_case_settlement_batch
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    pricing_facts_cache: dict[str, object] = {}
    loaded_cases_cache: dict[str, object] = {}
    evidences_cache: dict[str, object] = {}

    def monthly_cases_batch(case_nos: tuple[str, ...]) -> dict[str, object]:
        unique_cases = tuple(dict.fromkeys(case_nos))
        missing = tuple(case_no for case_no in unique_cases if case_no not in loaded_cases_cache)
        if not missing:
            return {case_no: loaded_cases_cache[case_no] for case_no in unique_cases}

        clients_map: dict[str, str] = {}
        markers_map: dict[str, object] = {}
        plan_arrangements_map: dict[str, object] = {}
        subsidies_map: dict[str, object] = {}
        staff_settlements_map: dict[str, object] = {}
        pricing_totals_map: dict[str, object] = {}
        payment_terms_map: dict[str, object] = {}
        evidences_map: dict[str, object] = {}

        for offset in range(0, len(missing), 200):
            chunk = missing[offset:offset + 200]
            marks = ",".join("%s" for _ in chunk)
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT o.case_no, c.name FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no IN ({marks})",
                    chunk,
                )
                for row in cursor.fetchall():
                    clients_map[str(row["case_no"])] = str(row["name"])
            markers_map.update(application.state.case_list_markers_batch(chunk))
            plan_arrangements_map.update(application.state.case_list_plan_arrangement_batch(chunk))
            subsidies_map.update(query_case_subsidy_amount_batch(connection, chunk))
            staff_settlements_map.update(query_staff_case_settlement_batch(connection, chunk))
            chunk_pricing = load_case_list_pricing_facts(connection, chunk)
            pricing_facts_cache.update(chunk_pricing)
            pricing_totals_map.update(query_case_pricing_total_batch(connection, chunk, preloaded=chunk_pricing))
            payment_terms_map.update(query_case_payment_terms_batch(connection, chunk, preloaded=chunk_pricing))
            chunk_evidences = query_reconciled_subsidy_evidence_batch(connection, chunk)
            evidences_map.update(chunk_evidences)
            evidences_cache.update(chunk_evidences)

        class _CachedWorkspaceState:
            def __init__(self, base_state):
                self._base = base_state
                self.connection = base_state.connection

            def case_client(self, case_no: str) -> str:
                if case_no in clients_map:
                    return clients_map[case_no]
                raise LookupError("accounting_case_not_found")

            def marker(self, case_no: str):
                if case_no in markers_map:
                    return _unwrap_batch_value(markers_map[case_no])
                return None

            def dismissed(self, _case_no: str, **_kwargs):
                # Monthly accounting never reads warning dismissals.
                return {}

            def arrangement(self, case_no: str):
                if case_no in plan_arrangements_map:
                    return _unwrap_batch_value(plan_arrangements_map[case_no])[1]
                return self._base.arrangement(case_no)

            def subsidy_plan(self, case_no: str):
                if case_no in plan_arrangements_map:
                    return _unwrap_batch_value(plan_arrangements_map[case_no])[0]
                return self._base.subsidy_plan(case_no)

        cached_state = _CachedWorkspaceState(application.state)

        def cached_payment_terms(case_no: str):
            if case_no in payment_terms_map:
                return _unwrap_batch_value(payment_terms_map[case_no])
            return application.payment_terms(case_no)

        def cached_subsidy_detail(case_no: str, **_kwargs):
            if case_no in subsidies_map:
                return _unwrap_batch_value(subsidies_map[case_no])
            return application.subsidy_detail(case_no)

        def cached_subsidy(case_no: str):
            return cached_subsidy_detail(case_no).amount_ntd

        def cached_case_total(case_no: str, **_kwargs):
            if case_no in pricing_totals_map:
                value = pricing_totals_map[case_no]
                if isinstance(value, ValueError):
                    # Match query_case_pricing_total: a bad case price has no total.
                    return None
                return _unwrap_batch_value(value)[0]
            return application.case_total(case_no)

        def cached_evidence(case_no: str, **_kwargs):
            if case_no in evidences_map:
                return evidences_map[case_no]
            return application.subsidy_evidence(case_no)

        def cached_staff_settlement(case_no: str):
            if case_no in staff_settlements_map:
                return staff_settlements_map[case_no]
            return application.staff_settlement(case_no)

        batch_workspace = AccountingWorkspace(
            cached_state,
            application.client,
            application.staff,
            bank=application.bank,
            subsidy=cached_subsidy if application.subsidy is not None else None,
            payment_terms=cached_payment_terms if application.payment_terms is not None else None,
            plan=cached_state.subsidy_plan if application.plan is not None else None,
            cancellation=application.cancellation,
            bank_memos=application.bank_memos,
            subsidy_plan_preview=application.subsidy_plan_preview,
            subsidy_plan_apply=application.subsidy_plan_apply,
            case_total=cached_case_total if application.case_total is not None else None,
            subsidy_evidence=cached_evidence if application.subsidy_evidence is not None else None,
            subsidy_coverage_pending_reason=application.subsidy_coverage_pending_reason,
            subsidy_detail=cached_subsidy_detail if application.subsidy_detail is not None else None,
            order_status_allows_accounting_close=application.order_status_allows_accounting_close,
            staff_settlement=cached_staff_settlement if application.staff_settlement is not None else None,
            staff_availability=application.staff_availability,
            proven_correction_refund=application.proven_correction_refund,
        )

        for case_no in missing:
            loaded_cases_cache[case_no] = batch_workspace.query(
                case_no, include_sources=False, include_collection_scheme=True,
            )
        return {case_no: loaded_cases_cache[case_no] for case_no in unique_cases}

    def advance_route_batch(case_nos: tuple[str, ...]) -> dict[str, bool]:
        return query_verified_unsplit_advance_bank_batch(
            connection,
            case_nos,
            preloaded_cases=loaded_cases_cache,
            preloaded_evidences=evidences_cache,
        )

    def payroll_estimates_batch(forecast_ends: dict[str, date]) -> dict[str, int | None]:
        return source.in_service_payroll_estimates_batch(
            forecast_ends,
            preloaded_pricing=pricing_facts_cache,
        )

    return monthly_cases_batch, advance_route_batch, payroll_estimates_batch
