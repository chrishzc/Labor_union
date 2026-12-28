"""Capture production router responses from a same-run disposable MySQL database."""

from argparse import Namespace
from collections.abc import Iterator
from copy import deepcopy
from contextlib import contextmanager
from datetime import date, datetime
from importlib import import_module
import json
import os
from pathlib import Path
import re
import traceback
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pymysql
import pytest

from api.dependencies.admin_auth import require_admin, require_line_matching_override, require_system_admin
from api.dependencies.assignment_plan import get_assignment_plan_application, build_assignment_plan_application
from api.dependencies.durable_job_handlers import assignment_plan_apply_handler
from api.dependencies.jobs import get_durable_job_application
from api.dependencies.official_service_date_correction import get_official_service_date_correction_workflow
from api.dependencies.order_actual_start import ActualStartApplication, get_actual_start_application
from api.dependencies.order_terms import OrderTermsApplication, get_order_terms_application
from api.dependencies import service_date_confirmation as service_date_confirmation_dependencies
from api.exception_handlers import CorrelationBoundaryMiddleware, install_typed_error_handlers
from api.routes import holidays
from api.routes import (
    assignment_plan, matches, official_service_date_correction, order_actual_start, order_terms,
    service_date_confirmation,
)
from api.schemas.errors import (
    GlobalErrorCategory,
    GlobalFieldErrorView,
    GlobalTypedErrorDetailView,
    GlobalTypedErrorResponseView,
    GlobalTypedErrorView,
)
from domains.orders.service_date_confirmation import ConfirmedServiceDateCandidate
from domains.scheduling.service_start import ServiceStartDecision, ServiceStartSubmission
from infrastructure.mysql import mysql_adapter
from infrastructure.mysql.background_job_repository import BackgroundJobRepository
from infrastructure.mysql.nas_mutations import ensure_nas_procedures
from infrastructure.mysql.official_service_date_correction_repository import MySqlOfficialServiceDateCorrectionRepository
from infrastructure.mysql.order_actual_start_repository import MySqlOrderActualStartRepository
from infrastructure.mysql.order_terms_repository import MySqlOrderTermsRepository
from infrastructure.mysql.segmented_availability_repository import MySqlSegmentedAvailabilityFactsRepository
from infrastructure.mysql.service_date_confirmation_repository import MySqlServiceDateConfirmationRepository
from infrastructure.mysql.service_start_repository import MySqlServiceStartRepository
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from scripts.bootstrap_disposable_mysql_schema import bootstrap
from scripts.migrate_preserved_database_additive_schema import _normalize_check_contract, split_sql
from shared_kernel.clock import FixedBusinessClock, TAIPEI_TIME_ZONE
from shared_kernel.durable_job_queue import TerminalDurableJobError
from shared_kernel.migration_release import load_migration_release_manifest
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.jobs.command_application import DurableJobCommandApplication
from subsystems.jobs.durable_job_worker import DurableJobWorker
from subsystems.orders.actual_start_workflow import ActualStartWorkflow
from subsystems.orders.official_service_date_correction_workflow import OfficialServiceDateCorrectionWorkflow
from subsystems.orders.service_date_confirmation_workflow import _command_fingerprint
from subsystems.orders.terms_workflow import OrderTermsWorkflow
from subsystems.scheduling import matching_plan_workflow

from tests.domains.orders.subsystems.orders.integration.test_order_actual_start_date_only_disposable_mysql import _seed_order
from tests.domains.orders.subsystems.orders.integration.test_order_terms_empty_service_time_disposable_mysql import (
    _CASE_NO as _TERMS_CASE,
    _seed as _seed_terms_case,
    _seed_effective_assignment,
    _snapshot,
)


_CAPTURE_PATH = os.getenv("ORDERS_EXCHANGE_PATH")
pytestmark = pytest.mark.skipif(
    not _CAPTURE_PATH,
    reason="run with ORDERS_EXCHANGE_PATH to produce the same-run frontend exchange",
)
_DATE_CASE = "EXCHANGE-DATE-ONLY"
_ASSIGNMENT_CASE = "EXCHANGE-ASSIGNMENT"
_OFFICIAL_CASE = "ISSUE-346"
_ACTOR = AdminPrincipal(1, "exchange-admin", "Synthetic Exchange Admin", "system_admin")
_CLOCK = FixedBusinessClock(datetime(2026, 9, 22, 12, tzinfo=TAIPEI_TIME_ZONE))


@contextmanager
def _disposable_mysql() -> Iterator[Any]:
    assert os.environ["APP_ENV"] == "development"
    host = os.environ["LABOR_UNION_TEST_MYSQL_HOST"]
    database_prefix = os.environ["LABOR_UNION_TEST_MYSQL_DATABASE"]
    assert host in {"127.0.0.1", "localhost"} and host == os.environ["DB_HOST"]
    assert database_prefix == os.environ["DB_DATABASE"]
    assert re.fullmatch(r"lu_test_orders_exchange_[a-z0-9_]+", database_prefix)
    database = f"{database_prefix}_{uuid4().hex[:8]}"
    assert len(database) <= 64
    settings = {
        "host": host,
        "port": int(os.environ["LABOR_UNION_TEST_MYSQL_PORT"]),
        "user": os.environ["LABOR_UNION_TEST_MYSQL_USER"],
        "password": os.environ["LABOR_UNION_TEST_MYSQL_PASSWORD"],
    }
    # A unique disposable schema also prevents two local capture runs
    # from attempting to clean up each other's partial bootstrap.
    admin = pymysql.connect(**settings, autocommit=True)
    owned = False
    try:
        with admin.cursor() as cursor:
            cursor.execute("SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME=%s", (database,))
            assert cursor.fetchone() is None
            owned = True
        bootstrap(Namespace(**settings, database=database, confirm_database=database))
        def open_connection():
            return pymysql.connect(
                **settings, database=database, charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor, autocommit=False,
                init_command="SET SESSION time_zone = '+00:00'",
            )

        with open_connection() as connection:
            ensure_nas_procedures(connection)
            yield connection, open_connection
    finally:
        try:
            if owned:
                with admin.cursor() as cursor:
                    cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
        finally:
            admin.close()


def _client(connection, open_connection, monkeypatch) -> TestClient:
    app = FastAPI()
    app.add_middleware(CorrelationBoundaryMiddleware)
    install_typed_error_handlers(app)
    for route in (
        order_actual_start, order_terms, assignment_plan, official_service_date_correction,
        service_date_confirmation, matches, holidays,
    ):
        app.include_router(route.router)
    app.dependency_overrides[require_system_admin] = lambda: _ACTOR
    app.dependency_overrides[require_admin] = lambda: _ACTOR
    monkeypatch.setattr(holidays, "get_connection", open_connection)
    monkeypatch.setattr(service_date_confirmation_dependencies, "get_connection", open_connection)
    app.dependency_overrides[require_line_matching_override] = lambda: _ACTOR
    monkeypatch.setattr(matching_plan_workflow, "get_connection", open_connection)
    monkeypatch.setattr(matches, "_matching_facts_port", MySqlSegmentedAvailabilityFactsRepository(open_connection))

    def unit():
        return MySqlUnitOfWork(connection)

    actual = MySqlOrderActualStartRepository(connection)
    terms = MySqlOrderTermsRepository(connection)
    official = MySqlOfficialServiceDateCorrectionRepository(connection)
    app.dependency_overrides[get_actual_start_application] = lambda: ActualStartApplication(
        actual, ActualStartWorkflow(actual, unit, _CLOCK),
    )
    app.dependency_overrides[get_order_terms_application] = lambda: OrderTermsApplication(
        connection, terms, OrderTermsWorkflow(terms, unit, _CLOCK),
    )
    app.dependency_overrides[get_assignment_plan_application] = lambda: build_assignment_plan_application(connection)
    app.dependency_overrides[get_official_service_date_correction_workflow] = lambda: OfficialServiceDateCorrectionWorkflow(
        official, unit,
    )
    app.dependency_overrides[get_durable_job_application] = lambda: DurableJobCommandApplication(
        BackgroundJobRepository(connection), connection,
    )

    @app.post("/api/v1/_test/orders-exchange/typed-rejection", include_in_schema=False)
    def unknown_code_serialization_probe() -> None:
        # A serializer-only control. Not a real terms rejection or an endpoint
        # registered in the production application.
        envelope = GlobalTypedErrorResponseView(detail=GlobalTypedErrorDetailView(error=GlobalTypedErrorView(
            category=GlobalErrorCategory.VALIDATION,
            code="order_exchange_unmapped_rejection",
            message="請核對案例所用時段",
            field_errors=[GlobalFieldErrorView(
                field="proposed_terms.service_time", code="order_exchange_time_invalid", message="時段未完整",
            )],
            domain_blockers=["order_exchange_recheck"],
            retryable=False,
            correlation_id="orders-exchange-typed_rejection",
            current_version=4,
        )))
        raise HTTPException(status_code=422, detail=envelope.detail.model_dump(mode="json"))

    return TestClient(app)


class _Exchange:
    def __init__(self, client: TestClient):
        self.client = client
        self.cases: dict[str, dict[str, Any]] = {}

    def record(
        self, name: str, path: str, *, body: dict[str, Any] | None = None,
        status: int = 200, apply: bool = False,
    ) -> dict[str, Any]:
        method = "POST" if body is not None else "GET"
        request_headers = {"X-Correlation-ID": f"orders-exchange-{name}"}
        if apply:
            request_headers["Idempotency-Key"] = f"orders-exchange-{name}"
        response = self.client.request(method, path, json=body, headers=request_headers)
        assert response.status_code == status, (name, response.text)
        assert response.headers["x-correlation-id"] == request_headers["X-Correlation-ID"]
        assert response.headers["content-type"].startswith("application/json")
        assert name not in self.cases
        self.cases[name] = {
            "method": method,
            "path": path,
            "request_json": deepcopy(body),
            "status": response.status_code,
            "headers": {key: response.headers[key] for key in ("content-type", "x-correlation-id")},
            "raw_body": response.content.decode("utf-8"),
        }
        payload = response.json()
        return payload["data"] if status < 400 else payload["detail"]["error"]


def _actual_start(
    exchange: _Exchange, name: str, case_no: str, start: str, dates: list[str] | None = None,
) -> dict[str, Any]:
    path = f"/api/v1/orders/{case_no}/actual-start"
    query = exchange.record(f"actual_{name}_query", path)
    assert query["has_formal_assignments"] == (dates is not None)
    body: dict[str, Any] = {"new_actual_start_date": start}
    if dates is not None:
        panel_preview = exchange.record("actual_reschedule_panel_preview", f"{path}/preview", body=body)
        assert panel_preview["accounting_freeze_reminder"]
        exchange.record(
            "actual_reschedule_panel_holidays", "/api/v1/holidays?from_date=2026-10-01&to_date=2026-10-31",
        )
        body["selected_service_dates"] = dates
    preview = exchange.record(f"actual_{name}_preview", f"{path}/preview", body=body)
    assert preview["operation"] == name
    assert preview["after_actual_start_date"] == start
    apply_body = {
        **body, "operation": name, "expected_order_version": query["order_version"],
        "preview_fingerprint": preview["preview_fingerprint"],
    }
    if dates is not None:
        assert preview["accounting_freeze_reminder"]
        apply_body["expected_scheduling_version"] = query["scheduling_version"]
        apply_body["reason"] = ""
    receipt = exchange.record(f"actual_{name}_apply", f"{path}/apply", body=apply_body, apply=True)
    assert receipt["order_version"] == query["order_version"] + 1
    if dates is not None:
        assert receipt["accounting_freeze_reminder"] == preview["accounting_freeze_reminder"]
    readback = exchange.record(f"actual_{name}_readback", path)
    assert readback["current_actual_start_date"] == start
    assert readback["planned_start_date"] == query["planned_start_date"]
    return readback


def _terms(exchange: _Exchange, connection) -> None:
    path = f"/api/v1/orders/{_TERMS_CASE}/terms"
    query = exchange.record("terms_query", path)
    assert query["terms"]["service_time"]["end_time"] == "17:00:00"
    # A readback contains derived day quotas and defaults for plans, which are
    # not command inputs for this ordinary unsegmented edit. Capture the same
    # strict writable shape the React editor submits, rather than echoing the
    # entire response into a permissive server input and failing Zod replay.
    command_terms = {key: query["terms"][key] for key in (
        "planned_start_date", "service_days", "service_hours_per_day",
        "requires_cooking", "floor_fee_ntd", "service_time",
    )}
    assert query["terms"]["service_day_quotas"] == []
    assert query["terms"]["ordered_pricing_choices"] == []
    before = _snapshot(connection)
    partial = {**command_terms, "service_time": {
        "start_time": None, "end_time": None, "end_day_offset": None,
    }}
    rejected = exchange.record(
        "terms_rejected", f"{path}/preview", body={"proposed_terms": partial}, status=422,
    )
    assert rejected["code"] == "service_time_terms_incomplete"
    assert _snapshot(connection) == before
    proposed = {**command_terms, "service_time": {
        "start_time": "09:00:00", "end_time": "17:30:00", "end_day_offset": 0,
    }}
    preview = exchange.record("terms_preview", f"{path}/preview", body={"proposed_terms": proposed})
    assert preview["requires_formal_apply"] is False
    assert _snapshot(connection) == before
    receipt = exchange.record("terms_apply", f"{path}/apply", body={
        "proposed_terms": proposed,
        "expected_order_version": query["order_version"],
        "expected_scheduling_version": query["scheduling_version"],
        "expected_client_finance_version": preview["client_finance_version"],
        "expected_payroll_version": preview["payroll_version"],
        "preview_fingerprint": preview["preview_fingerprint"],
        "requires_formal_apply": False,
    }, apply=True)
    assert receipt["order_version"] == query["order_version"] + 1
    assert exchange.record("terms_readback", path)["terms"] == {
        **proposed, "service_day_quotas": [], "ordered_pricing_choices": [],
    }


def _seed_confirmed_assignment_execution(
    connection, case_no: str, query: dict[str, Any], assignment: dict[str, Any],
) -> None:
    """Persist the already-completed caregiver confirmation for the incumbent."""
    dates = tuple(date.fromisoformat(value) for value in assignment["official_service_dates"])
    staff_id = int(assignment["staff_id"])
    candidate = ConfirmedServiceDateCandidate(
        case_no, query["order_version"], query["scheduling_version"], dates, len(dates),
    )
    key = "orders-exchange-service-start"
    confirmation = MySqlServiceDateConfirmationRepository(connection).save(
        candidate, actor=_ACTOR.username, reason="Synthetic caregiver confirmation",
        idempotency_key=f"{key}-dates",
        command_fingerprint=_command_fingerprint(
            case_no, dates, candidate.order_version, candidate.scheduling_version, candidate.fingerprint.value,
        ),
        staff_ids=(staff_id,) * len(dates),
    )
    start = MySqlServiceStartRepository(connection)
    request_id = start.create_submission(
        ServiceStartSubmission(case_no, staff_id, None, ServiceStartDecision.ACCEPTED, dates[0],
                               candidate.order_version, key, assignment["assignment_id"]),
        {"plan_id": None, "assignment_id": assignment["assignment_id"]},
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE scheduling_service_start_requests r JOIN confirmed_service_date_versions v "
            "ON v.case_no=r.case_no AND v.version=%s AND v.is_current=1 "
            "SET r.execution_dates=%s,r.confirmed_version_id=v.id WHERE r.id=%s",
            (confirmation.confirmed_version, json.dumps([{
                "staff_id": staff_id, "start_date": dates[0].isoformat(),
                "dates": [day.isoformat() for day in dates],
            }]), request_id),
        )
        assert cursor.rowcount == 1
    start.complete(request_id, {
        "actual_start_date": dates[0].isoformat(), "actual_end_date": dates[-1].isoformat(),
        "order_version": candidate.order_version,
        "assignments": [{"staff_id": staff_id, "service_dates": [day.isoformat() for day in dates]}],
    }, _ACTOR.username, key, enqueue_group_schedule=False)
    connection.commit()


def _assignment(exchange: _Exchange, connection, open_connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_terms_case(connection, empty_service_time=False, case_no=_ASSIGNMENT_CASE)
    _seed_effective_assignment(connection, case_no=_ASSIGNMENT_CASE)
    _seed_manual_accounting(connection, case_no=_ASSIGNMENT_CASE)
    path = f"/api/v1/orders/{_ASSIGNMENT_CASE}/assignment-plan"
    seed_basis = exchange.client.get(path)
    assert seed_basis.status_code == 200, seed_basis.text
    before_confirmation = seed_basis.json()["data"]
    incumbent, = before_confirmation["assignments"]
    _seed_confirmed_assignment_execution(connection, _ASSIGNMENT_CASE, before_confirmation, incumbent)
    query = exchange.record("assignment_query", path)
    assert query == before_confirmation
    old, = query["assignments"]
    body = {"segments": [{key: old[key] for key in (
        "staff_id", "assigned_start_date", "assigned_end_date", "official_service_dates",
    )}]}
    preview = exchange.record("assignment_preview", f"{path}/preview", body=body)
    assert old["assignment_id"] in preview["cancelled_assignment_ids"]
    assert preview["accounting_freeze_reminder"]
    receipt = exchange.record("assignment_apply", f"{path}/apply", body={
        **body,
        **{f"expected_{key}": preview[key] for key in (
            "order_version", "scheduling_version", "client_finance_version", "payroll_version",
        )},
        "preview_fingerprint": preview["preview_fingerprint"],
        "reason": "",
    }, apply=True, status=202)
    job_id = receipt["job_id"]
    assert receipt["status_url"] == f"/api/v1/jobs/{job_id}"
    # A persisted queued command is not an applied assignment.
    with connection.cursor() as cursor:
        cursor.execute("SELECT status,command_type FROM background_jobs WHERE job_id=%s", (job_id,))
        assert cursor.fetchone() == {"status": "queued", "command_type": "assignment_plan_apply"}
    assert exchange.record("assignment_queued_readback", path) == query
    connection.rollback()

    balances_before = _assignment_accounting_snapshot(connection)
    connection.rollback()
    _upgrade_assignment_receipt_check(connection)
    # End the fixture connection's metadata read transaction before the worker
    # commits on a separate connection. The next API GET must read fresh state.
    connection.rollback()
    handler_tracebacks: list[str] = []
    applied: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def run_assignment(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        try:
            result, reference = assignment_plan_apply_handler(payload)
            applied.append((deepcopy(payload), result))
            return result, reference
        except Exception:
            handler_tracebacks.append(traceback.format_exc())
            raise

    with monkeypatch.context() as worker_environment, open_connection() as worker_connection:
        worker_environment.setattr(mysql_adapter, "get_connection", open_connection)
        jobs = BackgroundJobRepository(worker_connection)
        worker = DurableJobWorker(
            jobs, worker_connection, {"assignment_plan_apply": run_assignment},
            "orders-exchange-assignment-worker",
        )
        assert worker.recover_and_run_once()
        completed = jobs.get_job(job_id)
        assert completed is not None
        assert completed.status == "succeeded", (completed.error_payload, "\n".join(handler_tracebacks))
        assert completed.result_reference == f"assignment_plan:{_ASSIGNMENT_CASE}"
        (command, result), = applied
        persisted = _assignment_apply_receipt(worker_connection, command["idempotency_key"])
        assert persisted["case_no"] == _ASSIGNMENT_CASE
        assert persisted["preview_fingerprint"] == preview["preview_fingerprint"]
        assert persisted["expected_order_version"] == query["order_version"]
        assert persisted["resulting_order_version"] == query["order_version"] + 1
        assert persisted["expected_scheduling_version"] == query["scheduling_version"]
        assert persisted["resulting_scheduling_version"] == query["scheduling_version"] + 1
        for owner in ("client_finance", "payroll"):
            key = f"{owner}_version"
            assert persisted[f"expected_{key}"] == persisted[f"resulting_{key}"] == query[key]
        worker_connection.rollback()
        replay, reference = assignment_plan_apply_handler(command)
        assert (replay, reference) == (result, completed.result_reference)
        with pytest.raises(TerminalDurableJobError) as reused:
            assignment_plan_apply_handler({**command, "reason": "different command"})
        assert reused.value.error.code == "idempotency_mismatch"
        assert _assignment_apply_receipt(worker_connection, command["idempotency_key"]) == persisted
        worker_connection.rollback()

    readback = exchange.client.get(path)
    assert readback.status_code == 200, readback.text
    updated = readback.json()["data"]
    assert updated["scheduling_version"] == query["scheduling_version"] + 1
    current, = updated["assignments"]
    assert current["assignment_id"] != old["assignment_id"]
    assert {key: current[key] for key in body["segments"][0]} == body["segments"][0]
    assert _assignment_accounting_snapshot(connection) == balances_before
    connection.rollback()
    _assert_assignment_receipt_check_matrix(connection, persisted)


def _assignment_accounting_snapshot(connection):
    with connection.cursor() as cursor:
        snapshot = []
        for table, key in (
            ("client_finance_accounts", "case_no"),
            ("payroll_case_accounts", "case_no"),
            ("client_obligations", "obligation_identity"),
            ("staff_obligations", "obligation_identity"),
            ("client_finance_amount_controls", "obligation_identity"),
        ):
            cursor.execute(f"SELECT * FROM {table} WHERE case_no=%s ORDER BY {key}", (_ASSIGNMENT_CASE,))
            snapshot.append(cursor.fetchall())
        return tuple(snapshot)


def _assignment_apply_receipt(connection, key):
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM assignment_plan_apply_receipts WHERE idempotency_key=%s", (key,))
        rows = cursor.fetchall()
    (receipt,) = rows
    return receipt


def _upgrade_assignment_receipt_check(connection):
    # Exercise the preserve-data artifact against the actual predecessor shape.
    # This connection belongs solely to _disposable_mysql's generated schema.
    root = Path(__file__).resolve().parents[6]
    part = root / "db/schema_parts"
    source = (part / "119_assignment_plan_workflow.sql").read_text(encoding="utf-8")
    check = "chk_assignment_plan_receipt_versions"
    old_check = source.split(f"CONSTRAINT {check}", 1)[1].split(",\n    CONSTRAINT", 1)[0].strip()
    artifact = "1093_assignment_plan_receipt_versions.sql"
    release_path = root / "db/migration_releases/labor_union_2026_12_10_assignment_plan_receipt_versions_v1.json"
    release = load_migration_release_manifest(release_path, root)
    (upgrade,) = split_sql((part / artifact).read_text(encoding="utf-8"))
    expected = release.owned_object_descriptors(root)[artifact]["checks"][("assignment_plan_apply_receipts", check)]
    def current_check(cursor):
        cursor.execute(
            "SELECT c.CHECK_CLAUSE AS clause FROM information_schema.CHECK_CONSTRAINTS c "
            "JOIN information_schema.TABLE_CONSTRAINTS t "
            "USING (CONSTRAINT_SCHEMA, CONSTRAINT_NAME) "
            "WHERE t.CONSTRAINT_SCHEMA=DATABASE() AND t.TABLE_NAME='assignment_plan_apply_receipts' "
            "AND t.CONSTRAINT_NAME=%s AND t.CONSTRAINT_TYPE='CHECK' AND t.ENFORCED='YES'",
            (check,),
        )
        return _normalize_check_contract(cursor.fetchone()["clause"])

    with connection.cursor() as cursor:
        expected = _normalize_check_contract(expected)
        assert current_check(cursor) == expected
        cursor.execute(
            f"ALTER TABLE assignment_plan_apply_receipts DROP CHECK {check}, ADD CONSTRAINT {check} {old_check}"
        )
        assert current_check(cursor) != expected
        cursor.execute(upgrade)
        assert current_check(cursor) == expected


def _assert_assignment_receipt_check_matrix(connection, receipt):
    columns = tuple(key for key in receipt if key not in {"id", "created_at"})
    template = dict(receipt)
    for key in ("cancelled_assignment_ids", "created_assignment_keys"):
        if not isinstance(template[key], str):
            template[key] = json.dumps(template[key])
    insert = (
        f"INSERT INTO assignment_plan_apply_receipts ({','.join(columns)}) "
        f"VALUES ({','.join(['%s'] * len(columns))})"
    )
    # Same real FK anchors, independent expected outcomes, rolled back after each probe.
    cases = (
        ((1, 1, 0, 0), True),
        ((1, 1, 1, 0), True),
        ((1, 1, 0, 1), True),
        ((1, 1, 1, 1), True),
        ((0, 1, 0, 0), False),
        ((1, 0, 0, 0), False),
        ((1, 1, 2, 0), False),
        ((1, 1, 0, 2), False),
    )
    for index, (deltas, allowed) in enumerate(cases):
        row = {**template, "idempotency_key": f"assignment-check-probe-{index}"}
        for owner, delta in zip(("order", "scheduling", "client_finance", "payroll"), deltas, strict=True):
            row[f"resulting_{owner}_version"] = row[f"expected_{owner}_version"] + delta
        with connection.cursor() as cursor:
            try:
                if allowed:
                    cursor.execute(insert, tuple(row[key] for key in columns))
                    assert cursor.rowcount == 1
                else:
                    with pytest.raises(pymysql.MySQLError) as error:
                        cursor.execute(insert, tuple(row[key] for key in columns))
                    assert error.value.args[0] == 3819
            finally:
                connection.rollback()


def _seed_manual_accounting(connection, *, case_no: str = _TERMS_CASE) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO client_finance_amount_controls"
            "(obligation_identity,case_no,amount_mode,computed_ntd,effective_ntd) "
            "SELECT obligation_identity,case_no,'manual',amount_due_ntd,amount_due_ntd "
            "FROM client_obligations WHERE case_no=%s AND obligation_type='deposit' "
            "ON DUPLICATE KEY UPDATE amount_mode='manual'",
            (case_no,),
        )
        assert cursor.rowcount > 0
    connection.commit()


def _reschedule(exchange: _Exchange, connection) -> None:
    dates = [f"2026-10-{day:02d}" for day in range(2, 7)]
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT obligation_identity,amount_due_ntd FROM client_obligations "
            "WHERE case_no=%s ORDER BY obligation_identity", (_TERMS_CASE,),
        )
        obligations_before = cursor.fetchall()
    readback = _actual_start(exchange, "reschedule", _TERMS_CASE, dates[0], dates)
    assert readback["planned_start_date"] == "2026-10-01"
    assignment = exchange.record(
        "actual_reschedule_assignment_readback", f"/api/v1/orders/{_TERMS_CASE}/assignment-plan",
    )
    assert assignment["scheduling_version"] == readback["scheduling_version"]
    assert [row["official_service_dates"] for row in assignment["assignments"]] == [dates]
    with connection.cursor() as cursor:
        cursor.execute("SELECT start_date,end_date,actual_start_date,actual_end_date FROM orders WHERE case_no=%s",
                       (_TERMS_CASE,))
        order = cursor.fetchone()
        assert order["start_date"] == date(2026, 10, 1)
        assert order["end_date"] == date(2026, 10, 5)
        assert order["actual_start_date"] == date.fromisoformat(dates[0])
        assert order["actual_end_date"] == date.fromisoformat(dates[-1])
        cursor.execute(
            "SELECT obligation_identity,amount_due_ntd FROM client_obligations "
            "WHERE case_no=%s ORDER BY obligation_identity", (_TERMS_CASE,),
        )
        assert cursor.fetchall() == obligations_before

    def matching_snapshot():
        connection.commit()
        with connection.cursor() as cursor:
            snapshots = []
            for table in ("caregiver_matching_plans", "matching_plan_create_receipts"):
                cursor.execute(f"SELECT id FROM {table} WHERE case_no=%s ORDER BY id", (_TERMS_CASE,))
                snapshots.append(cursor.fetchall())
            return tuple(snapshots)

    before_matching = matching_snapshot()
    staff_id = assignment["assignments"][0]["staff_id"]
    for name, period in (
        ("old", ("2026-10-01", "2026-10-05")),
        ("new", (dates[0], dates[-1])),
    ):
        rejection = exchange.record(
            f"actual_reschedule_matching_{name}_rejected", f"/api/v1/orders/{_TERMS_CASE}/matching-plans",
            body={
                "segments": [{"staff_id": staff_id, "start_date": period[0], "end_date": period[1]}],
                "created_by": _ACTOR.username,
                "as_of": "2026-10-02",
                "event_key": f"orders-exchange-matching-{name}",
            },
            status=409,
        )
        assert rejection["code"] == "candidate_matching_service_started"
        assert matching_snapshot() == before_matching


def _official(exchange: _Exchange, connection) -> None:
    # Reuse the existing completed-order fixture rather than reconstructing the
    # completion event, lock, effective generation, and originating obligations.
    fixture = import_module(
        "tests.domains.orders.subsystems.orders.modules.official-service-date-correction."
        "integration.test_official_service_date_correction_disposable_mysql"
    )
    assignment_id, _, _ = fixture._seed(connection)
    from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from subsystems.client_finance.difference_resolution import ClientDifferenceApplication, ClientDifferenceCommand

    differences = ClientDifferenceApplication(MySqlClientDifferenceRepository(connection), lambda: MySqlUnitOfWork(connection))
    view = differences.query(_OFFICIAL_CASE)
    (item,) = view.items
    frozen = differences.apply(ClientDifferenceCommand(
        _OFFICIAL_CASE, item.identity, "manual_amount", item.effective_ntd - 1,
        "Confirm the manually adjusted receivable", view.version, "official-manual-amount", _ACTOR.username,
    ))
    assert frozen.items[0].mode == "manual"
    path = f"/api/v1/orders/{_OFFICIAL_CASE}/official-service-dates"
    exchange.record("official_service_dates_auxiliary", f"/api/v1/orders/{_OFFICIAL_CASE}/service-dates")
    query = exchange.record("official_query", path)
    exchange.record(
        "official_panel_holidays", "/api/v1/holidays?from_date=2026-09-01&to_date=2026-09-30",
    )
    dates = ["2026-09-19", "2026-09-21"]
    body = {"assignments": [{"assignment_id": assignment_id, "service_dates": dates}]}
    before = fixture._snapshot(connection)
    money_before = fixture._monetary_snapshot(connection)
    preview = exchange.record("official_preview", f"{path}/preview", body=body)
    assert fixture._snapshot(connection) == before
    apply_body = {
        **body,
        "expected_order_version": query["order_version"],
        "expected_scheduling_version": query["scheduling_version"],
        "preview_fingerprint": preview["preview_fingerprint"],
        "reason": "Synthetic service date correction",
    }
    receipt = exchange.record("official_apply", f"{path}/apply", body=apply_body, apply=True)
    assert receipt["order_version"] == query["order_version"] + 1
    assert receipt["accounting_freeze_reminder"] == ACCOUNTING_FREEZE_REMINDER
    replay = exchange.client.post(f"{path}/apply", json=apply_body, headers={
        "Idempotency-Key": "orders-exchange-official_apply",
        "X-Correlation-ID": "orders-exchange-official-replay",
    })
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == receipt
    assert differences.query(_OFFICIAL_CASE) == frozen
    assert [row["service_dates"] for row in receipt["effective_assignments"]] == [dates]
    assert exchange.record("official_readback", path)["actual_end_date"] == dates[-1]
    assert fixture._monetary_snapshot(connection) == money_before


def test_capture_order_write_http_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    output = Path(os.environ["ORDERS_EXCHANGE_PATH"])
    run_id = os.environ["ORDERS_EXCHANGE_RUN_ID"]
    commit = os.environ["ORDERS_EXCHANGE_COMMIT"]
    assert run_id and re.fullmatch(r"[0-9a-f]{40}", commit)
    assert not output.exists(), "Each invocation must produce a new exchange."
    with _disposable_mysql() as (connection, open_connection), _client(connection, open_connection, monkeypatch) as client:
        exchange = _Exchange(client)
        _seed_order(connection, _DATE_CASE)
        _actual_start(exchange, "date_only", _DATE_CASE, "2026-09-04")
        _seed_terms_case(connection, empty_service_time=False)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE clients SET service_type='連續服務' WHERE case_no=%s", (_TERMS_CASE,))
        connection.commit()
        _terms(exchange, connection)
        _seed_effective_assignment(connection)
        _seed_manual_accounting(connection)
        _assignment(exchange, connection, open_connection, monkeypatch)
        _reschedule(exchange, connection)
        _official(exchange, connection)
        error = exchange.record(
            "typed_rejection", "/api/v1/_test/orders-exchange/typed-rejection", body={}, status=422,
        )
        assert error["code"] == "order_exchange_unmapped_rejection"
        assert error["field_errors"] and error["domain_blockers"]

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as artifact:
        json.dump({
            "schema_version": 1,
            "run_id": run_id,
            "commit": commit,
            "cases": exchange.cases,
        }, artifact, ensure_ascii=False, indent=2)
        artifact.write("\n")
