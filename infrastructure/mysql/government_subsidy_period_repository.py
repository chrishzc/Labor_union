"""
File: government_subsidy_period_repository.py
Description: 政府補助整期核銷 MySQL repository，由上層單一交易擁有 commit。
"""
from collections import defaultdict
from dataclasses import replace
from typing import Any
from infrastructure.mysql.accounting_due_date import effective_end_date_sql
from infrastructure.mysql.ordered_government_subsidy_source import load_ordered_subsidy_source
from infrastructure.mysql.pricing_configuration_repository import load_case_ordered_service_plans
from domains.government_subsidy.period_reconciliation import (
    PeriodReconciliationConflict, SubsidyPeriod, SubsidyPeriodLine,
)
from subsystems.government_subsidy.period_reconciliation import CasePeriodCoverage, PeriodBankRow, PeriodCoverage, SubsidyPeriodView,GovernmentAmountChange
from subsystems.government_subsidy.reconciliation_register_query import (
    ESTABLISHED_ORDER_STATUSES, SubsidyReceivableEstimate, _select_established_cases, project_receivable_estimate,
)


_ACTIVE = "entry.reversal_of_id IS NULL AND NOT EXISTS (SELECT 1 FROM government_subsidy_period_entries reversal WHERE reversal.reversal_of_id=entry.id) AND NOT EXISTS(SELECT 1 FROM government_subsidy_period_operations op WHERE op.bank_entry_id=entry.id)"
_RECOVERED = "(SELECT COALESCE(SUM(ledger.amount_ntd-COALESCE((SELECT SUM(reversed.amount_ntd) FROM client_ledger_entries reversed WHERE reversed.reversal_of_entry_id=ledger.id),0)),0) FROM government_subsidy_period_members member JOIN client_ledger_entries ledger ON ledger.case_no=member.case_no AND ledger.entry_type='subsidy_advance' WHERE member.receipt_id=entry.id AND ledger.occurred_on<=entry.paid_on)"


def query_case_subsidy_amount(connection, case_no, *, lock=False):
    """S uses the government owner's calculation, independent of scheme/payables."""
    sources = _select_established_cases(connection, None, None, case_no=case_no, lock=lock)
    estimate = _project_case_subsidy(sources)
    with connection.cursor() as cursor:
        cursor.execute('SELECT amount_mode,effective_ntd FROM government_subsidy_amount_controls WHERE case_no=%s'
                       + (' FOR UPDATE' if lock else ''), (case_no,))
        control = cursor.fetchone()
    return _apply_subsidy_amount_control(estimate, control)


def _project_case_subsidy(sources: list[dict]) -> SubsidyReceivableEstimate:
    if len(sources) != 1:
        return SubsidyReceivableEstimate(None, 'subsidy_case_source_missing')
    source = sources[0]
    return project_receivable_estimate(source, require_frozen_rate=str(source['order_status']).startswith('歷史'))


def _apply_subsidy_amount_control(estimate: SubsidyReceivableEstimate, control: dict | None) -> SubsidyReceivableEstimate:
    if control and control['amount_mode'] == 'manual':
        return SubsidyReceivableEstimate(int(control['effective_ntd']), None, manually_controlled=True)
    return estimate


def query_case_subsidy_amount_batch(
    connection: Any, case_nos: tuple[str, ...],
) -> dict[str, SubsidyReceivableEstimate | LookupError | ValueError]:
    if not case_nos:
        return {}
    sources: dict[str, list[dict]] = defaultdict(list)
    for row in _select_established_cases(connection, None, None, case_nos=case_nos):
        sources[row['case_no']].append(row)
    marks = ','.join('%s' for _ in case_nos)
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT case_no,amount_mode,effective_ntd FROM government_subsidy_amount_controls WHERE case_no IN ({marks})',
            case_nos,
        )
        controls = {row['case_no']: row for row in cursor.fetchall()}
    result: dict[str, SubsidyReceivableEstimate | LookupError | ValueError] = {}
    for case_no in case_nos:
        try:
            result[case_no] = _apply_subsidy_amount_control(_project_case_subsidy(sources[case_no]), controls.get(case_no))
        except (LookupError, ValueError) as error:
            result[case_no] = error
    return result


class MySqlGovernmentSubsidyPeriodRepository:
    def __init__(self, connection):
        self.connection = connection

    def candidate_end_dates(self, paid_on, *, lock=False):
        placeholders = ",".join("%s" for _ in ESTABLISHED_ORDER_STATUSES)
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {effective_end_date_sql('o')} AS service_end_date,o.case_no,o.status AS order_status,"
                "o.pricing_override_event_id,o.pricing_policy_id,o.service_days FROM orders o "
                f"WHERE status IN ({placeholders}) AND ({effective_end_date_sql('o')}<=%s "
                "OR o.pricing_override_event_id IS NOT NULL) "
                "ORDER BY case_no" + (" FOR UPDATE" if lock else ""),
                (*ESTABLISHED_ORDER_STATUSES, paid_on),
            )
            dates = set()
            for raw in cursor.fetchall():
                row = dict(raw)
                ordered = load_ordered_subsidy_source(cursor, row, lock=lock)
                end = ordered.projection.service_end if ordered is not None else row["service_end_date"]
                if end is not None and end <= paid_on:
                    dates.add(end)
            return tuple(sorted(dates))

    def bank_paid_on(self, bank_row_id):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT transaction_date FROM finance_import_rows WHERE id=%s", (bank_row_id,))
            row = cursor.fetchone()
            return row["transaction_date"] if row else None

    def query(self, period, *, lock=False):
        with self.connection.cursor() as cursor:
            if lock:
                cursor.execute('INSERT IGNORE INTO government_subsidy_period_years(period_year) VALUES (%s)', (period.year,))
            cursor.execute('SELECT aggregate_version FROM government_subsidy_period_years WHERE period_year=%s' +
                           (' FOR UPDATE' if lock else ''), (period.year,))
            root = cursor.fetchone()
            version = int(root['aggregate_version']) if root else 0
            sources = _select_established_cases(self.connection, period.start, period.end, lock=lock)
            by_case = {}
            for source in sources:
                estimate = project_receivable_estimate(source)
                line = SubsidyPeriodLine(source['case_no'], source['actual_end_date'], estimate.amount_ntd, estimate.unavailable_reason)
                if line.case_no in by_case and by_case[line.case_no] != line:
                    raise PeriodReconciliationConflict('subsidy_period_source_ambiguous')
                by_case[line.case_no] = line
            from infrastructure.mysql.government_period_difference_repository import apply_amount_controls,period_difference_views
            lines,controls = apply_amount_controls(cursor,tuple(by_case.values()))
            by_case={line.case_no:line for line in lines}
            cursor.execute('SELECT entry.id,entry.period_unit,entry.period_year,entry.period_index,entry.amount_ntd,'+_RECOVERED+' recovered_advance_ntd FROM government_subsidy_period_entries entry WHERE ' + _ACTIVE +
                ' AND entry.period_start<%s AND entry.period_end>%s ORDER BY entry.id', (period.end, period.start))
            coverage = tuple(PeriodCoverage(int(row['id']), SubsidyPeriod(row['period_unit'], row['period_year'], row['period_index']),
                                           int(row['amount_ntd']), int(row['recovered_advance_ntd'])) for row in cursor.fetchall())
            balances,operations=period_difference_views(cursor,[c.receipt_id for c in coverage])
            originals={b.root_receipt_id:b for b in balances if b.kind=='original'}
            coverage=tuple(replace(c,settled=originals[c.receipt_id].settled) if c.receipt_id in originals else c for c in coverage)
            # A case moved to a different month/year after receipt remains attached to its immutable receipt.
            blocked = []
            if lines:
                cursor.execute('SELECT DISTINCT member.case_no FROM government_subsidy_period_members member '
                    'JOIN government_subsidy_period_entries entry ON entry.id=member.receipt_id WHERE ' + _ACTIVE +
                    ' AND member.case_no IN (' + ','.join(['%s'] * len(lines)) + ')', tuple(line.case_no for line in lines))
                blocked = [row['case_no'] for row in cursor.fetchall()]
            # Preserved legacy cash is evidence of payment, never permission to collect it again.
            current_cases = tuple(by_case)
            bound_cases = (" OR item.case_no IN (" + ",".join(["%s"] * len(current_cases)) + ")") if current_cases else ""
            cursor.execute("SELECT DISTINCT item.case_no,o.pricing_override_event_id FROM subsidy_claim_batch_items item "
                "JOIN government_subsidy_allocations allocation ON allocation.claim_item_id=item.id "
                f"JOIN orders o ON o.case_no=item.case_no WHERE ({effective_end_date_sql('o')}>=%s "
                f"AND {effective_end_date_sql('o')}<%s{bound_cases}) GROUP BY item.case_no,o.pricing_override_event_id "
                "HAVING SUM(CASE WHEN allocation.allocation_type='receipt' THEN allocation.allocated_amount ELSE -allocation.allocated_amount END)>0",
                (period.start, period.end, *current_cases))
            for row in cursor.fetchall():
                if row["case_no"] in by_case or not load_case_ordered_service_plans(cursor, row, lock=lock):
                    blocked.append(row["case_no"])
            cursor.execute('SELECT member.* FROM government_subsidy_period_members member '
                'JOIN government_subsidy_period_entries entry ON entry.id=member.receipt_id WHERE ' + _ACTIVE +
                ' AND member.service_end_date>=%s AND member.service_end_date<%s ORDER BY member.case_no', (period.start,period.end))
            recorded = tuple(SubsidyPeriodLine(row['case_no'],row['service_end_date'],int(row['amount_ntd']),None) for row in cursor.fetchall())
            from infrastructure.mysql.government_period_difference_repository import recorded_case_amount_control
            controls=(*controls,*(recorded_case_amount_control(self.connection,cursor,line) for line in recorded if line.case_no not in by_case))
            changed = tuple(sorted(set(line.case_no for line in recorded if by_case.get(line.case_no) != line) |
                {line.case_no for line in lines if any(item.period.contains(line.service_end_date) for item in coverage)
                 and line.case_no not in {record.case_no for record in recorded}}))
            cases=sorted({line.case_no for line in (*lines,*recorded)})
            changes=()
            if cases:
                cursor.execute('SELECT * FROM government_subsidy_amount_changes WHERE case_no IN ('+','.join(['%s']*len(cases))+') ORDER BY id',tuple(cases))
                changes=tuple(GovernmentAmountChange(r['case_no'],r['action'],int(r['before_ntd']),int(r['after_ntd']),int(r['computed_ntd']),r['reason'],r['actor'],str(r['confirmed_on'])) for r in cursor.fetchall())
        total = sum(line.amount_ntd for line in lines) if all(line.amount_ntd is not None for line in lines) else None
        return SubsidyPeriodView(period, version, lines, total, coverage, tuple(sorted(set(blocked))),recorded,changed,
                                 bool(lines) and total is not None and total > 0 and not coverage and not blocked,balances,controls,operations,changes)

    def apply_difference(self,command):
        from infrastructure.mysql.government_period_difference_repository import apply_government_difference
        return apply_government_difference(self,command)

    def find_replay(self, key, command):
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT id,period_unit,period_year,period_index,finance_import_row_id,reversal_of_id '
                           'FROM government_subsidy_period_entries WHERE idempotency_key=%s FOR UPDATE', (key,))
            row = cursor.fetchone()
        if row is None:
            return None
        actual = tuple(row[name] for name in ('period_unit','period_year','period_index','finance_import_row_id','reversal_of_id'))
        if actual != command:
            raise PeriodReconciliationConflict('subsidy_period_idempotency_conflict')
        return int(row['id'])

    def bank_amount(self, bank_row_id, *, reversal=False, lock=True):
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT bank.credit,bank.debit,bank.currency,bank.transaction_date,bank.direction,bank.reconciliation_status, '
                'bank.format_id,bank.memo,bank.bank_references,classification.reason AS classification_event_reason, '
                'classification.disposition,COALESCE(classification.classification_type,bank.classification_type) classification_type, '
                'EXISTS(SELECT 1 FROM finance_import_integrity_events issue WHERE issue.finance_import_row_id=bank.id AND issue.active=1 '
                'AND issue.id=(SELECT MAX(latest.id) FROM finance_import_integrity_events latest WHERE latest.batch_id=issue.batch_id '
                'AND latest.finance_import_row_id=issue.finance_import_row_id AND latest.issue_code=issue.issue_code)) has_active_integrity '
                'FROM finance_import_rows bank LEFT JOIN finance_import_classification_events classification '
                'ON classification.id=(SELECT MAX(latest.id) FROM finance_import_classification_events latest '
                'WHERE latest.finance_import_row_id=bank.id) WHERE bank.id=%s' + (' FOR UPDATE' if lock else ''), (bank_row_id,))
            row = cursor.fetchone()
            memo_text = str(row.get('memo') or '') if row else ''
            is_stale_non_gov_taishin = bool(
                row and not reversal
                and row.get('format_id') == 'taishin'
                and row.get('direction') == 'incoming'
                and (row.get('classification_event_reason') or 'initial_bank_classification') == 'initial_bank_classification'
                and '"manual_supplement"' not in str(row.get('bank_references') or '')
                and '新竹市政府' not in memo_text
                and '新竹市府' not in memo_text
            )
            if (row is None or is_stale_non_gov_taishin or row['currency'] not in (None,'TWD','NTD') or row['transaction_date'] is None
                    or row['reconciliation_status']!='pending'
                    or row.get('disposition')=='blocked' or row.get('has_active_integrity')
                    or (row['classification_type'] not in ('government_subsidy', 'review', 'receivable') if not reversal else row['classification_type'] not in ('government_subsidy', 'review', 'subsidy_return', 'payable'))
                    or row['direction'] != ('outgoing' if reversal else 'incoming')):
                raise PeriodReconciliationConflict('subsidy_period_bank_invalid')
            amount, other = (row['debit'], row['credit']) if reversal else (row['credit'], row['debit'])
            if amount is None or amount <= 0 or int(amount) != amount or (other or 0) != 0:
                raise PeriodReconciliationConflict('subsidy_period_bank_invalid')
            cursor.execute('SELECT id FROM government_subsidy_period_entries WHERE finance_import_row_id=%s UNION ALL '
                'SELECT id FROM government_subsidy_transactions WHERE finance_import_row_id=%s UNION ALL '
                'SELECT id FROM finance_import_reconciliation_receipts WHERE finance_import_row_id=%s UNION ALL '
                'SELECT id FROM client_ledger_entries WHERE finance_import_row_id=%s UNION ALL '
                'SELECT id FROM staff_payout_events WHERE finance_import_row_id=%s',
                (bank_row_id, bank_row_id, bank_row_id,bank_row_id,bank_row_id))
            if cursor.fetchone():
                raise PeriodReconciliationConflict('subsidy_period_bank_already_used')
        return int(amount)

    def bank_rows(self) -> tuple[PeriodBankRow, ...]:
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT bank.id,bank.transaction_date,bank.credit,bank.debit FROM finance_import_rows bank "
                "LEFT JOIN finance_import_classification_events classification ON classification.id=(SELECT MAX(latest.id) "
                "FROM finance_import_classification_events latest WHERE latest.finance_import_row_id=bank.id) "
                "WHERE COALESCE(classification.classification_type,bank.classification_type)='government_subsidy' "
                "AND NOT (bank.format_id='taishin' AND bank.direction='incoming' "
                "AND COALESCE(classification.reason,'initial_bank_classification')='initial_bank_classification' "
                "AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(bank.bank_references,'$.source')),'')<>'manual_supplement' "
                "AND LOCATE('新竹市政府',COALESCE(bank.memo,''))=0 AND LOCATE('新竹市府',COALESCE(bank.memo,''))=0) "
                "AND bank.reconciliation_status='pending' "
                "AND COALESCE(classification.disposition,'')<>'blocked' "
                "AND NOT EXISTS(SELECT 1 FROM finance_import_integrity_events issue WHERE issue.finance_import_row_id=bank.id AND issue.active=1 AND issue.id=(SELECT MAX(latest.id) FROM finance_import_integrity_events latest WHERE latest.batch_id=issue.batch_id AND latest.finance_import_row_id=issue.finance_import_row_id AND latest.issue_code=issue.issue_code)) "
                "AND NOT EXISTS(SELECT 1 FROM government_subsidy_period_entries entry WHERE entry.finance_import_row_id=bank.id) "
                "AND NOT EXISTS(SELECT 1 FROM government_subsidy_transactions old WHERE old.finance_import_row_id=bank.id) "
                "AND NOT EXISTS(SELECT 1 FROM finance_import_reconciliation_receipts receipt WHERE receipt.finance_import_row_id=bank.id) "
                "ORDER BY bank.transaction_date DESC,bank.id DESC LIMIT 200")
            return tuple({'id': int(row['id']), 'paid_on': row['transaction_date'],
                          'amount_ntd': int(row['credit'] or 0) - int(row['debit'] or 0)} for row in cursor.fetchall())

    def case_coverage(self, case_no: str) -> CasePeriodCoverage:
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT {effective_end_date_sql('o')} service_end_date,o.case_no,o.status AS order_status,"
                           "o.pricing_override_event_id,o.pricing_policy_id,o.service_days FROM orders o WHERE case_no=%s",(case_no,))
            row = cursor.fetchone()
            if row is None:
                raise PeriodReconciliationConflict('subsidy_case_not_found')
            ordered = load_ordered_subsidy_source(cursor, row)
            end = ordered.projection.service_end if ordered is not None else row['service_end_date']
            cursor.execute('SELECT entry.id,entry.period_unit,entry.period_year,entry.period_index,entry.amount_ntd,'+_RECOVERED+' recovered_advance_ntd,member.service_end_date,member.amount_ntd member_amount_ntd '
                'FROM government_subsidy_period_members member JOIN government_subsidy_period_entries entry ON entry.id=member.receipt_id '
                'WHERE member.case_no=%s AND '+_ACTIVE+' ORDER BY entry.id',(case_no,))
            coverage = tuple({'receipt_id':int(record['id']),
                'label':SubsidyPeriod(record['period_unit'],record['period_year'],record['period_index']).label,
                'amount_ntd':int(record['amount_ntd']),'recorded_case_amount_ntd':int(record['member_amount_ntd']),
                'recorded_service_end_date':record['service_end_date'],
                'recovered_advance_ntd':int(record['recovered_advance_ntd'])} for record in cursor.fetchall())
            from infrastructure.mysql.government_period_difference_repository import period_difference_views
            balances,_=period_difference_views(cursor,[c['receipt_id'] for c in coverage])
            originals={b.root_receipt_id:b for b in balances if b.kind=='original'}
            coverage=tuple({**c,'settled':originals[c['receipt_id']].settled if c['receipt_id'] in originals else True} for c in coverage)
            return {'case_no':case_no,'service_end_date':end,'amount_ntd':query_case_subsidy_amount(self.connection, case_no).amount_ntd,'coverage':coverage}

    def save(self, view, bank_row_id, key, actor):
        with self.connection.cursor() as cursor:
            period = view.period
            # Current client accounts serialize refund payout classification and government recovery.
            for line in sorted(view.lines, key=lambda item: item.case_no):
                cursor.execute('SELECT case_no FROM client_finance_accounts WHERE case_no=%s FOR UPDATE', (line.case_no,))
                cursor.fetchall()
            identity = self._insert(cursor, period, bank_row_id, view.total_ntd, None, key, actor)
            for line in view.lines:
                cursor.execute('INSERT INTO government_subsidy_period_members(receipt_id,case_no,service_end_date,amount_ntd) '
                               'VALUES (%s,%s,%s,%s)', (identity,line.case_no,line.service_end_date,line.amount_ntd))
                cursor.execute("INSERT IGNORE INTO government_subsidy_amount_controls(case_no,period_year,amount_mode,computed_ntd,effective_ntd) VALUES(%s,%s,'automatic',%s,%s)",
                    (line.case_no,period.year,line.amount_ntd,line.amount_ntd))
            from infrastructure.mysql.government_period_difference_repository import initialize_balance
            initialize_balance(cursor,identity,sum(line.amount_ntd for line in view.lines),view.total_ntd)
            self._advance_version(cursor, period.year)
            # The government receipt and a newly confirmed customer return share this outer UoW.
            from hashlib import sha256
            from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
            from infrastructure.mysql.automatic_client_accounting import synchronize_terminal_subsidy_outcomes
            for line in view.lines:
                child_key = 'government-return:' + sha256((key + ':' + line.case_no).encode()).hexdigest()
                synchronize_terminal_subsidy_outcomes(cursor, line.case_no, actor=ActorContext(actor),
                    key=IdempotencyKey(child_key), correlation_id=CorrelationId('government-period:' + str(identity)),
                    source_family='government-period', source_id=identity)
            from infrastructure.mysql.client_subsidy_obligation_writer import attempt_subsidy_coverage
            for line in sorted(view.lines, key=lambda item: item.case_no):
                attempt_subsidy_coverage(
                    self.connection, case_no=line.case_no, actor=actor,
                    reason='Government period receipt reconciled',
                )
            return identity

    def reverse(self, receipt_id, bank_row_id, key, actor):
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT * FROM government_subsidy_period_entries WHERE id=%s', (receipt_id,))
            row = cursor.fetchone()
            if not row or row['reversal_of_id'] is not None:
                raise PeriodReconciliationConflict('subsidy_period_receipt_not_found')
            period = SubsidyPeriod(row['period_unit'],row['period_year'],row['period_index'])
            replay = self.find_replay(key,(period.unit,period.year,period.index,bank_row_id,receipt_id))
            if replay is not None:
                return replay
            cursor.execute('SELECT aggregate_version FROM government_subsidy_period_years WHERE period_year=%s FOR UPDATE', (period.year,))
            cursor.fetchone()
            cursor.execute('SELECT expected_ntd,received_ntd,recognized_ntd,returned_ntd FROM government_subsidy_period_balances WHERE root_receipt_id=%s',(receipt_id,))
            balances=cursor.fetchall()
            cursor.execute('SELECT 1 FROM government_subsidy_period_operations op JOIN government_subsidy_period_balances b ON b.balance_identity=op.balance_identity WHERE b.root_receipt_id=%s LIMIT 1',(receipt_id,))
            if cursor.fetchone() or any(int(b['expected_ntd'])!=int(row['amount_ntd']) or int(b['received_ntd'])!=int(row['amount_ntd']) or int(b['recognized_ntd']) or int(b['returned_ntd']) for b in balances):
                raise PeriodReconciliationConflict('subsidy_period_difference_requires_original_flow')
            cursor.execute('SELECT id FROM government_subsidy_period_entries WHERE reversal_of_id=%s', (receipt_id,))
            if cursor.fetchone():
                raise PeriodReconciliationConflict('subsidy_period_already_reversed')
            # The period lock precedes the affected Orders/Client roots, just as
            # in reconciliation. Lock only members of this immutable receipt.
            cursor.execute('SELECT case_no FROM government_subsidy_period_members '
                           'WHERE receipt_id=%s ORDER BY case_no', (receipt_id,))
            cases = tuple(member['case_no'] for member in cursor.fetchall())
            for case_no in cases:
                cursor.execute('SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE', (case_no,))
                cursor.fetchall()
            accounting_cases = []
            for case_no in cases:
                cursor.execute('SELECT case_no FROM client_finance_accounts WHERE case_no=%s FOR UPDATE', (case_no,))
                if cursor.fetchone():
                    accounting_cases.append(case_no)
            if self.bank_amount(bank_row_id,reversal=True) != int(row['amount_ntd']):
                raise PeriodReconciliationConflict('subsidy_period_amount_mismatch')
            identity = self._insert(cursor,period,bank_row_id,row['amount_ntd'],receipt_id,key,actor)
            self._advance_version(cursor,period.year)
            if accounting_cases:
                from infrastructure.mysql.client_subsidy_coverage_receipt_repository import SubsidyCoverageReceiptConflict
                from infrastructure.mysql.client_subsidy_obligation_writer import reverse_subsidy_coverage_for_source

                try:
                    for case_no in accounting_cases:
                        reverse_subsidy_coverage_for_source(
                            self.connection, case_no=case_no, source_kind="government_receipt",
                            source_id=receipt_id, source_event_identity=f"government-period:{identity}",
                            actor=actor, reason="Original government period receipt reversed",
                        )
                except SubsidyCoverageReceiptConflict as error:
                    raise PeriodReconciliationConflict(str(error)) from error
            return identity

    @staticmethod
    def _advance_version(cursor, year):
        cursor.execute('UPDATE government_subsidy_period_years SET aggregate_version=aggregate_version+1 WHERE period_year=%s', (year,))

    @staticmethod
    def _insert(cursor,period,bank_row_id,amount,reversal,key,actor):
        cursor.execute('INSERT INTO government_subsidy_period_entries(period_unit,period_year,period_index,period_start,period_end,'
            'finance_import_row_id,amount_ntd,reversal_of_id,paid_on,idempotency_key,actor) '
            'SELECT %s,%s,%s,%s,%s,id,%s,%s,transaction_date,%s,%s FROM finance_import_rows WHERE id=%s',
            (period.unit,period.year,period.index,period.start,period.end,amount,reversal,key,actor,bank_row_id))
        entry_id = int(cursor.lastrowid)
        cursor.execute(
            "UPDATE finance_import_rows SET reconciliation_status='reconciled', "
            "classification_type='government_subsidy' WHERE id=%s AND reconciliation_status='pending'",
            (bank_row_id,),
        )
        return entry_id
