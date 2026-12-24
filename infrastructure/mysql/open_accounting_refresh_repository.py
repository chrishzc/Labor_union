"""Case-scoped refresh for eligible unpaid amounts and funding projections."""

from dataclasses import dataclass
from typing import Any, Protocol

from pymysql import MySQLError
from pymysql.cursors import DictCursor

from domains.client_finance.difference_resolution import ClientDifferenceConflict
from domains.orders.lifecycle import OrderLifecycleStatus
from infrastructure.mysql.accounting_read_predicates import (root_accounting_marker_exists_sql, latest_subsidy_plan_field_sql, lifecycle_statuses_sql)
from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates
from infrastructure.mysql.accounting_freeze import has_only_verified_self_pay_funding
from infrastructure.mysql.client_subsidy_obligation_writer import (
    SubsidyCoverageLockContention,
    attempt_subsidy_coverage,
    lock_subsidy_coverage_account,
    subsidy_coverage_is_ready,
)
from infrastructure.mysql.staff_payable_correction_sql import effective_staff_obligation_amount, selectable_staff_obligation
from infrastructure.mysql.unsettled_accounting_adjustment import MySqlUnsettledAccountingAdjustment
from shared_kernel.errors import ErrorCategory
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from subsystems.client_finance.pricing_configuration import PricingConflict
from infrastructure.mysql.open_staff_payable_refresh import SettlementReviewRequired
from infrastructure.mysql.root_obligation_settlement import root_accounting_is_closed
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork, TransactionConnection
from subsystems.finance_import.open_accounting_refresh import (
    CaseRefreshFailed,
    CaseRefreshResult,
    CaseSettlementReadFailed,
    RefreshedCaseSettlement,
)
from subsystems.finance_import.accounting_workspace import AccountingConflict
from subsystems.payroll.rebuild_workflow import PayrollRebuildError

_COMPLETED = lifecycle_statuses_sql((
    OrderLifecycleStatus.COMPLETED, OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED,
    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED,
))
_LAST_SCHEME = latest_subsidy_plan_field_sql("o", "scheme")
_MISSING_ADVANCE = f"""
    (o.status IN {_COMPLETED} AND {_LAST_SCHEME} = 'advance'
     AND NOT EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no
                     AND c.obligation_type='subsidy_return' AND c.status<>'cancelled'))
"""
def _stale_installment_predicate(*, subsidy_only: bool = False) -> str:
    subsidy_filter = " AND i.funding_kind='subsidy' AND i.amount_ntd>0" if subsidy_only else ""
    return f"""
    EXISTS (
        SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status<>'cancelled'
        AND s.obligation_kind='service_pay' AND s.direction='payable_to_staff'
        AND {selectable_staff_obligation("s")}
        AND EXISTS (SELECT 1 FROM staff_obligation_installments i
                    WHERE i.obligation_identity=s.obligation_identity{subsidy_filter})
        AND (SELECT SUM(i.amount_ntd) FROM staff_obligation_installments i WHERE i.obligation_identity=s.obligation_identity)
            <> {effective_staff_obligation_amount("s")}
    )
"""


_STALE_FUNDING = _stale_installment_predicate()
_STALE_SUBSIDY = _stale_installment_predicate(subsidy_only=True)
_OPEN_CLIENT_PRINCIPAL = """
    EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='open'
            AND c.obligation_type IN ('deposit','first','second') AND c.amount_due_ntd>0)
"""
_OPEN_SUBSIDY_RETURN = """
    EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='open'
            AND c.obligation_type='subsidy_return' AND c.direction='payable_to_client')
"""
_OPEN_STAFF_PRINCIPAL = f"""
    EXISTS (
        SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status='open'
        AND s.obligation_kind='service_pay' AND s.direction='payable_to_staff'
        AND {selectable_staff_obligation("s")} AND {effective_staff_obligation_amount("s")}>0
        AND ((o.status NOT IN ('歷史訂單－服務完成','歷史訂單－帳務完成')
              AND NOT (o.status='訂單完成' AND COALESCE({_LAST_SCHEME} IN ('advance','direct'),FALSE))) OR
             {effective_staff_obligation_amount("s")} <> COALESCE((
                 SELECT SUM(CASE WHEN e.event_type='payout' THEN l.allocated_amount_ntd
                                 WHEN e.event_type IN ('return','reversal') THEN -l.allocated_amount_ntd ELSE 0 END)
                 FROM staff_payout_obligation_links l JOIN staff_payout_events e ON e.id=l.payout_event_id
                 WHERE l.obligation_identity=s.obligation_identity
             ),0))
    )
"""
_HISTORICAL_ROSTER = """
    (o.status IN ('歷史訂單－服務完成','歷史訂單－帳務完成')
      AND EXISTS (
          SELECT 1 FROM scheduling_aggregates sa
          JOIN case_staff_assignments a ON a.generation_id=sa.effective_generation_id AND a.case_no=sa.case_no
          JOIN staff_schedule d ON d.assignment_id=a.id AND d.generation_id=a.generation_id
              AND d.effective_marker=1 AND d.is_work_day=1
          WHERE sa.case_no=o.case_no AND a.status IN ('planned','active','completed')
      ))
"""
_MISSING_FORMAL_PAYROLL = f"""
    (o.status IN ('服務中','訂單完成','歷史訂單－服務完成','歷史訂單－帳務完成') AND EXISTS (
        SELECT 1 FROM scheduling_aggregates sa
        JOIN case_staff_assignments a ON a.generation_id=sa.effective_generation_id AND a.case_no=sa.case_no
        JOIN staff_schedule d ON d.assignment_id=a.id AND d.generation_id=a.generation_id
            AND d.effective_marker=1 AND d.is_work_day=1
        WHERE sa.case_no=o.case_no AND a.status IN ('planned','active','completed')
          AND NOT EXISTS (SELECT 1 FROM staff_obligations s WHERE s.assignment_id=a.id AND s.case_no=a.case_no
                          AND s.status<>'cancelled' AND s.obligation_kind='service_pay'
                          AND s.direction='payable_to_staff' AND {selectable_staff_obligation("s")})
    ))
"""
_COMPLETED_SHORTENING = """
    (o.status='訂單完成' AND o.actual_end_date IS NOT NULL AND (
        o.actual_end_date<o.end_date OR EXISTS (
            SELECT 1 FROM order_terms_apply_receipts receipt JOIN order_terms_change_events event
            ON event.id=receipt.order_terms_event_id AND event.case_no=receipt.case_no
            WHERE receipt.case_no=o.case_no AND receipt.lifecycle_status IN ('服務中','訂單完成')
            AND CAST(JSON_EXTRACT(event.before_terms,'$.service_days') AS UNSIGNED)>o.service_days
            AND CAST(JSON_EXTRACT(event.after_terms,'$.service_days') AS UNSIGNED)=o.service_days
            AND NOT EXISTS (
                SELECT 1 FROM order_terms_apply_receipts newer JOIN order_terms_change_events newer_event
                ON newer_event.id=newer.order_terms_event_id AND newer_event.case_no=newer.case_no
                WHERE newer.case_no=receipt.case_no AND newer.order_version>receipt.order_version
                AND CAST(JSON_EXTRACT(newer_event.before_terms,'$.service_days') AS UNSIGNED)
                    <>CAST(JSON_EXTRACT(newer_event.after_terms,'$.service_days') AS UNSIGNED)
            )
        )
    ))
"""
# Separate completed, verified started-service changes from genuine shortening.
# This is a discovery filter only; the shared receipt loader must recheck every
# current fact before any refund write.
_COMPLETED_STARTED_SERVICE_REFUND = """
    (o.status='訂單完成' AND o.actual_end_date IS NOT NULL AND EXISTS (
        SELECT 1 FROM order_terms_apply_receipts receipt WHERE receipt.case_no=o.case_no
        AND receipt.id=(SELECT MAX(recent.id) FROM order_terms_apply_receipts recent WHERE recent.case_no=o.case_no)
        AND JSON_EXTRACT(receipt.result_snapshot,'$.started_service_accounting_reconciled') IS NOT NULL
        AND JSON_EXTRACT(receipt.result_snapshot,'$.started_service_refund_basis') IS NOT NULL
    ))
"""
_CANDIDATE = f"""
(
    EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='open')
    OR EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status='open')
    OR {_MISSING_FORMAL_PAYROLL}
    OR (({_COMPLETED_SHORTENING} OR {_COMPLETED_STARTED_SERVICE_REFUND}) AND EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no
        AND c.status='settled' AND c.obligation_type IN ('deposit','first','second')))
    OR {_MISSING_ADVANCE}
    OR {_STALE_FUNDING}
    OR (
        o.staff_payment_due_date IS NULL
        AND o.status IN ('待補件','洽談中','訂單成立','服務中','歷史訂單－服務中','訂單完成','歷史訂單－服務完成')
        AND NOT EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no)
        AND NOT EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no)
    )
)
"""


class _CursorContext(Protocol):
    def __enter__(self) -> Any: ...
    def __exit__(self, *exc_info: object) -> None: ...


class _Connection(TransactionConnection, Protocol):
    def cursor(self, *args: type[DictCursor]) -> _CursorContext: ...


class MySqlOpenAccountingRefreshRepository:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def count_root_or_settled(self) -> int:
        # Aggregate only for the receipt; excluded cases are not loaded or locked for refresh.
        with MySqlUnitOfWork(self.connection), self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT COUNT(*) AS skipped FROM orders o
                WHERE {root_accounting_marker_exists_sql('o')}
                   OR (
                       (EXISTS (SELECT 1 FROM client_obligations c WHERE c.case_no=o.case_no AND c.status='settled')
                        OR EXISTS (SELECT 1 FROM staff_obligations s WHERE s.case_no=o.case_no AND s.status='settled'))
                       AND NOT {_CANDIDATE}
                   )
                """
            )
            return int(cursor.fetchone()["skipped"])

    def candidates(self, after: str, limit: int) -> tuple[str, ...]:
        with MySqlUnitOfWork(self.connection), self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT o.case_no FROM orders o WHERE o.case_no>%s AND {_CANDIDATE} "
                f"AND NOT {root_accounting_marker_exists_sql('o')} "
                "ORDER BY o.case_no LIMIT %s",
                (after, limit),
            )
            return tuple(row["case_no"] for row in cursor.fetchall())

    def read_settlement_states(self, case_nos: tuple[str, ...]) -> tuple[RefreshedCaseSettlement, ...]:
        from infrastructure.mysql.case_list_accounting_repository import query_case_list_accounting_batch

        if not case_nos:
            return ()
        try:
            # Use exactly the list's owner snapshot after the write transactions.
            with MySqlUnitOfWork(self.connection):
                with self.connection.cursor() as cursor:
                    placeholders = ",".join("%s" for _ in case_nos)
                    cursor.execute(f"SELECT case_no,status FROM orders WHERE case_no IN ({placeholders})", case_nos)
                    orders = {row["case_no"]: row["status"] for row in cursor.fetchall()}
                sources = query_case_list_accounting_batch(self.connection, orders)
        except MySQLError as error:
            raise CaseSettlementReadFailed from error
        result = []
        for case_no in case_nos:
            source = sources.get(case_no)
            if source is None or source.accounting_read_failed:
                result.append(RefreshedCaseSettlement(case_no, None, ("case_list_accounting_unavailable",)))
                continue
            accounting = source.accounting
            result.append(RefreshedCaseSettlement(
                case_no, accounting.ongoing_completed, accounting.ongoing_blocking_reasons,
            ))
        return tuple(result)

    def refresh_case(self, case_no: str, *, actor: str) -> CaseRefreshResult:
        try:
            with MySqlUnitOfWork(self.connection) as uow, self.connection.cursor() as cursor:
                # Lock the order before checking markers, in the same order as Root close.
                cursor.execute("SELECT case_no FROM orders WHERE case_no=%s FOR UPDATE", (case_no,))
                if cursor.fetchone() is None:
                    return CaseRefreshResult()
                cursor.execute(
                    "SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s FOR UPDATE", (case_no,),
                )
                if cursor.fetchone() is not None:
                    # Even an incomplete marker retains the due-date writer's existing freeze.
                    return CaseRefreshResult(root_settled=root_accounting_is_closed(self.connection, case_no))
                cursor.execute(
                    f"SELECT o.status AS order_status,{_OPEN_CLIENT_PRINCIPAL} AS client_open,{_OPEN_STAFF_PRINCIPAL} AS staff_open,"
                    f"{_STALE_FUNDING} AS stale_at_start,{_HISTORICAL_ROSTER} AS formal_historical,"
                    f"{_LAST_SCHEME} AS saved_scheme,{_MISSING_FORMAL_PAYROLL} AS missing_formal_payroll,"
                    f"{_OPEN_SUBSIDY_RETURN} AS open_subsidy_return, {_COMPLETED_SHORTENING} AS completed_shortening, "
                    f"{_COMPLETED_STARTED_SERVICE_REFUND} AS completed_started_service_refund "
                    f"FROM orders o WHERE o.case_no=%s AND {_CANDIDATE}", (case_no,),
                )
                facts = cursor.fetchone()
                if facts is None:
                    return CaseRefreshResult()
                if facts.get("saved_scheme") == "split" and (facts.get("order_status") or "").startswith("歷史訂單"):
                    from infrastructure.mysql.case_list_accounting_repository import query_case_list_accounting

                    settlement = query_case_list_accounting(self.connection, case_no, facts["order_status"])
                    if not settlement.accounting_read_failed and settlement.accounting.ongoing_completed:
                        return CaseRefreshResult()
                recomputed = False
                formal_historical = bool(facts.get("formal_historical"))
                client_review = False
                repair_refund = False
                try:
                    _require_early_end_refund_covered(self.connection, cursor, case_no)
                except SettlementReviewRequired as error:
                    if (str(error) == "client_early_end_refund_missing" and facts.get("completed_shortening")
                            and _can_repair_completed_shortening_refund(cursor, case_no)):
                        repair_refund = True
                    elif formal_historical:
                        client_review = True
                    else:
                        raise
                coverage_eligible = (
                    not client_review and facts.get("saved_scheme") == "split"
                    and lock_subsidy_coverage_account(cursor, case_no)
                )
                staff_review: list[str] = []
                # Coverage can settle the receivable without repricing its principal.
                # A formal historical roster still has its independent payroll work.
                if (formal_historical or repair_refund or facts.get("completed_shortening")
                        or facts.get("missing_formal_payroll") or ((facts["client_open"] or facts["staff_open"]) and not (
                    coverage_eligible and subsidy_coverage_is_ready(self.connection, case_no=case_no)
                ))):
                    recomputed = MySqlUnsettledAccountingAdjustment(self.connection).refresh_in_transaction(
                        cursor, case_no, actor=actor,
                        refresh_client=bool(facts["client_open"] or repair_refund or facts.get("completed_shortening"))
                        and not formal_historical and not client_review,
                        staff_review_reasons=staff_review,
                    )
                repaired_refund = 0
                if facts.get("completed_started_service_refund") and not facts.get("completed_shortening"):
                    # Terms already persisted the repriced principal. Recheck
                    # the exact deferred proof, never reclassify as shortening.
                    from infrastructure.mysql.split_shortening_coverage_sql import load_current_early_end_split_refund_basis
                    from infrastructure.mysql.client_difference_repository import reconcile_refund_at_service_completion

                    _, basis = load_current_early_end_split_refund_basis(cursor, case_no, started_service=True)
                    if basis is not None:
                        terms_key, payable, scheme = basis
                        kwargs = ({"verified_split_self_pay_ntd": payable} if scheme == "split"
                                  else {"verified_non_split_payable_ntd": payable})
                        repaired_refund = int(reconcile_refund_at_service_completion(
                            cursor, case_no, key=terms_key, actor=actor,
                            reason="服務中條件變更未結帳務退款補結算", **kwargs,
                        ))
                if repair_refund:
                    # Re-run after the owner terms writer corrects effective stage amounts;
                    # it preserves all posted allocations and is a no-op when already balanced.
                    cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE",
                                   (case_no,))
                    account = cursor.fetchone()
                    if account is None:
                        raise SettlementReviewRequired("client_early_end_terms_unconfirmed")
                    key = f"open-accounting-early-end:{case_no}:{account['aggregate_version']}"
                    repaired_refund = int(_reconcile_verified_shortening_refund(
                        cursor, case_no, key=key, actor=actor, reason="提前結束服務未結帳務退款補結算",
                    ))
                    _require_early_end_refund_covered(self.connection, cursor, case_no)
                funding = (
                    _FundingRefresh() if client_review else _sync_confirmed_subsidy_plan(
                        self.connection, cursor, case_no, actor=actor, split_already_planned=formal_historical,
                    )
                )
                synced_subsidy_refunds = (
                    _sync_unpaid_subsidy_return_amount(self.connection, cursor, case_no, actor=actor)
                    if not client_review and facts.get("open_subsidy_return") and funding.created_refunds == 0
                    else 0
                )
                change = sync_unpaid_case_due_dates(
                    cursor, case_no, completed=True, include_cancelled_refunds=True, include_subsidy_refunds=True,
                    include_staff=not formal_historical, include_refunds=not client_review,
                    refresh_payable_projections=True, actor=actor,
                )
                if facts["stale_at_start"] and not formal_historical:
                    cursor.execute(
                        f"SELECT 1 FROM orders o WHERE o.case_no=%s AND {_STALE_FUNDING}", (case_no,),
                    )
                    if cursor.fetchone() is not None:
                        raise SettlementReviewRequired("staff_subsidy_split_schedule_changed")
                coverage = (
                    attempt_subsidy_coverage(self.connection, case_no=case_no, actor=actor, reason="open_accounting_refresh")
                    if coverage_eligible else ()
                )
                result = CaseRefreshResult(
                    orders=change.orders, staff_obligations=change.staff_obligations,
                    installments=change.installments, refunds=change.refunds + synced_subsidy_refunds + repaired_refund,
                    rebalanced_installments=funding.added_installments + change.rebalanced_installments,
                    synced_projections=change.synced_projections, recomputed_principal=int(recomputed),
                    created_subsidy_refunds=funding.created_refunds,
                    retired_subsidy_installments=funding.retired_installments,
                    settlement_blocked=client_review or bool(staff_review),
                    created_subsidy_coverage_receipts=len(coverage),
                )
                if result.changed:
                    uow.commit()
                return result
        except (SettlementReviewRequired, PricingConflict, AccountingConflict,
                ClientDifferenceConflict, SubsidyCoverageLockContention):
            return CaseRefreshResult(settlement_blocked=True)
        except PayrollRebuildError as error:
            if error.error.category in {
                ErrorCategory.CONFLICT, ErrorCategory.DOMAIN_BLOCKED, ErrorCategory.IDEMPOTENCY_MISMATCH,
            }:
                return CaseRefreshResult(settlement_blocked=True)
            raise CaseRefreshFailed(case_no) from error
        except ValueError as error:
            if str(error) in {
                "staff_obligation_frozen", "payroll_candidate_stale", "official_service_ownership_conflict",
                "staff_obligation_due_date_stale", "client_finance_payment_terms_conflict",
            }:
                return CaseRefreshResult(settlement_blocked=True)
            raise CaseRefreshFailed(case_no) from error
        except RuntimeError as error:
            if str(error) in {"client_finance_candidate_stale", "client_obligation_not_found"}:
                return CaseRefreshResult(settlement_blocked=True)
            raise CaseRefreshFailed(case_no) from error
        except (LookupError, MySQLError) as error:
            raise CaseRefreshFailed(case_no) from error


@dataclass(frozen=True, slots=True)
class _FundingRefresh:
    added_installments: int = 0
    created_refunds: int = 0
    retired_installments: int = 0


def _sync_confirmed_subsidy_plan(
    connection: Any, cursor: Any, case_no: str, *, actor: str, split_already_planned: bool = False,
) -> _FundingRefresh:
    from infrastructure.mysql.payroll_installments import retire_obsolete_subsidy_portions
    from infrastructure.mysql.subsidy_confirmation_repository import (
        persist_confirmed_refund,
        preview_manual_subsidy_plan,
    )

    cursor.execute(
        "SELECT scheme,version FROM finance_case_subsidy_plan_events WHERE case_no=%s "
        "ORDER BY version DESC LIMIT 1 FOR UPDATE", (case_no,),
    )
    plan = cursor.fetchone()
    if plan is None:
        return _FundingRefresh()
    scheme, version = plan["scheme"], int(plan["version"])
    if scheme == "split":
        if split_already_planned:
            return _FundingRefresh()
        return _FundingRefresh(added_installments=_establish_missing_confirmed_split(
            connection, cursor, case_no, version,
        ))
    if scheme not in {"advance", "direct"}:
        return _FundingRefresh()
    cursor.execute(
        f"SELECT {_MISSING_ADVANCE} AS missing_refund,{_STALE_SUBSIDY} AS stale_funding "
        "FROM orders o WHERE o.case_no=%s AND o.status IN " + _COMPLETED, (case_no,),
    )
    opportunities = cursor.fetchone()
    if not opportunities or not (opportunities["missing_refund"] or opportunities["stale_funding"]):
        return _FundingRefresh()
    if not has_only_verified_self_pay_funding(cursor, case_no, lock=True, require_paid=False):
        raise SettlementReviewRequired("protected_subsidy_plan_requires_review")
    preview = preview_manual_subsidy_plan(connection, case_no, scheme, version, for_update=True)
    if preview.blocker:
        raise SettlementReviewRequired(preview.blocker)
    if opportunities["stale_funding"] and not preview.obsolete_staff_subsidy_portions:
        raise SettlementReviewRequired("staff_subsidy_split_schedule_changed")
    if opportunities["missing_refund"] and (
        preview.confirmation_only or (preview.refund_plan is None and preview.subsidy_ntd != 0)
    ):
        raise SettlementReviewRequired("subsidy_advance_settlement_ambiguous")
    portions = preview.obsolete_staff_subsidy_portions
    if portions:
        retire_obsolete_subsidy_portions(cursor, portions)
    refund = preview.refund_plan if opportunities["missing_refund"] else None
    if refund is not None:
        # The manual preview is shared, but refresh does not change the scheme
        # or execute the unrelated manual general-refund side effects.
        key = fingerprint_payload({"case": case_no, "preview": preview.fingerprint.value}).value
        persist_confirmed_refund(
            connection, case_no, refund, ActorContext(actor), IdempotencyKey("refresh:" + key),
            CorrelationId("subsidy-refresh:" + case_no), f"{case_no}:confirmed-plan:{version}",
        )
    return _FundingRefresh(created_refunds=int(refund is not None), retired_installments=len(portions))


def _establish_missing_confirmed_split(connection: Any, cursor: Any, case_no: str, version: int) -> int:
    from infrastructure.mysql.accounting_due_date import staff_payout_evidence_sql
    from infrastructure.mysql.payroll_installments import (
        establish_confirmed_subsidy_installments,
    )
    from infrastructure.mysql.staff_payable_correction_sql import (
        selectable_staff_obligation,
        staff_obligation_funding_not_held,
    )
    from infrastructure.mysql.subsidy_confirmation_repository import (
        preview_manual_subsidy_plan,
    )

    cursor.execute(
        "SELECT o.obligation_identity FROM staff_obligations o "
        "WHERE o.case_no=%s AND o.status='open' AND o.direction='payable_to_staff' "
        f"AND {selectable_staff_obligation('o')} AND {staff_obligation_funding_not_held('o')} "
        f"AND NOT {staff_payout_evidence_sql('o')} "
        "AND NOT EXISTS (SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) "
        "ORDER BY o.obligation_identity FOR UPDATE", (case_no,),
    )
    missing = {row["obligation_identity"] for row in cursor.fetchall()}
    if not missing:
        return 0
    preview = preview_manual_subsidy_plan(
        connection, case_no, "split", version, for_update=True, require_effective_scheme=True,
    )
    if preview.blocker is not None or preview.confirmation_only:
        return 0
    created = 0
    for item in preview.installments:
        if item.identity in missing and not item.replace_unpaid_client_only:
            establish_confirmed_subsidy_installments(cursor, item.identity, item.portions)
            created += len(item.portions)
    return created

def _reconcile_verified_shortening_refund(cursor: Any, case_no: str, *, key: str, actor: str, reason: str) -> bool:
    """The caller independently verified the same completed shortening and cash history."""
    from infrastructure.mysql.automatic_client_accounting import synchronize_client_refund_at_completion

    cursor.execute(
        "SELECT scheme FROM finance_case_subsidy_plan_events "
        "WHERE case_no=%s ORDER BY version DESC LIMIT 1 FOR UPDATE", (case_no,),
    )
    selected = cursor.fetchone()
    if selected is not None and selected["scheme"] == "split":
        # Legacy split may predate the exact receipt marker consumed by the
        # automatic route. Its current confirmed scheme/amount are checked by
        # the canonical resolver, not inferred from a generic cash balance.
        from infrastructure.mysql.client_difference_repository import reconcile_refund_at_service_completion
        from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms

        terms = query_case_payment_terms(cursor.connection, case_no)
        return reconcile_refund_at_service_completion(
            cursor, case_no, key=key, actor=actor, reason=reason,
            force_zero_client_payable=terms.full_subsidy_eligibility is True,
        )
    return synchronize_client_refund_at_completion(
        cursor, case_no, key=key, actor=actor, reason=reason, accounting_intervened=True,
    )


def _can_repair_completed_shortening_refund(cursor: Any, case_no: str) -> bool:
    from infrastructure.mysql.accounting_freeze import has_client_manual_override
    from infrastructure.mysql.full_subsidy_client_cash import load_full_subsidy_client_cash

    cursor.execute(
        f"SELECT 1 FROM orders o WHERE o.case_no=%s AND {_COMPLETED_SHORTENING} "
        "AND NOT EXISTS (SELECT 1 FROM order_cancellation_events e WHERE e.case_no=o.case_no) "
        f"AND NOT {root_accounting_marker_exists_sql('o')}",
        (case_no,),
    )
    if cursor.fetchone() is None or has_client_manual_override(cursor, case_no, lock=True):
        return False
    cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
    return (cash is not None and not cash.unsupported_history
            and 0 <= cash.net_general_refunded_ntd <= cash.net_received_ntd)


def _require_early_end_refund_covered(connection: Any, cursor: Any, case_no: str) -> None:
    from infrastructure.mysql.accounting_workspace_repository import (
        build_accounting_workspace,
    )
    from infrastructure.mysql.full_subsidy_client_cash import (
        load_full_subsidy_client_cash,
    )

    cursor.execute(
        f"SELECT 1 FROM orders o WHERE o.case_no=%s AND ({_COMPLETED_SHORTENING} "
        "OR (o.actual_end_date<o.end_date AND o.status<>'服務中') "
        "OR EXISTS (SELECT 1 FROM order_cancellation_events e WHERE e.case_no=o.case_no))", (case_no,),
    )
    if cursor.fetchone() is None:
        return
    cash = load_full_subsidy_client_cash(cursor, (case_no,)).get(case_no)
    if cash is None or cash.net_received_ntd <= cash.net_general_refunded_ntd:
        return
    try:
        case = build_accounting_workspace(connection, include_staff_availability=False).query(case_no, for_update=True)
    except (LookupError, ValueError) as error:
        raise SettlementReviewRequired("client_early_end_terms_unconfirmed") from error
    cancelled = case.cancellation_settlement
    if cancelled is not None:
        # The cancellation writer already determined the refund, accounting for
        # retained service, fees and earlier cash. Compare only its current obligation.
        if cancelled.refund_due_ntd <= cash.open_general_refund_ntd + cash.net_general_refunded_ntd:
            return
        raise SettlementReviewRequired("client_early_end_refund_missing")
    if case.scheme_case_total_ntd is None or case.scheme_conflict:
        raise SettlementReviewRequired("client_early_end_terms_unconfirmed")
    total = case.scheme_case_total_ntd
    selected = case.subsidy_plan.selected_scheme if case.subsidy_plan is not None else None
    if case.full_subsidy:
        total = 0
    elif selected in {"split", "direct"}:
        subsidy = case.subsidy_ntd
        if subsidy is None or not 0 <= subsidy <= total:
            raise SettlementReviewRequired("client_early_end_terms_unconfirmed")
        total -= subsidy
    if cash.net_received_ntd - cash.net_general_refunded_ntd - total > cash.open_general_refund_ntd:
        raise SettlementReviewRequired("client_early_end_refund_missing")



def _sync_unpaid_subsidy_return_amount(connection: Any, cursor: Any, case_no: str, *, actor: str) -> int:
    """Sync a single unpaid open subsidy_return for eligible advance cases before due-date locking."""
    from datetime import date

    from domains.client_finance.obligation_planning import ClientSubsidyReturnPlan, subsidy_advance_due_date
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace
    from infrastructure.mysql.client_difference_repository import query_subsidy_return_settlement_state
    from infrastructure.mysql.payroll_installments import query_subsidy_completion_date
    from infrastructure.mysql.subsidy_confirmation_repository import persist_confirmed_refund
    from shared_kernel.money import MoneyNTD

    cursor.execute("SELECT status FROM orders WHERE case_no=%s", (case_no,))
    order_row = cursor.fetchone()
    if order_row is None or order_row["status"] == OrderLifecycleStatus.CANCELLED.value:
        return 0
    cursor.execute("SELECT 1 FROM finance_case_accounting_markers WHERE case_no=%s", (case_no,))
    if cursor.fetchone() is not None:
        return 0
    cursor.execute(
        "SELECT obligation_identity,status,direction,amount_due_ntd,due_date,current_event_id "
        "FROM client_obligations WHERE case_no=%s AND obligation_type='subsidy_return' "
        "ORDER BY obligation_identity",
        (case_no,),
    )
    rows = tuple(cursor.fetchall())
    if len(rows) != 1:
        return 0
    current = rows[0]
    if current["status"] != "open" or current["direction"] != "payable_to_client":
        return 0
    identity = str(current["obligation_identity"])
    settlement = query_subsidy_return_settlement_state(cursor, identity)
    if (
        settlement["paid"] != 0
        or settlement["recovered"] != 0
        or settlement["noncash"] != 0
        or settlement["amount_mode"] == "manual"
    ):
        return 0
    case = build_accounting_workspace(connection, include_staff_availability=False).query(case_no)
    if (
        case.scheme != "advance"
        or case.scheme_conflict
        or case.full_subsidy
        or case.subsidy_ntd is None
        or int(case.subsidy_ntd) < 0
    ):
        return 0
    target_ntd = int(case.subsidy_ntd)
    if int(current["amount_due_ntd"]) == target_ntd:
        return 0
    raw_due = current["due_date"]
    if isinstance(raw_due, str):
        due_date = date.fromisoformat(raw_due)
    elif isinstance(raw_due, date):
        due_date = raw_due
    else:
        completed_on = query_subsidy_completion_date(cursor, case_no, for_update=False)
        if completed_on is None:
            return 0
        due_date = subsidy_advance_due_date(completed_on)
    event_id = int(current["current_event_id"])
    key_digest = fingerprint_payload({
        "case": case_no,
        "current_event_id": event_id,
        "subsidy_ntd": target_ntd,
    }).value
    persist_confirmed_refund(
        connection,
        case_no,
        ClientSubsidyReturnPlan(identity, MoneyNTD(target_ntd), due_date),
        ActorContext(actor),
        IdempotencyKey("refresh-subsidy-return:" + key_digest),
        CorrelationId("subsidy-return-refresh:" + case_no),
        f"{case_no}:subsidy-return-refresh:{event_id}",
    )
    return 1
