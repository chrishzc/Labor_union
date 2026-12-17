"""Parity and query-count coverage for the read-only accounting list adapter."""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from functools import partial
from statistics import median
from types import SimpleNamespace
from time import perf_counter
from typing import Any, cast

import pytest

from infrastructure.mysql import case_list_accounting_repository as repository
from subsystems.finance_import.case_list_query import CaseListSource
from subsystems.government_subsidy.reconciliation_register_query import SubsidyReceivableEstimate


_Row = dict[str, object]
_START = date(2026, 11, 4)
_END = date(2026, 11, 5)
_HISTORICAL_START = date(2025, 9, 1)
_HISTORICAL_MARKER_REASON = "未能還原歷史帳務"
_KINDS = (
    "active", "full", "indigenous", "historical", "substitute", "refund", "cancelled",
    "cross_bank", "invalid", "missing", "split", "lookup",
)


@dataclass(frozen=True)
class _Case:
    number: str
    kind: str
    sequence: int

    @property
    def identity(self) -> str:
        if self.kind == "indigenous":
            return "原住民"
        if self.kind in {"full", "cross_bank"}:
            return "補助市民"
        return "一般市民"

    @property
    def status(self) -> str:
        if self.kind == "historical":
            return "歷史訂單－服務完成"
        if self.kind == "substitute":
            return "服務中"
        # The cancelled fixture tests settlement precedence even when the
        # Orders result handed to the accounting port is still in progress.
        return "訂單成立"

    @property
    def bank_id(self) -> int:
        return 800 if self.kind == "cross_bank" else self.sequence + 900

    @property
    def pricing_event(self) -> int | None:
        return self.sequence if self.kind in {"full", "indigenous", "cross_bank", "split", "substitute"} else None

    @property
    def generation_id(self) -> int | None:
        return self.sequence + 2_000 if self.kind == "substitute" else None

    def scheduling_aggregate(self) -> _Row:
        return {
            "case_no": self.number,
            "aggregate_version": int(self.generation_id is not None),
            "generation_counter": int(self.generation_id is not None),
            "effective_generation_id": self.generation_id,
        }

    def schedule(self) -> list[_Row]:
        if self.generation_id is None:
            return []
        return [
            {
                "id": self.sequence * 10 + day,
                "generation_id": self.generation_id,
                "assignment_id": self.sequence * 10 + day,
                "staff_id": day,
                "work_date": work_date,
                "is_work_day": 1,
                "effective_marker": 1,
                "service_hours_override": None,
            }
            for day, work_date in enumerate((_START, _END), start=1)
        ]

    def order(self) -> _Row:
        start, end = (_HISTORICAL_START, date(2025, 9, 2)) if self.kind == "historical" else (_START, _END)
        substitute = self.generation_id is not None
        return {
            "case_no": self.number, "status": self.status, "start_date": start,
            "end_date": date(2026, 11, 6) if substitute else end,
            "actual_start_date": start if substitute else None, "actual_end_date": None, "lifecycle_version": 1,
            "service_days": 3 if substitute else 2, "service_hours_per_day": 4, "floor_fee": 0,
            "pricing_policy_id": None, "pricing_override_event_id": self.pricing_event,
            "pricing_revision": 0, "client_identity_status": self.identity, "service_data_locked": False,
            "bound_policy_id": None, "policy_json": None, "pricing_event_id": self.pricing_event,
            "pricing_json": self.pricing(),
            "legacy_hourly_rate_ntd": self.legacy_rate(),
            "historical_day_event_id": self.sequence if self.kind == "historical" else None,
            "id": self.sequence, "total_actual_service_hours": 8, "total_actual_service_days": 2,
            "historical_floor_fee_ntd": 0, "adopted": self.kind == "historical",
            **self.terms(),
            "client_account_case_no": self.number, "client_account_version": 1,
            "terms_event_id": self.pricing_event, "has_client_ledger": bool(self.ledger()),
            "rate_client_id": self.sequence, "rate_client_identity": self.identity,
            "bound_birth_id": None, "ambiguous_birth_source": 0,
            "survey_details": None, "effective_values_json": None,
            "shortening_receipt_id": None,
            **self.scheduling_aggregate(),
            "scheduling_case_no": self.number if substitute else None,
            "valid_generation_id": self.generation_id,
            # This case retains its earlier pricing provenance after a formal precision restart.
            "holiday_excluded": substitute,
        }

    def pricing(self) -> _Row | None:
        if self.pricing_event is None:
            return None
        rate = 125 if self.kind == "split" else 100
        return {
            "identity_name": self.identity, "rule": "social" if self.identity == "補助市民" else "citizen",
            "subsidy_hours": 120 if self.identity == "補助市民" else 80,
            "daily_subsidy_hours": 4, "deposit_service_days": 0,
            "client": {"covered": rate, "excess": rate}, "payroll": {"covered": rate, "excess": rate},
        }

    def legacy_rate(self) -> int | None:
        return 100 if self.kind in {"historical", "active"} else None

    def terms(self) -> _Row:
        return {
            "case_no": self.number, "aggregate_version": 1, "identity_status": self.identity,
            "client_hourly_rate_ntd": 100, "deposit_service_days": 0, "deposit_due_date": _START,
            "first_payment_due_date": _START, "second_payment_due_date": _END,
            "open_nonstage_obligation_count": 0, "existing_subsidy_return_count": 0,
            "deposit_gate_override_active": False,
        }

    def ledger(self) -> list[_Row]:
        if self.kind not in {"cross_bank", "split"}:
            return []
        amount = 200 if self.kind == "split" else 100
        return [{
            "case_no": self.number, "id": self.sequence + 1200, "net_ntd": amount, "amount_ntd": amount,
            "entry_type": "receipt", "finance_import_row_id": self.bank_id, "direction": "incoming",
            "reversed_ntd": None,
        }]

    def obligations(self) -> list[_Row]:
        if self.kind == "split":
            stages = [("deposit", 200, 200), ("first", 400, 0), ("second", 400, 0)]
        elif self.kind in {"active", "historical", "refund"}:
            stages = [("refund" if self.kind == "refund" else "deposit", 300, 0)]
        else:
            return []
        return [
            {
                "scope_case_no": self.number, "case_no": self.number,
                "obligation_identity": f"{self.number}:{stage}", "obligation_type": stage,
                "direction": "payable_to_client" if stage == "refund" else "receivable_from_client",
                "due_date": _END, "status": "settled" if amount == paid else "open",
                "amount_due_ntd": amount - paid, "after_amount_ntd": amount, "allocated_ntd": paid,
                "allocation_count": int(bool(paid)), "recognized_ntd": 0, "overage_ntd": 0,
                "confirmation_kind": None, "amount_snapshot_ntd": None, "historical_event": None,
                "nominal": amount, "current_event_id": self.sequence, "projection_version": 1,
                "has_historical_projection": False,
            }
            for stage, amount, paid in stages
        ]


class _CountingConnection:
    def __init__(self, cases: Sequence[_Case]) -> None:
        self.cases = {case.number: case for case in cases}
        self.statements: list[str] = []

    def cursor(self) -> _CountingCursor:
        return _CountingCursor(self)


class _CountingCursor:
    def __init__(self, connection: _CountingConnection) -> None:
        self.connection = connection
        self.rows: list[_Row] = []

    def __enter__(self) -> _CountingCursor:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> None:
        sql = " ".join(sql.split())
        assert sql.startswith(("SELECT ", "WITH ")), sql
        assert "FOR UPDATE" not in sql and "IN ()" not in sql, sql
        assert sql.replace("%%", "").count("%s") == len(parameters), (sql, parameters)
        self.connection.statements.append(sql)
        keys = tuple(dict.fromkeys(value for value in parameters if isinstance(value, str) and value in self.connection.cases))
        selected = [self.connection.cases[key] for key in keys]
        self.rows = self._rows_for(sql, parameters, selected)

    def fetchone(self) -> _Row | None:
        return self.rows.pop(0) if self.rows else None

    def fetchall(self) -> list[_Row]:
        rows, self.rows = self.rows, []
        return rows

    def _rows_for(self, sql: str, parameters: tuple[object, ...], cases: list[_Case]) -> list[_Row]:
        if sql.startswith("SELECT fact.case_no,'roster' AS staff_settlement_kind,"):
            return [
                {"case_no": case.number, "staff_settlement_kind": "roster",
                 "payload": json.dumps({"status": case.status, "actual_start_date": str(_START),
                                         "formal": case.generation_id is not None, "generation_valid": case.generation_id is not None})}
                for case in cases if case.kind != "missing"
            ] + [
                {"case_no": case.number, "staff_settlement_kind": "formal",
                 "payload": json.dumps({"id": day["assignment_id"], "staff_id": day["staff_id"]})}
                for case in cases for day in case.schedule()
            ]
        if "CASE WHEN LEFT(o.status,2)" in sql and "AS order_status" in sql:
            return [{"case_no": case.number, "order_status": case.status, "identity_status": case.identity}
                    for case in cases if case.kind != "missing"]
        if sql.startswith("SELECT o.case_no,o.status,o.lifecycle_version,"):
            return [case.order() for case in cases if case.kind != "missing"]
        if "SELECT pricing_json FROM case_pricing_events " in sql:
            return [{"pricing_json": case.pricing()} for case in cases if case.pricing_event == parameters[0]]
        if "FROM scheduling_aggregates WHERE case_no" in sql:
            return [case.scheduling_aggregate() for case in cases if case.generation_id is not None]
        if sql.startswith("SELECT id,generation_number FROM scheduling_generations "):
            return [{"id": case.generation_id, "generation_number": 1}
                    for case in cases if case.generation_id == parameters[0]]
        if "JOIN staff_schedule s " in sql:
            return [row for case in cases for row in case.schedule()]
        if "FROM staff_schedule WHERE generation_id=%s " in sql:
            return [row for case in self.connection.cases.values()
                    if case.generation_id == parameters[0] for row in case.schedule()]
        if "trigger_event='orders_historical_precision_restart'" in sql:
            return [{"id": case.sequence} for case in cases if case.generation_id is not None]
        if "FROM government_subsidy_amount_controls " in sql:
            return [{"case_no": case.number, "amount_mode": "manual", "effective_ntd": 800}
                    for case in cases if case.kind in {"full", "indigenous", "cross_bank", "split"}]
        if "idempotency_key LIKE " in sql and "FROM client_finance_apply_receipts " in sql:
            return []
        if "AS contracted_amount_ntd" in sql and "o.obligation_type IN ('deposit','first','second')" in sql:
            return [row for case in cases if isinstance(case, _CompletedCorrectionCase)
                    for row in case.obligations() if row["obligation_type"] != "refund"]
        if "AS allocation_count" in sql:
            return [row for case in cases for row in case.obligations() if row["status"] != "cancelled"]
        if sql.startswith("WITH cash AS ") and " AS unsupported_history " in sql:
            return [
                {"case_no": case.number, "unpaid": 0,
                 "net_received": sum(int(row["amount_ntd"]) for row in case.ledger()),
                 "open_refund": 0, "net_refunded": 0, "subsidy_conflict": 0,
                 "unsupported_history": bool(case.ledger())}
                for case in cases if case.kind != "missing"
            ]
        if "AS collected_ntd" in sql and "FROM client_over_refund_recoveries " in sql:
            return [{"case_no": case.number, "recovery_identity": f"{case.number}:recovery", "status": "recovered",
                     "original_ntd": 50, "collected_ntd": 50, "recognized_ntd": 0}
                    for case in cases if case.kind == "refund"]
        if " AS missing_projection" in sql:
            rows = [{"case_no": case.number, "total_ntd": 300 if case.kind == "substitute" else None,
                     "missing_projection": int(case.kind == "invalid")} for case in cases]
            return rows if " GROUP BY o.case_no" not in sql else [
                row for row in rows if row["total_ntd"] is not None or row["missing_projection"]
            ]
        if " AS staff_name" in sql and "FROM staff_obligations o" in sql:
            return [{"case_no": case.number, "staff_name": name}
                    for case in cases if case.kind == "substitute" for name in ("照服員甲", "照服員乙")]
        if "FROM finance_case_subsidy_plan_events " in sql:
            return [{"case_no": case.number, "version": 1, "scheme": "split", "actor": "operator",
                     "operation_key": "manual", "created_epoch": 1793894400} for case in cases if case.kind == "split"]
        if "FROM finance_case_accounting_markers " in sql:
            return [{"case_no": case.number, "reason": _HISTORICAL_MARKER_REASON, "actor": "operator",
                     "created_at": _START, "accounting_snapshot": '{"amounts": []}'}
                    for case in cases if case.kind == "historical" and case.sequence <= len(_KINDS)]
        if ("AS net_ntd" in sql and "FROM client_ledger_entries e " in sql) or "r.amount_ntd reversed_ntd" in sql:
            return [row for case in cases for row in case.ledger()]
        if " AS bank_id," in sql or sql.startswith("SELECT row_id FROM (") or (
            "finance_import_row_id IN (" in sql and "case_no<>%s" in sql
        ):
            return self._bank_proofs(sql, parameters)
        if "WHERE a.ledger_entry_id IN (" in sql:
            return []
        if "member.amount_ntd" in sql and "FROM government_subsidy_period_members member" in sql:
            return [{"scope_case_no": case.number, "id": case.sequence, "amount_ntd": 800}
                    for case in cases if case.kind == "split"]
        if "FROM government_subsidy_period_members m " in sql:
            return [{"case_no": case.number, "id": case.sequence} for case in cases if case.kind == "split"]
        if "HAVING SUM(CASE WHEN a.allocation_type='receipt'" in sql:
            return [{"case_no": case.number, "id": case.sequence} for case in cases if case.kind == "indigenous"]
        if "JSON_CONTAINS_PATH(finance.result_snapshot" in sql:
            return [{"case_no": case.number} for case in cases if case.kind == "cancelled"]
        if sql.startswith("SELECT p.total_actual_service_hours,") and "FROM historical_service_day_projections p " in sql:
            return [case.order() for case in cases if case.kind == "historical"]
        if sql.startswith("SELECT id FROM historical_order_adoption_receipts "):
            return [{"id": case.sequence} for case in cases if case.kind == "historical"]
        if sql.startswith("SELECT aggregate_version FROM client_finance_accounts "):
            return [{"aggregate_version": 1} for case in cases if case.kind != "missing"]
        if sql.startswith("SELECT COUNT(*) AS entry_count FROM client_ledger_entries "):
            return [{"entry_count": len(case.ledger())} for case in cases]
        if sql.startswith("SELECT client_hourly_rate_ntd FROM client_payment_terms "):
            return [{"client_hourly_rate_ntd": case.legacy_rate()} for case in cases if case.legacy_rate() is not None]
        if "FROM client_finance_accounts a " in sql and "JOIN client_payment_terms t " in sql:
            return [case.terms() for case in cases if case.pricing_event is not None]
        if "SELECT clients.identity_status,orders.start_date,state.effective_values_json " in sql:
            return [{"identity_status": case.identity, "start_date": _START, "effective_values_json": None}
                    for case in cases]
        if "FROM client_ledger_entries l " in sql and "x.amount_ntd<>0" in sql:
            return [{"case_no": case.number} for case in cases if case.kind == "split" or
                    " UNION " in sql and case.kind == "cross_bank"]
        if "FROM client_ledger_entries l " in sql and "l.amount_ntd-COALESCE" in sql:
            return [{"case_no": case.number} for case in cases if case.kind == "cross_bank"]
        if " AS nominal" in sql and "o.obligation_type IN ('deposit','first','second')" in sql:
            return [row for case in cases if case.kind == "split" for row in case.obligations()]
        if sql.startswith("WITH coverage_stages AS "):
            return [self._split_cash(case) for case in cases if case.kind == "split"]
        if sql.startswith("SELECT l.case_no,l.entry_type,a.amount_ntd,"):
            return [self._split_cash(case) for case in self.connection.cases.values()
                    if case.kind == "split" and parameters == (f"{case.number}:deposit",)]
        if "links.allocated_amount_ntd FROM staff_payout_obligation_links links " in sql:
            return [{"scope_case_no": case.number, "id": case.sequence * 100 + allocation_id,
                     "allocated_amount_ntd": 400} for case in cases if case.kind == "split"
                    for allocation_id in (1, 2)]
        no_rows = (
            "FROM staff_payout_difference_sources d ", "FROM finance_case_arrangement_events ",
            "i.funding_kind='subsidy'", "FROM beclass_records b ",
            "FROM staff_schedule ", "FROM precontract_service_commitment_days ", "confirmed_service_date_versions ",
            "FROM scheduling_aggregates", "FROM admin_command_receipts receipt ",
            "FROM service_date_adjustment_receipts ", "FROM order_terms_apply_receipts receipt ",
            "FROM order_lifecycle_state_events ", "FROM holidays ",
            "FROM historical_client_payment_projections ", "AS matches_selected_case",
            "AS contracted_amount_ntd", "SELECT case_no,amount_ntd FROM client_finance_noncash_events ",
            "FROM client_over_refund_recovery_events event JOIN client_over_refund_recoveries recovery ",
        )
        if any(marker in sql for marker in no_rows):
            return []
        raise AssertionError(f"No fixture for SQL: {sql}")

    def _bank_proofs(self, sql: str, parameters: tuple[object, ...]) -> list[_Row]:
        excluded_case = parameters[-1] if "case_no<>%s" in sql else None
        if excluded_case is not None and "FROM client_ledger_entries e " not in sql and not sql.startswith(
            "SELECT row_id FROM ("
        ):
            return []
        return [{"bank_id": case.bank_id, "row_id": case.bank_id, "case_no": case.number}
                for case in self.connection.cases.values()
                if case.ledger() and case.bank_id in parameters and case.number != excluded_case]

    @staticmethod
    def _split_cash(case: _Case) -> _Row:
        return {"scope_case_no": case.number, "obligation_identity": f"{case.number}:deposit", "fact_kind": "cash",
                "case_no": case.number, "entry_type": "receipt", "amount_ntd": 200,
                "original_case": None, "original_entry_type": None}


def _fixtures(size: int) -> list[_Case]:
    return [
        _Case(f"{114 if kind == 'historical' else 115}{i:06d}", kind, i)
        for i, kind in enumerate((_KINDS[i % len(_KINDS)] for i in range(size)), start=1)
    ]


def _read_one_by_one(
    connection: repository._CursorConnection, cases: dict[str, str],
) -> dict[str, CaseListSource | None]:
    result: dict[str, CaseListSource | None] = {}
    for case_no, status in cases.items():
        try:
            result[case_no] = repository.query_case_list_accounting(connection, case_no, status)
        except (LookupError, ValueError):
            result[case_no] = None
    return result


def _assert_healthy_parity(
    before: dict[str, CaseListSource | None], after: dict[str, CaseListSource | None],
) -> None:
    assert tuple(after) == tuple(before)
    for case_no, source in before.items():
        if source is not None:
            assert after[case_no] == source
        else:
            degraded = after[case_no]
            assert degraded is not None and degraded.accounting_read_failed


@pytest.fixture
def _lookup_error_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from infrastructure.mysql import government_subsidy_period_repository as government

    original = government.project_receivable_estimate

    def estimate(source: dict[str, Any], *, require_frozen_rate: bool = False) -> SubsidyReceivableEstimate:
        # An isolated owner projection failure takes the same path as a bad
        # snapshot in both entry points, without altering either assembly.
        if source["case_no"].endswith("000012"):
            raise LookupError("synthetic subsidy source disappeared")
        return original(source, require_frozen_rate=require_frozen_rate)

    monkeypatch.setattr(government, "project_receivable_estimate", estimate)


def test_batch_case_list_matches_single_case_for_mixed_states(_lookup_error_case: None) -> None:
    fixtures = _fixtures(20)
    cases = {case.number: case.status for case in fixtures}
    before = _read_one_by_one(cast(repository._CursorConnection, _CountingConnection(fixtures)), cases)
    after = repository.query_case_list_accounting_batch(
        cast(repository._CursorConnection, _CountingConnection(fixtures)), cases,
    )

    _assert_healthy_parity(before, after)
    by_kind = {case.kind: after[case.number] for case in fixtures[:len(_KINDS)]}
    for kind, reasons in {
        "invalid": ("case_list_staff_payables_unavailable", "staff_payment_projection_missing"),
        "missing": ("case_list_payment_terms_unavailable",),
        "lookup": ("case_list_subsidy_unavailable",),
    }.items():
        unavailable = by_kind[kind]
        assert unavailable is not None and unavailable.accounting_read_failed
        assert unavailable.accounting.accounting_pending_reasons == reasons
        assert not unavailable.accounting.ongoing_completed
    active, full, indigenous, historical, substitute, refund, cancelled, cross_bank, split = (
        by_kind[kind] for kind in (
            "active", "full", "indigenous", "historical", "substitute", "refund", "cancelled", "cross_bank", "split",
        )
    )
    assert active is not None and active.accounting.collection_progress.stage == "deposit"
    assert full is not None and full.accounting.full_subsidy
    assert indigenous is not None and indigenous.accounting.full_subsidy
    assert historical is not None and historical.accounting.historical_stages
    assert historical.accounting.historical_marked
    assert historical.accounting.historical_marker_reason == _HISTORICAL_MARKER_REASON
    unmarked_case = next(case for case in fixtures[len(_KINDS):] if case.kind == "historical")
    unmarked = after[unmarked_case.number]
    assert unmarked is not None and unmarked.accounting.historical_stages
    assert not unmarked.accounting.historical_marked
    assert unmarked.accounting.historical_marker_reason is None
    assert substitute is not None and substitute.staff_parties == "照服員甲、照服員乙"
    assert substitute.accounting.case_total_ntd == 800
    assert refund is not None and refund.accounting.has_formal_obligations
    assert cancelled is not None and cancelled.accounting.case_total_ntd == 0
    assert cross_bank is not None and "subsidy_evidence_ambiguous" in cross_bank.accounting.accounting_pending_reasons
    assert split is not None and "subsidy_coverage_stage_ambiguous" in split.accounting.accounting_pending_reasons


def test_batch_case_list_query_count_is_fixed_for_20_and_40_cases(_lookup_error_case: None) -> None:
    counts: dict[int, tuple[int, int]] = {}
    for size in (20, 40):
        fixtures = _fixtures(size)
        cases = {case.number: case.status for case in fixtures}
        durations: dict[str, list[float]] = {"single": [], "batch": []}
        for _ in range(3):
            baseline = _CountingConnection(fixtures)
            candidate = _CountingConnection(fixtures)
            start = perf_counter()
            before = _read_one_by_one(cast(repository._CursorConnection, baseline), cases)
            durations["single"].append((perf_counter() - start) * 1_000)
            start = perf_counter()
            after = repository.query_case_list_accounting_batch(cast(repository._CursorConnection, candidate), cases)
            durations["batch"].append((perf_counter() - start) * 1_000)
            _assert_healthy_parity(before, after)
            counts[size] = len(baseline.statements), len(candidate.statements)
        single_ms, batch_ms = durations["single"], durations["batch"]
        print(
            f"{size} cases: single={counts[size][0]} SQL, batch={counts[size][1]} SQL; "
            f"mock DB, 3 runs each, median single={median(single_ms):.3f} ms "
            f"({min(single_ms):.3f}–{max(single_ms):.3f}), batch={median(batch_ms):.3f} ms "
            f"({min(batch_ms):.3f}–{max(batch_ms):.3f})"
        )
    assert 0 < counts[20][1] == counts[40][1] <= 30
    assert counts[40][0] > counts[20][0] > counts[20][1]


def test_evidence_parser_accepts_new_type_without_inventing_subsidy_proof() -> None:
    new_client_entry = repository._EvidenceEntry.model_validate({
        "id": 12, "net_ntd": 100, "entry_type": "future_ledger_type", "finance_import_row_id": 99,
    })
    staff = repository._StaffEvidence.model_validate({
        "finance_import_row_id": 98, "event_type": "new_owner_metadata",
    })
    evidence = repository._assemble_evidence((new_client_entry,), (staff,), False, False)
    assert evidence == repository.ReconciledSubsidyEvidence((), ("bank:98",), (), False, False)


def test_empty_case_list_batch_does_not_touch_the_connection() -> None:
    connection = _CountingConnection(())
    assert repository.query_case_list_accounting_batch(cast(repository._CursorConnection, connection), {}) == {}
    assert connection.statements == []


def test_batch_reads_orders_in_case_chunks(_lookup_error_case: None) -> None:
    fixtures = _fixtures(201)
    cases = {case.number: case.status for case in fixtures}
    connection = _CountingConnection(fixtures)
    rows = repository.query_case_list_accounting_batch(cast(repository._CursorConnection, connection), cases)

    assert tuple(rows) == tuple(cases)
    order_queries = [sql for sql in connection.statements if sql.startswith("SELECT o.case_no,o.status,o.lifecycle_version,")]
    assert [sql.count("%s") for sql in order_queries] == [200, 1]
    marker_queries = [sql for sql in connection.statements if "FROM finance_case_accounting_markers " in sql]
    assert [sql.count("%s") for sql in marker_queries] == [200, 1]


@dataclass(frozen=True)
class _CompletedCorrectionCase(_Case):
    correction: int | None

    @property
    def status(self) -> str:
        return "訂單完成"

    @property
    def pricing_event(self) -> int:
        return self.sequence

    @property
    def generation_id(self) -> int:
        return self.sequence + 2000

    def schedule(self) -> list[_Row]:
        from datetime import timedelta

        template = super().schedule()[0]
        return [
            {**template, "id": day + 1, "work_date": _START + timedelta(days=day)}
            for day in range(8)
        ]

    def order(self) -> _Row:
        from datetime import timedelta

        return {**super().order(), "service_days": 30, "service_hours_per_day": 8,
                "end_date": _START + timedelta(days=29), "actual_end_date": _START + timedelta(days=7)}

    def pricing(self) -> _Row:
        return {**super().pricing(), "deposit_service_days": 5,
                "client": {"covered": 300, "excess": 300}}

    def terms(self) -> _Row:
        return {**super().terms(), "deposit_service_days": 5, "client_hourly_rate_ntd": 300,
                "formal_correction_net_ntd": -self.correction if self.correction is not None else None}

    def obligations(self) -> list[_Row]:
        stages = [("deposit", 12000, 12000), ("first", 24000, 24000), ("second", 0, 0)]
        if self.correction is not None:
            stages.append(("refund", self.correction, 0))
        return [
            {"scope_case_no": self.number, "case_no": self.number,
             "obligation_identity": f"client-correction:{self.number}" if stage == "refund" else f"{self.number}:{stage}",
             "obligation_type": stage, "direction": "payable_to_client" if stage == "refund" else "receivable_from_client",
             "due_date": _END, "status": "cancelled" if not amount else "settled" if paid else "open",
             "amount_due_ntd": amount - paid, "after_amount_ntd": amount, "allocated_ntd": paid,
             "allocation_count": int(bool(paid)), "recognized_ntd": 0, "overage_ntd": 0,
             "confirmation_kind": None, "amount_snapshot_ntd": None, "historical_event": None,
             "nominal": amount, "current_event_id": self.sequence, "projection_version": 1,
             "has_historical_projection": False, "contracted_amount_ntd": amount,
             "net_settled_amount_ntd": paid, "net_receipt_amount_ntd": paid, "formal_history_exists": bool(paid),
             "automatic_amount_ntd": None, "manual_amount_ntd": None}
            for stage, amount, paid in stages
        ]


@pytest.mark.parametrize(("correction", "complete"), [(16800, True), (None, False), (10000, False)])
def test_completed_shortened_services_agree_in_list_and_single_workspace(correction, complete):
    from domains.client_finance.reconciliation import PaymentStage
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms, query_case_payment_terms_batch
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    case = _CompletedCorrectionCase("115900001", "completed-correction", 1, correction)
    cases = {case.number: case.status}
    connection = cast(repository._CursorConnection, _CountingConnection([case]))

    batch_terms = query_case_payment_terms_batch(connection, (case.number,))[case.number]
    single_terms = query_case_payment_terms(connection, case.number)
    assert single_terms == batch_terms
    assert single_terms.zero_stages == ({PaymentStage.SECOND} if complete else frozenset())

    batch = repository.query_case_list_accounting_batch(connection, cases)[case.number]
    single = repository.query_case_list_accounting(connection, case.number, case.status)
    assert batch == single
    assert batch is not None
    accounting = batch.accounting
    assert accounting.collection_progress.stage == ("scheme" if complete else "second")
    assert accounting.collection_progress.sources_complete is complete
    assert ("client_payment_stages_incomplete" in accounting.accounting_pending_reasons) is not complete

    # Run the actual single-case workspace projection with the canonical terms
    # reader. Unrelated bank, staff and persistence ports are isolation doubles.
    items = tuple(
        ClientAccountingItem(str(row["obligation_identity"]), "payable" if row["obligation_type"] == "refund" else "receivable",
                             str(row["obligation_type"]), "synthetic customer", int(row["after_amount_ntd"]),
                             int(row["allocated_ntd"]), bool(row["allocation_count"]), "v1", None,
                             settled=row["status"] == "settled",
                             payment_stage=None if row["obligation_type"] == "refund" else str(row["obligation_type"]))
        for row in case.obligations() if row["status"] != "cancelled"
    )
    workspace = AccountingWorkspace(
        SimpleNamespace(case_client=lambda _: "synthetic customer", dismissed=lambda *a, **kw: {}),
        lambda *a, **kw: (items, ()), lambda *a, **kw: ((), ()),
        payment_terms=partial(query_case_payment_terms, connection),
        case_total=lambda _: 19200,
    ).query(case.number)
    assert workspace.collection_progress == accounting.collection_progress
    assert ("client_payment_stages_incomplete" in workspace.accounting_pending_reasons) is not complete
    assert sum(item.remaining_ntd for item in workspace.client_items if item.direction == "payable") == (correction or 0)
