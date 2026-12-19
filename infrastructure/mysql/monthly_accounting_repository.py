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
