from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import Redis

from api.routes import notification_tasks, staff_profile_change as route
from domains.staff.retirement import StaffLifecycleState
from infrastructure.redis.staff_profile_change_staging import StaffProfileChangeStaging
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, ExpectedVersion
from subsystems.staff.profile_change_approval import VersionedChange


def test_liff_submission_and_review_with_disposable_redis(monkeypatch):
    port = os.getenv("STAFF_PROFILE_CHANGE_TEST_REDIS_PORT")
    if port is None:
        pytest.skip("requires a disposable Redis bound to localhost")
    assert int(port) != 6379
    redis = Redis(host="127.0.0.1", port=int(port), decode_responses=True, socket_connect_timeout=2)
    assert redis.ping()
    staging = StaffProfileChangeStaging(redis)
    basis = {"profile": 0, "bank": 0, "relations": "a" * 64, "transportation": "b" * 64, "matching": 0}
    writes = []
    actor = ActorContext("admin:fixture")
    synthetic_account = "0123456789"

    class Application:
        def form(self, staff_id):
            assert staff_id == 7
            return {"basis": basis}

        def prepare(self, staff_id, proposed, expected):
            assert staff_id == 7 and expected == basis
            contact = VersionedChange(proposed["profile"], ExpectedVersion(0), PreviewFingerprint("c" * 64))
            bank = VersionedChange(
                {**proposed["bank"], "operation": "replace", "account_id": 3},
                ExpectedVersion(0), PreviewFingerprint("d" * 64),
            )
            return {"profile": asdict(contact), "bank": asdict(bank)}, {
                "bank": {"before": {"account_last4": "0000"}, "after": {"account_last4": "6789"}},
            }

        def apply(self, change, operation, actor, reason):
            assert change.staff_id == 7
            assert change.bank.proposed["account_no"] == synthetic_account
            assert change.profile.proposed["phone"] == "0900000000"
            writes.append((operation, actor.actor_id))

    @contextmanager
    def application():
        def load(staff_id, *, lock):
            assert staff_id == 7 and not lock
            return SimpleNamespace(state=StaffLifecycleState.ACTIVE)

        yield Application(), SimpleNamespace(load=load)

    monkeypatch.setattr(route, "staff_profile_change_application", application)
    monkeypatch.setattr(route, "staff_profile_change_staging", lambda: staging)
    monkeypatch.setattr(route, "_bound_staff_id", lambda body: 8 if body.line_id_token == "other-staff" else 7)
    monkeypatch.setattr(route, "admin_actor_context", lambda principal: actor)
    monkeypatch.setattr(notification_tasks, "admin_actor_context", lambda principal: actor)
    monkeypatch.setattr(notification_tasks, "staff_profile_change_staging", lambda: staging)
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.require_registry_writer] = lambda: object()
    with TestClient(app) as client:
        intake = "/api/v1/line/staff-self-service/profile-change"
        assert client.post(f"{intake}/query", json={}).json()["data"]["basis"] == basis
        payload = {
            "submission_id": str(uuid4()), "basis": basis, "profile": {"phone": "0900000000"},
            "bank": {"bank_code": "001", "branch_code": "0001", "account_no": synthetic_account},
        }
        original = {"submission_id": payload["submission_id"]}
        status_url = f"{intake}/submission-status"
        assert client.post(status_url, json=original).json()["data"] == {"status": "not_received"}
        submitted = client.post(f"{intake}/submit", json=payload)
        assert submitted.status_code == 200
        receipt = submitted.json()["data"]
        assert receipt["status"] == "pending" and not writes
        assert set(receipt) == {"id", "status", "version"}
        assert client.post(status_url, json=original).json()["data"] == receipt
        assert client.post(status_url, json={**original, "line_id_token": "other-staff"}).json()["data"] == {"status": "not_received"}
        assert client.post(f"{intake}/submit", json=payload).json()["data"] == receipt
        notice = notification_tasks._read_source(notification_tasks.Source.STAFF_PROFILE, 0, None)
        assert any(item.reference_id == receipt["id"] for item in notice.items)
        assert synthetic_account not in notice.model_dump_json()
        review = f"/api/v1/admin/staff-profile-change-requests/{receipt['id']}"
        assert synthetic_account not in client.get(review).text
        decision = {"version": receipt["version"], "action": "approve"}
        assert client.post(f"{review}/decision", json=decision).json()["data"]["status"] == "approved"
        assert client.post(f"{review}/decision", json=decision).json()["data"]["status"] == "approved"
        assert len(writes) == 1
        assert client.post(status_url, json=original).json()["data"]["status"] == "approved"
        assert "content" not in staging.get(receipt["id"])
        notice = notification_tasks._read_source(notification_tasks.Source.STAFF_PROFILE, 0, None)
        assert all(item.reference_id != receipt["id"] for item in notice.items)
        second = client.post(f"{intake}/submit", json={**payload, "submission_id": str(uuid4())}).json()["data"]
        rejected = client.post(f"/api/v1/admin/staff-profile-change-requests/{second['id']}/decision",
                               json={"version": second["version"], "action": "reject"})
        assert rejected.json()["data"]["status"] == "rejected"
        assert "content" not in staging.get(second["id"])
        assert len(writes) == 1
    redis.close()


def test_query_form_translates_missing_redis_configuration_to_typed_503(monkeypatch):
    from api.exception_handlers import install_typed_error_handlers
    from infrastructure.redis.registration_connection import RegistrationRedisConfigurationError

    @contextmanager
    def application():
        yield (
            SimpleNamespace(form=lambda staff_id: {"basis": {"version": 1}}),
            SimpleNamespace(load=lambda staff_id, lock=False: SimpleNamespace(state=StaffLifecycleState.ACTIVE)),
        )

    def missing_staging():
        raise RegistrationRedisConfigurationError("missing registration redis password")

    monkeypatch.setattr(route, "staff_profile_change_application", application)
    monkeypatch.setattr(route, "staff_profile_change_staging", missing_staging)
    monkeypatch.setattr(route, "_bound_staff_id", lambda body: 7)
    app = FastAPI()
    install_typed_error_handlers(app)
    app.include_router(route.router)
    with TestClient(app) as client:
        for path, body in (("query", {}), ("submission-status", {"submission_id": str(uuid4())})):
            response = client.post(f"/api/v1/line/staff-self-service/profile-change/{path}", json=body)
            assert response.status_code == 503
            assert response.json()["detail"]["error"]["code"] == "staff_profile_change_unavailable"



@pytest.mark.parametrize("scenario", ["receipt-lost", "not-received", "known-conflict", "lost-reopen", "absent-reopen"])
def test_liff_submission_recovery_in_browser(scenario):
    from playwright.sync_api import expect, sync_playwright

    from api.routes.line_identity import page_router

    app = FastAPI()
    app.include_router(page_router)
    origin = "https://staff-profile-receipt.example.test"
    root = next(path for path in Path(__file__).resolve().parents if (path / "line" / "static").is_dir())
    photo_script = (root / "line/static/staff_profile_web_photos.js").read_text(encoding="utf-8")
    prefix = "/api/v1/line/staff-self-service/profile-change"
    form_data = {
        "basis": {"profile": 0, "bank": 0, "relations": "a" * 64, "transportation": "b" * 64, "matching": 0},
        "profile": {"phone": "0900000000"}, "relations": {},
    }
    receipt = {"id": 17, "status": "pending", "version": 1}
    submissions = []
    statuses = []

    with TestClient(app) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()

        def handle(request):
            url = request.request.url
            if url == f"{origin}/line-staff-profile-update":
                document = client.get("/line-staff-profile-update")
                request.fulfill(status=document.status_code, body=document.text, content_type="text/html; charset=utf-8")
            elif url.endswith("/sdk.js"):
                request.fulfill(content_type="text/javascript", body=(
                    'window.liff = {init: async () => {}, isLoggedIn: () => true, getIDToken: () => "fixture-token"};'
                ))
            elif url == f"{origin}/static/staff_profile_web_photos.js":
                request.fulfill(content_type="text/javascript", body=photo_script)
            elif url == f"{origin}/api/v1/line/identity/runtime-config":
                request.fulfill(json={"data": {"liff_id": "fixture"}})
            elif url == f"{origin}{prefix}/query":
                request.fulfill(json={"data": form_data})
            elif url == f"{origin}{prefix}/submit":
                submissions.append(request.request.post_data_json)
                if len(submissions) > 1:
                    request.fulfill(json={"data": receipt})
                elif scenario == "known-conflict":
                    request.fulfill(status=409, json={"detail": {"error": {"code": "staff_profile_change_stale"}}})
                elif scenario == "not-received":
                    request.fulfill(json={"data": {**receipt, "id": 0}})
                else:
                    request.abort()
            elif url == f"{origin}{prefix}/submission-status":
                statuses.append(request.request.post_data_json)
                if scenario == "not-received" and len(statuses) == 1:
                    request.fulfill(status=503, json={"detail": {"error": {"code": "staff_profile_change_unavailable"}}})
                elif scenario in {"known-conflict", "not-received"} or (
                    scenario == "absent-reopen" and len(statuses) == 1
                ):
                    request.fulfill(json={"data": {"status": "not_received"}})
                else:
                    request.fulfill(json={"data": receipt})
            else:
                request.abort()

        page.route("**/*", handle)
        page.goto(f"{origin}/line-staff-profile-update")
        phone = page.locator("#phone")
        recovery = page.locator("#submission-recovery")
        status = page.locator("#status")
        phone.fill("0911111111")
        page.locator("#send").click()
        expect(recovery).to_be_visible()
        expect(page.locator("#send")).to_be_disabled()
        expect(phone).to_have_value("0911111111")
        assert len(submissions) == 1
        submission_id = submissions[0]["submission_id"]
        saved = page.evaluate("Object.values(sessionStorage)")
        assert saved and set(saved) == {submission_id}

        if scenario in {"lost-reopen", "absent-reopen"}:
            page.reload()
        else:
            expect(recovery).to_have_text("查詢原申請" if scenario == "known-conflict" else "確認送出結果")
            recovery.click()

        if scenario == "not-received":
            expect(status).to_contain_text("還不知道工會有沒有收到")
            expect(recovery).to_be_enabled()
            assert len(submissions) == 1
            recovery.click()

        if scenario == "absent-reopen":
            expect(status).to_contain_text("這頁也沒有剛才填的資料")
            expect(page.locator("#form")).to_be_hidden()
            expect(page.locator("#send")).to_be_disabled()
            expect(recovery).to_have_text("查詢原申請")
            expect(recovery).to_be_enabled()
            assert len(submissions) == 1
            assert page.evaluate("Object.values(sessionStorage)") == [submission_id]
            recovery.click()

        if scenario == "known-conflict":
            expect(status).to_contain_text("本次申請未送出")
            expect(recovery).to_be_hidden()
            expect(page.locator("#send")).to_be_disabled()
            page.reload()
            expect(status).to_contain_text("本次申請未送出")
            expect(page.locator("#form")).to_be_hidden()
        else:
            expect(status).to_have_text("申請 #17，待工會審核。重新開啟此頁後，可在「我的申請紀錄」查看進度。")
            expect(page.locator("#form")).to_be_hidden()
            assert page.evaluate("Object.values(sessionStorage)") == []

        assert len(submissions) == (2 if scenario == "not-received" else 1)
        assert all(submission == submissions[0] for submission in submissions)
        assert statuses == [{"line_id_token": "fixture-token", "submission_id": submission_id}] * (
            2 if scenario in {"known-conflict", "not-received", "absent-reopen"} else 1
        )
        browser.close()


def test_review_detail_includes_staff_union_no_and_name(monkeypatch):
    closed = []
    record = {
        "id": 3,
        "staff_id": 2,
        "status": "pending",
        "version": 1,
        "review": {"bank": {"before": {"account_last4": "0001"}, "after": {"account_last4": "0002"}}},
    }
    monkeypatch.setattr(
        route,
        "staff_profile_change_staging",
        lambda: SimpleNamespace(get=lambda app_id, include_content=False: record if app_id == 3 else None),
    )

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, sql, params):
            assert params == (2,)

        def fetchone(self):
            return {"union_no": " E002 ", "name": " 林美玲 "}

    monkeypatch.setattr(
        route,
        "get_connection",
        lambda: SimpleNamespace(cursor=lambda: _Cursor(), close=lambda: closed.append(True)),
    )
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.require_registry_writer] = lambda: object()

    with TestClient(app) as client:
        res = client.get("/api/v1/admin/staff-profile-change-requests/3")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["staff_union_no"] == "E002"
        assert data["staff_name"] == "林美玲"
        assert closed == [True]

        monkeypatch.setattr(route, "get_connection", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
        fallback = client.get("/api/v1/admin/staff-profile-change-requests/3").json()["data"]
        assert fallback["staff_union_no"] is None
        assert fallback["staff_name"] is None


@pytest.mark.parametrize(("code", "message"), [
    ("staff_profile_change_empty", "沒有可送出的異動項目"),
    ("staff_profile_email_invalid", "電子郵件格式不正確"),
    ("staff_profile_value_too_long", "填寫的資料超過欄位長度限制"),
    ("staff_case_preference_time_invalid", "服務時段的開始或結束時間格式不正確"),
    ("staff_case_preference_time_duration_mismatch", "服務時段與開始、結束時間不一致"),
    ("staff_case_preference_time_required", "請選擇偏好服務開始時間"),
    ("staff_case_preference_detail_not_editable", "既有服務偏好的備註無法在此修改"),
    ("staff_case_preference_option_invalid", "服務偏好包含不支援的選項"),
    ("staff_case_preference_relation_duplicate", "服務偏好有重複的選項"),
    ("staff_profile_change_bank_replacement_required", "請使用收款帳號更換功能"),
    ("synthetic-private-value", "請核對異動欄位與格式"),
])
def test_profile_change_validation_error_has_safe_code_and_log(code, message, caplog):
    from fastapi import HTTPException

    safe_code = "staff_profile_change_invalid" if code == "synthetic-private-value" else code
    from domains.staff.profile import StaffProfileValidationError

    with pytest.raises(HTTPException) as raised, route._translate_errors():
        if code in {"staff_profile_email_invalid", "staff_profile_value_too_long"}:
            raise StaffProfileValidationError(code, "email")
        raise ValueError(code)
    assert raised.value.status_code == 422
    detail = raised.value.detail["error"]
    assert detail["code"] == safe_code
    assert message in detail["message"]
    assert safe_code in caplog.text
    assert "synthetic-private-value" not in caplog.text


def test_profile_change_error_does_not_log_unrecognized_field(caplog):
    from fastapi import HTTPException
    from domains.staff.profile import StaffProfileValidationError

    with pytest.raises(HTTPException), route._translate_errors():
        raise StaffProfileValidationError("staff_profile_value_too_long", "synthetic-private-field")
    assert "staff_profile_value_too_long" in caplog.text
    assert "synthetic-private-field" not in caplog.text


@pytest.mark.parametrize("edit", [
    "phone", "email", "address", "photo", "relation", "transportation", "period-without-time",
    "period-with-time", "period-reverted", "native-422", "bank-code-invalid", "bank-account-invalid", "empty",
])
def test_liff_only_submits_changed_preferences_in_browser(monkeypatch, edit):
    from base64 import b64decode
    from playwright.sync_api import expect, sync_playwright
    from api.routes.line_identity import page_router
    from domains.staff.case_preference_manual import RELATION_KEYS, RELATION_OPTIONS
    from subsystems.staff.case_preference_manual_workflow import StaffCasePreferenceManualWorkflow
    from subsystems.staff.profile_change_approval import StaffProfileChangeApproval

    root = next(path for path in Path(__file__).resolve().parents if (path / "line" / "static").is_dir())
    photo_script = (root / "line/static/staff_profile_web_photos.js").read_text(encoding="utf-8")
    origin = "https://staff-profile-edits.example.test"
    prefix = "/api/v1/line/staff-self-service/profile-change"
    basis = {"profile": 0, "bank": 0, "relations": "a" * 64, "transportation": "b" * 64, "matching": 0}
    form_data = {
        "basis": basis,
        "profile": {"phone": " 0900000000 ", "email": " before@example.test ", "address": " 舊地址 "},
        "relations": {
            "service_regions": [{"value": "北區", "detail": "舊備註"}, {"value": "東區", "detail": None}],
            "rest_schedule": [{"value": "週休二日"}, {"value": "週休一日"}],
            "baby_types": [{"value": "雙胞胎"}, {"value": "單胞胎"}],
            "holiday_availability": [{"value": "農曆春節"}, {"value": "國定假日"}],
            "service_periods": [{"value": "8小時"}, {"value": "4小時"}],
        },
        "transportation": ["自用小客車", "機車"],
        "web_profile": {"templates": [{"item_id": 1, "version": 1, "name": "測試照片", "category": "photo"}]},
    }
    if edit in {"email", "address"}:
        # Asymmetric legacy windows must not be expanded into a Cartesian product in unrelated edits.
        form_data["relations"]["service_periods"] = [
            {"value": "8小時(08:00-16:30)", "detail": "既有備註"},
            {"value": "4小時(09:00-13:00)"},
        ]
    submissions = []
    prepared = []
    file_id = "cf_" + "a" * 32
    receipt = {"id": 17, "status": "pending", "version": 1}
    relation_repository = SimpleNamespace(
        staff_exists=lambda staff_id: staff_id == 7,
        load_relations=lambda staff_id, for_update: {
            key: form_data["relations"].get(key, []) for key in RELATION_KEYS
        },
    )
    relation_workflow = StaffCasePreferenceManualWorkflow(relation_repository, None)
    basis["relations"] = relation_workflow.query(7).snapshot_fingerprint.value
    approval = StaffProfileChangeApproval(None, None, None, relation_workflow, None, None)

    @contextmanager
    def application():
        def prepare(staff_id, proposed, expected):
            assert staff_id == 7 and expected == basis
            if proposed.get("relations"):
                # Use the real approval prepare and owner preview; only persistence is replaced.
                content, review = approval.prepare(staff_id, {"relations": proposed["relations"]}, expected)
                assert "relations" in content and "relations" in review
            prepared.append(proposed)
            return {}, {}
        yield SimpleNamespace(prepare=prepare), SimpleNamespace(
            load=lambda staff_id, lock=False: SimpleNamespace(state=StaffLifecycleState.ACTIVE)
        )

    monkeypatch.setattr(route, "staff_profile_change_application", application)
    monkeypatch.setattr(route, "_bound_staff_id", lambda body: 7)
    monkeypatch.setattr(route, "staff_profile_change_staging", lambda: SimpleNamespace(
        find_submission=lambda *_: None, submit=lambda *_: receipt,
    ))
    app = FastAPI()
    app.include_router(page_router)
    app.include_router(route.router)

    with TestClient(app) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()

        def handle(request):
            url = request.request.url
            if url == f"{origin}/line-staff-profile-update":
                response = client.get("/line-staff-profile-update")
                request.fulfill(status=response.status_code, body=response.text, content_type="text/html; charset=utf-8")
            elif url.endswith("/sdk.js"):
                request.fulfill(content_type="text/javascript", body=(
                    'window.liff = {init: async () => {}, isLoggedIn: () => true, getIDToken: () => "fixture-token"};'
                ))
            elif url == f"{origin}/static/staff_profile_web_photos.js":
                request.fulfill(content_type="text/javascript", body=photo_script)
            elif url == f"{origin}/api/v1/line/identity/runtime-config":
                request.fulfill(json={"data": {"liff_id": "fixture"}})
            elif url == f"{origin}{prefix}/query":
                request.fulfill(json={"data": form_data})
            elif url == f"{origin}{prefix}/photos":
                request.fulfill(json={"data": {"file_id": file_id}})
            elif url == f"{origin}{prefix}/submit":
                payload = request.request.post_data_json
                submissions.append(payload)
                if edit == "native-422" and len(submissions) == 1:
                    # Actual FastAPI/Pydantic request-validation envelope, not a typed domain error.
                    response = client.post(f"{prefix}/submit", json={**payload, "profile": {"phone": "x" * 21}})
                else:
                    response = client.post(f"{prefix}/submit", json=payload)
                request.fulfill(status=response.status_code, json=response.json())
            else:
                request.abort()

        page.route("**/*", handle)
        page.goto(f"{origin}/line-staff-profile-update")
        expect(page.locator("#send")).to_be_enabled()
        options = {
            key: page.locator(f"#chips-{key} .chip-btn").evaluate_all("els => els.map(el => el.dataset.value)")
            for key in ("service_regions", "rest_schedule", "baby_types", "holiday_availability")
        }
        if edit in {"phone", "native-422"}:
            page.locator("#phone").fill("0911111111")
        elif edit == "email":
            page.locator("#email").fill("after@example.test")
        elif edit == "address":
            page.locator("#address").fill("新地址")
        elif edit == "photo":
            page.locator("#photo-template").select_option("1")
            page.locator("#photo-files").set_input_files({"name": "fixture.png", "mimeType": "image/png", "buffer": b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="
            )})
        elif edit == "relation":
            page.locator('#chips-service_regions [data-value="東區"]').click()
            page.locator('#chips-service_regions [data-value="北埔鄉"]').click()
        elif edit == "transportation":
            page.locator('#chips-transportation [data-value="機車"]').click()
        elif edit == "period-without-time":
            page.locator('#chips-service_periods [data-value="4小時"]').click()
        elif edit == "period-reverted":
            period = page.locator('#chips-service_periods [data-value="4小時"]')
            period.click()
            period.click()
            page.locator("#phone").fill("0911111111")
        elif edit == "period-with-time":
            page.locator('#chips-preferred_start_time [data-value="8:00"]').click()
        elif edit.startswith("bank-"):
            page.locator("#replace-bank").check()
            page.locator("#bank_branch_code").fill("123" if edit == "bank-code-invalid" else "1234567")
            page.locator("#account_no").fill("12" if edit == "bank-account-invalid" else "123456")
        page.locator("#send").click()
        if edit in {"period-without-time", "bank-code-invalid", "bank-account-invalid", "empty"}:
            message = {
                "period-without-time": "請先選擇偏好服務開始時間",
                "bank-code-invalid": "請填寫 7 碼數字",
                "bank-account-invalid": "收款帳號須為 6 至 20 碼數字",
                "empty": "目前沒有任何異動內容",
            }[edit]
            expect(page.locator("#submit-status")).to_contain_text(message)
            expect(page.locator("#send")).to_be_enabled()
            assert submissions == prepared == []
            assert page.evaluate("Object.values(sessionStorage)") == []
        elif edit == "native-422":
            expect(page.locator("#submit-status")).to_contain_text("請核對資料後再試")
            expect(page.locator("#send")).to_be_enabled()
            expect(page.locator("#submission-recovery")).to_be_hidden()
            assert page.evaluate("Object.values(sessionStorage)") == []
            assert len(submissions) == 1 and not prepared
            page.locator("#phone").fill("0922222222")
            page.locator("#send").click()
            expect(page.locator("#status")).to_contain_text("申請 #17")
            assert len(submissions) == 2 and len(prepared) == 1
            assert submissions[0]["submission_id"] != submissions[1]["submission_id"]
            assert prepared[0]["profile"] == {"phone": "0922222222"}
        else:
            expect(page.locator("#status")).to_contain_text("申請 #17")
            assert len(submissions) == len(prepared) == 1
            payload = submissions[0]
            if edit != "transportation":
                assert "transportation" not in payload
            if edit in {"phone", "period-reverted"}:
                assert payload["profile"] == {"phone": "0911111111"}
                assert "relations" not in payload
            elif edit == "email":
                assert payload["profile"] == {"email": "after@example.test"}
                assert "relations" not in payload
            elif edit == "address":
                assert payload["profile"] == {"address": "新地址"}
                assert "relations" not in payload
            elif edit == "photo":
                assert payload["web_contents"][0]["original_file_id"] == file_id
                assert "profile" not in payload and "relations" not in payload
            elif edit == "transportation":
                assert payload["transportation"] == ["自用小客車"]
                assert "relations" not in payload
            elif edit == "relation":
                assert payload["relations"] == {"service_regions": [
                    {"value": "北區", "detail": "舊備註"}, {"value": "北埔鄉"},
                ]}
            else:
                assert payload["relations"] == {"service_periods": [
                    {"value": "4小時(08:00-12:00)"}, {"value": "8小時(08:00-16:30)"},
                ]}
        assert options == {key: list(RELATION_OPTIONS[key]) for key in options}
        browser.close()
