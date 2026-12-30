"""Tests for admin staff LIFF read-only preview APIs, actual order dates, and static HTML contracts."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_admin
from api.dependencies.staff_availability import get_staff_availability_application
from api.routes import line_identity, line_staff_liff_preview, line_staff_self_service
from api.schemas.line_staff_self_service import (
    StaffAvailabilityLiffPage,
    StaffOrderPageView,
    StaffPayoutPageView,
    StaffScheduleView,
)
from domains.scheduling.staff_availability import (
    StaffAvailabilityBlockStatus,
    StaffUnavailabilityBlock,
    StaffUnavailabilityKind,
)
from infrastructure.mysql.customer_service_repository import (
    MySqlCustomerServiceRepository,
    _STAFF_ORDER_SQL,
    _STAFF_PREVIEW_CONTEXT_SQL,
)
from shared_kernel.identities import ActorContext, CorrelationId


ROOT = Path(__file__).resolve().parents[1]


class _FakeCustomerService:
    def __init__(self, *, missing: bool = False) -> None:
        self.missing = missing

    def staff_preview_context(self, staff_id: int):
        if self.missing:
            return None
        return {
            "staff_id": staff_id,
            "union_no": "E038",
            "staff_name": "林敏真",
            "status": "active",
            "has_line_user_id": True,
            "binding_resolved": True,
        }

    def staff_subject(self, line_user_id: str):
        assert line_user_id == "Ustaff42"
        return {"staff_id": 42, "staff_name": "林敏真"}

    def staff_orders(self, staff_id: int, keyword: str, closure_filter: str = "all"):
        assert staff_id == 42
        return [
            {
                "case_no": "115000118",
                "client_name": "王小美",
                "client_phone": "0912345678",
                "city": "新竹市",
                "address": "東區光復路",
                "order_status": "服務中",
                "start_date": date(2026, 4, 1),
                "end_date": date(2026, 4, 15),
                "actual_start_date": date(2026, 4, 3),
                "actual_end_date": date(2026, 4, 17),
                "service_days": 15,
                "service_hours_per_day": 8.0,
                "service_plan_segments": [
                    {"service_days": 10, "daily_hours": 8.0},
                    {"service_days": 5, "daily_hours": 4.5},
                ],
                "total_service_hours": 102.5,
                "due_month": "2026-04",
                "service_start_date": "2026-04-01",
                "service_time": "09:00-17:00",
                "residence_type": "透天",
                "delivery_type": "自然產",
                "service_type": "日間",
                "multi_birth_count": "單胞胎",
                "notes": f"{keyword}|{closure_filter}",
            },
            {
                "case_no": "115000119",
                "client_name": "陳大華",
                "client_phone": None,
                "city": "新竹縣",
                "address": "竹北市",
                "order_status": "訂單成立",
                "start_date": date(2026, 5, 1),
                "end_date": date(2026, 5, 10),
                "actual_start_date": None,
                "actual_end_date": None,
                "service_days": 10,
                "service_hours_per_day": 9.0,
                "due_month": "2026-05",
                "service_start_date": "2026-05-01",
                "service_time": "09:00-18:00",
                "residence_type": None,
                "delivery_type": None,
                "service_type": None,
                "multi_birth_count": None,
                "notes": None,
            },
        ]


class _FakePayoutRepo:
    def query(self, staff_id: int, year: int, month: int):
        assert (staff_id, year, month) == (42, 2026, 4)
        return [
            {
                "assignment_id": 101,
                "case_no": "115000118",
                "total_payable": Decimal("36000"),
                "amount_paid": Decimal("18000"),
                "amount_remaining": Decimal("18000"),
                "due_date": date(2026, 4, 25),
                "paid_at": None,
                "payment_status": "partially_paid",
                "transactions": [
                    {
                        "transaction_type": "payout",
                        "transaction_status": "paid",
                        "amount": Decimal("18000"),
                        "occurred_at": date(2026, 4, 10),
                    }
                ],
            }
        ]

    def query_unscheduled(self, staff_id: int):
        assert staff_id == 42
        return []


class _FakePayoutQuery:
    def __init__(self, repo) -> None:
        self._repo = repo

    def query(self, staff_id: int, year: int, month: int):
        return self._repo.query(staff_id, year, month)

    def query_unscheduled(self, staff_id: int):
        return self._repo.query_unscheduled(staff_id)


class _FakeAvailabilityApp:
    def query_records(self, query):
        assert query.staff_id == 42
        return [
            StaffUnavailabilityBlock(
                block_id=7,
                staff_id=42,
                kind=StaffUnavailabilityKind.LONG_LEAVE,
                status=StaffAvailabilityBlockStatus.EFFECTIVE,
                start_date=date(2026, 4, 20),
                end_date=date(2026, 4, 22),
                reason="返鄉休息",
            ),
            StaffUnavailabilityBlock(
                block_id=8,
                staff_id=42,
                kind=StaffUnavailabilityKind.LONG_LEAVE,
                status=StaffAvailabilityBlockStatus.CANCELLED,
                start_date=date(2026, 4, 25),
                end_date=date(2026, 4, 25),
                reason="已取消",
            ),
        ]


def _make_preview_client(
    monkeypatch,
    *,
    auth_mode: str = "admin",
    missing_staff: bool = False,
) -> TestClient:
    app = FastAPI()
    app.include_router(line_staff_liff_preview.router)
    app.include_router(line_staff_self_service.router)
    app.include_router(line_identity.public_router)

    @contextmanager
    def _fake_uow():
        yield SimpleNamespace(
            customer_service=_FakeCustomerService(missing=missing_staff),
            staff_payout_self_service=_FakePayoutRepo(),
        )

    monkeypatch.setattr(line_staff_liff_preview, "open_line_unit_of_work", _fake_uow)
    monkeypatch.setattr(line_staff_self_service, "open_line_unit_of_work", _fake_uow)
    monkeypatch.setattr(
        line_staff_liff_preview,
        "StaffPayoutSelfServiceQuery",
        _FakePayoutQuery,
    )
    monkeypatch.setattr(
        line_staff_self_service,
        "StaffPayoutSelfServiceQuery",
        _FakePayoutQuery,
    )

    def _fake_schedule(staff_id: int, year: int, month: int, *, include_historical_reservations: bool):
        assert include_historical_reservations is False
        return {
            "staff_id": staff_id,
            "year": year,
            "month": month,
            "days": [
                {
                    "work_date": date(year, month, 3),
                    "status": "working",
                    "assignment_id": 101,
                    "case_no": "115000118",
                    "staff_id": staff_id,
                    "client_name": "王小美",
                    "order_status": "服務中",
                    "staff_name": "林敏真",
                    "is_work_day": True,
                    "is_double_pay": False,
                    "notes": None,
                    "service_date": date(year, month, 3),
                    "starts_at": None,
                    "ends_at": None,
                    "lock_id": None,
                    "plan_id": None,
                    "unavailability_block_id": None,
                    "unavailability_kind": None,
                    "unavailability_reason": None,
                }
            ],
        }

    monkeypatch.setattr(
        line_staff_liff_preview,
        "get_staff_monthly_calendar_schedule",
        _fake_schedule,
    )
    monkeypatch.setattr(
        line_staff_self_service,
        "get_staff_monthly_calendar_schedule",
        _fake_schedule,
    )
    app.dependency_overrides[get_staff_availability_application] = lambda: _FakeAvailabilityApp()

    fake_profile_writes: list[str] = []

    class _FakeProfileChangeApp:
        def form(self, staff_id: int):
            assert staff_id == 42
            return {
                "profile": {
                    "phone": "0911111111",
                    "tel": None,
                    "tel_ext": None,
                    "email": "mei@example.test",
                    "city": "新竹市",
                    "zip_code": "300",
                    "address": "東區光復路一段 1 號",
                    "emergency_contact_name": "林先生",
                    "emergency_contact_phone": "0922222222",
                },
                "bank": {
                    "bank_code": "807",
                    "branch_code": "0012",
                    "account_last4": "6789",
                },
                "relations": {
                    "service_regions": [{"value": "東區"}],
                    "service_periods": [{"value": "8小時(09:00-17:30)"}],
                    "rest_schedule": [{"value": "週休二日"}],
                    "baby_types": [{"value": "單胞胎"}],
                    "holiday_availability": [{"value": "國定假日可接案"}],
                },
                "relation_options": {
                    "service_regions": ["東區", "北區"],
                    "service_periods": ["4小時", "8小時"],
                    "rest_schedule": ["週休二日", "排休"],
                    "baby_types": ["單胞胎", "雙胞胎"],
                    "holiday_availability": ["國定假日可接案", "農曆春節可接案"],
                },
                "transportation": ["機車"],
                "matching": {
                    "preferred_service_days": {"min": 15, "max": 30},
                    "daily_service_hours": [8],
                },
                "basis": {
                    "profile": 3,
                    "bank": 2,
                    "relations": "a" * 64,
                    "transportation": "b" * 64,
                    "matching": 1,
                },
                "web_profile": {
                    "templates": [{"item_id": 1, "name": "生活照", "category": "photo", "version": 1}],
                    "published": [],
                },
            }

        def prepare(self, *_args, **_kwargs):
            fake_profile_writes.append("prepare")
            raise AssertionError("read-only preview must not call prepare")

        def apply(self, *_args, **_kwargs):
            fake_profile_writes.append("apply")
            raise AssertionError("read-only preview must not call apply")

    class _FakeProfileStaging:
        def for_staff(self, staff_id: int):
            assert staff_id == 42
            return [{"id": 12, "status": "pending", "version": 1, "staff_id": staff_id, "secret": "hidden"}]

        def submit(self, *_args, **_kwargs):
            fake_profile_writes.append("submit")
            raise AssertionError("read-only preview must not call submit")

    @contextmanager
    def _fake_profile_change_application():
        yield _FakeProfileChangeApp(), SimpleNamespace()

    monkeypatch.setattr(
        line_staff_liff_preview,
        "staff_profile_change_application",
        _fake_profile_change_application,
    )
    monkeypatch.setattr(
        line_staff_liff_preview,
        "staff_profile_change_staging",
        lambda: _FakeProfileStaging(),
    )

    if auth_mode == "admin":
        app.dependency_overrides[require_admin] = lambda: SimpleNamespace(admin_user_id=1, role="admin")
    elif auth_mode == "forbidden":
        def _deny():
            raise HTTPException(status_code=403, detail="forbidden")

        app.dependency_overrides[require_admin] = _deny
    return TestClient(app)


def test_preview_routes_require_admin_auth(monkeypatch) -> None:
    unauth = _make_preview_client(monkeypatch, auth_mode="real")
    for path in (
        "/api/v1/line/admin/staff-liff-preview/42/context",
        "/api/v1/line/admin/staff-liff-preview/42/schedule?year=2026&month=4",
        "/api/v1/line/admin/staff-liff-preview/42/availability-blocks",
        "/api/v1/line/admin/staff-liff-preview/42/orders",
        "/api/v1/line/admin/staff-liff-preview/42/payouts?year=2026&month=4",
        "/api/v1/line/admin/staff-liff-preview/42/profile",
    ):
        assert unauth.get(path).status_code == 401

    forbidden = _make_preview_client(monkeypatch, auth_mode="forbidden")
    for path in (
        "/api/v1/line/admin/staff-liff-preview/42/context",
        "/api/v1/line/admin/staff-liff-preview/42/schedule?year=2026&month=4",
        "/api/v1/line/admin/staff-liff-preview/42/availability-blocks",
        "/api/v1/line/admin/staff-liff-preview/42/orders",
        "/api/v1/line/admin/staff-liff-preview/42/payouts?year=2026&month=4",
        "/api/v1/line/admin/staff-liff-preview/42/profile",
    ):
        assert forbidden.get(path).status_code == 403


def test_preview_routes_return_404_when_staff_missing(monkeypatch) -> None:
    client = _make_preview_client(monkeypatch, missing_staff=True)
    for path in (
        "/api/v1/line/admin/staff-liff-preview/999/context",
        "/api/v1/line/admin/staff-liff-preview/999/schedule?year=2026&month=4",
        "/api/v1/line/admin/staff-liff-preview/999/availability-blocks",
        "/api/v1/line/admin/staff-liff-preview/999/orders",
        "/api/v1/line/admin/staff-liff-preview/999/payouts?year=2026&month=4",
        "/api/v1/line/admin/staff-liff-preview/999/profile",
    ):
        res = client.get(path)
        assert res.status_code == 404


def test_preview_context_does_not_leak_sensitive_fields(monkeypatch) -> None:
    client = _make_preview_client(monkeypatch)
    res = client.get("/api/v1/line/admin/staff-liff-preview/42/context")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data == {
        "staff_id": 42,
        "union_no": "E038",
        "staff_name": "林敏真",
        "status": "active",
        "has_line_user_id": True,
        "binding_resolved": True,
    }
    for forbidden_key in ("line_user_id", "phone", "identity_card", "birthday"):
        assert forbidden_key not in data


def test_preview_routes_match_self_service_schemas_and_include_actual_dates(monkeypatch) -> None:
    client = _make_preview_client(monkeypatch)
    monkeypatch.setattr(
        line_staff_self_service,
        "_verified_line_user_id",
        lambda payload: SimpleNamespace(value="Ustaff42"),
    )

    preview_schedule = client.get("/api/v1/line/admin/staff-liff-preview/42/schedule?year=2026&month=4")
    self_schedule = client.post(
        "/api/v1/line/staff-self-service/schedule?year=2026&month=4",
        json={"line_id_token": "tok"},
    )
    assert preview_schedule.status_code == 200
    assert StaffScheduleView.model_validate(preview_schedule.json()["data"]) == StaffScheduleView.model_validate(
        self_schedule.json()["data"]
    )

    preview_blocks = client.get("/api/v1/line/admin/staff-liff-preview/42/availability-blocks")
    assert preview_blocks.status_code == 200
    parsed_blocks = StaffAvailabilityLiffPage.model_validate(preview_blocks.json()["data"])
    assert [item.block_id for item in parsed_blocks.items] == [7]

    preview_orders = client.get("/api/v1/line/admin/staff-liff-preview/42/orders?keyword=王&closure_filter=open")
    self_orders = client.post(
        "/api/v1/line/staff-self-service/orders",
        json={"line_id_token": "tok", "keyword": "王", "closure_filter": "open"},
    )
    assert preview_orders.status_code == 200
    assert StaffOrderPageView.model_validate(preview_orders.json()["data"]) == StaffOrderPageView.model_validate(
        self_orders.json()["data"]
    )
    first_order = preview_orders.json()["data"]["items"][0]
    assert first_order["actual_start_date"] == "2026-04-03"
    assert first_order["actual_end_date"] == "2026-04-17"
    assert first_order["service_plan_segments"] == [
        {"service_days": 10, "daily_hours": 8.0},
        {"service_days": 5, "daily_hours": 4.5},
    ]
    assert first_order["total_service_hours"] == 102.5
    second_order = preview_orders.json()["data"]["items"][1]
    assert second_order["actual_start_date"] is None
    assert second_order["actual_end_date"] is None
    assert second_order["service_plan_segments"] is None
    assert second_order["total_service_hours"] is None

    preview_payouts = client.get("/api/v1/line/admin/staff-liff-preview/42/payouts?year=2026&month=4")
    self_payouts = client.post(
        "/api/v1/line/staff-self-service/payouts?year=2026&month=4",
        json={"line_id_token": "tok"},
    )
    assert preview_payouts.status_code == 200
    assert StaffPayoutPageView.model_validate(preview_payouts.json()["data"]) == StaffPayoutPageView.model_validate(
        self_payouts.json()["data"]
    )


def test_staff_order_sql_and_preview_context_sql() -> None:
    assert "o.actual_start_date,o.actual_end_date" in _STAFF_ORDER_SQL
    assert "ORDER BY {order_by_clause} LIMIT 20" in _STAFF_ORDER_SQL
    assert "SELECT s.id AS staff_id,s.union_no,s.name AS staff_name,s.status" in _STAFF_PREVIEW_CONTEXT_SQL
    assert "phone" not in _STAFF_PREVIEW_CONTEXT_SQL
    assert "identity_card" not in _STAFF_PREVIEW_CONTEXT_SQL

    executed: list[tuple[str, tuple]] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            executed.append((sql, params))

        def fetchone(self):
            return {
                "staff_id": 42,
                "union_no": "E038",
                "staff_name": "林敏真",
                "status": "active",
                "has_line_user_id": 1,
                "binding_resolved": 0,
            }

        def fetchall(self):
            return [{"case_no": "115000118", "actual_start_date": date(2026, 4, 3), "actual_end_date": None}]

    repo = MySqlCustomerServiceRepository(SimpleNamespace(cursor=lambda: _Cursor()))
    ctx = repo.staff_preview_context(42)
    assert ctx == {
        "staff_id": 42,
        "union_no": "E038",
        "staff_name": "林敏真",
        "status": "active",
        "has_line_user_id": True,
        "binding_resolved": False,
    }
    orders = repo.staff_orders(42, "", closure_filter="all")
    assert orders[0]["actual_start_date"] == date(2026, 4, 3)
    assert executed[1][1] == (42, 42, "%%", "%%")


def test_studio_preview_staff_html_routes_serve_200(monkeypatch) -> None:
    client = _make_preview_client(monkeypatch)
    for route in (
        "/api/v1/line/identity/studio-preview/staff-schedule",
        "/api/v1/line/identity/studio-preview/staff-orders",
        "/api/v1/line/identity/studio-preview/staff-payout",
        "/api/v1/line/identity/studio-preview/staff-profile",
    ):
        res = client.get(route)
        assert res.status_code == 200
        assert "<!doctype html>" in res.text.lower()


def test_static_staff_schedule_admin_preview_blocks_writes_and_skips_liff() -> None:
    source = (ROOT / "line/static/staff_schedule.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    harness = r"""
const vm = require('node:vm');
const elements = new Map();
const makeEl = (id = '') => ({
  id,
  value: id === 'unavailStartDate' ? '2026-04-10' : id === 'unavailEndDate' ? '2026-04-11' : id === 'unavailReason' ? '休息' : '',
  textContent: '',
  disabled: false,
  hidden: false,
  className: '',
  style: { display: '' },
  children: [],
  attributes: {},
  classList: { add() {}, remove() {}, toggle() {} },
  setAttribute(k, v) { this.attributes[k] = v; },
  getAttribute(k) { return this.attributes[k] ?? null; },
  addEventListener() {},
  append(...nodes) { this.children.push(...nodes); },
  appendChild(node) { this.children.push(node); return node; },
  prepend(node) { this.children.unshift(node); },
  replaceChildren(...nodes) { this.children = [...nodes]; },
  querySelectorAll() { return []; },
});
const get = id => {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
};
const mainEl = makeEl('main');
const listeners = {};
const requests = [];
const parentMessages = [];
let liffInitCalls = 0;

const context = vm.createContext({
  URL,
  URLSearchParams,
  Intl,
  Date,
  Set,
  Map,
  Error,
  Number,
  Object,
  Array,
  Math,
  JSON,
  Promise,
  AbortController,
  setTimeout: () => 1,
  clearTimeout() {},
  crypto: { randomUUID: () => 'uuid-1' },
  location: { search: '?admin_preview=1&staff_id=42&mode=postpone', origin: 'https://union.example.test' },
  document: {
    body: mainEl,
    getElementById: id => (id === 'adminPreviewBanner' ? mainEl.children.find(c => c.id === id) || null : get(id)),
    querySelector: sel => (sel === 'main' ? mainEl : sel === '#unavailabilitySection .form-grid' ? get('formGrid') : null),
    querySelectorAll: () => [],
    createElement: () => makeEl(),
    createTextNode: t => String(t),
  },
  window: {
    location: { origin: 'https://union.example.test' },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    parent: { postMessage(msg, origin) { parentMessages.push({ msg, origin }); } },
    close() {},
  },
  liff: { init() { liffInitCalls++; }, login() { liffInitCalls++; } },
  fetch: async (url, init = {}) => {
    requests.push({ url, method: init.method || 'GET', auth: init.headers?.Authorization || '' });
    if (url.includes('/schedule')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          success: true,
          data: { staff_id: 42, staff_name: '林敏真', year: 2026, month: 4, days: [] },
        }),
      };
    }
    if (url.includes('/availability-blocks')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          success: true,
          data: {
            staff_id: 42,
            items: [{
              block_id: 7, staff_id: 42, kind: 'long_leave', status: 'effective',
              start_date: '2026-04-20', end_date: '2026-04-22', reason: '返鄉休息',
            }],
            next_after_id: null,
          },
        }),
      };
    }
    throw new Error('Unexpected fetch: ' + url);
  },
});

vm.runInContext(SOURCE, context);
(async () => {
  await Promise.resolve();
  // Cross-origin message must be ignored
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://evil.example', data: { type: 'union:staff-liff-preview-auth', token: 'evil-tok' } });
  }
  const requestsAfterEvil = requests.length;
  // Same-origin auth message loads schedule & availability blocks
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://union.example.test', data: { type: 'union:staff-liff-preview-auth', token: 'adm-tok-1' } });
  }
  // Attempted write paths must all be blocked cleanly
  await vm.runInContext('submitUnavailability()', context);
  await vm.runInContext('submitPostponeProposal()', context);
  let writeThrew = false;
  try {
    await vm.runInContext('postUnavailability("apply", {})', context);
  } catch (e) {
    writeThrew = e.code === 'admin_preview_readonly';
  }
  process.stdout.write(JSON.stringify({
    liffInitCalls,
    parentMessages,
    requestsAfterEvil,
    requests,
    writeThrew,
    bannerText: mainEl.children[0]?.textContent || '',
    submitUnavailHidden: get('submitUnavailBtn').hidden,
    submitUnavailDisabled: get('submitUnavailBtn').disabled,
    formGridHidden: get('formGrid').hidden,
  }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(source))
    proc = subprocess.run(["node"], input=harness, text=True, encoding="utf-8", capture_output=True, timeout=10, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["liffInitCalls"] == 0
    assert out["requestsAfterEvil"] == 0
    assert out["parentMessages"] == [
        {"msg": {"type": "union:staff-liff-preview-ready", "staff_id": 42}, "origin": "https://union.example.test"}
    ]
    assert out["writeThrew"] is True
    assert "管理員唯讀預覽模式（月嫂 #42）" in out["bannerText"]
    assert out["submitUnavailHidden"] is True
    assert out["submitUnavailDisabled"] is True
    assert out["formGridHidden"] is True
    assert len(out["requests"]) == 2
    assert out["requests"][0]["url"].startswith("/api/v1/line/admin/staff-liff-preview/42/schedule")
    assert out["requests"][0]["auth"] == "Bearer adm-tok-1"
    assert out["requests"][1]["url"].startswith("/api/v1/line/admin/staff-liff-preview/42/availability-blocks")


def test_static_staff_order_search_actual_dates_and_admin_preview() -> None:
    source = (ROOT / "line/static/staff_order_search.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    harness = r"""
const vm = require('node:vm');
const elements = new Map();
const makeEl = (id = '') => ({
  id, value: '', textContent: '', disabled: false, hidden: false, className: '', style: {},
  children: [], dataset: {}, attributes: {},
  setAttribute(k, v) { this.attributes[k] = v; },
  getAttribute(k) { return this.attributes[k] ?? null; },
  addEventListener() {},
  append(...nodes) { this.children.push(...nodes); },
  appendChild(node) { this.children.push(node); return node; },
  prepend(node) { this.children.unshift(node); },
  replaceChildren(...nodes) { this.children = [...nodes]; },
});
const get = id => {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
};
const mainEl = makeEl('main');
const listeners = {};
const requests = [];
let liffInitCalls = 0;

const context = vm.createContext({
  URL, URLSearchParams, encodeURIComponent, Error, Number, Object, Array, String, Boolean, Promise, JSON,
  location: { search: '?admin_preview=1&staff_id=42', origin: 'https://union.example.test' },
  document: {
    body: mainEl,
    getElementById: get,
    querySelector: sel => (sel === 'main' ? mainEl : null),
    querySelectorAll: () => [],
    createElement: tag => makeEl(tag),
    createTextNode: t => ({ textContent: String(t) }),
  },
  window: {
    location: { origin: 'https://union.example.test' },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    parent: { postMessage() {} },
  },
  liff: { init() { liffInitCalls++; } },
  fetch: async (url, init = {}) => {
    requests.push({ url, auth: init.headers?.Authorization || '' });
    return {
      ok: true,
      json: async () => ({
        success: true,
        data: {
          staff_id: 42,
          staff_name: '林敏真',
          items: [
            {
              case_no: '115000118',
              client_name: '王小美',
              start_date: '2026-04-01',
              end_date: '2026-04-15',
              actual_start_date: '2026-04-03',
              actual_end_date: '2026-04-17',
              order_status: '服務中',
            },
            {
              case_no: '115000119',
              client_name: '陳大華',
              start_date: '2026-05-01',
              end_date: '2026-05-10',
              actual_start_date: null,
              actual_end_date: null,
              order_status: '訂單成立',
            },
            {
              case_no: '115000120',
              client_name: '李小花',
              start_date: '2026-06-01',
              end_date: '2026-06-10',
              actual_start_date: '2026-06-01',
              actual_end_date: '2026-06-10',
              order_status: '訂單完成',
            },
          ],
        },
      }),
    };
  },
});

vm.runInContext(SOURCE, context);
(async () => {
  await Promise.resolve();
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://union.example.test', data: { type: 'union:staff-liff-preview-auth', token: 'adm-tok-orders' } });
  }
  const actualSummary = vm.runInContext('formatOrderDateSummary({start_date:"2026-04-01",end_date:"2026-04-15",actual_start_date:"2026-04-03",actual_end_date:"2026-04-17"})', context);
  const fallbackSummary = vm.runInContext('formatOrderDateSummary({start_date:"2026-05-01",end_date:"2026-05-10",actual_start_date:null,actual_end_date:null})', context);
  const flatten = el => (el.children || []).map(c => (c.textContent || '') + flatten(c)).join('|');
  const diffGrid = flatten(vm.runInContext('buildOrderDetailsGrid({case_no:"115000118",client_name:"王小美",start_date:"2026-04-01",end_date:"2026-04-15",actual_start_date:"2026-04-03",actual_end_date:"2026-04-17"})', context));
  const sameGrid = flatten(vm.runInContext('buildOrderDetailsGrid({case_no:"115000120",client_name:"李小花",start_date:"2026-06-01",end_date:"2026-06-10",actual_start_date:"2026-06-01",actual_end_date:"2026-06-10"})', context));
  const noActualGrid = flatten(vm.runInContext('buildOrderDetailsGrid({case_no:"115000119",client_name:"陳大華",start_date:"2026-05-01",end_date:"2026-05-10",actual_start_date:null,actual_end_date:null})', context));
  const segmentedGrid = flatten(vm.runInContext('buildOrderDetailsGrid({case_no:"SYNTH-SEGMENTED",client_name:"測試客戶",service_days:44,service_hours_per_day:13,service_plan_segments:[{service_days:24,daily_hours:13},{service_days:20,daily_hours:8}],total_service_hours:472})', context));
  const scalarGrid = flatten(vm.runInContext('buildOrderDetailsGrid({case_no:"SYNTH-SCALAR",client_name:"測試客戶",service_days:12,service_hours_per_day:4})', context));
  process.stdout.write(JSON.stringify({ liffInitCalls, requests, actualSummary, fallbackSummary, diffGrid, sameGrid, noActualGrid, segmentedGrid, scalarGrid }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(source))
    proc = subprocess.run(["node"], input=harness, text=True, encoding="utf-8", capture_output=True, timeout=10, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["liffInitCalls"] == 0
    assert out["requests"] == [
        {
            "url": "/api/v1/line/admin/staff-liff-preview/42/orders?keyword=&closure_filter=open",
            "auth": "Bearer adm-tok-orders",
        }
    ]
    assert out["actualSummary"] == "2026-04-03 至 2026-04-17"
    assert out["fallbackSummary"] == "2026-05-01 至 2026-05-10"
    assert "服務期間|2026-04-03 至 2026-04-17" in out["diffGrid"]
    assert "原預定期間|2026-04-01 至 2026-04-15" in out["diffGrid"]
    assert "服務期間|2026-06-01 至 2026-06-10" in out["sameGrid"]
    assert "原預定期間" not in out["sameGrid"]
    assert "服務期間|2026-05-01 至 2026-05-10" in out["noActualGrid"]
    assert "原預定期間" not in out["noActualGrid"]
    assert "每日時數|24 天 × 13 小時 + 20 天 × 8 小時" in out["segmentedGrid"]
    assert "約定總時數|472 小時" in out["segmentedGrid"]
    assert "每日時數|13" not in out["segmentedGrid"]
    assert "每日時數|4" in out["scalarGrid"]
    assert "約定總時數" not in out["scalarGrid"]


def test_static_staff_payout_admin_preview_ignores_foreign_origin_and_loads_with_token() -> None:
    source = (ROOT / "line/static/staff_payout.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    harness = r"""
const vm = require('node:vm');
const elements = new Map();
const makeEl = (id = '') => ({
  id, value: '', textContent: '', disabled: false, hidden: false, className: '', style: {},
  children: [], addEventListener() {},
  append(...nodes) { this.children.push(...nodes); },
  appendChild(node) { this.children.push(node); return node; },
  prepend(node) { this.children.unshift(node); },
  replaceChildren(...nodes) { this.children = [...nodes]; },
});
const get = id => {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
};
const mainEl = makeEl('main');
const listeners = {};
const requests = [];
let liffInitCalls = 0;

const context = vm.createContext({
  URL, URLSearchParams, Intl, Date, Number, Object, Array, Promise, JSON,
  location: { search: '?admin_preview=1&staff_id=42', origin: 'https://union.example.test' },
  document: {
    body: mainEl,
    getElementById: get,
    querySelector: sel => (sel === 'main' ? mainEl : null),
    createElement: tag => makeEl(tag),
  },
  window: {
    location: { origin: 'https://union.example.test' },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    parent: { postMessage() {} },
  },
  liff: { init() { liffInitCalls++; } },
  fetch: async (url, init = {}) => {
    requests.push({ url, auth: init.headers?.Authorization || '' });
    return {
      ok: true,
      json: async () => ({
        success: true,
        data: { staff_id: 42, staff_name: '林敏真', year: 2026, month: 4, items: [], unscheduled_items: [] },
      }),
    };
  },
});

vm.runInContext(SOURCE, context);
(async () => {
  await Promise.resolve();
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://evil.example', data: { type: 'union:staff-liff-preview-auth', token: 'evil' } });
  }
  const beforeCount = requests.length;
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://union.example.test', data: { type: 'union:staff-liff-preview-auth', token: 'adm-tok-payout' } });
  }
  process.stdout.write(JSON.stringify({ liffInitCalls, beforeCount, requests }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(source))
    proc = subprocess.run(["node"], input=harness, text=True, encoding="utf-8", capture_output=True, timeout=10, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["liffInitCalls"] == 0
    assert out["beforeCount"] == 0
    assert len(out["requests"]) == 1
    assert out["requests"][0]["url"].startswith("/api/v1/line/admin/staff-liff-preview/42/payouts?year=")
    assert out["requests"][0]["auth"] == "Bearer adm-tok-payout"


def test_preview_staff_profile_returns_readonly_payload_and_handles_missing_redis(monkeypatch) -> None:
    client = _make_preview_client(monkeypatch)
    res = client.get("/api/v1/line/admin/staff-liff-preview/42/profile")
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-store"
    data = res.json()["data"]
    assert data["profile"]["phone"] == "0911111111"
    assert data["profile"]["city"] == "新竹市"
    assert data["bank"] == {"bank_code": "807", "branch_code": "0012", "account_last4": "6789"}
    assert "account_no" not in data["bank"]
    assert data["relations"]["holiday_availability"] == [{"value": "國定假日可接案"}]
    assert data["relation_options"]["holiday_availability"] == ["國定假日可接案", "農曆春節可接案"]
    assert data["transportation"] == ["機車"]
    assert data["applications"] == [{"id": 12, "status": "pending", "version": 1}]
    assert "secret" not in data["applications"][0]

    # Write HTTP methods must not be exposed on preview profile endpoint
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/api/v1/line/admin/staff-liff-preview/42/profile").status_code == 405

    # Graceful fallback when Redis staging is unconfigured
    from infrastructure.redis.registration_connection import RegistrationRedisConfigurationError

    def _raise_unconfigured():
        raise RegistrationRedisConfigurationError("missing redis")

    monkeypatch.setattr(line_staff_liff_preview, "staff_profile_change_staging", _raise_unconfigured)
    res_no_redis = client.get("/api/v1/line/admin/staff-liff-preview/42/profile")
    assert res_no_redis.status_code == 200
    assert res_no_redis.json()["data"]["applications"] == []


def test_static_staff_profile_update_admin_preview_readonly_and_holiday_note() -> None:
    html = (ROOT / "line/static/staff_profile_update.html").read_text(encoding="utf-8")
    # Extract the inline <script> block (the second <script> tag after staff_profile_web_photos.js)
    source = html.split("<script>", 1)[1].split("</script>", 1)[0]
    harness = r"""
const vm = require('node:vm');
const elements = new Map();
const makeEl = (id = '', tag = 'div') => {
  const el = {
    id,
    tagName: tag.toUpperCase(),
    type: '',
    value: '',
    checked: false,
    textContent: '',
    disabled: false,
    readOnly: false,
    hidden: false,
    inert: false,
    className: '',
    dataset: {},
    attributes: {},
    children: [],
    listeners: {},
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object' && n.id) elements.set(n.id, n);
        this.children.push(n);
      }
    },
    appendChild(node) { this.append(node); return node; },
    prepend(node) {
      if (node && typeof node === 'object' && node.id) elements.set(node.id, node);
      this.children.unshift(node);
    },
    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    },
    querySelector(sel) {
      if (sel === 'ul') return this.children.find(c => c.tagName === 'UL') || (this.children.push(makeEl('', 'ul')), this.children[this.children.length - 1]);
      return null;
    },
    querySelectorAll(sel) {
      const results = [];
      const wantTags = sel.split(',').map(s => s.trim().toUpperCase());
      const walk = node => {
        if (!node || typeof node !== 'object') return;
        for (const child of node.children || []) {
          if (child && typeof child === 'object') {
            if (wantTags.includes(child.tagName)) results.push(child);
            walk(child);
          }
        }
      };
      walk(this);
      return results;
    },
    reset() {},
  };
  return el;
};
const get = id => {
  if (!elements.has(id)) {
    const tag = id === 'send' || id === 'submission-recovery' ? 'button'
      : id === 'replace-bank' || id === 'photo-files' ? 'input'
      : id === 'photo-template' ? 'select'
      : id === 'form' ? 'form' : 'div';
    elements.set(id, makeEl(id, tag));
  }
  return elements.get(id);
};
const mainEl = makeEl('main', 'main');
const formEl = get('form');
formEl.append(
  get('contact'),
  get('address-fields'),
  get('emergency'),
  get('replace-bank'),
  get('bank-fields'),
  get('preferences'),
  get('photo-template'),
  get('photo-files'),
  get('profile-applications'),
  get('send'),
);
const listeners = {};
const requests = [];
const parentMessages = [];
const storageOps = [];
let liffInitCalls = 0;

const context = vm.createContext({
  URL,
  URLSearchParams,
  Set,
  Map,
  Error,
  Number,
  Object,
  Array,
  String,
  Boolean,
  JSON,
  Promise,
  AbortController,
  setTimeout: () => 1,
  clearTimeout() {},
  crypto: { randomUUID: () => 'uuid-preview-1' },
  location: { search: '?admin_preview=1&staff_id=42', origin: 'https://union.example.test', href: 'https://union.example.test/api/v1/line/identity/studio-preview/staff-profile?admin_preview=1&staff_id=42' },
  sessionStorage: {
    getItem(k) { storageOps.push(['get', k]); return null; },
    setItem(k, v) { storageOps.push(['set', k, v]); },
    removeItem(k) { storageOps.push(['remove', k]); },
  },
  createProfilePhotoForm: () => ({
    load(wp) {
      get('photo-template').disabled = !(wp?.templates?.length);
    },
    async upload() { throw new Error('upload_should_not_be_called'); },
    clear() {},
  }),
  document: {
    body: mainEl,
    getElementById: id => (id === 'adminPreviewBanner' ? mainEl.children.find(c => c.id === id) || null : get(id)),
    querySelector: sel => (sel === 'main' ? mainEl : null),
    querySelectorAll: () => [],
    createElement: tag => makeEl('', tag),
  },
  window: {
    location: { origin: 'https://union.example.test' },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    parent: { postMessage(msg, origin) { parentMessages.push({ msg, origin }); } },
    scrollTo() {},
  },
  liff: { init() { liffInitCalls++; }, login() { liffInitCalls++; } },
  fetch: async (url, init = {}) => {
    requests.push({ url, method: init.method || 'GET', auth: init.headers?.Authorization || '' });
    if (url === '/api/v1/line/admin/staff-liff-preview/42/profile') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          success: true,
          data: {
            profile: {
              phone: '0911111111', tel: '', tel_ext: '', email: 'mei@example.test',
              city: '新竹市', zip_code: '300', address: '東區光復路',
              emergency_contact_name: '林先生', emergency_contact_phone: '0922222222',
            },
            bank: { bank_code: '807', branch_code: '0012', account_last4: '6789' },
            relations: {
              service_regions: [{ value: '東區' }],
              service_periods: [{ value: '8小時(09:00-17:30)' }],
              rest_schedule: [{ value: '週休二日' }],
              baby_types: [{ value: '單胞胎' }],
              holiday_availability: [{ value: '國定假日可接案' }],
            },
            relation_options: {
              holiday_availability: ['國定假日可接案', '農曆春節可接案'],
            },
            transportation: ['機車'],
            web_profile: { templates: [{ item_id: 1, name: '生活照', category: 'photo', version: 1 }], published: [] },
            applications: [{ id: 12, status: 'pending', version: 1 }],
            basis: { profile: 1, bank: 1, relations: 'a'.repeat(64), transportation: 'b'.repeat(64), matching: 1 },
          },
        }),
      };
    }
    throw new Error('Unexpected fetch: ' + url);
  },
});

vm.runInContext(SOURCE, context);
(async () => {
  await Promise.resolve();
  // Cross-origin message must be ignored
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://evil.example', data: { type: 'union:staff-liff-preview-auth', token: 'evil-tok' } });
  }
  const requestsAfterEvil = requests.length;
  // Same-origin auth message loads read-only profile
  for (const fn of listeners.message || []) {
    await fn({ origin: 'https://union.example.test', data: { type: 'union:staff-liff-preview-auth', token: 'adm-tok-profile' } });
  }

  // Try clicking a holiday chip: aria-pressed must remain unchanged
  const holidayGroup = get('group-holiday_availability');
  const holidayChips = get('chips-holiday_availability').children;
  const firstChip = holidayChips[0];
  const beforePressed = firstChip.getAttribute('aria-pressed');
  if (typeof firstChip.onclick === 'function') firstChip.onclick();
  const afterPressed = firstChip.getAttribute('aria-pressed');

  // Check double-pay note text under holiday_availability group
  const holidayNoteTexts = holidayGroup.children.filter(c => c.className === 'help').map(c => c.textContent);

  // Try submitting form: must not call fetch
  for (const fn of formEl.listeners.submit || []) {
    await fn({ preventDefault() {} });
  }
  // Try programmatic write via request(): must throw admin_preview_readonly
  let writeThrew = false;
  try {
    await vm.runInContext('request("submit", {})', context);
  } catch (e) {
    writeThrew = e.code === 'admin_preview_readonly';
  }

  process.stdout.write(JSON.stringify({
    liffInitCalls,
    storageOps,
    parentMessages,
    requestsAfterEvil,
    requests,
    writeThrew,
    bannerText: mainEl.children[0]?.textContent || '',
    phoneValue: get('phone').value,
    phoneDisabled: get('phone').disabled,
    replaceBankDisabled: get('replace-bank').disabled,
    photoTemplateDisabled: get('photo-template').disabled,
    sendDisabled: get('send').disabled,
    firstChipDisabled: firstChip.disabled,
    beforePressed,
    afterPressed,
    holidayNoteTexts,
  }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(source))
    proc = subprocess.run(["node"], input=harness, text=True, encoding="utf-8", capture_output=True, timeout=10, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["liffInitCalls"] == 0
    assert out["storageOps"] == []
    assert out["requestsAfterEvil"] == 0
    assert out["parentMessages"] == [
        {"msg": {"type": "union:staff-liff-preview-ready", "staff_id": 42}, "origin": "https://union.example.test"}
    ]
    assert out["requests"] == [
        {
            "url": "/api/v1/line/admin/staff-liff-preview/42/profile",
            "method": "GET",
            "auth": "Bearer adm-tok-profile",
        }
    ]
    assert out["writeThrew"] is True
    assert out["bannerText"] == "管理員唯讀預覽模式（月嫂 #42）— 僅供除錯檢視，已停用所有送出與修改動作"
    assert out["phoneValue"] == "0911111111"
    assert out["phoneDisabled"] is True
    assert out["replaceBankDisabled"] is True
    assert out["photoTemplateDisabled"] is True
    assert out["sendDisabled"] is True
    assert out["firstChipDisabled"] is True
    assert out["beforePressed"] == "true"
    assert out["afterPressed"] == "true"
    assert "僅春節（小年夜至初三）、端午節及中秋節為雙薪。" in out["holidayNoteTexts"]
