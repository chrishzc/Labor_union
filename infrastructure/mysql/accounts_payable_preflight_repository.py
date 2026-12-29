"""Read the selected month's repair and scheme candidates in the export snapshot."""

from calendar import monthrange
import logging
from datetime import date
from typing import Any

from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.accounting_read_predicates import (root_accounting_marker_exists_sql, latest_subsidy_plan_field_sql, lifecycle_statuses_sql)
from infrastructure.mysql.accounting_due_date import (
    _formal_staff_date,
    _needs_due_date,
    effective_end_date_sql,
    staff_payout_evidence_sql,
)
from infrastructure.mysql.formal_payroll_schedule import formal_payroll_evidence_sql
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
)
from subsystems.staff_payables.accounts_payable_preflight import (
    AccountsPayablePreflight,
    BlockedSettlementCase,
    UnselectedSubsidyCase,
)

_logger = logging.getLogger(__name__)


def _expected_staff_service_pay_total(connection: Any, case_no: str, order_status: str | None) -> int | None:
    """Price service pay from its owners, not AccountingWorkspace's booked obligations."""
    from domains.payroll.calculation import build_case_payroll_candidate
    from infrastructure.mysql.payroll_rebuild_repository import MySqlPayrollRebuildRepository
    from infrastructure.mysql.pricing_configuration_repository import (
        is_pricing_input_missing, load_historical_pricing_facts, _person_amounts,
    )
    from infrastructure.mysql.payroll_amount_correction_repository import read_confirmed_historical_service_pay_amounts
    from subsystems.client_finance.pricing_configuration import pricing_impact

    is_historical = order_status in (
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED, OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
    )
    manual, other = {}, frozenset()
    if is_historical:
        manual, other = read_confirmed_historical_service_pay_amounts(connection, case_no)
        if manual and not other:
            return sum(manual.values())

    try:
        facts = MySqlPayrollRebuildRepository(connection, preflight_service_hours=True).load(case_no, for_update=False)
        if facts.service_facts:
            payroll = build_case_payroll_candidate(
                facts.service_facts, facts.rate_snapshots, facts.terms, facts.adjustments,
            )
            if manual:
                calculated = {item.assignment_identity: item.total_payable.amount for item in payroll.assignments}
                if other <= calculated.keys():
                    return sum((calculated | manual).values())
            else:
                return payroll.total_payable.amount
    except ValueError as error:
        if not is_pricing_input_missing(error):
            raise

    if is_historical:
        try:
            historical = load_historical_pricing_facts(connection, case_no, readback=False)
            if historical is not None and historical.historical_service_hours is not None:
                if manual:
                    calculated = _person_amounts(
                        historical.terms, historical, use_legacy_person_rates=historical.source == "legacy",
                    )
                    if calculated and len(calculated) == len(historical.historical_people) and other <= calculated.keys():
                        return sum((calculated | manual).values())
                else:
                    return pricing_impact(
                        historical.terms, historical, use_legacy_person_rates=historical.source == "legacy",
                    ).staff_total_amount
        except ValueError as error:
            if not is_pricing_input_missing(error) and str(error) not in {
                "historical_client_payment_terms_missing", "historical_payroll_rate_policy_missing",
            }:
                raise
    return None


def load_export_preflight(connection: Any, target: date) -> AccountsPayablePreflight:
    from domains.payroll.installment_reconciliation import (
        NeedsOverpaymentOrReview,
        reconcile_obligation_installments_and_balance,
    )
    from domains.payroll.installments import PayrollInstallment
    from domains.payroll.tiered_rates import funding_due_date
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace,
    )
    from infrastructure.mysql.full_subsidy_client_cash import (
        load_full_subsidy_client_cash,
    )
    from infrastructure.mysql.staff_payout_repository import _funding_settlements
    from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired
    from infrastructure.mysql.subsidy_confirmation_repository import preview_manual_subsidy_plan

    eligible_statuses = lifecycle_statuses_sql((
        OrderLifecycleStatus.PENDING_COMPLETION, OrderLifecycleStatus.DISCUSSION,
        OrderLifecycleStatus.ESTABLISHED, OrderLifecycleStatus.IN_SERVICE,
        OrderLifecycleStatus.HISTORICAL_IN_SERVICE, OrderLifecycleStatus.COMPLETED,
        OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
    ))
    started = target.replace(day=1)
    query = f"""
        WITH candidates AS (
            SELECT o.case_no,o.status AS order_status,o.staff_payment_due_date,o.service_days,
                   o.service_hours_per_day,o.floor_fee,o.pricing_policy_id,o.pricing_override_event_id,
                   {formal_payroll_evidence_sql()} AS formal_schedule_published,
                   (SELECT SUM(COALESCE(d.service_hours_override,o.service_hours_per_day)) FROM staff_schedule d
                    JOIN scheduling_generations g ON g.id=d.generation_id AND g.case_no=d.case_no AND g.status='effective'
                    JOIN case_staff_assignments a ON a.id=d.assignment_id AND a.case_no=d.case_no
                         AND a.generation_id=d.generation_id AND a.staff_id=d.staff_id
                         AND a.status IN ('planned','active','completed')
                    WHERE d.case_no=o.case_no AND d.generation_id=agg.effective_generation_id
                         AND d.effective_marker=1 AND d.is_work_day=1) AS work_hours,
                   {effective_end_date_sql()} AS end_date,
                   c.identity_status,
                   {latest_subsidy_plan_field_sql('o', 'scheme')} AS scheme,
                   {latest_subsidy_plan_field_sql('o', 'version')} AS scheme_version
            FROM orders o LEFT JOIN clients c ON c.id=o.client_id
            LEFT JOIN scheduling_aggregates agg ON agg.case_no=o.case_no
            WHERE NOT {root_accounting_marker_exists_sql('o')}
        )
        SELECT c.*,c.identity_status AS client_identity_status,
               p.obligation_identity,p.due_date AS obligation_due,
               {effective_staff_obligation_amount('p')} AS effective_total,
               {staff_payout_evidence_sql('p')} AS has_payment,
               {staff_obligation_funding_not_held('p')} AS funding_not_held,
               pr.status AS projection_status,pr.net_paid_ntd,pr.obligation_amount_ntd,pr.balance_ntd,
               (ctrl.settlement_base_ntd IS NOT NULL OR EXISTS(
                   SELECT 1 FROM historical_staff_payout_projections hist
                   WHERE hist.obligation_identity=p.obligation_identity
               )) AS frozen_obligation
        FROM candidates c JOIN staff_obligations p ON p.case_no=c.case_no
        LEFT JOIN staff_payable_projections pr ON pr.obligation_identity=p.obligation_identity
        LEFT JOIN payroll_amount_controls ctrl ON ctrl.obligation_identity=p.obligation_identity
        WHERE c.order_status IN {eligible_statuses}
          AND p.status='open' AND p.direction='payable_to_staff' AND {selectable_staff_obligation('p')}
          AND (p.due_date=%s OR EXISTS (SELECT 1 FROM staff_obligation_installments dated
                 WHERE dated.obligation_identity=p.obligation_identity AND dated.amount_ntd>0 AND dated.due_date=%s)
               OR (p.due_date IS NULL AND (c.staff_payment_due_date=%s OR
                    PERIOD_DIFF(EXTRACT(YEAR_MONTH FROM %s), EXTRACT(YEAR_MONTH FROM c.end_date)) IN (1,2))))
        ORDER BY c.case_no,p.obligation_identity
    """
    refresh_by_case: dict[str, list[str]] = {}
    root_dates: dict[str, date] = {}
    blocked: dict[str, str] = {}
    unselected: dict[str, str] = {}
    establishable_splits: dict[str, frozenset[str]] = {}
    export_month_orders: dict[str, str] = {}
    with connection.cursor() as cursor:
        cursor.execute(query, (target, target, target, started))
        for row in cursor.fetchall():
            case_no = row["case_no"]

            key = row["obligation_identity"]
            cursor.execute(
                "SELECT funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
                "WHERE obligation_identity=%s ORDER BY funding_kind", (key,),
            )
            portions = tuple(PayrollInstallment(p["funding_kind"], int(p["amount_ntd"]), p["due_date"])
                             for p in cursor.fetchall())
            end = row["end_date"]
            root_due = row["staff_payment_due_date"]
            if (row.get("formal_schedule_published") and not row.get("work_hours")
                    and root_due is None and row["obligation_due"] is None
                    and not any(part.amount and part.due_date is not None for part in portions)):
                blocked[case_no] = "正式排班資料不完整，無法推算付款日。"
                continue
            if end is not None and case_no not in root_dates:
                try:
                    root_dates[case_no] = _formal_staff_date(cursor, row, end)
                except SettlementReviewRequired:
                    blocked[case_no] = "分段服務計價或正式排班資料待核對，無法推算付款日。"
                    continue
            inferred = root_due or root_dates.get(case_no)
            in_export_month = row["obligation_due"] == target or any(
                portion.amount and portion.due_date == target for portion in portions
            ) or (row["obligation_due"] is None and inferred == target)
            if not in_export_month:
                continue
            export_month_orders.setdefault(case_no, str(row["order_status"] or ""))
            if row["scheme"] is None and row["order_status"] in {"訂單完成", "歷史訂單－服務完成"}:
                unselected[case_no] = row["identity_status"] or ""
            if not row["funding_not_held"]:
                blocked[case_no] = "有分期付款來源待確認，請先核對案件帳務。"
                continue
            missing_split = row["scheme"] == "split" and not portions and not row["has_payment"]
            if row["projection_status"] == "completed":
                continue
            if row["frozen_obligation"]:
                if missing_split:
                    blocked[case_no] = "帳務已凍結，不能由一鍵重算建立分期。"
                continue
            net = int(row["net_paid_ntd"] or 0)
            if row["projection_status"] in {"anomaly", "recovery_required"}:
                blocked[case_no] = "已有待查核的超付或追償，請先處理原帳務。"
                continue
            if row["has_payment"] and not net:
                continue
            paid, uncertain = _funding_settlements(cursor, key) if net else ({}, False)
            total = int(row["effective_total"])
            decision = reconcile_obligation_installments_and_balance(
                total, portions, net_paid=net, settled_by_kind=paid, unconfirmed_payout=uncertain,
                funding_held=not row["funding_not_held"],
            )
            if isinstance(decision, NeedsOverpaymentOrReview):
                blocked[case_no] = "分期或付款證據尚待核對，請先確認差額或超付追償。"
                continue
            if missing_split:
                if case_no not in establishable_splits:
                    try:
                        plan = preview_manual_subsidy_plan(
                            connection, case_no, "split", int(row["scheme_version"]), require_effective_scheme=True,
                        )
                        establishable_splits[case_no] = frozenset(
                            item.identity for item in plan.installments
                            if not item.replace_unpaid_client_only and bool(item.portions)
                        ) if plan.blocker is None and not plan.confirmation_only else frozenset()
                    except (ValueError, LookupError) as error:
                        _logger.warning("Accounts payable split unavailable: case_no=%s reason=%s", case_no, error)
                        establishable_splits[case_no] = frozenset()
                if key not in establishable_splits[case_no]:
                    blocked[case_no] = "正式計價、既有付款或分期資料待核對，無法由一鍵重算建立分期。"
                    continue
            target_root = root_dates.get(case_no)
            root_changes = not row["has_payment"] and target_root is not None and _needs_due_date(
                row["obligation_due"], target_root, only_missing=False,
            )
            portion_changes = end is not None and any(
                portion.amount > paid.get(portion.funding_kind, 0) and _needs_due_date(
                    portion.due_date, funding_due_date(end, directly_subsidized=portion.funding_kind == "subsidy"),
                    only_missing=False,
                ) for portion in portions
            )
            if root_changes or portion_changes:
                refresh_by_case.setdefault(case_no, []).append("date")
            elif (portions and sum(p.amount for p in portions) != total) or (
                row["projection_status"] is not None and row["obligation_amount_ntd"] != total
            ):
                refresh_by_case.setdefault(case_no, []).append("amount")
            elif missing_split:
                refresh_by_case.setdefault(case_no, []).append("scheme")

        month_end = target.replace(day=monthrange(target.year, target.month)[1])
        cursor.execute(
            f"""
            SELECT c.case_no,c.obligation_identity,c.amount_due_ntd,e.after_amount_ntd AS nominal_ntd,
                   (SELECT COUNT(*) FROM client_obligations all_sr
                    WHERE all_sr.case_no=c.case_no AND all_sr.obligation_type='subsidy_return') AS lineage_count
            FROM client_obligations c
            JOIN orders o ON o.case_no=c.case_no
            JOIN client_obligation_events e ON e.id=c.current_event_id
            WHERE c.obligation_type='subsidy_return' AND c.direction='payable_to_client'
              AND c.status='open' AND c.due_date BETWEEN %s AND %s
              AND o.status<>'訂單取消'
              AND NOT {root_accounting_marker_exists_sql('o')}
            ORDER BY c.case_no,c.obligation_identity
            """,
            (started, month_end),
        )
        subsidy_return_rows = tuple(cursor.fetchall())
        subsidy_return_settlements: dict[str, dict[str, int | str | None]] = {}
        if subsidy_return_rows:
            from infrastructure.mysql.client_difference_repository import query_subsidy_return_settlement_state

            for row in subsidy_return_rows:
                identity = str(row["obligation_identity"])
                subsidy_return_settlements[identity] = query_subsidy_return_settlement_state(cursor, identity)

        staff_totals_by_case: dict[str, int] = {}
        client_receivables_by_case: dict[str, tuple[int, int]] = {}
        audit_cases = tuple(sorted(c for c in export_month_orders if c not in blocked))
        if audit_cases:
            audit_marks = ",".join("%s" for _ in audit_cases)
            cursor.execute(
                f"SELECT s.case_no, COALESCE(SUM({effective_staff_obligation_amount('s')}), 0) AS staff_total_ntd "
                "FROM staff_obligations s "
                f"WHERE s.case_no IN ({audit_marks}) AND s.status IN ('open', 'settled') "
                f"AND s.direction='payable_to_staff' AND s.obligation_kind='service_pay' "
                f"AND {selectable_staff_obligation('s')} GROUP BY s.case_no",
                audit_cases,
            )
            for agg_row in cursor.fetchall():
                staff_totals_by_case[str(agg_row["case_no"])] = int(agg_row["staff_total_ntd"])
            cursor.execute(
                "SELECT c.case_no, "
                "COALESCE(SUM(CASE WHEN c.status='open' THEN c.amount_due_ntd ELSE 0 END), 0) AS open_receivable_ntd, "
                "COALESCE(SUM(e.after_amount_ntd), 0) AS nominal_receivable_ntd "
                "FROM client_obligations c "
                "JOIN client_obligation_events e ON e.id=c.current_event_id "
                f"WHERE c.case_no IN ({audit_marks}) AND c.obligation_type IN ('deposit','first','second') "
                "AND c.status IN ('open','settled') GROUP BY c.case_no",
                audit_cases,
            )
            for rec_row in cursor.fetchall():
                client_receivables_by_case[str(rec_row["case_no"])] = (
                    int(rec_row["open_receivable_ntd"]),
                    int(rec_row["nominal_receivable_ntd"]),
                )
        names: dict[str, list[str]] = {}
        cash_cases = tuple(dict.fromkeys((*unselected, *client_receivables_by_case)))
        cash = load_full_subsidy_client_cash(cursor, cash_cases)
        if unselected:
            marks = ",".join("%s" for _ in unselected)
            cursor.execute(
                "SELECT DISTINCT a.case_no,s.id,s.union_no,s.name FROM case_staff_assignments a "
                "JOIN staff s ON s.id=a.staff_id WHERE a.status IN ('planned','active','completed') "
                f"AND a.case_no IN ({marks}) ORDER BY a.case_no,s.id", tuple(unselected),
            )
            for row in cursor.fetchall():
                label = " ".join(str(value) for value in (row["union_no"], row["name"]) if value)
                names.setdefault(row["case_no"], []).append(label)
    cases = []
    if unselected:
        workspace = build_accounting_workspace(connection, include_staff_availability=False)
        for case_no, identity in unselected.items():
            try:
                case = workspace.query(case_no)
                if case.subsidy_plan is not None and case.subsidy_plan.selected_scheme is not None:
                    continue
                if case.subsidy_ntd is None:
                    raise ValueError("accounts_payable_subsidy_facts_incomplete")
                if case.subsidy_ntd <= 0:
                    continue
                total = case.scheme_case_total_ntd
                if total is None or case.subsidy_ntd > total or case_no not in cash:
                    raise ValueError("accounts_payable_subsidy_facts_incomplete")
                paid = max(0, cash[case_no].net_received_ntd - cash[case_no].net_general_refunded_ntd)
                cases.append(UnselectedSubsidyCase(
                    case_no, case.client_name or "", identity, case.full_subsidy_eligibility is True,
                    total, paid, max(0, total - paid), case.subsidy_ntd,
                    tuple(names.get(case_no, ())), case.subsidy_plan.version if case.subsidy_plan else 0,
                ))
            except (ValueError, LookupError) as error:
                _logger.warning("Accounts payable preflight case unavailable: case_no=%s reason=%s", case_no, error)
                blocked.setdefault(case_no, "正式計價或收款資料不完整，請先核對案件帳務。")
    if subsidy_return_rows:
        from subsystems.staff_payables.accounts_payable_export import subsidy_return_preflight_blocker

        workspace = build_accounting_workspace(connection, include_staff_availability=False)
        case_cache: dict[str, Any] = {}
        for row in subsidy_return_rows:
            case_no = str(row["case_no"])
            identity = str(row["obligation_identity"])
            lineage_count = int(row["lineage_count"])
            settlement = subsidy_return_settlements[identity]
            if lineage_count > 1:
                reason, _ = subsidy_return_preflight_blocker(
                    scheme=None, scheme_conflict=False, full_subsidy=False, subsidy_ntd=None,
                    obligation_amount_ntd=int(row["amount_due_ntd"]), nominal_amount_ntd=int(row["nominal_ntd"]),
                    paid_ntd=int(settlement["paid"]), recovered_ntd=int(settlement["recovered"]),
                    noncash_ntd=int(settlement["noncash"]), amount_mode=settlement["amount_mode"],
                    lineage_count=lineage_count,
                )
                if reason is not None:
                    blocked.setdefault(case_no, reason)
                continue
            if settlement["amount_mode"] == "manual":
                continue
            if case_no not in case_cache:
                try:
                    case_cache[case_no] = workspace.query(case_no)
                except (ValueError, LookupError) as error:
                    _logger.warning("Accounts payable subsidy_return preflight unavailable: case_no=%s reason=%s", case_no, error)
                    case_cache[case_no] = None
            case = case_cache[case_no]
            if case is None:
                blocked.setdefault(case_no, "補助退款的案件帳務資料不完整，請先核對案件帳務。")
                continue
            reason, needs_refresh = subsidy_return_preflight_blocker(
                scheme=case.scheme,
                scheme_conflict=bool(case.scheme_conflict),
                full_subsidy=bool(case.full_subsidy),
                subsidy_ntd=case.subsidy_ntd,
                obligation_amount_ntd=int(row["amount_due_ntd"]),
                nominal_amount_ntd=int(row["nominal_ntd"]),
                paid_ntd=int(settlement["paid"]),
                recovered_ntd=int(settlement["recovered"]),
                noncash_ntd=int(settlement["noncash"]),
                amount_mode=settlement["amount_mode"],
                lineage_count=lineage_count,
            )
            if reason is not None:
                blocked.setdefault(case_no, reason)
            elif needs_refresh:
                refresh_by_case.setdefault(case_no, []).append("amount")
    drift_check_cases = tuple(sorted(set(staff_totals_by_case) | set(client_receivables_by_case)))
    if drift_check_cases:
        from subsystems.staff_payables.accounts_payable_export import (
            split_self_pay_preflight_blocker,
            staff_total_drift_preflight_blocker,
        )

        workspace = build_accounting_workspace(connection, include_staff_availability=False)
        for case_no in drift_check_cases:
            if case_no in blocked:
                continue
            try:
                case = workspace.query(case_no)
            except (ValueError, LookupError) as error:
                _logger.warning("Accounts payable drift preflight unavailable: case_no=%s reason=%s", case_no, error)
                continue
            order_status = export_month_orders.get(case_no)
            staff_reason = staff_total_drift_preflight_blocker(
                order_status=order_status,
                scheme_conflict=bool(case.scheme_conflict),
                scheme_case_total_ntd=case.scheme_case_total_ntd,
                staff_obligations_total_ntd=staff_totals_by_case.get(case_no),
                expected_staff_total_ntd=(
                    _expected_staff_service_pay_total(connection, case_no, order_status)
                    if case_no in staff_totals_by_case and not case.scheme_conflict else None
                ),
            )
            if staff_reason is not None:
                blocked.setdefault(case_no, staff_reason)
                continue
            if case_no in client_receivables_by_case:
                open_rec, nominal_rec = client_receivables_by_case[case_no]
                case_cash = cash.get(case_no)
                customer_paid = (
                    max(0, case_cash.net_received_ntd - case_cash.net_general_refunded_ntd)
                    if case_cash is not None else 0
                )
                split_reason = split_self_pay_preflight_blocker(
                    order_status=order_status,
                    scheme=case.scheme,
                    scheme_conflict=bool(case.scheme_conflict),
                    full_subsidy=bool(case.full_subsidy),
                    scheme_case_total_ntd=case.scheme_case_total_ntd,
                    subsidy_ntd=case.subsidy_ntd,
                    open_client_receivable_ntd=open_rec,
                    nominal_client_receivable_ntd=nominal_rec,
                    customer_paid_ntd=customer_paid,
                )
                if split_reason is not None:
                    blocked.setdefault(case_no, split_reason)
    categories = [kind for case_no, kinds in refresh_by_case.items() if case_no not in blocked for kind in kinds]
    refresh = {kind: categories.count(kind) for kind in ("date", "amount", "scheme")}
    return AccountsPayablePreflight(
        sum(refresh.values()), f"待補日期 {refresh['date']} 筆、待重算金額 {refresh['amount']} 筆、待確認分期 {refresh['scheme']} 筆。",
        tuple(BlockedSettlementCase(key, reason) for key, reason in sorted(blocked.items())), tuple(cases),
    )
