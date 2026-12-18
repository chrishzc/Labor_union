"""Read Client Finance facts without creating accounts or changing financial state."""
from datetime import date, datetime

from subsystems.client_finance.deposit_payment_query import DepositPayment
from infrastructure.mysql.order_notification_continuation_query_repository import MySqlOrderNotificationContinuationQueryRepository
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from subsystems.client_finance.virtual_account_resolution import resolve_case_virtual_account


class MySqlDepositPaymentQueryRepository:
    def __init__(self, connection):
        self._connection = connection

    def get(self, case_no, *, lock=False):
        suffix = " FOR UPDATE" if lock else ""
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT case_no FROM orders WHERE case_no=%s AND status IN ('洽談中','訂單成立','服務中')" + suffix, (case_no,))
            if cursor.fetchone() is None:
                return None
            cursor.execute(
                "SELECT d.obligation_identity,d.projection_version,d.status,d.due_date, "
                "CASE WHEN d.status='settled' THEN e.after_amount_ntd ELSE d.amount_due_ntd END AS amount_due_ntd "
                "FROM client_obligations d JOIN client_obligation_events e ON e.id=d.current_event_id "
                "WHERE d.case_no=%s AND d.obligation_type='deposit' "
                "AND d.direction='receivable_from_client' AND d.status<>'cancelled'"
                f" AND {root_obligation_is_open_sql('d.case_no', 'd.obligation_identity', include_legacy=True)}"
                + suffix, (case_no,),
            )
            rows = tuple(cursor.fetchall())
            if len(rows) != 1 or int(rows[0]['amount_due_ntd']) <= 0:
                return None
            obligation = rows[0]
            cursor.execute(
                "SELECT p.settlement_identity,l.occurred_on FROM client_deposit_settlement_projection p "
                "JOIN client_ledger_entries l ON l.id=p.latest_ledger_entry_id AND l.case_no=p.case_no "
                "AND l.entry_type='receipt' WHERE p.case_no=%s AND p.deposit_obligation_identity=%s "
                "AND p.settlement_state='settled' AND p.contracted_amount_ntd=%s "
                "AND p.allocated_net_amount_ntd=p.contracted_amount_ntd" + suffix,
                (case_no, obligation['obligation_identity'], obligation['amount_due_ntd']),
            )
            settlement = cursor.fetchone()
            if obligation['status']=='settled' and settlement is None:
                return None
            account = resolve_case_virtual_account(cursor, case_no)
        continuation = MySqlOrderNotificationContinuationQueryRepository(self._connection).get(case_no,lock=lock)
        if continuation is None:
            return None
        return DepositPayment(
            case_no, str(obligation['obligation_identity']), int(obligation['projection_version']),
            int(obligation['amount_due_ntd']), _date(obligation['due_date']), account['virtual_account'],
            str(settlement['settlement_identity']) if settlement else None,
            _date(settlement['occurred_on']) if settlement else None, continuation,
        )


def _date(value):
    if value is None or isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])
