"""Staff owner projection for one case, including effective historical facts."""
import json
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pymysql.connections import Connection

from domains.orders.lifecycle import OrderLifecycleStatus
from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount, selectable_staff_obligation
from subsystems.orders.historical_service_accounting_workflow import HISTORICAL_COMPLETED_SCHEDULE_FAMILY
from subsystems.staff_payables.case_accounting_query import (
    StaffAccountingAvailability, StaffAccountingItem, StaffAccountingTransaction,
)


def query_case_staff_accounting_availability(
    connection: Connection, case_no: str,
) -> tuple[StaffAccountingAvailability, ...]:
    """Read effective scheduling, or the historical basis when no formal scheduling exists."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.status,"
            "o.staff_payment_due_date,p.current_event_id AS day_event_id,"
            # Imported history may have a generation pointer for work-day evidence only.
            "CASE WHEN EXISTS(SELECT 1 FROM case_staff_assignments linked "
            "WHERE linked.case_no=o.case_no AND linked.generation_id=agg.effective_generation_id "
            "AND linked.status IN ('planned','active','completed')) OR EXISTS("
            "SELECT 1 FROM scheduling_command_receipts schedule_receipt "
            "WHERE schedule_receipt.case_no=o.case_no "
            "AND schedule_receipt.resulting_generation_id=agg.effective_generation_id) "
            "THEN agg.effective_generation_id END AS effective_generation_id,"
            "JSON_EXTRACT(day_event.result_snapshot,'$.accounting_pending') AS attribution_accounting_pending,"
            "(SELECT receipt.id FROM historical_order_adoption_receipts receipt "
            "WHERE receipt.case_no=o.case_no AND receipt.outcome='adopted' "
            "ORDER BY receipt.id DESC LIMIT 1) AS adoption_receipt_id "
            "FROM orders o LEFT JOIN scheduling_aggregates agg ON agg.case_no=o.case_no "
            "LEFT JOIN historical_service_day_projections p ON p.case_no=o.case_no "
            "LEFT JOIN historical_service_day_events day_event ON day_event.id=p.current_event_id "
            "AND day_event.case_no=o.case_no WHERE o.case_no=%s", (case_no,),
        )
        root = cursor.fetchone()
        if root is None or (root["adoption_receipt_id"] is None and root["day_event_id"] is None
                            and not str(root["status"]).startswith("歷史")):
            return ()
        formal_generation_id = root.get("effective_generation_id")
        if formal_generation_id is not None:
            cursor.execute(
                "SELECT a.id AS assignment_id,a.staff_id,s.name AS staff_name,s.union_no AS staff_union_no,"
                "COUNT(DISTINCT day.work_date) AS service_days,MAX(day.work_date) AS official_end_date,"
                "1 AS assignment_valid,0 AS pairing_evidence_count,NULL AS source_end_date "
                "FROM scheduling_generations g "
                "JOIN case_staff_assignments a ON a.generation_id=g.id AND a.case_no=g.case_no "
                "JOIN staff s ON s.id=a.staff_id "
                "LEFT JOIN staff_schedule day ON day.case_no=g.case_no AND day.generation_id=g.id "
                "AND day.assignment_id=a.id AND day.staff_id=a.staff_id "
                "AND day.effective_marker=1 AND day.is_work_day=1 "
                "WHERE g.case_no=%s AND g.id=%s AND g.status='effective' "
                "AND a.status IN ('planned','active','completed') "
                "GROUP BY a.id,a.staff_id,a.assignment_sequence,s.name,s.union_no "
                "ORDER BY a.assignment_sequence,a.id",
                (case_no, formal_generation_id),
            )
        elif root["day_event_id"] is not None:
            cursor.execute(
                "SELECT item.assignment_id,item.staff_id,item.actual_service_days AS service_days,s.name AS staff_name,s.union_no AS staff_union_no,"
                "a.id IS NOT NULL AS assignment_valid,"
                "(SELECT CASE WHEN COUNT(*)=1 THEN MIN(evidence.source_end_date) END "
                "FROM historical_order_pairing_evidence evidence "
                "WHERE evidence.receipt_id=%s AND evidence.assignment_id=item.assignment_id "
                "AND evidence.staff_id=item.staff_id) AS source_end_date,"
                "(SELECT COUNT(*) FROM historical_order_pairing_evidence evidence "
                "WHERE evidence.receipt_id=%s AND evidence.assignment_id=item.assignment_id "
                "AND evidence.staff_id=item.staff_id) AS pairing_evidence_count,"
                "(SELECT MAX(day.work_date) FROM scheduling_aggregates agg "
                "JOIN scheduling_command_receipts receipt ON receipt.case_no=agg.case_no "
                "AND receipt.resulting_generation_id=agg.effective_generation_id "
                "AND receipt.command_family=%s AND receipt.idempotency_key=event.idempotency_key "
                "JOIN scheduling_rebuild_lineage lineage ON lineage.rebuild_event_id=receipt.rebuild_event_id "
                "AND lineage.new_generation_id=receipt.resulting_generation_id "
                "AND lineage.old_assignment_identity=CONCAT('assignment:',item.assignment_id) "
                "JOIN staff_schedule day ON day.case_no=agg.case_no AND day.generation_id=agg.effective_generation_id "
                "AND day.assignment_id=lineage.new_assignment_id AND day.staff_id=item.staff_id "
                "AND day.effective_marker=1 AND day.is_work_day=1 "
                "WHERE agg.case_no=event.case_no) AS official_end_date "
                "FROM historical_service_day_items item "
                "JOIN historical_service_day_events event ON event.id=item.event_id "
                "LEFT JOIN case_staff_assignments a ON a.id=item.assignment_id "
                "AND a.staff_id=item.staff_id AND a.case_no=%s "
                "LEFT JOIN staff s ON s.id=item.staff_id "
                "WHERE item.event_id=%s ORDER BY item.item_ordinal",
                (root["adoption_receipt_id"], root["adoption_receipt_id"], HISTORICAL_COMPLETED_SCHEDULE_FAMILY,
                 case_no, root["day_event_id"]),
            )
        else:
            cursor.execute(
                "SELECT evidence.assignment_id,evidence.staff_id,NULL AS service_days,s.name AS staff_name,s.union_no AS staff_union_no,"
                "a.id IS NOT NULL AS assignment_valid,evidence.source_end_date,1 AS pairing_evidence_count "
                "FROM historical_order_pairing_evidence evidence "
                "JOIN historical_order_adoption_receipts receipt ON receipt.id=evidence.receipt_id "
                "LEFT JOIN case_staff_assignments a ON a.id=evidence.assignment_id "
                "AND a.staff_id=evidence.staff_id AND a.case_no=receipt.case_no "
                "LEFT JOIN staff s ON s.id=evidence.staff_id "
                "WHERE evidence.receipt_id=%s AND evidence.resolution <> 'blank' ORDER BY evidence.assignment_id",
                (root["adoption_receipt_id"],),
            )
        sources = tuple(cursor.fetchall())
        amount = effective_staff_obligation_amount("o")
        cursor.execute(
            "SELECT o.assignment_id,o.staff_id,s.name AS staff_name,s.union_no AS staff_union_no,o.obligation_identity,o.due_date,"
            + amount + " AS expected_ntd,"
            "(COALESCE(p.status='completed',0) OR COALESCE(h.confirmation_kind IN ('paid','settled'),0)) AS settled,"
            "EXISTS(SELECT 1 FROM staff_obligation_installments part "
            "WHERE part.obligation_identity=o.obligation_identity AND part.amount_ntd>0) AS has_installments,"
            "EXISTS(SELECT 1 FROM staff_obligation_installments part "
            "WHERE part.obligation_identity=o.obligation_identity AND part.amount_ntd>0 "
            "AND part.due_date IS NULL) AS missing_installment_date,"
            "EXISTS(SELECT 1 FROM staff_obligation_installments part "
            "WHERE part.obligation_identity=o.obligation_identity AND part.amount_ntd>0 "
            "AND part.funding_kind='client' AND part.due_date IS NULL) AS missing_client_date,"
            "EXISTS(SELECT 1 FROM staff_obligation_installments part "
            "WHERE part.obligation_identity=o.obligation_identity AND part.amount_ntd>0 "
            "AND part.funding_kind='subsidy' AND part.due_date IS NULL) AS missing_subsidy_date "
            "FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
            "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
            "LEFT JOIN historical_staff_payout_projections h ON h.obligation_identity=o.obligation_identity "
            "AND h.amount_snapshot_ntd=" + amount + " AND h.obligation_payroll_version=o.payroll_version "
            "WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status<>'cancelled' "
            "AND " + selectable_staff_obligation("o") + " ORDER BY o.obligation_identity", (case_no,),
        )
        obligations = tuple(cursor.fetchall())
        if formal_generation_id is not None and sources:
            obligations = _bind_formal_payables_to_schedule(cursor, case_no, sources, obligations)

    raw_pending = root.get("attribution_accounting_pending")
    if isinstance(raw_pending, str):
        raw_pending = json.loads(raw_pending)
    attribution_pending = tuple(code for code in raw_pending if isinstance(code, str)) if isinstance(raw_pending, list) else ()
    source_by_person = {}
    for row in sources:
        source_by_person.setdefault((row["assignment_id"], row["staff_id"]), []).append(row)
    people = tuple(dict.fromkeys((*source_by_person, *((row["assignment_id"], row["staff_id"]) for row in obligations))))
    if not people:
        return (StaffAccountingAvailability(
            None, None, "", (), "needs_review", ("historical_payroll_unique_assignment_required",),
        ),)
    result: list[StaffAccountingAvailability] = []
    baseline_preview = None
    dated_handoff = None
    for assignment_id, staff_id in people:
        person_sources = source_by_person.get((assignment_id, staff_id), ())
        source = person_sources[0] if len(person_sources) == 1 else None
        service_days = source.get("service_days") if source is not None else None
        formal = tuple(row for row in obligations if (row["assignment_id"], row["staff_id"]) == (assignment_id, staff_id))
        person = source or (formal[0] if formal else {})
        party = str(person.get("staff_name") or "")
        staff_union_no = person.get("staff_union_no")
        pairing_evidence_count = int(source["pairing_evidence_count"]) if source is not None else 0
        official_end_date = _availability_date(source.get("official_end_date")) if source is not None else None
        source_is_unique = source is not None and bool(source["assignment_valid"]) and (
            formal_generation_id is not None or pairing_evidence_count == 1 or official_end_date is not None
        )
        end_date = (official_end_date or _availability_date(source["source_end_date"])
                    if source is not None and source_is_unique else None)
        reasons: list[str] = []
        if len(person_sources) > 1 or (pairing_evidence_count > 1 and official_end_date is None):
            reasons.append("historical_payroll_assignment_source_ambiguous")
        estimated_self_pay = estimated_subsidy = None
        if formal:
            if formal_generation_id is None and (not person_sources or (source is not None and not source_is_unique)):
                reasons.append("historical_payroll_assignment_source_missing")
            if any(row["missing_installment_date"] for row in formal):
                reasons.append("historical_payroll_installment_date_pending")
                if end_date is not None:
                    if any(row["missing_client_date"] for row in formal):
                        estimated_self_pay = funding_due_date(end_date, directly_subsidized=False).isoformat()
                    if any(row["missing_subsidy_date"] for row in formal):
                        estimated_subsidy = funding_due_date(end_date, directly_subsidized=True).isoformat()
                else:
                    reasons.append("historical_payroll_end_date_missing")
            recorded_due = None
            if any(not row["has_installments"] and row["due_date"] is None for row in formal):
                reasons.append("historical_payroll_due_date_missing")
                recorded_due = _availability_date(root["staff_payment_due_date"])
                if recorded_due is None:
                    funding_known = False
                    if (len(people) == len(obligations) == 1 and source_is_unique and end_date is not None
                            and _positive_number(formal[0].get("expected_ntd"))):
                        from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

                        handoff = query_subsidy_payable_handoff(connection, case_no)
                        total = int(formal[0]["expected_ntd"])
                        subsidy = handoff.subsidy_ntd
                        if (handoff.staff_subsidy_reason is None and handoff.full_subsidy
                                and subsidy == total and handoff.scheme != "advance"):
                            funding_known = True
                            estimated_subsidy = funding_due_date(end_date, directly_subsidized=True).isoformat()
                        elif (handoff.staff_subsidy_reason is None
                                and handoff.scheme in {"split", "advance", "direct"}
                                and subsidy is not None and 0 <= subsidy <= total):
                            funding_known = True
                            if handoff.scheme == "split" and subsidy:
                                estimated_subsidy = funding_due_date(end_date, directly_subsidized=True).isoformat()
                            if handoff.scheme != "split" or subsidy < total:
                                estimated_self_pay = funding_due_date(end_date, directly_subsidized=False).isoformat()
                    if not funding_known:
                        reasons.append("historical_payroll_funding_source_missing")
                        if end_date is None:
                            reasons.append("historical_payroll_end_date_missing")
            elif any(not row["has_installments"] and not row["settled"] for row in formal):
                if dated_handoff is None:
                    from infrastructure.mysql.accounting_workspace_repository import query_subsidy_payable_handoff

                    dated_handoff = query_subsidy_payable_handoff(connection, case_no)
                if dated_handoff.staff_subsidy_reason is not None or (
                    dated_handoff.subsidy_ntd != 0 and dated_handoff.scheme not in {"advance", "direct"}
                ):
                    reasons.append("historical_payroll_funding_source_missing")
            result.append(StaffAccountingAvailability(
                assignment_id, staff_id, party, tuple(str(row["obligation_identity"]) for row in formal),
                "formal", tuple(reasons), estimated_self_pay, estimated_subsidy,
                recorded_due_date=recorded_due.isoformat() if recorded_due is not None else None,
                service_days=int(service_days) if service_days is not None else None,
                staff_union_no=staff_union_no,
            ))
            continue
        if formal_generation_id is not None:
            # A missing payable on a current formal assignment is not missing
            # historical pairing evidence. The formal correction owns creation.
            reasons.append("historical_payroll_obligation_not_established")
        elif not person_sources or (source is not None and not source_is_unique):
            reasons.append("historical_payroll_assignment_source_missing")
        estimated_amount = None
        if not reasons and official_end_date is not None:
            reasons.extend(attribution_pending)
        if not reasons:
            if root["status"] == "歷史訂單－帳務完成":
                reasons.append("historical_payroll_settled_source_required")
            elif root["status"] != "歷史訂單－服務完成":
                reasons.append("historical_service_not_completed")
            else:
                if baseline_preview is None:
                    from subsystems.payroll.historical_baseline_obligation_sync import synchronize_historical_payroll

                    baseline_preview = synchronize_historical_payroll(connection, case_no, dry_run=True)
                outcomes = baseline_preview.get("items") or [baseline_preview]
                matching = [row for row in outcomes if row.get("assignment_id") == assignment_id and row.get("staff_id") == staff_id]
                outcome = matching[0] if len(matching) == 1 else {}
                if outcome.get("action") == "created" and _positive_number(outcome.get("amount_ntd")):
                    estimated_amount = int(outcome["amount_ntd"])
                    if outcome.get("pending_reason"):
                        reasons.append(outcome["pending_reason"])
                else:
                    reasons.append(outcome.get("reason") or (
                        baseline_preview.get("reason") if not baseline_preview.get("items") else None
                    ) or "historical_payroll_baseline_preview_unmatched")
        result.append(StaffAccountingAvailability(
            assignment_id, staff_id, party, (), "not_established" if estimated_amount is not None else "needs_review",
            tuple(reasons), estimated_amount_ntd=estimated_amount,
            service_days=int(service_days) if service_days is not None else None,
            staff_union_no=staff_union_no,
        ))
    return tuple(result)



def _bind_formal_payables_to_schedule(cursor, case_no, sources, obligations):
    from infrastructure.mysql.order_terms_read_model import _select_payroll_assignment_ancestry

    # The payoff identity stays historical. A unique same-staff successor
    # can present it, but two successors cannot claim the same payable.
    ancestry = _select_payroll_assignment_ancestry(
        cursor, case_no, tuple({"id": row["assignment_id"], "staff_id": row["staff_id"]} for row in sources), False,
    )
    current = set(ancestry)
    successors = {}
    for identity, ancestors in ancestry.items():
        for ancestor in ancestors:
            successors.setdefault(ancestor, []).append(identity)
    return tuple(
        {**item, "assignment_id": matched[0]}
        if item["assignment_id"] not in current and len(matched := successors.get(item["assignment_id"], ())) == 1
        else item
        for item in obligations
    )

def _availability_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _positive_number(value: object) -> bool:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return False
    return number.is_finite() and number > 0


def _completed_case_due_date(connection: Connection, case_no: str) -> date | None:
    from infrastructure.mysql.payroll_rebuild_repository import _payment_due_date
    from infrastructure.mysql.pricing_configuration_repository import load_case_pricing

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT o.case_no,o.staff_payment_due_date,o.actual_end_date,o.service_days,o.service_hours_per_day,"
            "o.pricing_policy_id,o.pricing_override_event_id,c.identity_status "
            "FROM orders o LEFT JOIN clients c ON c.case_no=o.case_no WHERE o.case_no=%s AND o.status IN (%s,%s,%s)",
            (case_no, OrderLifecycleStatus.COMPLETED, OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
             OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED),
        )
        root = cursor.fetchone()
        if root is None or (root["staff_payment_due_date"] is None and root["actual_end_date"] is None):
            return None
        if root["staff_payment_due_date"] is not None:
            return root["staff_payment_due_date"]
        return _payment_due_date(root, load_case_pricing(cursor, root))


def query_case_staff_accounting(connection, case_no, *, for_update=False):
    lock = " FOR UPDATE" if for_update else ""
    with connection.cursor() as cursor:
        if for_update:
            cursor.execute("SELECT case_no FROM payroll_case_accounts WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchall()
            cursor.execute("SELECT a.staff_id FROM staff_payable_accounts a WHERE a.staff_id IN (SELECT staff_id FROM staff_obligations WHERE case_no=%s) ORDER BY a.staff_id FOR UPDATE", (case_no,))
            cursor.fetchall()
            cursor.execute("SELECT obligation_identity FROM staff_obligations WHERE case_no=%s FOR UPDATE", (case_no,))
            cursor.fetchall()
        amount = effective_staff_obligation_amount("o")
        cursor.execute(
            "SELECT o.obligation_identity,o.staff_id,o.due_date,o.payroll_version,s.name AS staff_name,s.union_no AS staff_union_no,"
            "(SELECT COUNT(DISTINCT day.work_date) FROM staff_schedule day "
            "WHERE day.case_no=o.case_no AND day.staff_id=o.staff_id AND day.assignment_id=o.assignment_id "
            "AND day.effective_marker=1 AND day.is_work_day=1) AS service_days,"
            "EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) AS has_installments,"
            + amount + " AS expected_ntd,p.net_paid_ntd,p.aggregate_version,p.status AS payout_status,"
            "h.confirmation_kind,h.amount_snapshot_ntd,h.current_event_id AS historical_event,"
            "COALESCE(a.aggregate_version,0) AS account_version "
            "FROM staff_obligations o JOIN staff s ON s.id=o.staff_id "
            "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
            "LEFT JOIN staff_payable_accounts a ON a.staff_id=o.staff_id "
            "LEFT JOIN historical_staff_payout_projections h ON h.obligation_identity=o.obligation_identity "
            "AND h.amount_snapshot_ntd=" + amount + " AND h.obligation_payroll_version=o.payroll_version "
            "WHERE o.case_no=%s AND o.direction='payable_to_staff' AND o.status<>'cancelled' AND "
            + selectable_staff_obligation("o") + " ORDER BY o.obligation_identity" + lock, (case_no,),
        )
        obligations = cursor.fetchall()
        cursor.execute(
            "SELECT e.id,e.event_type,e.occurred_on,l.obligation_identity,l.allocated_amount_ntd,b.format_id,e.reconciliation_reference,b.summary "
            ",COALESCE(b.format_id,original_bank.format_id) AS settlement_bank "
            ",(SELECT COUNT(*) FROM staff_payout_obligation_links all_links "
            "WHERE all_links.payout_event_id=e.id)>1 AS combined_payout "
            ",CASE WHEN e.event_type='payout' THEN e.amount_ntd ELSE NULL END AS bank_amount_ntd,CASE WHEN e.event_type='payout' THEN GREATEST(0,"
            "(SELECT SUM(all_links.allocated_amount_ntd) FROM staff_payout_obligation_links all_links WHERE all_links.payout_event_id=e.id)-e.amount_ntd) ELSE 0 END AS transfer_fee_ntd "
            "FROM staff_payout_obligation_links l JOIN staff_obligations o ON o.obligation_identity=l.obligation_identity "
            "JOIN staff_payout_events e ON e.id=l.payout_event_id "
            "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "LEFT JOIN staff_payout_events original ON original.id=e.reversal_of_event_id "
            "LEFT JOIN finance_import_rows original_bank ON original_bank.id=original.finance_import_row_id "
            "WHERE o.case_no=%s ORDER BY e.id,l.obligation_identity" + lock, (case_no,),
        )
        rows = cursor.fetchall()
        cursor.execute(
            "SELECT d.payout_difference_identity,d.bank_total_ntd,d.obligation_total_ntd,"
            "x.obligation_identity,d.staff_id,d.resulting_staff_payables_version,"
            "(SELECT GROUP_CONCAT(DISTINCT all_o.case_no ORDER BY all_o.case_no) "
            "FROM staff_payout_difference_source_obligations all_x JOIN staff_obligations all_o "
            "ON all_o.obligation_identity=all_x.obligation_identity "
            "WHERE all_x.payout_difference_identity=d.payout_difference_identity) AS related_cases,"
            "(SELECT COUNT(*) FROM staff_payout_difference_source_obligations all_x "
            "WHERE all_x.payout_difference_identity=d.payout_difference_identity) AS source_count "
            "FROM staff_payout_difference_sources d "
            "JOIN staff_payout_difference_source_obligations x ON x.payout_difference_identity=d.payout_difference_identity "
            "JOIN staff_obligations o ON o.obligation_identity=x.obligation_identity "
            "WHERE o.case_no=%s AND d.difference_mode='overpayment' "
            "AND NOT EXISTS (SELECT 1 FROM staff_payout_difference_source_bank_rows source_row "
            "JOIN staff_payout_events payout ON payout.finance_import_row_id=source_row.finance_import_row_id "
            "JOIN staff_payout_events reversal ON reversal.reversal_of_event_id=payout.id "
            "WHERE source_row.payout_difference_identity=d.payout_difference_identity)" + lock,
            (case_no,),
        )
        overages = cursor.fetchall()
    surplus = {}
    for row in overages:
        if int(row["source_count"]) == 1:
            identity = row["obligation_identity"]
            surplus[identity] = surplus.get(identity, 0) + int(row["bank_total_ntd"]) - int(row["obligation_total_ntd"])
    from infrastructure.mysql.staff_payout_repository import (
        earliest_unpaid_installment_due_date, query_staff_funding_portions, staff_funding_kind_for_bank,
    )

    transactions = tuple(StaffAccountingTransaction(
        f"staff-event:{row['id']}:{row['obligation_identity']}", row["obligation_identity"],
        str(row["occurred_on"]), row["event_type"], int(row["allocated_amount_ntd"]) * (
            -1 if row["event_type"] in {"return", "reversal"} else 1
        ), "manual" if ((row.get("reconciliation_reference") or "").startswith("manual") or row.get("summary") == "人工補登") else row["format_id"],
        None if row.get('bank_amount_ntd') is None else int(row['bank_amount_ntd']),
        None if row.get('transfer_fee_ntd') is None else int(row['transfer_fee_ntd']),
        funding_kind=staff_funding_kind_for_bank(row.get("settlement_bank")),
        combined_payout=bool(row.get("combined_payout")),
        payout_event_identity=f"staff-event:{row['id']}",
    ) for row in rows)
    paid_ids = {row.item_identity for row in transactions}
    items = []
    with connection.cursor() as cursor:
        funding = {row['obligation_identity']: query_staff_funding_portions(cursor, row['obligation_identity'], lock=for_update)
            if row.get('has_installments') else () for row in obligations}
    case_due_date_loaded = False
    case_due_date = None
    for row in obligations:
        identity = row["obligation_identity"]
        if identity in paid_ids and row["net_paid_ntd"] is None:
            raise ValueError("staff_payment_projection_missing")
        actual = int(row["net_paid_ntd"] or 0)
        actual += surplus.get(identity, 0)
        if row["confirmation_kind"] == "paid":
            actual += int(row["amount_snapshot_ntd"])
        if funding[identity] and (sum(p.settled_ntd or 0 for p in funding[identity]) != actual
                or sum(p.amount_ntd for p in funding[identity]) != int(row['expected_ntd'])):
            funding[identity] = tuple(replace(p, settled_ntd=None, remaining_ntd=None) for p in funding[identity])
        settled = row["confirmation_kind"] == "settled" or row.get("payout_status") == "completed"
        installment_due_date = None if settled else earliest_unpaid_installment_due_date(funding[identity])
        due_date = installment_due_date or row["due_date"]
        if due_date is None:
            if not case_due_date_loaded:
                case_due_date = _completed_case_due_date(connection, case_no)
                case_due_date_loaded = True
            due_date = case_due_date
        items.append(StaffAccountingItem(
            identity, "payable", "月嫂付款", str(row["staff_name"]), int(row["expected_ntd"]), actual,
            identity in paid_ids or row["confirmation_kind"] == "paid",
            f"{row['account_version']}:{row['payroll_version']}:{row['aggregate_version'] or 0}:{row['historical_event'] or 0}",
            str(due_date) if due_date is not None else None,
            settled=settled,
            funding_portions=funding[identity],
            service_days=int(row["service_days"]) if row.get("service_days") else None,
            staff_id=row.get("staff_id"), staff_union_no=row.get("staff_union_no"),
        ))
    seen = set()
    for row in overages:
        source = row["payout_difference_identity"]
        if int(row["source_count"]) <= 1 or source in seen:
            continue
        seen.add(source)
        related = str(row["related_cases"]).split(",")
        counterpart = next(item for item in items if item.identity == row["obligation_identity"])
        items.append(StaffAccountingItem(
            f"staff-overpayment:{source}", "payable", "跨項付款來源（" + "、".join(related) + "）",
            counterpart.party, int(row["obligation_total_ntd"]), int(row["bank_total_ntd"]), True,
            counterpart.version, None, False,
            int(row["bank_total_ntd"]) - int(row["obligation_total_ntd"]) if related == [case_no] else 0,
            staff_id=counterpart.staff_id, staff_union_no=counterpart.staff_union_no,
        ))
    from infrastructure.mysql.staff_recovery_disposition_repository import query_case_staff_recoveries
    recoveries,recovery_cash=query_case_staff_recoveries(connection,case_no)
    return (*items,*recoveries),(*transactions,*recovery_cash)
