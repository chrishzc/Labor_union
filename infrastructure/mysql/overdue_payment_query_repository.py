"""Read stage-local canonical remaining balances, never sum across payment stages."""
from infrastructure.mysql.client_reminder_collection import (
    effective_locked_reminder_row, effective_reminder_rows,
    read_collection_fence, reminder_subsidy_candidate_sql,
)
from infrastructure.mysql.split_shortening_coverage_sql import payment_not_awaiting_split_shortening_coverage
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from subsystems.client_finance.overdue_payment_query import OverdueClientPayment
from infrastructure.mysql.order_notification_continuation_query_repository import (
    historical_case_sql, notification_continuation_eligible_sql,
)

_FROM = (
    ' FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
    'JOIN orders orders_root ON orders_root.case_no=o.case_no '
    "WHERE o.direction='receivable_from_client' AND o.obligation_type IN ('deposit','first','second') "
    "AND orders_root.status IN ('洽談中','訂單成立','服務中','訂單完成') "
    "AND (EXISTS (SELECT 1 FROM order_contract_flow_events flow "
    "WHERE flow.case_no=orders_root.case_no AND flow.event_type='contract_completed' "
    "AND flow.contract_identity=orders_root.contract_identity) OR "
    + historical_case_sql('orders_root') + ') AND '
    + notification_continuation_eligible_sql('orders_root') + ' '
    + "AND o.status='open' AND o.amount_due_ntd>0 AND e.after_amount_ntd>0 AND o.due_date IS NOT NULL"
    + " AND " + payment_not_awaiting_split_shortening_coverage() + " "
    + f" AND {root_obligation_is_open_sql('o.case_no', 'o.obligation_identity', include_legacy=True)} "
)
_SUBSIDY_CANDIDATE = reminder_subsidy_candidate_sql("orders_root")
_SELECT = ('SELECT o.case_no,o.obligation_type,o.obligation_identity,o.projection_version,'
           'o.current_event_id,o.due_date,o.amount_due_ntd, orders_root.status AS case_status, '
           + _SUBSIDY_CANDIDATE + ' AS subsidy_candidate')
_ORDER = ' ORDER BY o.due_date,o.case_no,o.obligation_type,o.obligation_identity'
_PAGE_CURSOR = '(o.due_date,o.case_no,o.obligation_type,o.obligation_identity)'
_PAGE_SIZE = 100


class MySqlOverduePaymentQueryRepository:
    def __init__(self, connection):
        self.connection = connection

    def list(self, day, page, page_size):
        predicate = _FROM + ' AND o.due_date<%s'
        skip = (page - 1) * page_size
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT 1' + predicate + ' AND ' + _SUBSIDY_CANDIDATE + ' LIMIT 1', (day,))
            if cursor.fetchone() is None:
                cursor.execute('SELECT COUNT(*) n' + predicate, (day,))
                total = int(cursor.fetchone()['n'])
                cursor.execute(_SELECT + predicate + _ORDER + ' LIMIT %s OFFSET %s', (day, page_size, skip))
                return tuple(_payment(row) for row in cursor.fetchall()), total

        after = None
        eligible, total = [], 0
        while True:
            boundary = (' AND ' + _PAGE_CURSOR + ' > (%s,%s,%s,%s)') if after else ''
            with self.connection.cursor() as cursor:
                cursor.execute(_SELECT + predicate + boundary + _ORDER + ' LIMIT %s',
                    (day, *(after or ()), _PAGE_SIZE))
                rows = cursor.fetchall()
            if not rows:
                break
            for row in effective_reminder_rows(self.connection, rows):
                if row.get('collection_unavailable') or row['amount_due_ntd'] <= 0:
                    continue
                if skip <= total < skip + page_size:
                    eligible.append(_payment(row))
                total += 1
            if len(rows) < _PAGE_SIZE:
                break
            after = tuple(rows[-1][key] for key in ('due_date', 'case_no', 'obligation_type', 'obligation_identity'))
        return tuple(eligible), total

    def get(self, identity, *, lock=False):
        fence = None
        with self.connection.cursor() as cursor:
            if lock:
                cursor.execute('SELECT case_no FROM client_obligations WHERE obligation_identity=%s',(identity,))
                owner = cursor.fetchone()
                if owner is None:
                    return None
                # Match the existing order -> Finance -> obligation read-lock order.
                cursor.execute('SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE',(owner['case_no'],))
                cursor.fetchone()
                fence = read_collection_fence(cursor, owner['case_no'], lock=True)
            cursor.execute(_SELECT+_FROM+' AND o.obligation_identity=%s'+(' FOR UPDATE' if lock else ''), (identity,))
            row = cursor.fetchone()
        if row is None:
            return None
        if fence is None:
            (effective,) = effective_reminder_rows(self.connection, (row,))
        else:
            effective = effective_locked_reminder_row(self.connection, row, fence)
        return (_payment(effective) if effective is not None and not effective.get('collection_unavailable')
                and effective['amount_due_ntd'] > 0 else None)


def _payment(row):
    return OverdueClientPayment(str(row['case_no']), row['obligation_type'],str(row['obligation_identity']),
        int(row['projection_version']),int(row['current_event_id']),row['due_date'],int(row['amount_due_ntd']))
