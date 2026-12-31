"""Tests for 12 客戶結算 / 13 月嫂結算 / 已結案 projection when subsidy_return or subsidy coverage clears client balance."""

from __future__ import annotations

from datetime import date, datetime
import re
import sqlite3
from typing import Any

import pytest

from domains.client_finance.obligation_balance_projection import CustomerCollectionAmount
from domains.finance_import.statement_archive import CollectionProgress
from domains.orders.lifecycle import OrderLifecycleScope, OrderLifecycleStatus
from infrastructure.mysql import orders_stage_projection_repository as repo_module
from infrastructure.mysql.historical_orders_stage_projection_repository import (
    MySqlHistoricalAwareOrdersStageProjectionRepository,
)
from infrastructure.mysql.orders_stage_projection_repository import (
    MySqlOrdersStageProjectionRepository,
    _BOUNDED_FACTS_SQL,
    _PAGE_SQL,
)
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from subsystems.finance_import.case_list_query import CaseListAccounting, CaseListSource
from subsystems.orders.core_stage_filter_query import (
    CoreStageProjectionFilterQuery,
    query_core_stage_page,
)
from subsystems.orders.stage_projection_query import OrderStageProjectionQueryService


NOW = datetime(2026, 12, 17, 9, 0, 0)
BUSINESS_CLOCK = FixedBusinessClock(datetime(2026, 12, 17, 18, 0, tzinfo=TAIPEI_TIME_ZONE))


def _base_row(
    case_no: str,
    *,
    lifecycle_status: OrderLifecycleStatus = OrderLifecycleStatus.COMPLETED,
    client_obligation_count: int = 2,
    client_open_count: int = 0,
    client_open_refund_count: int = 0,
    client_has_open_recovery: int = 0,
    client_subsidy_candidate: int = 0,
    staff_obligation_count: int = 2,
    staff_open_count: int = 0,
) -> dict[str, object]:
    ts = NOW.timestamp()
    return {
        "case_no": case_no,
        "lifecycle_status": lifecycle_status.value,
        "replacement_resume_step": None,
        "order_version": 8,
        "order_updated_at": NOW,
        "import_receipt_id": 1,
        "import_created_at": NOW,
        "bootstrap_event_id": None,
        "bootstrap_created_at": None,
        "imported_terms_complete": 1,
        "intake_start_date_missing": 0,
        "intake_service_days_missing": 0,
        "intake_service_time_missing": 0,
        "intake_floor_fee_missing": 0,
        "historical_binding_receipt_id": None,
        "historical_binding_at": None,
        "historical_bound_staff_count": 0,
        "terms_event_id": 2,
        "terms_version": 2,
        "terms_created_at": NOW,
        "candidate_pool_id": 1,
        "candidate_pool_created_at": NOW,
        "candidate_pool_candidate_count": 1,
        "candidate_pool_contacted_count": 1,
        "candidate_pool_contacted_at": NOW,
        "candidate_pool_replied_count": 1,
        "candidate_pool_willing_count": 1,
        "candidate_pool_replied_at": NOW,
        "matching_plan_id": 3,
        "matching_plan_version": 1,
        "matching_plan_status": "accepted",
        "matching_created_at": NOW,
        "matching_customer_decision": "accepted",
        "matching_customer_decision_at": NOW,
        "matching_unwilling_count": 0,
        "waiting_deposit_lock_id": None,
        "waiting_deposit_lock_created_at": None,
        "willingness_contact_attempt_count": 1,
        "willingness_count": 1,
        "willingness_replied_count": 1,
        "willingness_accepted_count": 1,
        "willingness_contacted_at": NOW,
        "willingness_replied_at": NOW,
        "resume_attempt_count": 1,
        "resume_sent_count": 1,
        "resume_sent_at": NOW,
        "matching_segment_count": 1,
        "staff_contract_document_count": 1,
        "staff_contract_sent_count": 1,
        "staff_contract_sent_at": NOW,
        "staff_contract_signed_count": 1,
        "staff_contract_signed_at": NOW,
        "client_contract_sent_count": 1,
        "client_contract_sent_at": NOW,
        "client_contract_signed_count": 1,
        "client_contract_signed_at": NOW,
        "external_signing_session_id": "ces_" + "1" * 32,
        "external_signing_status_version": 2,
        "external_signing_handoff_at": NOW,
        "final_contract_document_id": "cfd_" + "2" * 32,
        "final_contract_completed_at": NOW,
        "contract_event_id": 4,
        "contract_created_at": NOW,
        "finance_version": 5,
        "deposit_obligation_count": 1,
        "deposit_open_count": 0,
        "deposit_updated_at": NOW,
        "deposit_gate_override_active": False,
        "deposit_gate_override_at": None,
        "confirmed_version_id": 6,
        "confirmed_version": 2,
        "confirmed_at": NOW,
        "scheduling_version": 8,
        "assignment_count": 1,
        "assignment_active_count": 0,
        "assignment_completed_count": 1,
        "assignment_updated_at": NOW,
        "assignment_first_service_date": date(2026, 11, 1),
        "assignment_last_service_date": date(2026, 11, 20),
        "service_start_seconds": 9 * 60 * 60,
        "service_end_seconds": 17 * 60 * 60,
        "service_end_day_offset": 0,
        "service_completion_identity": "orders-auto-completion-receipt:1",
        "service_completed_at": ts,
        "client_obligation_count": client_obligation_count,
        "client_open_count": client_open_count,
        "client_open_refund_count": client_open_refund_count,
        "client_has_open_recovery": client_has_open_recovery,
        "client_subsidy_candidate": client_subsidy_candidate,
        "client_updated_at": ts,
        "staff_obligation_count": staff_obligation_count,
        "staff_open_count": staff_open_count,
        "staff_payables_version": 9,
        "staff_updated_at": ts,
    }


def _subsidy_source(
    *,
    remaining_items: tuple[int, ...] = (),
    full_subsidy: bool = False,
    progress_remaining_ntd: int | None = None,
    accounting_read_failed: bool = False,
) -> CaseListSource:
    collection = tuple(
        CustomerCollectionAmount(f"ob-{idx}", 12000, rem)
        for idx, rem in enumerate(remaining_items, start=1)
    )
    progress = (
        CollectionProgress("settled" if progress_remaining_ntd == 0 else "second", True, 12000, 12000, progress_remaining_ntd)
        if progress_remaining_ntd is not None
        else None
    )
    return CaseListSource(
        accounting=CaseListAccounting(
            case_total_ntd=30000,
            collection_progress=progress,
            ongoing_completed=progress_remaining_ntd == 0,
            full_subsidy=full_subsidy,
        ),
        accounting_read_failed=accounting_read_failed,
        customer_collection=collection,
    )


def _client_fact_aggregate_sql() -> str:
    after_completion = _PAGE_SQL.split("completion_fact.case_no = o.case_no\n  LEFT JOIN (\n", 1)[1]
    sql = after_completion.split("\n  ) client_fact ON client_fact.case_no = o.case_no", 1)[0]
    sql = sql.replace("AS BINARY)", "AS TEXT)")
    sql = re.sub(
        r"JSON_TABLE\(\s*m\.accounting_snapshot,\s*'\$\.amounts\[\*\]'\s*COLUMNS\s*\(\s*"
        r"line_identity\s+VARCHAR\(255\)\s+PATH\s+'\$\.identity',\s*"
        r"settled_ntd\s+BIGINT\s+PATH\s+'\$\.root_settled_ntd'\s+DEFAULT\s+'0'\s+ON\s+EMPTY\s*\)\s*\)\s*root_line",
        "json_each(m.accounting_snapshot, '$.amounts') root_line",
        sql,
        flags=re.DOTALL,
    )
    sql = sql.replace("root_line.line_identity", "json_extract(root_line.value, '$.identity')")
    return sql.replace(
        "root_line.settled_ntd",
        "COALESCE(CAST(json_extract(root_line.value, '$.root_settled_ntd') AS INTEGER), 0)",
    )


def test_client_fact_sql_excludes_only_subsidy_return_and_keeps_obligation_count() -> None:
    assert "obligation_type <> 'subsidy_return'" in _PAGE_SQL
    assert "client_has_open_recovery" in _BOUNDED_FACTS_SQL
    assert "FROM page_client_over_refund_recoveries subsidy_recovery" in _BOUNDED_FACTS_SQL

    sql = _client_fact_aggregate_sql()
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE client_obligations (
                case_no TEXT NOT NULL,
                obligation_identity TEXT NOT NULL DEFAULT '',
                obligation_type TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE finance_case_accounting_markers (
                case_no TEXT NOT NULL,
                accounting_snapshot TEXT
            );
            INSERT INTO client_obligations (case_no, obligation_type, status, updated_at) VALUES
                ('ADV-ONLY-SUBSIDY-RET', 'first', 'settled', '2026-11-10'),
                ('ADV-ONLY-SUBSIDY-RET', 'second', 'settled', '2026-11-20'),
                ('ADV-ONLY-SUBSIDY-RET', 'subsidy_return', 'open', '2026-12-01'),

                ('ADV-PLUS-ADJ', 'first', 'settled', '2026-11-10'),
                ('ADV-PLUS-ADJ', 'subsidy_return', 'open', '2026-12-01'),
                ('ADV-PLUS-ADJ', 'adjustment', 'open', '2026-12-05'),

                ('ADV-PLUS-REFUND', 'first', 'settled', '2026-11-10'),
                ('ADV-PLUS-REFUND', 'subsidy_return', 'open', '2026-12-01'),
                ('ADV-PLUS-REFUND', 'refund', 'open', '2026-12-05'),

                ('ADV-DEPOSIT-OPEN', 'deposit', 'open', '2026-12-01'),
                ('ADV-FIRST-OPEN', 'first', 'open', '2026-12-01'),
                ('ADV-SECOND-OPEN', 'second', 'open', '2026-12-01');
            """
        )
        by_case = {row["case_no"]: dict(row) for row in conn.execute(sql).fetchall()}

    # Case A/B: only subsidy_return open -> client_open_count=0 while obligation_count remains > 0
    assert by_case["ADV-ONLY-SUBSIDY-RET"]["client_obligation_count"] == 3
    assert by_case["ADV-ONLY-SUBSIDY-RET"]["client_open_count"] == 0
    assert by_case["ADV-ONLY-SUBSIDY-RET"]["client_open_refund_count"] == 0

    # Case C: adjustment or general refund open still blocks client settlement
    assert by_case["ADV-PLUS-ADJ"]["client_open_count"] == 1
    assert by_case["ADV-PLUS-ADJ"]["client_open_refund_count"] == 0
    assert by_case["ADV-PLUS-REFUND"]["client_open_count"] == 1
    assert by_case["ADV-PLUS-REFUND"]["client_open_refund_count"] == 1

    # Ordinary deposit / first / second still remain open
    assert by_case["ADV-DEPOSIT-OPEN"]["client_open_count"] == 1
    assert by_case["ADV-FIRST-OPEN"]["client_open_count"] == 1
    assert by_case["ADV-SECOND-OPEN"]["client_open_count"] == 1


@pytest.mark.parametrize(
    "repository_cls",
    [MySqlOrdersStageProjectionRepository, MySqlHistoricalAwareOrdersStageProjectionRepository],
)
def test_subsidy_cases_a_through_e_core_stage_and_workbench_counts(
    monkeypatch: pytest.MonkeyPatch,
    repository_cls: type[MySqlOrdersStageProjectionRepository],
) -> None:
    rows = tuple(
        sorted(
            (
                # Case A: advance + only subsidy_return open + staff settled -> completed (已結案)
                _base_row("115000172", client_obligation_count=3, client_open_count=0, staff_open_count=0),
                # Case B: advance + only subsidy_return open + staff open -> 13 月嫂結算 (staff_payout)
                _base_row("115000174", client_obligation_count=3, client_open_count=0, staff_open_count=1),
                # Case C: advance + subsidy_return open + adjustment open -> 12 客戶結算 (client_settlement)
                _base_row("115000125", client_obligation_count=3, client_open_count=1, staff_open_count=0),
                # Case D: split + self-pay settled, remaining 12000 covered by subsidy + staff open -> 13 月嫂結算
                _base_row(
                    "115000038",
                    client_obligation_count=2,
                    client_open_count=1,
                    client_subsidy_candidate=1,
                    staff_open_count=1,
                ),
                # Case D2: direct full subsidy (customer_collection empty, progress remaining 0) + staff open -> 13 月嫂結算
                _base_row(
                    "115000053",
                    client_obligation_count=2,
                    client_open_count=1,
                    client_subsidy_candidate=1,
                    staff_open_count=1,
                ),
                # Case E: split + remaining self-pay > 0 -> stays in 12 客戶結算
                _base_row(
                    "115000057",
                    client_obligation_count=2,
                    client_open_count=1,
                    client_subsidy_candidate=1,
                    staff_open_count=1,
                ),
                # Guardrail: split with open refund or over-refund recovery must stay blocked in 12 客戶結算
                _base_row(
                    "115000071",
                    client_obligation_count=3,
                    client_open_count=1,
                    client_open_refund_count=1,
                    client_subsidy_candidate=1,
                    staff_open_count=1,
                ),
                _base_row(
                    "115000099",
                    client_obligation_count=2,
                    client_open_count=1,
                    client_has_open_recovery=1,
                    client_subsidy_candidate=1,
                    staff_open_count=1,
                ),
            ),
            key=lambda item: str(item["case_no"]),
        )
    )

    captured_candidate_cases: list[dict[str, str]] = []

    def fake_batch(_conn: Any, cases: dict[str, str]) -> dict[str, CaseListSource | None]:
        captured_candidate_cases.append(dict(cases))
        return {
            "115000038": _subsidy_source(remaining_items=(0, 0)),
            "115000053": _subsidy_source(remaining_items=(), full_subsidy=True, progress_remaining_ntd=0),
            "115000057": _subsidy_source(remaining_items=(0, 4000)),
        }

    monkeypatch.setattr(repo_module, "_query_subsidy_accounting_batch", fake_batch)

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, _sql: str, _params: Any) -> None:
            return None

        def fetchall(self):
            return tuple(dict(row) for row in rows)

    repo = repository_cls(type("Conn", (), {"cursor": _FakeCursor})())
    service = OrderStageProjectionQueryService(repo, BUSINESS_CLOCK)

    # Verify only clean split/direct open candidates trigger accounting batch lookup (refund/recovery excluded)
    in_progress_page = query_core_stage_page(
        service,
        CoreStageProjectionFilterQuery(page_size=20, workbench_scope="in_progress"),
    )
    assert captured_candidate_cases == [{"115000038": "訂單完成", "115000053": "訂單完成", "115000057": "訂單完成"}]

    by_case_in_progress = {item.case_no: item for item in in_progress_page.items}
    assert set(by_case_in_progress) == {
        "115000174",
        "115000125",
        "115000038",
        "115000053",
        "115000057",
        "115000071",
        "115000099",
    }

    # Case B & D & D2 move out of 12 客戶結算 into 13 月嫂結算
    for case_no in ("115000174", "115000038", "115000053"):
        item = by_case_in_progress[case_no]
        assert item.current_core_stage_code == "staff_payout"
        stages = {stage.code: stage for stage in item.core_stages}
        assert stages["client_settlement"].status == "completed"
        assert stages["staff_payout"].status == "blocked"

    # Case C, Case E, open refund, open over-refund recovery stay in 12 客戶結算
    for case_no in ("115000125", "115000057", "115000071", "115000099"):
        item = by_case_in_progress[case_no]
        assert item.current_core_stage_code == "client_settlement"
        stages = {stage.code: stage for stage in item.core_stages}
        assert stages["client_settlement"].status == "blocked"

    assert in_progress_page.stage_counts["client_settlement"] == 4
    assert in_progress_page.stage_counts["staff_payout"] == 3

    # Case A appears in completed workbench with both client_settlement & staff_payout completed
    completed_page = query_core_stage_page(
        service,
        CoreStageProjectionFilterQuery(page_size=20, workbench_scope="completed"),
    )
    assert [item.case_no for item in completed_page.items] == ["115000172"]
    case_a_stages = {stage.code: stage for stage in completed_page.items[0].core_stages}
    assert case_a_stages["client_settlement"].status == "completed"
    assert case_a_stages["staff_payout"].status == "completed"

    # Filter by stage=client_settlement matches substatus_counts consistently
    client_stage_page = query_core_stage_page(
        service,
        CoreStageProjectionFilterQuery(
            page_size=20,
            workbench_scope="in_progress",
            stage="client_settlement",
        ),
    )
    assert [item.case_no for item in client_stage_page.items] == ["115000057", "115000071", "115000099", "115000125"]
    assert client_stage_page.substatus_counts["client_balance_open"] == 3
    assert client_stage_page.substatus_counts["client_refund_pending"] == 1
    refund_page = query_core_stage_page(service, CoreStageProjectionFilterQuery(
        page_size=20, workbench_scope="in_progress", stage="client_settlement",
        substatus_code="client_refund_pending",
    ))
    assert [item.case_no for item in refund_page.items] == ["115000071"]
    notice, = refund_page.items[0].core_stages[11].blockers
    assert (notice.code, notice.message) == ("client_refund_pending", "本案有客戶退款待出款")
