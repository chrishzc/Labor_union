"""
File: client_difference_repository.py
Description: 客戶帳務差額處置與金額更正寫入器，保留真實金流，更正退款缺受款帳戶允許保持待補。
"""
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
import json
from typing import Protocol
from zoneinfo import ZoneInfo

from pymysql.cursors import DictCursor

from domains.client_finance.difference_resolution import (
    ClientDifferenceConflict, ClientDifferenceTarget, CLIENT_DIFFERENCE_LABELS,
    client_difference_options, client_stage_balance, merged_same_purpose_balance,
    require_client_disposition, plan_client_amount_change,
)
from domains.client_finance.obligation_planning import refund_due_date
from infrastructure.mysql.client_obligation_writer import ClientObligationWriter
from infrastructure.mysql.client_ledger_allocation_sql import ALLOCATION_ENTRY_TYPES_SQL, ALLOCATION_REVERSAL_TYPES_SQL
from subsystems.client_finance.difference_resolution import (
    ClientDifferenceItem, ClientDifferenceView, ClientDifferenceEvent,
)
def _today():
    return datetime.now(ZoneInfo('Asia/Taipei')).date()


def _digest(command):
    return sha256(json.dumps({name: getattr(command, name) for name in command.__dataclass_fields__},
                             sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _cash(cursor, identity):
    cursor.execute(f"SELECT COALESCE(SUM(CASE WHEN l.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
                   "THEN -a.amount_ntd ELSE a.amount_ntd END),0) amount FROM client_ledger_obligation_allocations a "
                   "JOIN client_ledger_entries l ON l.id=a.ledger_entry_id WHERE a.obligation_identity=%s "
                   f"AND l.entry_type IN ({ALLOCATION_ENTRY_TYPES_SQL})", (identity,))
    return int(cursor.fetchone()['amount'])


def _noncash(cursor, identity):
    cursor.execute('SELECT COALESCE(SUM(amount_ntd),0) amount FROM client_finance_noncash_events WHERE target_identity=%s',(identity,))
    return int(cursor.fetchone()['amount'])


def query_subsidy_return_settlement_state(cursor, identity: str) -> dict[str, int | str | None]:
    """Read paid/recovered/noncash totals and manual control without locking obligations."""
    from infrastructure.mysql.client_ledger_allocation_sql import (
        ALLOCATION_REVERSAL_TYPES_SQL,
        SUBSIDY_PAYOUT_TYPES_SQL,
    )

    cursor.execute(
        f"SELECT COALESCE(SUM(CASE WHEN ledger.entry_type IN ({SUBSIDY_PAYOUT_TYPES_SQL}) "
        f"THEN allocation.amount_ntd WHEN ledger.entry_type IN ({ALLOCATION_REVERSAL_TYPES_SQL}) "
        "THEN -allocation.amount_ntd ELSE 0 END),0) AS paid "
        "FROM client_ledger_obligation_allocations allocation "
        "JOIN client_ledger_entries ledger ON ledger.id=allocation.ledger_entry_id "
        "WHERE allocation.obligation_identity=%s",
        (identity,),
    )
    paid = int(cursor.fetchone()["paid"])
    cursor.execute(
        "SELECT COALESCE(SUM(CASE WHEN ledger.entry_type='receipt' THEN allocation.amount_ntd "
        "WHEN ledger.entry_type='reversal' THEN -allocation.amount_ntd ELSE 0 END),0) AS recovered "
        "FROM client_ledger_obligation_allocations allocation "
        "JOIN client_ledger_entries ledger ON ledger.id=allocation.ledger_entry_id "
        "WHERE allocation.obligation_identity=%s",
        (identity + ":difference",),
    )
    recovered = int(cursor.fetchone()["recovered"])
    noncash = _noncash(cursor, identity)
    cursor.execute(
        "SELECT amount_mode FROM client_finance_amount_controls WHERE obligation_identity=%s",
        (identity,),
    )
    control = cursor.fetchone()
    return {
        "paid": paid,
        "recovered": recovered,
        "noncash": noncash,
        "amount_mode": control["amount_mode"] if control else None,
    }


def _subsidy_return_rows(cursor, case_no, *, for_update=False):
    """Read the original payable and any history, not merely net bank cash."""
    cursor.execute(
        "SELECT o.obligation_identity,o.case_no,o.status,o.amount_due_ntd,o.due_date,o.current_event_id,"
        "e.after_amount_ntd nominal,c.amount_mode,"
        " (EXISTS(SELECT 1 FROM client_ledger_obligation_allocations a "
        "WHERE a.obligation_identity=o.obligation_identity OR a.obligation_identity=CONCAT(o.obligation_identity,':difference')) "
        "OR EXISTS(SELECT 1 FROM client_finance_noncash_events n WHERE n.target_identity=o.obligation_identity) "
        "OR EXISTS(SELECT 1 FROM client_refund_underpayment_source_obligations u WHERE u.refund_obligation_identity=o.obligation_identity) "
        "OR EXISTS(SELECT 1 FROM client_over_refund_recoveries r WHERE r.refund_obligation_identity=o.obligation_identity) "
        "OR EXISTS(SELECT 1 FROM historical_client_payment_obligation_links h WHERE h.obligation_identity=o.obligation_identity) "
        "OR EXISTS(SELECT 1 FROM client_obligations d WHERE d.source_obligation_identity=o.obligation_identity) "
        "OR o.source_obligation_identity IS NOT NULL) AS has_history "
        "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
        "LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity "
        "WHERE o.case_no=%s AND o.obligation_type='subsidy_return' AND o.direction='payable_to_client' "
        "ORDER BY o.obligation_identity" + (" FOR UPDATE" if for_update else ""), (case_no,),
    )
    return tuple(cursor.fetchall())


def subsidy_return_is_wholly_unpaid(row):
    return (
        row["status"] == "open"
        and int(row["amount_due_ntd"]) == int(row["nominal"]) > 0
        and not row["has_history"]
        and row["amount_mode"] != "manual"
    )


def query_unpaid_subsidy_return_adjustment(cursor, case_no, latest_ntd, *, for_update=False):
    if latest_ntd < 0:
        return None
    rows = _subsidy_return_rows(cursor, case_no, for_update=for_update)
    if len(rows) != 1:
        return None
    row, = rows
    if (not subsidy_return_is_wholly_unpaid(row) or row["amount_mode"] is not None
            or row["due_date"] is None or int(row["nominal"]) == latest_ntd):
        return None
    return row


def correct_unpaid_subsidy_return(cursor, case_no, identity, latest_ntd, expected_event_id, key, actor):
    """Persist only the reviewed refund, within the caller's existing transaction."""
    cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
    account = cursor.fetchone()
    row = query_unpaid_subsidy_return_adjustment(cursor, case_no, latest_ntd, for_update=True)
    if (not account or not row or row["obligation_identity"] != identity
            or int(row["current_event_id"]) != expected_event_id):
        raise ClientDifferenceConflict("subsidy_return_adjustment_stale")
    version = int(account["aggregate_version"]) + 1
    event = _obligation_event(
        cursor, row, identity, "subsidy_return", "payable_to_client", int(row["nominal"]), latest_ntd,
        "confirmed-advance-refund:" + key, actor, "依現行服務資料確認更新未出款補助退款",
        version, None,
    )
    ClientObligationWriter(cursor).replace_unpaid_subsidy_return(
        (latest_ntd, "open" if latest_ntd else "cancelled", event, version, case_no, identity, expected_event_id),
    )
    if cursor.rowcount != 1:
        raise ClientDifferenceConflict("subsidy_return_adjustment_stale")
    cursor.execute(
        "UPDATE client_finance_accounts SET aggregate_version=%s WHERE case_no=%s AND aggregate_version=%s",
        (version, case_no, version - 1),
    )
    if cursor.rowcount != 1:
        raise ClientDifferenceConflict("subsidy_return_adjustment_stale")
    cursor.execute(
        "INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) "
        "VALUES(%s,'projection_refresh',%s,%s)",
        (case_no, "confirmed-advance-refund:" + sha256(key.encode()).hexdigest(),
         json.dumps({"case_no": case_no, "account_version": version})),
    )


class MySqlClientDifferenceRepository:
    def __init__(self, connection):
        self.connection = connection

    def replay(self, command):
        with self.connection.cursor() as cursor:
            for table in ('client_finance_amount_changes','client_finance_noncash_events'):
                cursor.execute(f'SELECT command_digest FROM {table} WHERE operation_key=%s FOR UPDATE',(command.key,))
                row = cursor.fetchone()
                if row:
                    if row['command_digest'] != _digest(command):
                        raise ClientDifferenceConflict('client_difference_command_changed')
                    return self.query(command.case_no)
        # close_refund intentionally has no extra operation/audit record. Replay is
        # the already-closed owner state, with the original expected version.
        return None

    def query(self, case_no):
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s',(case_no,))
            root = cursor.fetchone()
            if not root:
                raise ClientDifferenceConflict('client_finance_account_missing')
            cursor.execute('SELECT o.*,e.after_amount_ntd nominal,c.amount_mode,c.computed_ntd,c.effective_ntd,source.direction source_direction '
                'FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
                'LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity '
                'LEFT JOIN client_obligations source ON source.obligation_identity=o.source_obligation_identity '
                "WHERE o.case_no=%s AND o.status<>'cancelled' ORDER BY o.due_date,o.obligation_identity",(case_no,))
            rows = cursor.fetchall()
            from infrastructure.mysql.client_payments_query_repository import query_case_accounting
            projected={i.identity:i for i in query_case_accounting(self.connection,case_no)[0]}
            computed = _latest_stage_computations(cursor, case_no)
            items = []
            for row in rows:
                actual, noncash = _cash(cursor,row['obligation_identity']), _noncash(cursor,row['obligation_identity'])
                expected = int(row['amount_due_ntd']) + actual + noncash
                # State-only refund closure preserves nominal payable without a waiver event.
                if row['status']=='settled' and not noncash:
                    expected = max(expected,int(row['nominal']))
                kind='over_refund_correction' if row['obligation_type']=='adjustment' and row['source_direction']=='payable_to_client' else row['obligation_type']
                target=ClientDifferenceTarget(row['obligation_identity'],kind,row['direction'],expected,actual,int(row['amount_due_ntd']),noncash)
                raw = computed.get(row['obligation_type'],int(row['computed_ntd'] if row['computed_ntd'] is not None else expected))
                cursor.execute('SELECT action FROM client_finance_noncash_events WHERE target_identity=%s ORDER BY id DESC LIMIT 1',(target.identity,))
                event=cursor.fetchone()
                cursor.execute("SELECT COALESCE(SUM(amount_ntd),0) amount FROM client_finance_noncash_events WHERE target_identity=%s AND action='reduce_service_fee'",(target.identity,))
                reduction=int(cursor.fetchone()['amount'])
                status = ('仍有餘額待處理' if target.remaining_ntd else CLIENT_DIFFERENCE_LABELS[event['action']] if event else
                    '已確認不用再退款' if row['direction']=='payable_to_client' and row['status']=='settled' and actual<expected else
                    '已結清' if row['status']=='settled' else '待處理')
                items.append(ClientDifferenceItem(target.identity,{'deposit':'訂金','first':'第一期','second':'第二期','refund':'客戶退款','subsidy_return':'補助退款','adjustment':'更正差額','over_refund_correction':'退款更正後待追回差額'}.get(target.kind,target.kind),
                    target.kind,target.direction,expected,projected[target.identity].actual_ntd if target.identity in projected else actual,target.remaining_ntd,noncash,row['amount_mode'] or 'automatic',raw,
                    int(row['effective_ntd']) if row['effective_ntd'] is not None else expected,status,client_difference_options(target),reduction,
                    max(0,(int(row['effective_ntd']) if row['effective_ntd'] is not None else expected)-reduction)))
            cursor.execute('SELECT r.*,e.after_amount_ntd original FROM client_over_refund_recoveries r '
                           "JOIN client_over_refund_recovery_events e ON e.recovery_identity=r.recovery_identity AND e.event_type='established' WHERE r.case_no=%s",(case_no,))
            for row in cursor.fetchall():
                noncash = _noncash(cursor,row['recovery_identity'])
                original=int(row['original']); remaining=int(row['amount_due_ntd']) if row['status'] in ('open','partially_recovered') else 0
                target=ClientDifferenceTarget(row['recovery_identity'],'over_refund_recovery','receivable_from_client',original,max(0,original-remaining-noncash),remaining,noncash)
                items.append(ClientDifferenceItem(target.identity,'客戶退款超付追償',target.kind,target.direction,original,target.actual_ntd,remaining,noncash,'automatic',original,original,
                    '待追償' if remaining else '已作差額處理' if noncash else '已追回',tuple(x for x in client_difference_options(target) if x not in ('manual_amount','adopt_calculation'))))
            cursor.execute('SELECT id,target_identity,action,amount_ntd,reason,actor,confirmed_on FROM client_finance_noncash_events WHERE case_no=%s ORDER BY id',(case_no,))
            events=[ClientDifferenceEvent(f'client-noncash:{r["id"]}',r['target_identity'],r['action'],int(r['amount_ntd']),r['reason'],r['actor'],str(r['confirmed_on'])) for r in cursor.fetchall()]
            cursor.execute('SELECT a.* FROM client_finance_amount_changes a JOIN client_obligations o ON o.obligation_identity=a.obligation_identity WHERE o.case_no=%s ORDER BY a.id',(case_no,))
            events += [ClientDifferenceEvent(f'client-amount:{r["id"]}',r['obligation_identity'],r['action'],int(r['after_ntd'])-int(r['before_ntd']),r['reason'],r['actor'],str(r['confirmed_on']),int(r['before_ntd']),int(r['after_ntd']),int(r['computed_ntd'])) for r in cursor.fetchall()]
        return ClientDifferenceView(case_no,int(root['aggregate_version']),tuple(items),tuple(events))

    def apply(self, command):
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE',(command.case_no,))
            account=cursor.fetchone()
            if not account:
                raise ClientDifferenceConflict('client_finance_account_missing')
            cursor.execute('SELECT case_no FROM finance_case_accounting_markers WHERE case_no=%s',(command.case_no,))
            if cursor.fetchone():
                raise ClientDifferenceConflict('historical_case_already_settled')
            view = self.query(command.case_no)
            item=next((x for x in view.items if x.identity==command.identity),None)
            if item is None:
                raise ClientDifferenceConflict('client_difference_target_missing')
            if command.action=='close_refund' and item.remaining_ntd==0 and item.status=='已確認不用再退款' and view.version==command.expected_version+1:
                return view
            if int(account['aggregate_version'])!=command.expected_version:
                raise ClientDifferenceConflict('client_difference_stale')
            if command.action == 'close_refund' and item.kind == 'subsidy_return':
                refund = next((r for r in _subsidy_return_rows(cursor, command.case_no, for_update=True)
                               if r["obligation_identity"] == item.identity), None)
                if refund is None or not subsidy_return_is_wholly_unpaid(refund):
                    raise ClientDifferenceConflict('subsidy_return_already_has_payment_or_disposition')
            target=ClientDifferenceTarget(item.identity,item.kind,item.direction,item.expected_ntd,item.actual_ntd,item.remaining_ntd,item.noncash_ntd)
            if command.action in ('manual_amount','adopt_calculation'):
                effective=item.computed_ntd if command.action=='adopt_calculation' else command.amount_ntd
                if effective is None or item.kind=='over_refund_recovery':
                    raise ClientDifferenceConflict('client_amount_correction_invalid')
                before=item.effective_ntd
                _set_client_amount(cursor,command.case_no,item.identity,effective,before,command.key,command.actor,command.reason,command.expected_version+1)
                cursor.execute('INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) VALUES(%s,%s,%s,%s,%s) '
                    'ON DUPLICATE KEY UPDATE amount_mode=VALUES(amount_mode),computed_ntd=VALUES(computed_ntd),effective_ntd=VALUES(effective_ntd)',
                    (item.identity,command.case_no,'manual' if command.action=='manual_amount' else 'automatic',item.computed_ntd,effective))
                _amount_event(cursor,item.identity,command.action,before,effective,item.computed_ntd,command.key,_digest(command),command.actor,command.reason)
            else:
                amount=item.remaining_ntd if command.action=='close_refund' else command.amount_ntd
                remaining=require_client_disposition(target,command.action,amount,command.reason)
                table='client_over_refund_recoveries' if item.kind=='over_refund_recovery' else 'client_obligations'
                column='recovery_identity' if item.kind=='over_refund_recovery' else 'obligation_identity'
                status=('partially_recovered' if remaining else 'adjusted') if item.kind=='over_refund_recovery' else ('open' if remaining else 'settled')
                cursor.execute(f'UPDATE {table} SET amount_due_ntd=%s,status=%s,projection_version=%s WHERE {column}=%s AND case_no=%s',
                    (remaining,status,command.expected_version+1,item.identity,command.case_no))
                if command.action!='close_refund':
                    cursor.execute('INSERT INTO client_finance_noncash_events(case_no,target_identity,target_kind,action,original_ntd,amount_ntd,before_remaining_ntd,after_remaining_ntd,operation_key,command_digest,actor,reason,confirmed_on) '
                        'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',(command.case_no,item.identity,'over_refund_recovery' if item.kind=='over_refund_recovery' else 'obligation',command.action,item.expected_ntd,amount,item.remaining_ntd,remaining,command.key,_digest(command),command.actor,command.reason,_today()))
            cursor.execute('UPDATE client_finance_accounts SET aggregate_version=aggregate_version+1 WHERE case_no=%s AND aggregate_version=%s',(command.case_no,command.expected_version))
            if cursor.rowcount!=1:
                raise ClientDifferenceConflict('client_difference_stale')
        return self.query(command.case_no)


def _amount_event(cursor,identity,action,before,after,computed,key,digest,actor,reason):
    cursor.execute('INSERT INTO client_finance_amount_changes(obligation_identity,action,before_ntd,after_ntd,computed_ntd,operation_key,command_digest,actor,reason,confirmed_on) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
        (identity,action,before,after,computed,key,digest,actor,reason,_today()))


def persist_historical_source_amounts(connection, plan, actor, reason, key):
    """Borrow the original correction writer and the caller's outer transaction."""
    if not plan.client_changed:
        return
    with connection.cursor() as cursor:
        cursor.execute('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE', (plan.case_no,))
        if int(cursor.fetchone()['aggregate_version']) != plan.client_version:
            raise ClientDifferenceConflict('client_difference_stale')
        version = plan.client_version + 1
        formal_end = _completed_service_end(cursor, plan.case_no)
        full_subsidy_settlement = getattr(plan, 'full_subsidy_cash_settlement', None) is not None
        before_effective, frozen_identities = (
            _stage_snapshot(cursor, plan.case_no) if formal_end is not None else ({}, set())
        )
        for item in plan.client_updates:
            if item.computed == item.before_computed and item.effective == item.before_effective:
                continue
            child = 'historical-client-source:' + sha256((key + ':' + item.identity).encode()).hexdigest()
            if plan.new_deposit is not None and item.identity == plan.new_deposit[0]:
                due_date = plan.new_deposit[1]
                direction = 'receivable_from_client'
                event = _obligation_event(cursor, {'case_no': plan.case_no, 'due_date': due_date},
                    item.identity, 'deposit', direction, 0, item.effective, child, actor, reason,
                    version, None, establishing=True)
                ClientObligationWriter(cursor).establish_historical_deposit(
                    (item.identity, plan.case_no, direction, item.effective, due_date, event, version))
            else:
                cursor.execute(
                    "SELECT obligation_type FROM client_obligations WHERE obligation_identity=%s AND case_no=%s",
                    (item.identity, plan.case_no),
                )
                obligation_row = cursor.fetchone()
                is_stage = bool(obligation_row and obligation_row["obligation_type"] in {"deposit", "first", "second"})
                _set_client_amount(
                    cursor, plan.case_no, item.identity, item.effective, item.before_effective,
                    child, actor, reason, version, cash_refund_only=is_stage,
                    defer_case_refund=(formal_end is not None or full_subsidy_settlement) and is_stage,
                )
            _amount_event(cursor, item.identity, 'source_update', item.before_effective, item.effective, item.computed, child, sha256(child.encode()).hexdigest(), actor, reason)
            cursor.execute('INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) '
                'VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE computed_ntd=VALUES(computed_ntd),effective_ntd=VALUES(effective_ntd)',
                (item.identity,plan.case_no,item.mode,item.computed,item.effective))
        if formal_end is not None:
            reconcile_completed_case_refund(
                cursor, plan.case_no, before_effective=before_effective,
                frozen_identities=frozen_identities, key=key, actor=actor, reason=reason,
                version=version, formal_end_date=formal_end, require_amount_change=not full_subsidy_settlement,
                force_zero_client_payable=full_subsidy_settlement,
            )
        cursor.execute('UPDATE client_finance_accounts SET aggregate_version=%s WHERE case_no=%s', (version,plan.case_no))
        cursor.execute("INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) VALUES(%s,'projection_refresh',%s,%s)",
            (plan.case_no,'historical-pricing:'+sha256(key.encode()).hexdigest(),json.dumps({'case_no':plan.case_no,'account_version':version})))


def _latest_historical_stage_computations(cursor, order):
    from decimal import Decimal
    from domains.orders.floor_fee import prorate_historical_floor_fee
    from infrastructure.mysql.pricing_configuration_repository import (
        preview_historical_service_volume_correction,
    )
    from shared_kernel.money import MoneyNTD
    from subsystems.client_finance.pricing_configuration import PricingConflict

    case_no = str(order['case_no'])
    cursor.execute(
        "SELECT e.id,JSON_TYPE(JSON_EXTRACT(e.result_snapshot,'$.financial_correction')) AS financial_correction_type "
        "FROM historical_service_day_projections p JOIN historical_service_day_events e ON e.id=p.current_event_id "
        "WHERE p.case_no=%s",
        (case_no,),
    )
    projection = cursor.fetchone()
    if projection is None or projection['financial_correction_type'] == 'OBJECT':
        return {}
    cursor.execute('SELECT 1 FROM client_finance_amount_controls WHERE case_no=%s LIMIT 1', (case_no,))
    if cursor.fetchone() is not None:
        return {}
    if (
        order.get('service_days') is None or int(order['service_days']) <= 0
        or order.get('service_hours_per_day') is None or order.get('floor_fee') is None
    ):
        return {}
    cursor.execute(
        'SELECT assignment_id,actual_service_days,actual_service_hours FROM historical_service_day_items '
        'WHERE event_id=%s ORDER BY item_ordinal',
        (int(projection['id']),),
    )
    items = cursor.fetchall()
    if not items or any(row['actual_service_days'] is None or int(row['actual_service_days']) <= 0 for row in items):
        return {}
    daily_hours = Decimal(str(order['service_hours_per_day']))
    after_days = {f"assignment:{int(row['assignment_id'])}": int(row['actual_service_days']) for row in items}
    after_hours = {
        f"assignment:{int(row['assignment_id'])}": (
            Decimal(str(row['actual_service_hours']))
            if row['actual_service_hours'] is not None
            else Decimal(int(row['actual_service_days'])) * daily_hours
        )
        for row in items
    }
    before_total_hours = daily_hours * int(order['service_days'])
    before_floor_fee_ntd = int(order['floor_fee'])
    after_floor_fee_ntd = prorate_historical_floor_fee(
        MoneyNTD(before_floor_fee_ntd), int(order['service_days']), sum(after_days.values()),
    ).amount
    try:
        plan = preview_historical_service_volume_correction(
            cursor.connection,
            case_no=case_no,
            before_hours_by_assignment={},
            after_hours_by_assignment=after_hours,
            after_days_by_assignment=after_days,
            before_floor_fee_ntd=before_floor_fee_ntd,
            after_floor_fee_ntd=after_floor_fee_ntd,
            before_total_hours=before_total_hours,
            for_update=False,
        )
    except (ValueError, PricingConflict):
        return {}
    if not plan.client_updates:
        return {}
    cursor.execute(
        "SELECT obligation_identity,obligation_type FROM client_obligations WHERE case_no=%s AND status<>'cancelled' "
        "AND source_obligation_identity IS NULL AND direction='receivable_from_client' "
        "AND obligation_type IN ('deposit','first','second')",
        (case_no,),
    )
    rows = cursor.fetchall()
    if len({row['obligation_type'] for row in rows}) != len(rows):
        return {}
    stage_by_identity = {row['obligation_identity']: row['obligation_type'] for row in rows}
    return {
        stage_by_identity[item.identity]: item.computed
        for item in plan.client_updates
        if item.identity in stage_by_identity
    }


def _latest_stage_computations(cursor,case_no):
    # Reuse the owner formula. An incomplete source remains unavailable; it is
    # never interpreted as a new zero amount.
    from infrastructure.mysql.order_terms_read_model import select_order,load_calculable_client_finance_facts
    from domains.client_finance.obligation_planning import _build_stage_plans
    order=select_order(cursor,case_no,lock=False)
    if order is not None and str(order['status']) in ('歷史訂單－服務完成','歷史訂單－帳務完成'):
        return _latest_historical_stage_computations(cursor,order)
    if order is None or any(order.get(name) is None for name in ('start_date','service_days','service_hours_per_day','floor_fee')):
        return {}
    cursor.execute('SELECT case_no FROM client_payment_terms WHERE case_no=%s',(case_no,))
    if cursor.fetchone() is None:
        return {}
    try:
        facts,_=load_calculable_client_finance_facts(cursor,order,lock=False,
            allow_planned=str(order['status']) not in ('訂單完成','訂單取消','成立後未服務'))
        return {p.payment_stage.value:p.amount.amount for p in _build_stage_plans(facts)} if facts else {}
    except ValueError as error:
        # Existing historical sources may legitimately lack calculable service
        # facts. All other failures must remain visible to the caller.
        if str(error) not in ('client_finance_terms_source_incomplete','client_finance_actual_service_required','formal client obligation history must be exactly settled','client_finance_service_facts_missing'):
            raise
        return {}


_COMPLETED_SERVICE_STATUSES = {'訂單完成', '歷史訂單－服務完成', '歷史訂單－帳務完成'}
_STAGE_ORDER = {'deposit': 0, 'first': 1, 'second': 2}


def _completed_service_end(cursor, case_no):
    """Formal service end for completed cases only; never guessed."""
    cursor.execute('SELECT status,actual_end_date FROM orders WHERE case_no=%s', (case_no,))
    row = cursor.fetchone()
    if not row or row.get('status') not in _COMPLETED_SERVICE_STATUSES:
        return None
    end = row.get('actual_end_date')
    if end is None:
        return None
    if isinstance(end, str):
        end = date.fromisoformat(end[:10])
    return end


def _stage_snapshot(cursor, case_no):
    """Stage effective amounts and frozen stages before a correction writes."""
    cursor.execute('SELECT o.obligation_identity,o.obligation_type,o.status,e.after_amount_ntd nominal,c.effective_ntd control_effective '
        'FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
        'LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity '
        "WHERE o.case_no=%s AND o.obligation_type IN ('deposit','first','second') FOR UPDATE", (case_no,))
    before = {}
    frozen = set()
    for row in cursor.fetchall():
        identity = row['obligation_identity']
        before[identity] = int(row['control_effective']) if row.get('control_effective') is not None else int(row['nominal'])
        if row['status'] == 'settled' or _has_separate_correction(cursor, identity):
            frozen.add(identity)
    return before, frozen


def _refund_due_date(formal_end_date):
    return refund_due_date(formal_end_date)


_COMPLETED_TERMINAL_RECEIPT = (
    "JSON_TYPE(JSON_EXTRACT(late.result_snapshot,'$.late_service_end_receipt.cancellation_event_id'))='NULL'"
)


def _unallocated_completed_receipt_cash(cursor: DictCursor, case_no: str) -> int:
    """Read only the residual of formally posted receipts for shortened service."""
    cursor.execute(
        "SELECT COALESCE(SUM((CASE WHEN e.entry_type='receipt' THEN 1 ELSE -1 END) * "
        "(e.amount_ntd-COALESCE((SELECT SUM(a.amount_ntd) FROM client_ledger_obligation_allocations a "
        "WHERE a.ledger_entry_id=e.id),0))),0) AS amount "
        "FROM client_finance_apply_receipts late JOIN client_ledger_entries e ON e.case_no=late.case_no AND "
        "((e.entry_type='receipt' AND e.id=JSON_EXTRACT(late.result_snapshot,'$.late_service_end_receipt.ledger_entry_id')) "
        "OR (e.entry_type='reversal' AND e.reversal_of_entry_id="
        "JSON_EXTRACT(late.result_snapshot,'$.late_service_end_receipt.ledger_entry_id'))) "
        f"WHERE late.case_no=%s AND {_COMPLETED_TERMINAL_RECEIPT}",
        (case_no,),
    )
    row = cursor.fetchone()
    assert row is not None
    return int(row['amount'])


def reconcile_completed_case_refund(
    cursor, case_no, *, before_effective, frozen_identities, key, actor, reason, version,
    formal_end_date, require_amount_change=False, force_zero_client_payable: bool = False,
    verified_split_self_pay_ntd: int | None = None,
    verified_non_split_payable_ntd: int | None = None, defer_new_refunds: bool = False,
):
    """Once-per-case general refund reconciliation for completed cases.

    Runs after every stage amount of the formal correction is written, in
    the caller's transaction. Only confirmed client cash on the stage
    obligations counts: subsidy advances stay on the subsidy_return
    obligation and unreconciled flows have no allocations. Already
    refunded principal is preserved; only the unrefunded remainder is
    created or reduced. Original allocations are never moved.
    """
    if verified_non_split_payable_ntd is not None and (
        type(verified_non_split_payable_ntd) is not int or verified_non_split_payable_ntd < 0
        or force_zero_client_payable or verified_split_self_pay_ntd is not None
    ):
        raise ValueError("early_end_non_split_payable_conflict")
    if formal_end_date is None:
        return False
    cursor.execute('SELECT o.*,e.after_amount_ntd nominal,c.effective_ntd control_effective '
        'FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
        'LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity '
        "WHERE o.case_no=%s AND o.obligation_type IN ('deposit','first','second') FOR UPDATE", (case_no,))
    stages = sorted(cursor.fetchall(), key=lambda row: _STAGE_ORDER.get(row['obligation_type'], 3))
    if not stages:
        return False
    stage_ids = tuple(stage['obligation_identity'] for stage in stages)
    placeholders = ','.join(['%s'] * len(stage_ids))
    adjustments = _completed_case_adjustments(cursor, case_no, stage_ids, placeholders)
    adjustment_settlements = {}
    for adjustment, cash, noncash, _ in adjustments:
        source = adjustment['source_obligation_identity']
        received, covered = adjustment_settlements.get(source, (0, 0))
        adjustment_settlements[source] = (received + cash, covered + noncash)
    balances = {}
    before_stages = []
    after_stages = []
    amount_changed = False
    for stage in stages:
        identity = stage['obligation_identity']
        adjustment_cash, adjustment_noncash = adjustment_settlements.get(identity, (0, 0))
        cash = _cash(cursor, identity) + adjustment_cash
        noncash = _noncash(cursor, identity) + adjustment_noncash
        current = int(stage['control_effective']) if stage.get('control_effective') is not None else int(stage['nominal'])
        before = int(before_effective.get(identity, current))
        amount_changed = amount_changed or before != current
        balances[identity] = (
            client_stage_balance(before, cash, noncash),
            client_stage_balance(current, cash, noncash),
        )
        before_stages.append((before, cash, noncash))
        after_stages.append((current, cash, noncash))
    if require_amount_change and not amount_changed:
        return False
    merged_before = merged_same_purpose_balance(before_stages)
    merged_after = merged_same_purpose_balance(after_stages)
    # Receipt overage refunds also link to a stage, but their surplus was
    # never allocated to it and is owned by the receipt disposition
    # record; exclude them from both correction-refund totals.
    overage_exclusion = (
        'AND NOT EXISTS(SELECT 1 FROM client_receipt_overage_dispositions d '
        'WHERE d.refund_obligation_identity=o.obligation_identity)'
    )
    refund_scope = (
        f"(o.source_obligation_identity IN ({placeholders}) OR EXISTS ("
        "SELECT 1 FROM client_finance_apply_receipts late WHERE late.case_no=o.case_no "
        f"AND {_COMPLETED_TERMINAL_RECEIPT} AND o.obligation_identity="
        "JSON_UNQUOTE(JSON_EXTRACT(late.result_snapshot,'$.late_service_end_receipt.refund_identity'))))"
    )
    cursor.execute('SELECT COALESCE(SUM(CASE WHEN l.entry_type=\'refund\' THEN a.amount_ntd '
        'WHEN l.entry_type IN (\'reversal\',\'refund_reversal\') THEN -a.amount_ntd ELSE 0 END),0) amount '
        'FROM client_ledger_obligation_allocations a JOIN client_ledger_entries l ON l.id=a.ledger_entry_id '
        'JOIN client_obligations o ON o.obligation_identity=a.obligation_identity '
        f"WHERE o.case_no=%s AND o.obligation_type='refund' AND {refund_scope} "
        f"{overage_exclusion}",
        (case_no, *stage_ids))
    refunded = int(cursor.fetchone()['amount'])
    cursor.execute('SELECT o.*,e.after_amount_ntd nominal FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
        f"WHERE o.case_no=%s AND o.obligation_type='refund' AND {refund_scope} "
        f"AND o.status='open' {overage_exclusion} ORDER BY o.obligation_identity FOR UPDATE", (case_no, *stage_ids))
    pending_rows = cursor.fetchall()
    current_pending = sum(int(item['amount_due_ntd']) for item in pending_rows)
    unallocated_cash = _unallocated_completed_receipt_cash(cursor, case_no)
    cash_received = sum(stage[1] for stage in after_stages) + unallocated_cash
    zero_client_payable = force_zero_client_payable and sum(stage[0] for stage in after_stages) == 0
    if force_zero_client_payable and not zero_client_payable:
        return False
    billed_ntd = sum(stage[0] for stage in after_stages)
    if verified_non_split_payable_ntd is not None and billed_ntd != verified_non_split_payable_ntd:
        raise ValueError("early_end_non_split_payable_changed")
    payable = (
        CompletedRefundPayable(verified_split_self_pay_ntd, uses_split_self_pay=True)
        if verified_split_self_pay_ntd is not None
        else CompletedRefundPayable(verified_non_split_payable_ntd)
        if verified_non_split_payable_ntd is not None
        else query_completed_refund_payable(cursor, case_no, billed_ntd)
        if not zero_client_payable and cash_received > 0 else None
    )
    split_refund = payable is not None and payable.uses_split_self_pay
    if zero_client_payable:
        refund_balance = -cash_received
    elif cash_received <= 0:
        refund_balance = 0
    elif payable is None:
        refund_balance = None
    elif payable.uses_split_self_pay:
        refund_balance = payable.amount_ntd - cash_received
    else:
        refund_balance = merged_after - unallocated_cash
    # Manual close_refund intentionally leaves the nominal event untouched
    # and writes no cash or noncash disposition, so the waived principal is
    # the gap nominal - due - cash - noncash. Settlement, reversal, noncash
    # dispositions, and reconciler reductions all preserve that gap: a pure
    # correction that cancels a row lowers nominal with due (gap 0), while
    # a waived row cancelled by a later reduction keeps its gap.
    from infrastructure.mysql.full_subsidy_client_cash import (
        REFUND_WAIVED_PRINCIPAL_SQL,
    )

    cursor.execute(f'SELECT {REFUND_WAIVED_PRINCIPAL_SQL} AS waived_ntd '
        'FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
        f"WHERE o.case_no=%s AND o.obligation_type='refund' AND {refund_scope} "
        "AND o.status IN ('open','settled','cancelled') "
        f"{overage_exclusion} ORDER BY o.obligation_identity FOR UPDATE", (case_no, *stage_ids))
    waived = sum(int(row['waived_ntd']) for row in cursor.fetchall())
    desired_pending = current_pending if refund_balance is None else max(0, -refund_balance - refunded - waived)
    # A verified revised schedule may still be running. Reconcile collectible
    # differences now, and reduce any obsolete unpaid refund, but do not create
    # or increase a customer payout before the revised final shift has ended.
    if defer_new_refunds:
        desired_pending = min(current_pending, desired_pending)
    reconciled = False
    if desired_pending > current_pending and (zero_client_payable or split_refund):
        candidate = pending_rows[0] if len(pending_rows) == 1 else None
        if not pending_rows:
            cursor.execute(
                'SELECT o.*,e.after_amount_ntd nominal FROM client_obligations o '
                'JOIN client_obligation_events e ON e.id=o.current_event_id '
                f"WHERE o.case_no=%s AND o.obligation_type='refund' AND {refund_scope} "
                "AND o.obligation_identity LIKE 'client-correction:%%' AND o.status='cancelled' "
                "AND e.after_amount_ntd=0 AND NOT EXISTS (SELECT 1 FROM client_ledger_obligation_allocations a "
                "WHERE a.obligation_identity=o.obligation_identity) "
                f"{overage_exclusion} ORDER BY o.obligation_identity FOR UPDATE",
                (case_no, *stage_ids),
            )
            reusable = cursor.fetchall()
            if len(reusable) == 1:
                candidate = reusable[0]
        if candidate is not None:
            added = desired_pending - current_pending
            nominal = int(candidate['nominal'])
            event = _obligation_event(
                cursor, candidate, candidate['obligation_identity'], 'refund', 'payable_to_client',
                nominal, nominal + added, key + ':merged', actor, reason, version,
                candidate['source_obligation_identity'],
            )
            ClientObligationWriter(cursor).replace_open_refund_amount(
                (desired_pending, event, version, candidate['obligation_identity']),
            )
            current_pending = desired_pending
            reconciled = True
    if desired_pending > current_pending:
        reconciled = True
        amount = desired_pending - current_pending
        source = min(stages, key=lambda row: (balances[row['obligation_identity']][1], _STAGE_ORDER.get(row['obligation_type'], 3)))
        source_id = source['obligation_identity']
        child = 'client-correction:' + sha256((case_no + ':' + key + ':merged-refund').encode()).hexdigest()
        due = _refund_due_date(formal_end_date)
        event = _obligation_event(cursor, {**source, 'due_date': due}, child, 'refund', 'payable_to_client', 0, amount, key, actor, reason, version, source_id)
        ClientObligationWriter(cursor).establish_service_refund((child, case_no, source_id, amount, due, event, version))
        cursor.execute('INSERT INTO client_refund_recipient_snapshots(refund_obligation_identity,case_no,bank_code,bank_account,source_kind) '
            "SELECT %s,case_no,bank_code,bank_account,'amount_correction' FROM client_refund_recipient_snapshots WHERE refund_obligation_identity=%s", (child, source_id))
        if cursor.rowcount == 0:
            from infrastructure.mysql.client_receipt_reconciliation_repository import _insert_refund_recipient_snapshot
            _insert_refund_recipient_snapshot(cursor, child, case_no, 'amount_correction', require_complete=False)
    elif desired_pending < current_pending:
        reconciled = True
        excess = current_pending - desired_pending
        for item in pending_rows:
            if not excess:
                break
            reduced = min(excess, int(item['amount_due_ntd']))
            remaining = int(item['amount_due_ntd']) - reduced
            event = _obligation_event(cursor, item, item['obligation_identity'], 'refund', 'payable_to_client', int(item['nominal']), int(item['nominal']) - reduced, key + ':merged', actor, reason, version, item['source_obligation_identity'])
            ClientObligationWriter(cursor).replace_adjusted_detail(
                (remaining, 'open' if remaining else 'cancelled', event, version, item['obligation_identity']))
            excess -= reduced
    delta_total = merged_after - merged_before
    delta_frozen = sum(balances[identity][1] - balances[identity][0] for identity in frozen_identities if identity in balances)
    # The original stage writer has already applied any reduction to its
    # own open amount. Only the uncovered remainder belongs to adjustments.
    open_stages = sum(int(stage['amount_due_ntd']) for stage in stages if stage['status'] == 'open')
    adjustable = [(item, cash) for item, cash, _, managed in adjustments if managed and item['status'] == 'open']
    managed_remaining = sum(int(item['amount_due_ntd']) for item, _ in adjustable)
    protected_remaining = sum(int(item['amount_due_ntd']) for item, _, _, managed in adjustments
                              if not managed and item['status'] == 'open')
    has_cash = unallocated_cash > 0 or any(cash for _, cash, _ in after_stages)
    customer_balance = refund_balance if has_cash and refund_balance is not None else merged_after
    needed = max(0, customer_balance + refunded - open_stages - protected_remaining)
    if delta_total < 0 and needed < managed_remaining:
        reconciled = _reduce_completed_adjustments(
            cursor, adjustable, managed_remaining - needed, key, actor, reason, version,
        ) or reconciled
    receivable = min(max(0, min(delta_frozen, delta_total)), max(0, needed - managed_remaining))
    if receivable:
        reconciled = True
        source = max(
            (stage for stage in stages if stage['obligation_identity'] in frozen_identities),
            key=lambda row: balances[row['obligation_identity']][1] - balances[row['obligation_identity']][0],
        )
        source_id = source['obligation_identity']
        child = 'client-correction:' + sha256((case_no + ':' + key + ':merged-receivable').encode()).hexdigest()
        event = _obligation_event(cursor, source, child, 'adjustment', 'receivable_from_client', 0, receivable, key, actor, reason, version, source_id)
        ClientObligationWriter(cursor).establish_service_receivable((child, case_no, source_id, receivable, source['due_date'], event, version))
    return reconciled


def _completed_case_adjustments(cursor, case_no, stage_ids, placeholders):
    """Read same-purpose correction receivables; never count their face amount twice."""
    cursor.execute(
        'SELECT o.*,e.after_amount_ntd nominal,c.amount_mode FROM client_obligations o '
        'JOIN client_obligation_events e ON e.id=o.current_event_id '
        'LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity '
        f"WHERE o.case_no=%s AND o.source_obligation_identity IN ({placeholders}) "
        "AND o.obligation_type='adjustment' AND o.direction='receivable_from_client' "
        "AND o.obligation_identity LIKE 'client-correction:%%' ORDER BY o.obligation_identity FOR UPDATE",
        (case_no, *stage_ids),
    )
    result = []
    for row in cursor.fetchall():
        cash = _cash(cursor, row['obligation_identity'])
        noncash = _noncash(cursor, row['obligation_identity'])
        managed = row['amount_mode'] != 'manual' and not noncash
        result.append((row, cash, noncash, managed))
    return result


def _reduce_completed_adjustments(cursor, adjustments, amount, key, actor, reason, version):
    changed = False
    for row, cash in adjustments:
        if not amount:
            break
        identity = row['obligation_identity']
        before = int(row['nominal'])
        due = int(row['amount_due_ntd'])
        reduced = min(amount, due, max(0, before - cash))
        if not reduced:
            continue
        changed = True
        remaining = due - reduced
        event = _obligation_event(
            cursor, row, identity, row['obligation_type'], row['direction'], before, before - reduced,
            key + ':merged', actor, reason, version, row['source_obligation_identity'],
        )
        status = 'open' if remaining else 'settled' if cash else 'cancelled'
        ClientObligationWriter(cursor).replace_adjusted_detail((remaining, status, event, version, identity))
        cursor.execute("UPDATE client_finance_amount_controls SET computed_ntd=%s,effective_ntd=%s "
            "WHERE obligation_identity=%s AND amount_mode='automatic'", (before - reduced, before - reduced, identity))
        amount -= reduced
    return changed


@dataclass(frozen=True, slots=True)
class CompletedRefundPayable:
    amount_ntd: int
    uses_split_self_pay: bool = False


class _ConnectionCursor(Protocol):
    @property
    def connection(self) -> object: ...


def query_completed_refund_payable(
    cursor: _ConnectionCursor, case_no: str, billed_ntd: int, *, lock: bool = False,
) -> CompletedRefundPayable | None:
    """Use the same formal scheme for late receipts and completed-case adjustments."""
    from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount

    subsidy = query_case_subsidy_amount(cursor.connection, case_no, lock=lock).amount_ntd
    if subsidy == 0:
        return CompletedRefundPayable(billed_ntd)
    if subsidy is None:
        return None
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    case = build_accounting_workspace(cursor.connection, include_staff_availability=False).query(
        case_no, for_update=lock,
    )
    if case.scheme_conflict or case.scheme not in {'split', 'advance', 'direct'}:
        return None
    if case.scheme != 'split':
        return CompletedRefundPayable(billed_ntd)
    total = case.scheme_case_total_ntd
    if total is None or not 0 < subsidy <= total:
        return None
    self_pay = total - subsidy
    if billed_ntd not in {self_pay, total}:
        return None
    return CompletedRefundPayable(self_pay, uses_split_self_pay=True)


def query_subsidy_return_obligations(cursor, case_no, *, include_cancelled=False, lock=False):
    """Read formal R台 roots; callers explicitly opt into cancelled lineage."""
    from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql

    cursor.execute(
        "SELECT o.obligation_identity,o.status,o.amount_due_ntd,o.due_date,o.current_event_id,"
        + root_obligation_is_open_sql("o.case_no", "o.obligation_identity", include_legacy=True)
        + " AS open_by_root FROM client_obligations o "
        "WHERE o.case_no=%s AND o.direction='payable_to_client' AND o.obligation_type='subsidy_return'"
        + ("" if include_cancelled else " AND o.status<>'cancelled'")
        + " ORDER BY o.obligation_identity" + (" FOR UPDATE" if lock else ""),
        (case_no,),
    )
    return tuple(cursor.fetchall())


def reconcile_refund_at_service_completion(
    cursor, case_no, *, key, actor, reason, force_zero_client_payable: bool = False,
    verified_split_self_pay_ntd: int | None = None,
    verified_non_split_payable_ntd: int | None = None,
):
    """Reconcile the general refund when the completion owner persists.

    The caller holds the case lock and runs within the existing transaction,
    after the order status is already completed. The gate
    re-reads that persisted status, so a shortened schedule whose last
    day has not been reached never opens the refund here.
    """
    formal_end = _completed_service_end(cursor, case_no)
    if formal_end is None:
        return False
    cursor.execute('SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE', (case_no,))
    account = cursor.fetchone()
    if not account:
        return False
    current_version = int(account['aggregate_version'])
    before_effective, frozen_identities = _stage_snapshot(cursor, case_no)
    version = current_version + 1
    reconciled = reconcile_completed_case_refund(
        cursor, case_no, before_effective=before_effective,
        frozen_identities=frozen_identities, key=key, actor=actor, reason=reason,
        version=version, formal_end_date=formal_end, force_zero_client_payable=force_zero_client_payable,
        verified_split_self_pay_ntd=verified_split_self_pay_ntd,
        **({"verified_non_split_payable_ntd": verified_non_split_payable_ntd} if verified_non_split_payable_ntd is not None else {}),
    )
    if not reconciled:
        return False
    cursor.execute('UPDATE client_finance_accounts SET aggregate_version=%s WHERE case_no=%s AND aggregate_version=%s',
        (version, case_no, current_version))
    if cursor.rowcount != 1:
        raise ClientDifferenceConflict('client_difference_stale')
    cursor.execute("INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) VALUES(%s,'projection_refresh',%s,%s)",
        (case_no, 'service-completion:' + sha256(key.encode()).hexdigest(), json.dumps({'case_no': case_no, 'account_version': version})))
    return True


def _set_client_amount(cursor,case_no,identity,effective,before,key,actor,reason,version, *, cash_refund_only: bool = False, defer_case_refund: bool = False, projected_refund_due_date: date | None = None):
    cursor.execute('SELECT o.*,e.after_amount_ntd nominal FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s AND o.case_no=%s FOR UPDATE',(identity,case_no))
    row=cursor.fetchone()
    if not row:
        raise ClientDifferenceConflict('client_difference_target_missing')
    if (effective != before and row["direction"] == "receivable_from_client"
            and row["obligation_type"] in {"deposit", "first", "second"}):
        from infrastructure.mysql.client_payments_query_repository import (
            ClientCoverageReconciliationRequired, query_case_accounting,
        )

        try:
            items, _ = query_case_accounting(cursor.connection, case_no, for_update=True)
        except ClientCoverageReconciliationRequired as error:
            raise ClientDifferenceConflict(str(error)) from error
        if any(item.identity == identity and item.subsidy_covered_ntd for item in items):
            # Coverage is not cash and cannot produce a customer refund. Keep
            # the current event and coverage intact pending reconciliation.
            raise ClientDifferenceConflict("subsidy_coverage_reprice_requires_review")
    cash,noncash=_cash(cursor,identity),_noncash(cursor,identity)
    target=ClientDifferenceTarget(identity,row['obligation_type'],row['direction'],before,cash,int(row['amount_due_ntd']),noncash)
    frozen=row['status']=='settled' or _has_separate_correction(cursor,identity)
    plan=plan_client_amount_change(target,effective,frozen=frozen,cash_refund_only=cash_refund_only)
    if effective==before:
        return
    if not frozen:
        event=_obligation_event(cursor,row,identity,row['obligation_type'],row['direction'],int(row['nominal']),effective,key,actor,reason,version,None)
        ClientObligationWriter(cursor).replace_adjusted_detail(
            (plan.remaining_ntd,'open' if plan.remaining_ntd else 'settled',event,version,identity))
    if cash_refund_only and defer_case_refund:
        return
    if plan.separate_amount_ntd:
        amount=_correct_unpaid_opposite(cursor,row,plan.separate_direction,plan.separate_amount_ntd,key,actor,reason,version)
        if not amount:
            return
        child='client-correction:'+sha256((identity+':'+key).encode()).hexdigest()
        kind='refund' if plan.separate_direction=='payable_to_client' else 'adjustment'
        if kind == 'refund' and projected_refund_due_date is not None:
            # The child is a new payable; do not inherit the settled receivable date.
            row = {**row, 'due_date': projected_refund_due_date}
        event=_obligation_event(cursor,row,child,kind,plan.separate_direction,0,amount,key,actor,reason,version,identity)
        ClientObligationWriter(cursor).establish_correction_detail((child,case_no,kind,plan.separate_direction,identity,amount,row['due_date'],event,version))
        if kind=='refund':
            cursor.execute('INSERT INTO client_refund_recipient_snapshots(refund_obligation_identity,case_no,bank_code,bank_account,source_kind) '
                "SELECT %s,case_no,bank_code,bank_account,'amount_correction' FROM client_refund_recipient_snapshots WHERE refund_obligation_identity=%s",(child,identity))
            if cursor.rowcount==0:
                from infrastructure.mysql.client_receipt_reconciliation_repository import _insert_refund_recipient_snapshot
                _insert_refund_recipient_snapshot(cursor,child,case_no,'amount_correction',require_complete=False)


def _correct_unpaid_opposite(cursor,source,direction,amount,key,actor,reason,version):
    """Recalculate unconsumed differences of this exact source first.

    This never offsets bank cash, other cases, manual amounts or a child with
    payment history. It prevents a repeated correction from manufacturing both
    a new refund and an obsolete, entirely unpaid collection for the same cause.
    """
    cursor.execute('SELECT o.*,e.after_amount_ntd nominal FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id '
        "WHERE o.source_obligation_identity=%s AND o.obligation_identity LIKE 'client-correction:%%' AND o.status='open' AND o.direction<>%s "
        'AND NOT EXISTS(SELECT 1 FROM client_ledger_obligation_allocations a WHERE a.obligation_identity=o.obligation_identity) '
        'AND NOT EXISTS(SELECT 1 FROM client_finance_noncash_events n WHERE n.target_identity=o.obligation_identity) '
        "AND NOT EXISTS(SELECT 1 FROM client_finance_amount_controls c WHERE c.obligation_identity=o.obligation_identity AND c.amount_mode='manual') ORDER BY o.obligation_identity FOR UPDATE",(source['obligation_identity'],direction))
    for row in cursor.fetchall():
        if not amount:
            break
        corrected=min(amount,int(row['amount_due_ntd']));remaining=int(row['amount_due_ntd'])-corrected
        event=_obligation_event(cursor,row,row['obligation_identity'],row['obligation_type'],row['direction'],int(row['nominal']),int(row['nominal'])-corrected,key+':pending',actor,reason,version,row['source_obligation_identity'])
        ClientObligationWriter(cursor).replace_adjusted_detail(
            (remaining,'open' if remaining else 'cancelled',event,version,row['obligation_identity']))
        cursor.execute("UPDATE client_finance_amount_controls SET computed_ntd=%s,effective_ntd=%s WHERE obligation_identity=%s AND amount_mode='automatic'",(int(row['nominal'])-corrected,int(row['nominal'])-corrected,row['obligation_identity']))
        amount-=corrected
    return amount


def _has_separate_correction(cursor,identity):
    cursor.execute("SELECT 1 FROM client_obligations WHERE source_obligation_identity=%s AND obligation_identity LIKE 'client-correction:%%' LIMIT 1",(identity,))
    return cursor.fetchone() is not None


def _obligation_event(cursor,row,identity,kind,direction,before,after,key,actor,reason,version,source,*,establishing=False):
    eventkey='client-amount:'+sha256((key+':'+identity).encode()).hexdigest()
    cursor.execute('INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,source_event_identity,source_obligation_identity,expected_account_version,idempotency_key,actor,reason) '
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",(identity,row['case_no'],kind,direction,'established' if establishing or source is not None else 'adjusted',before,after,row['due_date'] if before else None,row['due_date'],eventkey,source,version-1,eventkey,actor,reason))
    return int(cursor.lastrowid)


def persist_controlled_client_stage(cursor, command, stage):
    """Intercept only amounts already under manual/control or noncash treatment."""
    return persist_controlled_client_amount(cursor,command,stage.payment_stage.value,stage.amount.amount,stage.due_date)[0]


def persist_controlled_client_amount(cursor,command,kind,computed,due_date=None, *, create_linked_refund: bool = False, defer_case_refund: bool = False,
                                     projected_refund_due_date: date | None = None):
    cursor.execute('SELECT o.obligation_identity,o.status,c.amount_mode,c.computed_ntd,c.effective_ntd FROM client_obligations o '
        'LEFT JOIN client_finance_amount_controls c ON c.obligation_identity=o.obligation_identity '
        'WHERE o.case_no=%s AND o.obligation_type=%s FOR UPDATE',(command.candidate.case_no,kind))
    row=cursor.fetchone()
    if not row:
        return False,False
    identity=row['obligation_identity']
    if (row['amount_mode'] is None and not create_linked_refund
            and not _noncash(cursor,identity) and row['status']!='settled'):
        return False,False
    if row['amount_mode'] is None:
        cursor.execute('SELECT e.after_amount_ntd FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s',(identity,))
        before=int(cursor.fetchone()['after_amount_ntd'])
        cursor.execute("INSERT INTO client_finance_amount_controls(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) VALUES(%s,%s,'automatic',%s,%s)",(identity,command.candidate.case_no,before,before))
        row={**row,'amount_mode':'automatic','computed_ntd':before,'effective_ntd':before}
    effective=int(row['effective_ntd']) if row['amount_mode']=='manual' else computed
    changed=False
    key='client-source:'+sha256((command.idempotency_key.value+':'+identity).encode()).hexdigest()
    if computed!=int(row['computed_ntd']) or effective!=int(row['effective_ntd']):
        _set_client_amount(cursor,command.candidate.case_no,identity,effective,int(row['effective_ntd']),key,
            command.actor.actor_id,command.reason,command.candidate.resulting_account_version,
            cash_refund_only=kind in {'deposit', 'first', 'second'},
            defer_case_refund=defer_case_refund and kind in {'deposit', 'first', 'second'},
            projected_refund_due_date=projected_refund_due_date)
        _amount_event(cursor,identity,'source_update',int(row['effective_ntd']),effective,computed,key,sha256(key.encode()).hexdigest(),command.actor.actor_id,command.reason)
        cursor.execute('UPDATE client_finance_amount_controls SET computed_ntd=%s,effective_ntd=%s WHERE obligation_identity=%s',(computed,effective,identity))
        changed=True
    cursor.execute('SELECT o.*,e.after_amount_ntd nominal FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id WHERE o.obligation_identity=%s FOR UPDATE',(identity,))
    source=cursor.fetchone()
    if row['amount_mode']=='manual' and due_date is None:
        due_date=source['due_date']
    if source['status']=='open' and source['due_date']!=due_date:
        date_key=key+':due'
        cursor.execute('INSERT INTO client_obligation_events(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,source_event_identity,source_obligation_identity,expected_account_version,idempotency_key,actor,reason) '
            "VALUES(%s,%s,%s,%s,'adjusted',%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s)",(identity,source['case_no'],source['obligation_type'],source['direction'],int(source['nominal']),int(source['nominal']),source['due_date'],due_date,date_key,command.candidate.expected_account_version,date_key,command.actor.actor_id,command.reason))
        ClientObligationWriter(cursor).replace_due_date_and_version((due_date,int(cursor.lastrowid),command.candidate.resulting_account_version,identity))
        changed=True
    return True,changed
