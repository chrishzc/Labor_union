"""Issue 4 regression coverage: existing citizen matching, questionnaire backfill, and approval messages."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from domains.case_import.provisional_registration import (
    ProvisionalRegistrationIntent,
    build_provisional_registration_candidate,
)
from domains.line.identities import LineUserId
from domains.line.identity_binding import (
    LineBindingSubjectType,
    LineIdentityBindingSnapshot,
    LineIdentityBindingStatus,
)
from infrastructure.mysql.line_identity_management_repository import MySqlLineIdentityManagementRepository
from shared_kernel.identities import CorrelationId, ExpectedVersion
from subsystems.case_import.provisional_registration_types import (
    ProvisionalRegistrationReceipt,
    RegistrationApplicationSnapshot,
)
from subsystems.line.identity_application import LineIdentityApplication, LineIdentityConflictError
from subsystems.line.identity_contracts import LineIdentityCandidate


NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def _intent(*, registration_kind: str = "subsidy") -> ProvisionalRegistrationIntent:
    base = dict(
        line_user_id="U-registration",
        name="王小美",
        phone="0912-345-678",
        expected_date="2026-10-01",
        service_days=10,
        address="新竹市測試路 1 號",
        gender=None,
        email=None,
        birth_date=None,
        tel=None,
        ext=None,
        city=None,
        zip_code=None,
        id_number=None,
        liff_config_revision="sandbox",
        passbook_image_id="pbk_test_001",
        survey_details={"代購食材": "自行準備", "特殊計費:胎數": "單胞胎"},
    )
    if registration_kind == "non_citizen":
        base.update(
            registration_kind="non_citizen",
            gender="女",
            email="synthetic@example.test",
            birth_date="1990-01-01",
            city="新竹市",
            service_start_date="2026-10-01",
            service_time="08:30-16:30 (8小時)",
            residence_type="公寓",
            delivery_type="自然產",
            service_type="連續服務",
            baby_info="單胞胎",
            notes="無",
            survey_details={
                "代購食材": "自行準備",
                "特殊計費:胎數": "單胞胎",
                "服務時間內是否有其他寶寶": "無",
                "是否需要下廚": "需要下廚",
                "補助款退款:銀行代號+分行代號": "0000000",
                "銀行帳號": "000000000000",
            },
        )
    return ProvisionalRegistrationIntent(**base)


class _Uow:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0
        self.bind_calls: list[tuple[str, LineUserId, LineUserId | None]] = []
        self.backfill_calls: list[dict[str, object]] = []
        self.provisional_registrations = SimpleNamespace(
            load_application=lambda reg_id, **_k: RegistrationApplicationSnapshot(
                reg_id, 1, build_provisional_registration_candidate(_intent()), None, None, None
            ),
            approve=lambda reg_id, ver, actor, snapshot=None: ProvisionalRegistrationReceipt(
                reg_id, 289, 183, "王小美", False, False,
                case_no="115000216", reused_existing_client=True, existing_client_line_user_id=None,
            ),
            find_existing_formal_client=lambda **_k: None,
        )
        self.customers = SimpleNamespace(
            bind_customer=lambda ref, uid, exp: self.bind_calls.append((ref, uid, exp)),
        )
        self.identity_management = SimpleNamespace(
            backfill_unbound_questionnaire_for_customer=lambda **kwargs: (
                self.backfill_calls.append(kwargs) or {"status": "none", "warning": None}
            ),
        )
        self.current: LineIdentityBindingSnapshot | None = None
        self.identities = SimpleNamespace(
            get=lambda _uid, subject_type=None: self.current,
            list_by_user=lambda _uid: () if self.current is None else (self.current,),
            bind=self._bind,
        )
        self.outbox = SimpleNamespace(items=[], append=lambda item: self.outbox.items.append(item))
        self.audit = SimpleNamespace(items=[], append=lambda item: self.audit.items.append(item))
        self.platform_users = SimpleNamespace(ensure_verified_user=lambda _uid: None)

    def _bind(self, claim, *_):
        self.current = LineIdentityBindingSnapshot(
            claim.line_user_id,
            LineIdentityBindingStatus.BOUND,
            ExpectedVersion(1),
            claim.subject_type,
            claim.subject_reference,
        )
        return self.current

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_):
        if exc_type is not None:
            self.rollbacks += 1
        return False

    def commit(self) -> None:
        self.commits += 1


def test_reused_unbound_existing_formal_client_passes_none_expected_line_uid() -> None:
    uow = _Uow()
    app = LineIdentityApplication(lambda: uow, lambda: NOW)
    receipt, binding = app.approve_registration(5, 1, "admin:7", CorrelationId("approve:reused"))
    assert receipt.client_id == 289
    assert receipt.case_no == "115000216"
    assert binding.status.value == "bound"
    assert uow.commits == 1
    assert uow.bind_calls == [("289", LineUserId("U-registration"), None)]
    assert uow.backfill_calls == [
        {"target_client_id": 289, "target_case_no": "115000216", "line_user_id": "U-registration"}
    ]


def test_non_citizen_registration_preview_rejects_existing_citizen_case() -> None:
    uow = _Uow()
    uow.provisional_registrations.find_existing_formal_client = lambda **_k: {
        "client_id": 289,
        "case_no": "115000216",
        "identity_status": "一般市民",
        "line_user_id": None,
    }
    app = LineIdentityApplication(lambda: uow, lambda: NOW)
    with pytest.raises(LineIdentityConflictError, match="115000216"):
        app.preview_registration(_intent(registration_kind="non_citizen"), LineUserId("U-registration"), None)


def test_backfill_unbound_questionnaire_on_rebind_and_conflict_no_overwrite() -> None:
    class _BackfillCursor:
        def __init__(self, *, existing_bound_id: int | None):
            self.existing_bound_id = existing_bound_id
            self.rowcount = 0
            self.updates = []
            self._last = ""

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, args=()):
            self._last = sql
            self.rowcount = 0
            if sql.startswith("UPDATE beclass_records"):
                self.updates.append(args)
                self.rowcount = 1

        def fetchone(self):
            if "FROM orders o" in self._last:
                return {"case_no": "115000216"}
            if "WHERE b.bound_case_no IS NULL" in self._last:
                return {"id": 183}
            if "SELECT id FROM beclass_records WHERE bound_case_no=%s" in self._last:
                return {"id": self.existing_bound_id} if self.existing_bound_id is not None else None
            return None

    clean_cursor = _BackfillCursor(existing_bound_id=None)
    clean_repo = MySqlLineIdentityManagementRepository(SimpleNamespace(cursor=lambda: clean_cursor))
    clean_result = clean_repo.backfill_unbound_questionnaire_for_customer(
        target_client_id=289,
        target_case_no="115000216",
        line_user_id="U-216",
        previous_client_id=290,
    )
    assert clean_result["status"] == "backfilled"
    assert clean_result["beclass_record_id"] == 183
    assert clean_cursor.updates == [("115000216", "115000216", 289, 183)]

    conflict_cursor = _BackfillCursor(existing_bound_id=77)
    conflict_repo = MySqlLineIdentityManagementRepository(SimpleNamespace(cursor=lambda: conflict_cursor))
    conflict_result = conflict_repo.backfill_unbound_questionnaire_for_customer(
        target_client_id=289,
        target_case_no="115000216",
        line_user_id="U-216",
        previous_client_id=290,
    )
    assert conflict_result["status"] == "conflict"
    assert "115000216" in conflict_result["warning"]
    assert conflict_cursor.updates == []


def test_registration_applications_routes_return_three_approval_messages_and_match_warning(monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.dependencies.admin_auth import require_admin
    from api.dependencies.registration_applications import get_registration_review_application
    from api.routes import registration_applications as route_module
    from subsystems.access.authentication_session import AdminPrincipal

    candidate = build_provisional_registration_candidate(_intent())
    submitted = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    expires = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        route_module,
        "_lookup_existing_matches",
        lambda snaps: {
            s.registration_id: {"client_id": 289, "case_no": "115000216", "identity_status": "一般市民"}
            for s in snaps
        },
    )
    monkeypatch.setattr("api.dependencies.line_runtime.publish_line_wakeup_best_effort", lambda: None)

    scenarios = {
        1: SimpleNamespace(
            registration_id=1, version=2, status="approved", submitted_at_utc=submitted, expires_at_utc=expires,
            registration_kind="non_citizen", case_no="A115001", approved_at_utc=submitted, candidate=candidate,
        ),
        2: SimpleNamespace(
            registration_id=2, version=2, status="approved", submitted_at_utc=submitted, expires_at_utc=expires,
            registration_kind="subsidy", case_no="115000216", approved_at_utc=submitted, candidate=candidate,
        ),
        3: SimpleNamespace(
            registration_id=3, version=2, status="approved", submitted_at_utc=submitted, expires_at_utc=expires,
            registration_kind="subsidy", case_no=None, approved_at_utc=submitted, candidate=candidate,
        ),
    }
    pending = [
        SimpleNamespace(
            registration_id=10, version=1, status="pending", submitted_at_utc=submitted, expires_at_utc=expires,
            registration_kind="subsidy", case_no=None, approved_at_utc=None, candidate=candidate,
        )
    ]
    fake_app = SimpleNamespace(
        pending_registrations=lambda **_k: pending,
        approve_registration=lambda reg_id, *_args: scenarios[reg_id],
    )
    app = FastAPI()
    app.include_router(route_module.router)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal(1, "admin", "Admin", "system_admin")
    app.dependency_overrides[get_registration_review_application] = lambda: fake_app

    with TestClient(app) as client:
        listed = client.get("/api/v1/admin/registration-applications").json()["data"]
        assert listed[0]["matched_existing_case_no"] == "115000216"
        assert "115000216" in listed[0]["existing_match_warning"]

        assert client.post("/api/v1/admin/registration-applications/1/approve", json={"expected_version": 1}).json()["message"] == (
            "非市民申請已核准，已建立正式案件 A115001。"
        )
        assert client.post("/api/v1/admin/registration-applications/2/approve", json={"expected_version": 1}).json()["message"] == (
            "需求申請已核准，已將問卷關聯至案件 115000216。"
        )
        assert client.post("/api/v1/admin/registration-applications/3/approve", json={"expected_version": 1}).json()["message"] == (
            "需求申請已核准，已建立客戶與問卷資料（待市府匯入／建案後列入案件清單）。"
        )


def test_formal_client_and_backfill_queries_do_not_reference_nonexistent_orders_id() -> None:
    import sqlite3
    from infrastructure.mysql.provisional_registration_repository import find_existing_formal_client

    data = sqlite3.connect(":memory:")
    data.row_factory = sqlite3.Row
    data.executescript(
        """
        CREATE TABLE clients (
            id INTEGER PRIMARY KEY,
            name TEXT,
            phone TEXT,
            identity_status TEXT,
            line_user_id TEXT
        );
        CREATE TABLE orders (
            case_no TEXT PRIMARY KEY,
            client_id INTEGER,
            status TEXT,
            created_at TEXT
        );
        CREATE TABLE beclass_records (
            id INTEGER PRIMARY KEY,
            query_no TEXT,
            client_id INTEGER,
            bound_case_no TEXT
        );
        CREATE TABLE provisional_client_registrations (
            id INTEGER PRIMARY KEY,
            line_user_id TEXT,
            active_line_user_id TEXT,
            client_id INTEGER,
            beclass_record_id INTEGER
        );
        INSERT INTO clients (id, name, phone, identity_status, line_user_id)
        VALUES (289, '王小美', '0912345678', '一般市民', NULL);
        INSERT INTO orders (case_no, client_id, status, created_at) VALUES
            ('115000200', 289, '訂單取消', '2026-12-01 00:00:00'),
            ('115000216', 289, '洽談中', '2026-12-02 00:00:00');
        INSERT INTO beclass_records (id, query_no, client_id, bound_case_no)
        VALUES (183, NULL, 290, NULL);
        INSERT INTO provisional_client_registrations (id, line_user_id, active_line_user_id, client_id, beclass_record_id)
        VALUES (1, 'U-216', 'U-216', 290, 183);
        """
    )
    executed_sql: list[str] = []

    class _SqliteCursor:
        def __init__(self) -> None:
            self._rows = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            executed_sql.append(sql)
            normalized = sql.replace(" FOR UPDATE", "").replace("%s", "?")
            cur = data.execute(normalized, params)
            self._rows = cur.fetchall()
            self.rowcount = cur.rowcount

        def fetchone(self):
            if not self._rows:
                return None
            return dict(self._rows[0])

    try:
        cursor = _SqliteCursor()
        matched = find_existing_formal_client(cursor, name="王小美", phone="0912-345-678", line_user_id=None)
        assert matched is not None
        assert matched["client_id"] == 289
        assert matched["case_no"] == "115000216"

        repo = MySqlLineIdentityManagementRepository(SimpleNamespace(cursor=lambda: _SqliteCursor()))
        backfill_res = repo.backfill_unbound_questionnaire_for_customer(
            target_client_id=289,
            target_case_no=None,
            line_user_id="U-216",
            previous_client_id=290,
        )
        assert backfill_res["status"] == "backfilled"
        assert backfill_res["case_no"] == "115000216"
        assert backfill_res["beclass_record_id"] == 183
        assert all("o.id" not in sql for sql in executed_sql)
    finally:
        data.close()
