"""Client Finance-owned read projection; no writes, commits or provider calls."""
from dataclasses import replace
import json

from infrastructure.mysql.client_ledger_allocation_sql import current_stage_receipt_total
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from subsystems.client_finance.second_payment_query import SecondPaymentFinancialFacts


class MySqlSecondPaymentQueryRepository:
    def __init__(self, connection):
        self.connection = connection

    def get(self, case_no, *, lock=False):
        suffix = ' FOR UPDATE' if lock else ''
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT a.aggregate_version,t.second_payment_due_date FROM client_finance_accounts a '
                           'JOIN client_payment_terms t ON t.case_no=a.case_no WHERE a.case_no=%s' + suffix, (case_no,))
            account = cursor.fetchone()
            if not account or account['second_payment_due_date'] is None:
                return None
            cursor.execute('SELECT o.obligation_identity,o.amount_due_ntd,o.current_event_id,o.status,e.after_amount_ntd '
                           'FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
                           "WHERE o.case_no=%s AND o.obligation_type='second' AND o.direction='receivable_from_client' "
                           "AND o.status<>'cancelled' "
                           f"AND {root_obligation_is_open_sql('o.case_no', 'o.obligation_identity', include_legacy=True)} "
                           "ORDER BY o.obligation_identity" + suffix, (case_no,))
            stages = cursor.fetchall()
        if len(stages) != 1 or int(stages[0]['after_amount_ntd']) <= 0:
            return None
        stage = stages[0]
        return SecondPaymentFinancialFacts(case_no, str(stage['obligation_identity']), int(account['aggregate_version']),
            int(stage['current_event_id']), account['second_payment_due_date'], int(stage['after_amount_ntd']),
            int(stage['amount_due_ntd']), stage['status']=='settled')

    def settlement(self, case_no, identity, *, lock=False):
        current = self.get(case_no, lock=lock)
        if not current or not current.settled or current.remaining_amount != 0:
            return None
        suffix = ' FOR UPDATE' if lock else ''
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT payload_snapshot FROM client_finance_outbox WHERE case_no=%s AND intent_type='projection_refresh' "
                           "AND JSON_EXTRACT(payload_snapshot,'$.line_second_payment_notification')=TRUE "
                           "AND JSON_UNQUOTE(JSON_EXTRACT(payload_snapshot,'$.settlement_identity'))=%s" + suffix,
                           (case_no, identity))
            events = cursor.fetchall()
            if len(events) != 1:
                return None
            payload = _object(events[0]['payload_snapshot'])
            if payload['obligation_identities'] != [current.obligation_identity] or int(payload['amount_ntd']) <= 0:
                return None
            receipt_totals = current_stage_receipt_total(
                cursor, case_no, current.obligation_identity, identity, suffix=suffix,
            )
        if receipt_totals is None:
            return None
        received, net = receipt_totals
        if net != current.required_amount or received != int(payload['amount_ntd']):
            return None
        return replace(current, settlement_identity=identity, settled_amount=received)


def _object(value):
    return json.loads(value) if isinstance(value, str) else value
