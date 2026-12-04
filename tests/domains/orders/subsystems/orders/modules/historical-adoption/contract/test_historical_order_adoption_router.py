"""
File: test_historical_order_adoption_router.py
Description: 驗證訂單歷史 workbook HTTP Preview／Apply typed result、conflict 與暫存清理。
"""

from __future__ import annotations

import json
from datetime import date
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pymysql.err import DataError, IntegrityError, InterfaceError, OperationalError, ProgrammingError
from starlette.requests import Request

from api.dependencies.admin_auth import require_admin
from api.dependencies.historical_order_adoption import get_historical_order_workbook_import_service
from api.exception_handlers.typed_errors import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes.historical_order_adoption import router
from domains.orders.historical_adoption import HistoricalOrderOutcome
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import CorrelationId
from subsystems.orders.actual_start_workflow import ActualStartWorkflowError
from subsystems.orders.historical_adoption_workflow import (
    HistoricalOrderAdoptionPreview,
    HistoricalOrderAdoptionReceipt,
    HistoricalPairingCandidate,
    HistoricalPairingResolution,
)
from subsystems.orders.historical_order_workbook_import import (
    HistoricalOrderResultCounts,
    HistoricalOrderStatusCounts,
    HistoricalOrderWorkbookConflict,
    HistoricalOrderWorkbookImportService,
    HistoricalOrderWorkbookPreview,
    HistoricalOrderWorkbookReceipt,
)


class _Service:
    def __init__(
        self,
        conflict: bool = False,
        conflict_code: str = "historical_order_workbook_idempotency_conflict",
    ) -> None:
        self.conflict = conflict
        self.conflict_code = conflict_code
        self.paths: list[Path] = []

    def preview(self, path):
        self.paths.append(Path(path))
        return HistoricalOrderWorkbookPreview(
            "0" * 64, "1" * 64, 1, 1, 0, 0, 0, 0, 0,
            HistoricalOrderStatusCounts(0, 1, 0, 0),
            HistoricalOrderResultCounts(0, 0, 1, 0, 0), "2" * 64,
        )

    def apply(self, path, key, preview, actor, correlation):
        self.paths.append(Path(path))
        if self.conflict:
            raise HistoricalOrderWorkbookConflict(self.conflict_code)
        return HistoricalOrderWorkbookReceipt(
            "0" * 64, 1, 1, 0, 0, 0, 0, 0, False,
            HistoricalOrderStatusCounts(0, 1, 0, 0),
            HistoricalOrderResultCounts(0, 0, 1, 0, 0),
        )


@pytest.fixture(autouse=True)
def enable_historical_import_for_legacy_contract_tests(monkeypatch):
    monkeypatch.setenv("ENABLE_HISTORICAL_ORDER_IMPORT", "1")


@pytest.mark.parametrize("operation", ["preview", "apply"])
@pytest.mark.parametrize("setting", [None, "0", "false"])
def test_disabled_import_rejects_before_reading_body_or_resolving_dependencies(monkeypatch, operation, setting):
    if setting is None:
        monkeypatch.delenv("ENABLE_HISTORICAL_ORDER_IMPORT")
    else:
        monkeypatch.setenv("ENABLE_HISTORICAL_ORDER_IMPORT", setting)

    def unexpected(*args):
        pytest.fail("disabled import must not parse the upload or resolve the import service")

    monkeypatch.setattr(Request, "form", unexpected)
    application = FastAPI()
    application.include_router(router)
    application.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(application)
    application.dependency_overrides[get_historical_order_workbook_import_service] = unexpected
    application.dependency_overrides[require_admin] = unexpected

    response = TestClient(application).post(
        f"/api/v1/orders/historical-adoption/workbooks/{operation}",
        headers=_headers(), data={"preview_fingerprint": "2" * 64}, files=_file(),
    )

    assert response.status_code == 403
    error = response.json()["detail"]["error"]
    assert error["category"] == "forbidden"
    assert error["code"] == "historical_order_import_disabled"
    assert error["message"] == "歷史訂單匯入功能已停用，以避免誤觸檔外取消既有訂單。"
    assert error["correlation_id"] == "historical-order-router-test"


@pytest.mark.parametrize("setting", ["1", "true"])
def test_preview_and_apply_remove_server_temporary_workbooks(monkeypatch, setting):
    monkeypatch.setenv("ENABLE_HISTORICAL_ORDER_IMPORT", setting)
    service = _Service()
    client = _client(service)
    preview = client.post("/api/v1/orders/historical-adoption/workbooks/preview", files=_file())
    apply = client.post(
        "/api/v1/orders/historical-adoption/workbooks/apply", headers=_headers(),
        data={"preview_fingerprint": "2" * 64}, files=_file(),
    )

    assert preview.status_code == 200
    assert apply.status_code == 200
    assert all(path.exists() is False for path in service.paths)


def test_apply_conflict_is_typed_and_removes_temporary_workbook():
    service = _Service(conflict=True)
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/apply", headers=_headers(),
        data={"preview_fingerprint": "2" * 64}, files=_file(),
    )

    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "historical_order_workbook_idempotency_conflict"
    assert service.paths[0].exists() is False


def test_apply_stale_preview_is_a_conflict_not_a_validation_error():
    service = _Service(conflict=True, conflict_code="historical_order_preview_stale")
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/apply", headers=_headers(),
        data={"preview_fingerprint": "2" * 64}, files=_file(),
    )

    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "historical_order_preview_stale"


@pytest.mark.parametrize("number,suffix", [(2003, "connect_failed"), (1045, "authentication_failed"), (1049, "not_found"), (1142, "permission_denied")])
def test_database_dependency_unavailable_is_typed(monkeypatch, number, suffix):
    import api.dependencies.historical_order_adoption as dependency
    import pymysql

    monkeypatch.setattr(dependency, "get_connection", lambda: (_ for _ in ()).throw(pymysql.OperationalError(number, "SYNTHETIC_PRIVATE_CONNECTION_DETAIL")))
    application = FastAPI()
    application.include_router(router)
    application.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(application)
    application.dependency_overrides[require_admin] = lambda: SimpleNamespace(username="test-admin")

    response = TestClient(application).post("/api/v1/orders/historical-adoption/workbooks/preview", headers=_headers(), files=_file())

    assert response.status_code == 503
    error = response.json()["detail"]["error"]
    assert error["code"] == f"historical_order_database_{suffix}"
    assert f"MySQL {number}" in error["message"]
    assert error["correlation_id"] == "historical-order-router-test"
    assert "SYNTHETIC_PRIVATE_CONNECTION_DETAIL" not in response.text


@pytest.mark.parametrize("operation", ["preview", "apply"])
@pytest.mark.parametrize("error_type,number,suffix,retryable", [
    (OperationalError, 2003, "connect_failed", True),
    (OperationalError, 2005, "host_not_found", False),
    (OperationalError, 2006, "connection_lost", True),
    (OperationalError, 2026, "tls_failed", False),
    (OperationalError, 1045, "authentication_failed", False),
    (OperationalError, 1142, "permission_denied", False),
    (OperationalError, 1370, "permission_denied", False),
    (OperationalError, 1049, "not_found", False),
    (ProgrammingError, 1146, "table_missing", False),
    (OperationalError, 1054, "column_missing", False),
    (OperationalError, 1305, "routine_missing", False),
    (OperationalError, 1205, "lock_wait_exceeded", True),
    (OperationalError, 1213, "deadlock", True),
    (OperationalError, 1040, "connection_limit_reached", True),
    (ProgrammingError, 1064, "query_invalid", False),
    (DataError, 1406, "data_rejected", False),
    (IntegrityError, 1062, "constraint_rejected", False),
    (OperationalError, 3819, "check_rejected", False),
    (OperationalError, 9999, "mysql_9999", False),
    (InterfaceError, 0, "unknown_error", False),
])
def test_database_errors_are_precise_safe_and_keep_correlation_and_cleanup(operation, error_type, number, suffix, retryable, caplog):
    service = _Service()

    def fail(path, *_args):
        service.paths.append(Path(path))
        raise error_type(number, "SYNTHETIC_PRIVATE_SQL_AND_VALUES")

    setattr(service, operation, fail)
    response = _production_client(service).post(
        f"/api/v1/orders/historical-adoption/workbooks/{operation}",
        headers=_headers(), data={"preview_fingerprint": "2" * 64}, files=_file(),
    )

    assert response.status_code == 503
    error = response.json()["detail"]["error"]
    assert error["code"] == f"historical_order_database_{suffix}"
    assert error["retryable"] is retryable
    assert error["correlation_id"] == "historical-order-router-test"
    if number:
        assert f"MySQL {number}" in error["message"]
    assert "SYNTHETIC_PRIVATE_SQL_AND_VALUES" not in response.text
    assert "SYNTHETIC_PRIVATE_SQL_AND_VALUES" not in caplog.text
    assert f"mysql_errno={number}" in caplog.text
    assert "correlation_id=historical-order-router-test" in caplog.text
    assert all(not path.exists() for path in service.paths)


def test_apply_reports_pending_status_constraint_as_database_upgrade_required():
    service = _Service()

    def fail_apply(*_args):
        raise OperationalError(
            3819,
            "Check constraint 'chk_order_lifecycle_state_event_before_status' is violated.",
        )

    service.apply = fail_apply
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/apply",
        headers=_headers(),
        data={"preview_fingerprint": "2" * 64},
        files=_file(),
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error"]["code"] == (
        "historical_order_database_upgrade_required"
    )


@pytest.mark.parametrize("operation", ["preview", "apply"])
@pytest.mark.parametrize("identifier,expected_name", [
    ("chk_order_lifecycle_state_event_after_status", "chk_order_lifecycle_state_event_after_status"),
    ("chk_historical_order_adoption_shape", "chk_historical_order_adoption_shape"),
    ("chk_historical_order_pairing_assignment_shape", "chk_historical_order_pairing_assignment_shape"),
    ("orders_chk_1", "orders_chk_1"),
    ("SYNTHETIC_PRIVATE_SCHEMA.orders_chk_1", "orders_chk_1"),
    ("not-a-safe-identifier", None),
])
def test_check_constraint_failure_preserves_only_safe_rule_identifier(operation, identifier, expected_name, caplog):
    service = _Service()

    def fail(path, *_args):
        service.paths.append(Path(path))
        raise OperationalError(3819, f"Check constraint '{identifier}' is violated. SYNTHETIC_PRIVATE_SQL_AND_VALUES")

    setattr(service, operation, fail)
    response = _production_client(service).post(
        f"/api/v1/orders/historical-adoption/workbooks/{operation}",
        headers=_headers(), data={"preview_fingerprint": "2" * 64}, files=_file(),
    )
    error = response.json()["detail"]["error"]
    suffix = f"check_{expected_name}" if expected_name else "check_rejected"
    assert error["code"] == f"historical_order_database_{suffix}"
    assert error["retryable"] is False
    assert "MySQL 3819" in error["message"]
    assert "未分類" not in error["message"]
    assert "SYNTHETIC_PRIVATE_SQL_AND_VALUES" not in response.text + caplog.text
    assert "SYNTHETIC_PRIVATE_SCHEMA" not in response.text + caplog.text
    assert "not-a-safe-identifier" not in response.text + caplog.text
    assert all(not path.exists() for path in service.paths)


def test_apply_reports_pairing_resolution_enum_drift_as_database_upgrade_required():
    service = _Service()

    def fail_apply(*_args):
        raise DataError(1265, "Data truncated for column 'resolution' at row 1")

    service.apply = fail_apply
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/apply",
        headers=_headers(),
        data={"preview_fingerprint": "2" * 64},
        files=_file(),
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error"]["code"] == (
        "historical_order_database_upgrade_required"
    )
    assert response.json()["detail"]["error"]["retryable"] is False


def test_apply_actual_start_idempotency_mismatch_is_a_conflict_not_a_server_error():
    service = _Service()

    def fail_apply(*_args):
        raise ActualStartWorkflowError(
            TypedError(
                ErrorCategory.IDEMPOTENCY_MISMATCH,
                "idempotency_mismatch",
                "Idempotency key was already used with a different command.",
                CorrelationId("historical-order-router-test"),
            )
        )

    service.apply = fail_apply
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/apply",
        headers=_headers(),
        data={"preview_fingerprint": "2" * 64},
        files=_file(),
    )

    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "idempotency_mismatch"


def test_preview_actual_start_blocker_uses_domain_blocked_error_envelope():
    service = _Service()

    def fail_preview(*_args):
        raise ActualStartWorkflowError(
            TypedError(
                ErrorCategory.DOMAIN_BLOCKED,
                "historical_assignment_required_for_actual_start",
                "歷史訂單缺少重建實際開工所需的目前資料。",
                CorrelationId("historical-order-router-test"),
                domain_blockers=("historical_assignment_required_for_actual_start",),
            )
        )

    service.preview = fail_preview
    response = _production_client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/preview",
        headers=_headers(),
        files=_file(),
    )

    assert response.status_code == 409
    error = response.json()["detail"]["error"]
    assert error["category"] == "domain_blocked"
    assert error["code"] == "historical_assignment_required_for_actual_start"
    assert error["domain_blockers"] == ["historical_assignment_required_for_actual_start"]
    assert error["correlation_id"] == "historical-order-router-test"


def test_preview_rejects_source_schedule_overlap_as_a_validation_error():
    service = _Service()

    def fail_preview(*_args):
        raise ValueError("historical_order_source_schedule_conflict")

    service.preview = fail_preview
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/preview",
        headers={"X-Correlation-ID": "historical-source-overlap"},
        files=_file(),
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error"]["code"] == (
        "historical_order_source_schedule_conflict"
    )


def test_preview_projects_schedule_conflict_rows_and_cases_in_field_errors():
    from datetime import date
    from subsystems.orders.historical_order_workbook_import import (
        HistoricalOrderSourceScheduleConflict,
        HistoricalOrderSourceScheduleConflictError,
        HistoricalOrderSourceScheduleInterval,
    )

    service = _Service()

    def fail_preview(*_args):
        raise HistoricalOrderSourceScheduleConflictError(
            (
                HistoricalOrderSourceScheduleConflict(
                    HistoricalOrderSourceScheduleInterval(
                        2, 1, "CASE-1", 11, date(2026, 8, 1), date(2026, 8, 10)
                    ),
                    HistoricalOrderSourceScheduleInterval(
                        3, 1, "CASE-2", 11, date(2026, 8, 8), date(2026, 8, 15)
                    ),
                ),
            )
        )

    service.preview = fail_preview
    response = _client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/preview",
        headers={"X-Correlation-ID": "historical-source-overlap-details"},
        files=_file(),
    )

    assert response.status_code == 422
    error = response.json()["detail"]["error"]
    assert error["code"] == "historical_order_source_schedule_conflict"
    assert len(error["field_errors"]) == 1
    assert error["field_errors"][0]["field"] == "rows[2,3]"
    assert error["field_errors"][0]["code"] == "historical_order_source_schedule_conflict"
    assert "第 2 列" in error["field_errors"][0]["message"]
    assert "CASE-1" in error["field_errors"][0]["message"]
    assert "第 3 列" in error["field_errors"][0]["message"]
    assert "CASE-2" in error["field_errors"][0]["message"]
    assert "客戶" not in error["field_errors"][0]["message"]


@pytest.mark.parametrize(
    ("matching_sheets", "code", "message"),
    [
        (0, "historical_order_sheet_contract_not_found", "沒有工作表符合歷史訂單匯入格式"),
        (2, "historical_order_sheet_contract_not_unique", "有多張工作表符合歷史訂單匯入格式"),
    ],
)
def test_workbook_validation_reports_the_actual_sheet_problem(matching_sheets, code, message):
    service = HistoricalOrderWorkbookImportService(_WorkbookRepository(), _PreviewMatrixWorkflow(), _UnitOfWork)
    workbook = Workbook()
    workbook.active.append(["客戶姓名", "案件編號", "訂單狀態"] if matching_sheets else ["備註"])
    if matching_sheets == 2:
        workbook.create_sheet().append(["客戶姓名", "案件編號", "訂單狀態"])
    upload = BytesIO()
    workbook.save(upload)
    workbook.close()

    response = _production_client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/preview",
        files={"workbook": ("orders.xlsx", upload.getvalue(), _XLSX_MEDIA_TYPE)},
    )

    assert response.status_code == 422
    error = response.json()["detail"]["error"]
    assert error["code"] == code
    assert message in error["message"]
    assert error["correlation_id"] == response.headers["x-correlation-id"]


def test_unknown_workbook_validation_keeps_correlation_without_leaking_raw_values(caplog):
    service = _Service()

    def fail_preview(*_args):
        raise ValueError("SYNTHETIC_PRIVATE_CELL_VALUE")

    service.preview = fail_preview
    response = _production_client(service).post(
        "/api/v1/orders/historical-adoption/workbooks/preview",
        headers={"X-Correlation-ID": "historical-validation-test"},
        files=_file(),
    )

    assert response.status_code == 422
    error = response.json()["detail"]["error"]
    assert error["code"] == "historical_order_workbook_invalid"
    assert error["correlation_id"] == "historical-validation-test"
    assert "historical-validation-test" in caplog.text
    assert "SYNTHETIC_PRIVATE_CELL_VALUE" not in response.text + caplog.text


def test_actual_xlsx_preview_keeps_bad_rows_reviewable_without_aborting_good_rows():
    repository = _WorkbookRepository()
    service = HistoricalOrderWorkbookImportService(
        repository,
        _PreviewMatrixWorkflow(),
        _UnitOfWork,
    )
    client = _client(service)
    upload = _preview_matrix_workbook()

    preview_response = client.post(
        "/api/v1/orders/historical-adoption/workbooks/preview",
        headers={"X-Correlation-ID": "historical-matrix-preview"},
        files={"workbook": ("historical-preview-matrix.xlsx", upload, _XLSX_MEDIA_TYPE)},
    )

    assert preview_response.status_code == 200
    preview = preview_response.json()["data"]
    assert preview["source_row_count"] == 7
    assert preview["review_required_count"] == 2
    assert preview["row_issues"] == [
        {
            "source_row": 6,
            "case_no": "MATRIX-REVIEW",
            "fields": ["訂單狀態"],
            "issue_codes": ["historical_status_invalid"],
            "detail": None,
        },
        {
            "source_row": 8,
            "case_no": "MATRIX-STAFF",
            "fields": ["月嫂姓名", "第 1 位月嫂姓名"],
            "issue_codes": ["historical_staff_ambiguous"],
            "detail": None,
        },
    ]
    assert repository.receipts == {}


def _client(service):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(username="test-admin")
    app.dependency_overrides[get_historical_order_workbook_import_service] = lambda: service
    return TestClient(app)


def _production_client(service):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(app)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(username="test-admin")
    app.dependency_overrides[get_historical_order_workbook_import_service] = lambda: service
    return TestClient(app)


def _headers():
    return {"Idempotency-Key": "historical-order-router-test", "X-Correlation-ID": "historical-order-router-test"}


def _file():
    return {"workbook": ("orders.xlsx", b"test", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}


_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class _UnitOfWork:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def commit(self):
        return None


class _WorkbookRepository:
    def __init__(self):
        self.claims: dict[str, str] = {}
        self.receipts: dict[str, dict[str, str]] = {}
        self.locked: set[str] = set()

    def acquire_lock(self, key):
        if key in self.locked:
            return False
        self.locked.add(key)
        return True

    def release_lock(self, key):
        self.locked.remove(key)

    def load_receipt(self, key):
        return self.receipts.get(key)

    def find_absent_orders(self, _source_case_nos, *, for_update):
        assert type(for_update) is bool
        return ()

    def cancel_absent_orders(
        self,
        candidates,
        *,
        workbook_key,
        source_content_digest,
        actor,
        correlation_id,
    ):
        del workbook_key, source_content_digest, actor, correlation_id
        assert candidates == ()
        return 0

    def claim(self, key, digest, _correlation_id):
        prior = self.claims.get(key)
        if prior is not None and prior != digest:
            return "conflict"
        self.claims[key] = digest
        return "created"

    def save_receipt(self, key, digest, _preview_fingerprint, _actor, result):
        self.receipts[key] = {
            "request_fingerprint": digest,
            "result_snapshot": json.dumps(result),
        }


class _PreviewMatrixWorkflow:
    _OUTCOMES = {
        "MATRIX-CANCELLED": (HistoricalOrderOutcome.ADOPTED, (), ()),
        "MATRIX-DEPOSIT": (
            HistoricalOrderOutcome.ADOPTED,
            (HistoricalPairingResolution.ASSIGNMENT_CANDIDATE,),
            (),
        ),
        "MATRIX-DISCUSSION": (
            HistoricalOrderOutcome.ADOPTED,
            (HistoricalPairingResolution.EVIDENCE_ONLY,),
            (),
        ),
        "MATRIX-UNMATCHED": (HistoricalOrderOutcome.UNMATCHED_CASE, (), ()),
        "MATRIX-REVIEW": (
            HistoricalOrderOutcome.REVIEW_REQUIRED,
            (),
            ("historical_status_invalid",),
        ),
        "MATRIX-CONFLICT": (HistoricalOrderOutcome.CURRENT_CONFLICT, (), ()),
        "MATRIX-STAFF": (
            HistoricalOrderOutcome.REVIEW_REQUIRED,
            (HistoricalPairingResolution.STAFF_AMBIGUOUS,),
            ("historical_staff_ambiguous",),
        ),
    }

    def preview(self, row):
        outcome, resolutions, issues = self._OUTCOMES[row.case_no]
        pairings = tuple(
            HistoricalPairingCandidate(
                index,
                "月**",
                100 + index,
                row.actual_start_date,
                row.actual_end_date,
                resolution,
                issues if resolution is HistoricalPairingResolution.STAFF_AMBIGUOUS else (),
            )
            for index, resolution in enumerate(resolutions, start=1)
        )
        return HistoricalOrderAdoptionPreview(
            row.source_identity,
            row.source_fingerprint,
            outcome,
            None if outcome is HistoricalOrderOutcome.UNMATCHED_CASE else row.case_no,
            0,
            0,
            "洽談中",
            "洽談中",
            (),
            pairings,
            issues,
            fingerprint_payload({"source_identity": row.source_identity, "outcome": outcome.value}),
        )

    def apply(self, request):
        preview = self.preview(request.row)
        return HistoricalOrderAdoptionReceipt(
            preview.outcome,
            preview.case_no,
            preview.resulting_version,
            sum(
                pairing.resolution is HistoricalPairingResolution.ASSIGNMENT_CANDIDATE
                for pairing in preview.pairings
            ),
            "historical-review" if preview.outcome is HistoricalOrderOutcome.REVIEW_REQUIRED else None,
            False,
            request.preview_fingerprint,
        )

    def preview_in_current_unit_of_work(self, row, *, for_update):
        assert for_update is True
        return self.preview(row)

    def apply_in_current_unit_of_work(self, request):
        return self.apply(request)


def _preview_matrix_workbook() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "歷史訂單預覽矩陣"
    sheet.append(["客戶姓名", "案件編號", "開始日期", "結束日期", "狀態", "月嫂姓名"])
    sheet.append(["客戶甲", "MATRIX-CANCELLED", date(2025, 1, 2), date(2025, 1, 31), 0, None])
    sheet.append(["客戶乙", "MATRIX-DEPOSIT", date(2025, 2, 2), date(2025, 2, 28), 1, "月嫂甲"])
    sheet.append(["客戶丙", "MATRIX-DISCUSSION", date(2025, 3, 3), date(2025, 3, 31), 2, "月嫂乙"])
    sheet.append(["客戶丁", "MATRIX-UNMATCHED", None, None, 1, None])
    sheet.append(["客戶戊", "MATRIX-REVIEW", None, None, "無效狀態", None])
    sheet.append(["客戶己", "MATRIX-CONFLICT", None, None, 1, None])
    sheet.append(["客戶庚", "MATRIX-STAFF", None, None, 1, "同名月嫂"])
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()
