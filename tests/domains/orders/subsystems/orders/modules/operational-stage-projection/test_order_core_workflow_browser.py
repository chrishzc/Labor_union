"""Exercise a persisted recommendation through the real workbench and API."""

from datetime import date, timedelta
from io import BytesIO
import json
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import pytest


_BASE_URL = os.getenv("LABOR_UNION_ORDER_SMOKE_URL", "")
_CASE_NO = "DSV1-CASE-0001"
_CASE_PATH = f"/api/v1/orders/{_CASE_NO}"
_PLAN_PATH = f"{_CASE_PATH}/matching-plans"
_ACTIVE_PATH = f"{_PLAN_PATH}/active"
_RETRY_SELECTOR = '[data-control-id="orders.multi-plan-creation.readback"]'
_PROFILE_PATH = f"/api/v1/admin/registries/clients/{_CASE_NO}/profile"
_PRINT_PATH = f"{_CASE_PATH}/contract-signing/client/print"


def _payload(response, operation):
    assert response.status == 200, f"{operation} returned HTTP {response.status}"
    return response.json()["data"]


def _import_caregivers(api, origin, headers):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Synthetic only"
    sheet.append([
        "查詢序號", "報名時間", "IP位址", "姓名", "銀行帳號", "銀行代3碼+分行代號4碼",
        "身分證字號", "行動電話", "EMAIL", "出生年", "月", "日",
    ])
    names = []
    for index in range(2):
        nonce = uuid4().hex[:8]
        name = f"測試多月嫂{nonce}"
        names.append(name)
        digits = [1] + [int(value, 16) % 10 for value in nonce[:7]]
        # Z has prefix weight 30 in the workbook's identity validation.
        weighted = 30 + sum(value * weight for value, weight in zip(digits, range(8, 0, -1)))
        fixture_identity = "Z" + "".join(map(str, digits)) + str((-weighted) % 10)
        sheet.append([
            f"QA-{nonce}", "2026-11-21", "", name, "", "", fixture_identity,
            f"090000000{index}", f"{nonce}@example.com", 1990, 1, 2,
        ])
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()

    upload = {"workbook": {
        "name": "synthetic-multi-staff.xlsx",
        "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "buffer": buffer.getvalue(),
    }}
    path = f"{origin}/api/v1/case-import/staff-historical/workbooks"
    preview = _payload(api.post(f"{path}/preview", headers=headers, multipart=upload), "caregiver preview")
    receipt = _payload(api.post(f"{path}/apply", headers={
        **headers,
        "X-Preview-Fingerprint": preview["preview_fingerprint"],
        "Idempotency-Key": f"qa-order-smoke-{uuid4().hex}",
        "X-Correlation-ID": uuid4().hex,
    }, multipart=upload), "caregiver apply")
    assert receipt["created_count"] == 2
    return names


def _confirm_dates(api, origin, headers):
    case = _payload(api.get(f"{origin}{_CASE_PATH}", headers=headers), "synthetic case")
    start = date.fromisoformat(case["start_date"])
    service_days = case["service_days"]
    assert service_days >= 2
    dates = [(start + timedelta(days=offset)).isoformat() for offset in range(service_days)]
    url = f"{origin}{_CASE_PATH}/service-dates"
    preview = _payload(api.post(f"{url}/preview", headers=headers, data={"service_dates": dates}), "dates preview")
    _payload(api.post(f"{url}/apply", headers={**headers, "Idempotency-Key": f"qa-dates-{uuid4().hex}"}, data={
        "service_dates": dates,
        "expected_order_version": preview["order_version"],
        "expected_scheduling_version": preview["scheduling_version"],
        "preview_fingerprint": preview["preview_fingerprint"],
        "reason": "isolated synthetic dates for order smoke",
    }), "dates apply")
    return dates


def _fill_segments(panel, caregivers, dates, expect):
    split = (len(dates) + 1) // 2
    boundaries = ((dates[0], dates[split - 1]), (dates[split], dates[-1]))
    expected = []
    for segment, (name, (start, end)) in enumerate(zip(caregivers, boundaries), 1):
        caregiver = panel.get_by_label(f"第 {segment} 段月嫂", exact=True)
        option = caregiver.locator("option").filter(has_text=name)
        expect(option).to_have_count(1)
        staff_id = option.get_attribute("value")
        caregiver.select_option(value=staff_id)
        panel.get_by_label(f"第 {segment} 段服務開始日").fill(start)
        panel.get_by_label(f"第 {segment} 段服務結束日").fill(end)
        expected.append((segment, int(staff_id), start, end))
    return expected


def _segments(payload):
    return [
        (segment["segment_order"], segment["staff_id"], segment["assigned_start_date"], segment["assigned_end_date"])
        for segment in payload["segments"]
    ]


@pytest.mark.skipif(not _BASE_URL, reason="requires a fresh isolated LABOR_UNION_ORDER_SMOKE_URL")
def test_recommendation_readback_retries_without_recreating_the_plan():
    from playwright.sync_api import expect, sync_playwright

    location = urlsplit(_BASE_URL)
    assert location.scheme == "http" and location.hostname in {"localhost", "127.0.0.1", "::1"}
    assert not (location.username or location.password or location.query or location.fragment)
    assert location.path.rstrip("/") in {"", "/admin"}
    assert os.getenv("APP_ENV") == "development" and os.getenv("DB_HOST") in {"127.0.0.1", "localhost"}
    assert re.fullmatch(r"lu_test_dataset_[a-z0-9_]+", os.getenv("DB_DATABASE", ""))
    origin = f"{location.scheme}://{location.netloc}"
    workbench = f"{origin}/admin/#order-workbench-v2?case={_CASE_NO}"
    creates = 0
    interrupted = False

    def intercept(route):
        nonlocal creates, interrupted
        request = route.request
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != (location.scheme, location.netloc):
            return route.abort()
        if request.method == "POST" and url.path == _PLAN_PATH:
            creates += 1
            return route.continue_()
        if request.method == "GET" and url.path == _ACTIVE_PATH and creates and not interrupted:
            interrupted = True
            return route.fulfill(status=503, json={"detail": "synthetic read failure"})
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return route.continue_()
        if request.method == "POST" and url.path in {
            "/api/v1/admin/auth/refresh", f"{_CASE_PATH}/caregiver-segment-availability/search",
            f"{_PROFILE_PATH}/preview", f"{_PROFILE_PATH}/apply",
        }:
            return route.continue_()
        return route.abort()

    def active_read(response):
        return response.request.method == "GET" and urlsplit(response.url).path == _ACTIVE_PATH

    with sync_playwright() as playwright:
        chrome = os.getenv("LABOR_UNION_BROWSER_EXECUTABLE")
        browser = playwright.chromium.launch(executable_path=chrome or None)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 960}, service_workers="block")
            api = context.request
            session = _payload(api.post(f"{origin}/api/v1/admin/auth/development-session"), "development session")
            headers = {"Authorization": f"Bearer {session['access_token']}"}
            assert api.get(f"{origin}{_ACTIVE_PATH}", headers=headers).status == 404, "requires a fresh synthetic case"
            caregivers = _import_caregivers(api, origin, headers)
            dates = _confirm_dates(api, origin, headers)

            context.add_init_script(f"""(() => {{
                if (location.origin !== {json.dumps(origin)}) return;
                const session = {json.dumps(session)};
                if (!sessionStorage.getItem('union_admin_session_token')) {{
                    sessionStorage.setItem('union_admin_session_token', session.access_token);
                    sessionStorage.setItem('union_admin_session_user', JSON.stringify(session.admin));
                }}
            }})()""")
            context.route("**/*", intercept)
            page = context.new_page()
            page.goto(workbench, wait_until="domcontentloaded")
            expect(page.get_by_role("heading", name="案件處理", exact=True)).to_be_visible(timeout=20_000)
            work_steps = page.get_by_role("complementary", name="案件辦理事項")
            work_steps.get_by_role("button", name=re.compile("尋找月嫂與詢問意願")).click(timeout=20_000)
            candidates = page.get_by_role("region", name=f"案件 {_CASE_NO} 候選聯絡狀態", exact=True)
            expect(candidates.get_by_text("尚未加入候選月嫂", exact=True)).to_be_visible(timeout=16_000)
            matching_modes = page.get_by_role("navigation", name="尋找月嫂方式", exact=True)
            multi_mode = matching_modes.get_by_role("button", name="多月嫂分段", exact=True)
            multi_mode.click(timeout=15_000)
            expect(multi_mode).to_have_attribute("aria-pressed", "true", timeout=10_000)
            panel = page.get_by_role("region", name=f"案件 {_CASE_NO} 多月嫂分段方案", exact=True)
            expect(panel.get_by_label("第 1 段月嫂", exact=True)).to_be_enabled(timeout=16_000)
            expected_segments = _fill_segments(panel, caregivers, dates, expect)
            save = panel.get_by_role("button", name=re.compile("儲存.*段服務安排"))
            with page.expect_response(lambda response: active_read(response) and response.status == 503, timeout=25_000):
                with page.expect_response(lambda response: response.request.method == "POST" and urlsplit(response.url).path == _PLAN_PATH) as sent:
                    save.click(timeout=15_000)

            receipt = _payload(sent.value, "matching plan creation")
            plan_id = receipt["plan_id"]
            assert receipt["case_no"] == _CASE_NO and receipt["status"] == "proposed"
            assert _segments(receipt) == expected_segments
            retry = page.locator(_RETRY_SELECTOR)
            with page.expect_response(lambda response: active_read(response) and response.status == 200) as recovered:
                retry.click(timeout=10_000)
            assert _payload(recovered.value, "retried readback")["plan"]["id"] == plan_id
            expect(retry).to_have_count(0)

            page.reload(wait_until="domcontentloaded")
            page.get_by_role("button", name=re.compile("推薦月嫂給客戶確認")).first.click(timeout=15_000)
            expect(page.get_by_role("heading", name=re.compile("推薦方案.*多月嫂分段"))).to_be_visible(timeout=15_000)

            readback = _payload(api.get(f"{origin}{_ACTIVE_PATH}", headers=headers), "persisted matching plan")
            assert readback["plan"]["id"] == plan_id
            assert readback["plan"]["status"] == "proposed"
            assert _segments(readback) == expected_segments
            contact = _payload(api.get(f"{origin}{_PLAN_PATH}/{plan_id}/contact-state", headers=headers), "contact state")
            assert contact["customer_confirmation_task_id"] is None

            # Use the original Step 5 editor, persisted profile and original
            # unsigned print endpoint; never send a customer confirmation.
            note = page.get_by_label("契約備註", exact=True)
            marker_a, marker_b = (
                f"Step5-F41-{label}-{uuid4().hex[:8]}" for label in ("A", "B")
            )

            def assert_print(included, excluded=()):
                print_page = context.new_page()
                try:
                    print_page.set_extra_http_headers(headers)
                    printed = print_page.goto(f"{origin}{_PRINT_PATH}", wait_until="domcontentloaded")
                    assert printed is not None and printed.status == 200, (
                        f"unsigned client print returned {printed.status if printed else 'no response'}"
                    )
                    assert printed.headers.get("cache-control") == "no-store"
                    body = print_page.locator("body")
                    for marker in included:
                        expect(body).to_contain_text(marker)
                    for marker in excluded:
                        expect(body).not_to_contain_text(marker)
                    assert print_page.pdf(format="A4").startswith(b"%PDF")
                finally:
                    print_page.close()

            for marker, excluded in ((marker_a, ()), (marker_b, (marker_a,))):
                expect(note).to_be_editable(timeout=15_000)
                note.fill(marker)
                page.get_by_role("button", name="保存契約備註", exact=True).click()
                expect(page.get_by_text("契約備註已保存並重新載入。", exact=True)).to_be_visible()
                page.reload(wait_until="domcontentloaded")
                page.get_by_role("button", name=re.compile("推薦月嫂給客戶確認")).first.click(timeout=15_000)
                expect(note).to_have_value(marker, timeout=15_000)
                assert_print((marker,), excluded)

            page.get_by_role("button", name="清除契約備註", exact=True).click()
            expect(page.get_by_text("契約備註已清除並重新載入。", exact=True)).to_be_visible()
            page.reload(wait_until="domcontentloaded")
            page.get_by_role("button", name=re.compile("推薦月嫂給客戶確認")).first.click(timeout=15_000)
            expect(note).to_have_value("", timeout=15_000)
            assert_print((), (marker_a, marker_b))
            refreshed_contact = _payload(
                api.get(f"{origin}{_PLAN_PATH}/{plan_id}/contact-state", headers=headers),
                "contact state after note edits",
            )
            assert refreshed_contact["customer_confirmation_task_id"] is None
            assert creates == 1

            timeline = _payload(api.get(f"{origin}/api/orders/core-stage-timelines", headers=headers,
                                       params={"case_no_search": _CASE_NO}), "workbench core stages")
            item, = timeline["items"]
            assert item["case_no"] == _CASE_NO and item["branch_type"] == "normal"
            assert [stage["ordinal"] for stage in item["core_stages"]] == list(range(1, 14))
            recommendation = item["core_stages"][4]
            assert recommendation["code"] == "formal_recommendation"
            assert recommendation["status"] != "completed"
        finally:
            browser.close()
