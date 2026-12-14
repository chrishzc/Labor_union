"""
File: test_line_liff_entrypoint.py
Description: 驗證 LIFF 身分入口、Rich Menu 導向與月嫂自助服務靜態契約。
"""

from contextlib import closing
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

import pytest
from fastapi import HTTPException

from api.routes import line_identity
from api.schemas.line_identity import LineIdentityFlowValidationRequest
from domains.line.identities import LineUserId
from domains.line.identity_flow import LineIdentityFlowConflict
from api.dependencies import line_worker_operation


ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "requirements.txt").is_file() and (parent / "subsystems").is_dir()
)


class ExpiredFlowApplication:
    def validate_flow(self, *_):
        raise LineIdentityFlowConflict("LINE identity flow has expired")


def test_identity_flow_url_uses_supported_liff_additional_information_format(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LINE_LIFF_ID", "1234567890-AbCdEf")

    url = line_worker_operation._identity_flow_url("admin_binding", "flow with spaces")

    assert url == (
        "https://liff.line.me/1234567890-AbCdEf/"
        "?purpose=admin_binding&flow_id=flow+with+spaces"
    )


def test_identity_page_reads_flow_context_after_liff_initialization() -> None:
    source = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    initialize_source = source.split("async function initialize()", 1)[1]

    initialization = initialize_source.index("await sdk.init")
    context_read = initialize_source.index("readIdentityFlowContext()")

    assert initialization < context_read
    assert "location.assign(`/line-bind?flow_id=${encodeURIComponent(flowId)}`)" in source


def test_identity_page_accepts_both_liff_redirect_paths_without_redirecting() -> None:
    identity_page_paths = {
        route.path
        for route in line_identity.page_router.routes
        if route.endpoint is line_identity.identity_page
    }

    assert identity_page_paths == {"/line-identity", "/line-identity/"}


def test_identity_page_can_recover_flow_context_from_liff_state() -> None:
    source = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")

    assert "function identityFlowParameters()" in source
    assert 'parameters.get("liff.state")' in source
    assert "new URLSearchParams(stateQuery)" in source


def test_identity_page_validates_flow_before_showing_identity_form() -> None:
    source = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    initialize_source = source.split("async function initialize()", 1)[1]

    validation = initialize_source.index("await validateIdentityFlow(purpose)")
    form_display = initialize_source.index("showIdentityEntry(definition, purpose)")

    assert 'fetch("/api/v1/line/identity/flow/validate"' in source
    assert validation < form_display


def test_identity_page_safely_extracts_typed_errors_for_flow_commands() -> None:
    source = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    helper = source.split("function safeIdentityErrorMessage(result, fallback)", 1)[1].split(
        "async function ensureLineIdToken()", 1
    )[0]
    open_flow = source.split("async function openIdentityFlow(purpose)", 1)[1].split(
        "function configureCustomerChoice(definition)", 1
    )[0]
    validate_flow = source.split("async function validateIdentityFlow(purpose)", 1)[1].split(
        "async function initialize()", 1
    )[0]

    assert 'typeof result?.detail === "string" ? result.detail : null' in helper
    assert "result?.detail?.message" in helper
    assert "result?.detail?.error?.message" in helper
    assert "result?.error?.message" in helper
    assert 'candidate => typeof candidate === "string" && candidate.trim()' in helper
    assert "return message ? message.trim() : fallback;" in helper
    assert "JSON.stringify" not in helper
    assert "safeIdentityErrorMessage(result," in open_flow
    assert "safeIdentityErrorMessage(result," in validate_flow


def test_identity_preview_maps_machine_statuses_to_business_labels() -> None:
    source = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    labels_block = source.split("const identityPreviewStatusLabels = {", 1)[1].split("};", 1)[0]
    require_preview = source.split("function requireIdentityPreview(result)", 1)[1].split(
        "async function submitForm", 1
    )[0]

    assert 'authentication_pending: "等待套用時驗證管理員帳號"' in labels_block
    assert 'matched: "已找到可綁定資料"' in labels_block
    assert 'requires_review: "需要工會人員確認"' in labels_block
    assert "Object.hasOwn(identityPreviewStatusLabels, preview.status)" in require_preview
    assert "預覽狀態：" not in source


def test_flow_validation_route_translates_expired_flow_to_http_410(monkeypatch) -> None:
    monkeypatch.setattr(
        line_identity,
        "get_line_identity_application",
        lambda: ExpiredFlowApplication(),
    )
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-staff"))
    payload = LineIdentityFlowValidationRequest(
        flow_id="flow-expired",
        purpose="staff_verification",
        line_id_token="test-token",
    )

    with pytest.raises(HTTPException) as captured:
        line_identity.validate_identity_flow(payload)

    assert captured.value.status_code == 410


def test_gateway_restores_choices_after_cached_browser_back() -> None:
    source = (ROOT / "line/static/gateway.html").read_text(encoding="utf-8")
    script = source.split("<script>", 1)[1].split("</script>", 1)[0]
    runner = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
let restore;
let hasChoices = true;
let renderCount = 0;
const overlay = {style: {display: 'flex'}};
const nodes = {
  loaderOverlay: overlay,
  loaderText: {textContent: 'initializing'},
  actionsContainer: {hasChildNodes: () => hasChoices},
};
const context = vm.createContext({
  URLSearchParams,
  window: {
    location: {search: '', href: '/line-gateway'},
    addEventListener: (name, fn) => { if (name === 'pageshow') restore = fn; },
  },
  document: {getElementById: id => nodes[id]},
});
vm.runInContext(SOURCE, context);
vm.runInContext('renderActions = () => onRender()', context);
context.onRender = () => { renderCount++; };

restore({persisted: true});
assert.equal(overlay.style.display, 'flex');  // Initialization still owns its loading state.
vm.runInContext("navigateTo('/line-bind?entry=existing_case')", context);
assert.equal(nodes.loaderText.textContent, '正在為您跳轉...');
restore({persisted: false});
assert.equal(overlay.style.display, 'flex');
restore({persisted: true});
assert.equal(overlay.style.display, 'none');
assert.equal(renderCount, 0);  // Keep the previously selected branch.

hasChoices = false;
vm.runInContext("navigateTo('/line-bind')", context);
restore({persisted: true});
assert.equal(overlay.style.display, 'none');
assert.equal(renderCount, 1);  // A direct-entry redirect had no rendered choices yet.
""".replace("SOURCE", json.dumps(script))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)


def test_gateway_and_mobile_admin_use_canonical_liff_config_without_url_identity_bypass() -> None:
    gateway = (ROOT / "line" / "static" / "gateway.html").read_text(encoding="utf-8")
    mobile_admin = (ROOT / "line" / "static" / "mobile_admin.html").read_text(encoding="utf-8")

    assert "/api/v1/line/identity/runtime-config" in gateway
    assert "/api/v1/line/identity/runtime-config" in mobile_admin
    assert "/api/line/config" not in gateway
    assert "/api/config/liff/runtime?page=gateway" in gateway
    assert "urlUserId" not in gateway
    assert "?userId=" not in gateway
    assert "/api/line/config" not in mobile_admin


@pytest.mark.parametrize(("path", "shell"), [
    ("/line-identity?target=staff_verification&direct=1", "#form"),
    ("/line-mobile-admin", "#authLoading"),
    ("/line-deposit-payment?case_no=synthetic", "#status"),
    ("/line-staff-orders", "#keyword"),
    ("/line-staff-schedule", "#pageMainHeading"),
    ("/line-staff-payout", "#monthInput"),
    ("/line-staff-profile-update", "h1"),
    ("/line-staff-web-profile?staff_id=1&interaction=synthetic", "#status"),
])
def test_liff_shows_shell_and_starts_config_and_sdk_before_requesting_protected_data(path, shell):
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from fastapi.testclient import TestClient
    from playwright.sync_api import expect, sync_playwright

    from api.routes import line_deposit_payment, line_mobile_admin

    pages = FastAPI()
    for router in (line_identity.page_router, line_deposit_payment.page_router, line_mobile_admin.page_router):
        pages.include_router(router)
    pages.mount("/static", StaticFiles(directory=ROOT / "line/static"))
    origin = "https://liff.example.test"
    sdk_url = "https://static.line-scdn.net/liff/edge/2/sdk.js"
    config_url = origin + "/api/v1/line/identity/runtime-config"
    stalled = {}
    protected_requests = []
    sdk = """
        window.liff = {
            async init() {},
            isLoggedIn: () => true,
            getIDToken: () => { window.checkedToken = true; return window.testIdToken || ''; }
        };
    """

    def respond(route):
        url = route.request.url
        pathname = urlsplit(url).path
        if url in {config_url, sdk_url}:
            stalled[url] = route
        elif url == origin + path or (url.startswith(origin + "/") and pathname.startswith("/static/")):
            result = client.get(path if url == origin + path else pathname)
            route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])
        elif url.startswith(origin + "/api/"):
            protected_requests.append(pathname)
            data = {"flow_id": "synthetic-flow"} if pathname.endswith("/flow/open") else {"status": "not_found"}
            route.fulfill(json={"data": data})
        else:
            route.abort()

    with TestClient(pages) as client, sync_playwright() as playwright, closing(playwright.chromium.launch()) as browser:
        page = browser.new_page()
        page.route("**/*", respond)
        with page.expect_request(config_url), page.expect_request(sdk_url):
            page.goto(origin + path, wait_until="domcontentloaded")
        expect(page.locator(shell)).to_be_visible()
        early_form = shell == "#form"
        if early_form:
            page.locator("#name").fill("合成月嫂")
            expect(page.locator("#form button[type=submit]")).to_be_disabled()
            page.locator("#form").dispatch_event("submit")
        assert protected_requests == []

        stalled[config_url].fulfill(json={"data": {"liff_id": "synthetic-liff"}})
        stalled[sdk_url].fulfill(body=sdk, content_type="application/javascript")
        page.wait_for_function("window.checkedToken")
        assert protected_requests == []
        if early_form:
            expect(page.locator("#form button[type=submit]")).to_be_disabled()
            page.add_init_script("window.testIdToken = 'synthetic-token'")
            stalled.clear()
            with page.expect_request(config_url), page.expect_request(sdk_url):
                page.reload(wait_until="domcontentloaded")
            page.locator("#name").fill("合成月嫂")
            stalled[config_url].fulfill(json={"data": {"liff_id": "synthetic-liff"}})
            stalled[sdk_url].fulfill(body=sdk, content_type="application/javascript")
            expect(page.locator("#form button[type=submit]")).to_be_enabled()
            expect(page.locator("#name")).to_have_value("合成月嫂")
            assert "/api/v1/line/identity/flow/open" in protected_requests


def test_identity_page_routes_mobile_admin_targets_without_opening_staff_flow() -> None:
    source = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    mobile_admin_route = source.split("function requestedMobileAdminPage()", 1)[1].split(
        "function hasSensitiveFlowContext()", 1
    )[0]
    initialize_source = source.split("async function initialize()", 1)[1]

    assert 'customer_service: "/line-mobile-admin?target=customer_service"' in mobile_admin_route
    assert 'scheduling_review: "/line-mobile-admin?target=scheduling_review"' in mobile_admin_route
    assert 'staff_review: "/line-mobile-admin?target=staff_review"' in mobile_admin_route
    assert 'order_tracking: "/line-mobile-admin?target=order_tracking"' in mobile_admin_route
    assert 'anomalies_center: "/line-mobile-admin?target=anomalies_center"' in mobile_admin_route
    assert 'dashboard: "/line-mobile-admin?target=dashboard"' in mobile_admin_route
    assert "location.replace(mobileAdminPage);" in initialize_source
    assert initialize_source.index("location.replace(mobileAdminPage);") < initialize_source.index(
        "openStaffPage(staffPage)"
    )


def test_liff_targets_route_to_existing_pages() -> None:
    gateway = (ROOT / "line" / "static" / "gateway.html").read_text(encoding="utf-8")
    identity = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    staff_route = identity.split("function requestedStaffPage()", 1)[1].split(
        "function requestedMobileAdminPage()", 1
    )[0]
    standalone_route = identity.split("function requestedStandalonePage()", 1)[1].split(
        "function hasSensitiveFlowContext()", 1
    )[0]
    mobile_admin_route = identity.split("function requestedMobileAdminPage()", 1)[1].split(
        "function requestedStandalonePage()", 1
    )[0]

    assert "staff_leave_apply: '/line-identity?target=staff_leave_apply'" not in gateway
    for target, path in (
        ("non_citizen_registration", "/line-non-citizen-registration"),
        ("staff_entry", "/line-staff-gateway"),
        ("staff_application", "/line-staff-application"),
    ):
        assert f"{target}: '{path}'" in gateway
        assert f'{target}: "{path}"' in standalone_route
    assert 'id="register-non-citizen"' in identity
    assert 'location.assign("/line-non-citizen-registration")' in identity
    assert "profile_update: '/line-profile-guard'" not in gateway
    assert 'staff_leave_apply: "/line-staff-schedule"' not in staff_route
    assert 'if (target === "staff_leave_apply")' in identity
    assert '請從案件群組的小幫手發起「雙方合意延期」' in identity
    assert 'profile_update: "/line-profile-guard"' not in standalone_route
    assert 'staff_baby_log' not in staff_route
    assert 'staff_payout: "/line-staff-payout"' in staff_route
    assert 'staff_baby_log' not in gateway
    assert "staff_payout: '/line-identity?target=staff_payout'" in gateway
    assert 'faq: "/line-service-help"' in standalone_route
    assert 'ai_assistant: "/line-service-help"' in standalone_route
    for target in ("order_tracking", "anomalies_center", "dashboard"):
        assert f"{target}:" in mobile_admin_route
        assert f"/line-mobile-admin?target={target}" in gateway
    assert "requestedUnavailableTarget" not in identity


def test_old_staff_bind_button_enters_identity_without_a_redirect_loop() -> None:
    identity = (ROOT / "line/static/identity.html").read_text(encoding="utf-8")
    staff_gateway = (ROOT / "line/static/staff_gateway.html").read_text(encoding="utf-8")
    script = identity.split("<script>", 1)[1].split('initialize().catch', 1)[0]
    runner = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
async function visit(search) {
  const redirects = [];
  const binding = [];
  const nodes = new Map();
  const ctx = vm.createContext({
    URL, URLSearchParams, location: {
      search, hash: '', origin: 'https://example.test',
      replace: path => redirects.push(path),
    },
    document: {getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, {addEventListener() {}});
      return nodes.get(id);
    }},
    sessionStorage: {getItem: () => null},
    liff: {isLoggedIn: () => true},
  });
  vm.runInContext(SOURCE, ctx);
  ctx.buildForm = () => {};
  ctx.loadLiffId = async () => 'test-liff';
  ctx.loadLiffSdk = async () => ({init: async () => {}});
  ctx.ensureLineIdToken = async () => {};
  ctx.startIdentityReviewStatus = () => {};
  ctx.recoverPendingBinding = async () => false;
  ctx.openIdentityFlow = async (name) => {
    binding.push([name, vm.runInContext('bindingEntryFlow', ctx)]);
  };
  ctx.showIdentityEntry = () => {};
  await ctx.initialize();
  return {redirects, binding};
}
(async () => {
  const split = {redirects: ['/line-staff-gateway'], binding: []};
  assert.deepEqual(await visit('?target=staff_verification'), split);
  assert.deepEqual(await visit('?liff.state=' + encodeURIComponent('/?target=staff_verification')), split);
  assert.deepEqual(await visit('?target=staff_entry'), split);
  assert.deepEqual(await visit('?target=staff_verification&direct=0'), split);
  assert.deepEqual(await visit(OLD_BIND), {redirects: [], binding: [['staff_verification', '']]});
  assert.deepEqual(await visit(OLD_BIND + '&entry=gateway'), {redirects: [], binding: [['staff_verification', '']]});
  assert.deepEqual(await visit('?target=staff_verification&purpose=staff_verification'), {redirects: [], binding: [['staff_verification', '']]});
  assert.deepEqual(await visit('?target=staff_verification&flow_id='), {redirects: [], binding: [['staff_verification', '']]});
  assert.deepEqual(await visit('?purpose=staff_verification&flow_id=f1'), {redirects: [], binding: [['staff_verification', 'f1']]});
  assert.deepEqual(await visit('?target=staff_verification&flow_id=f2&mode=postpone'), {redirects: [], binding: [['staff_verification', 'f2']]});
  const state = encodeURIComponent('/?target=staff_verification&direct=1&flow_id=f3');
  assert.deepEqual(await visit('?liff.state=' + state), {redirects: [], binding: [['staff_verification', 'f3']]});
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(script))
    old_bind = staff_gateway.split("'go-existing-bind': '", 1)[1].split("'", 1)[0]
    assert old_bind.startswith("/line-identity?")
    runner = runner.replace("OLD_BIND", json.dumps("?" + urlsplit(old_bind).query))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)
    assert old_bind == "/line-identity?target=staff_verification&direct=1"


def test_active_liff_pages_do_not_accept_query_string_user_id() -> None:
    for name in (
        "identity.html",
        "register.html",
        "staff_order_search.html",
        "staff_schedule.html",
        "staff_payout.html",
        "mobile_admin.html",
    ):
        source = (ROOT / "line" / "static" / name).read_text(encoding="utf-8")
        assert 'get("userId")' not in source


def test_staff_schedule_page_uses_mutual_postponement_without_legacy_leave_submission() -> None:
    source=(ROOT/'line/static/staff_schedule.html').read_text(encoding='utf-8')
    assert '/api/v1/line/staff-self-service/leave-results/' in source
    assert "leaveResultPost('submit'" not in source
    assert "leaveResultPost('cases'," in source
    assert "leaveResultPost('preview'," in source
    assert "leaveResultPost('propose'," in source
    assert '需要安排代班' not in source and '已協調順延' not in source
    assert '/leave-requests/preview' not in source and 'confirmLeave' not in source
    assert '我的不接案日期' in source
    assert 'development_line_user_id: ""' in source
    assert 'params.get("userId")' not in source
    assert 'redirect.searchParams.set("target", "staff_schedule")' in source
    assert 'liff.login({redirectUri: redirect.toString()})' in source


@pytest.mark.parametrize("fail_send", [False, True], ids=["one-tap", "read-original-after-ambiguous-send"])
def test_staff_schedule_postpone_can_send_revised_proposal_from_same_page(fail_send: bool) -> None:
    source = (ROOT / "line/static/staff_schedule.html").read_text(encoding="utf-8")
    script = source.split("<script>", 1)[1].split(
        'document.getElementById("loadSchedule").addEventListener', 1
    )[0]
    runner = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const nodes = new Map();
const node = () => ({ style: {}, append() {}, appendChild() {}, replaceChildren() {} });
const messages = [];
let lineContext = 'external';
let writeScope = true;
let failSend = FAIL_SEND;
const storage = new Map();
const context = vm.createContext({
  document: {
    createElement: node,
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, node());
      return nodes.get(id);
    },
  },
  AbortController, crypto, setTimeout, clearTimeout,
  sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  },
  liff: {
    isInClient: () => lineContext !== 'external',
    getContext: () => ({type: lineContext, scope: writeScope ? ['chat_message.write'] : []}),
    async sendMessages(payload) {
      assert.equal(payload.length, 1);
      assert.equal(payload[0].type, 'text');
      messages.push(payload[0].text);
      if (failSend) throw new Error('LINE did not acknowledge delivery');
    },
  },
});
const evaluate = (script) => vm.runInContext(script, context);
evaluate(SOURCE);
evaluate(`
  focusCaseNo = 'TEST';
  postponeCase = {case_no: 'TEST', assignment_id: 12, service_dates: ['2027-01-05', '2027-01-08']};
  requirePostponeGroupReply = true;
  postponeSelectedDates = new Set(postponeCase.service_dates);
  postponeCalendar = {calendarWeekdays: ['日', '一', '二', '三', '四', '五', '六']};
  renderPostponeCalendar = () => {};
  let closeCount = 0;
  closeLiffWindow = () => { closeCount++; };
  const calls = [];
  const statusCalls = [];
  let groupReceived = ${!failSend};
  leaveResultPost = (path, payload, signal) => {
    if (path === 'proposal-status') {
      statusCalls.push(payload);
      return Promise.resolve({status: groupReceived ? 'group_received' : 'draft_saved', ...payload});
    }
    return new Promise((resolve, reject) => calls.push({path, payload, signal, resolve, reject}));
  };
  handlePostponeDateClick('2027-01-06');
`);
const settle = () => new Promise(setImmediate);

(async () => {
  assert.equal(nodes.get('postponeConservationText').textContent, '3 / 2 天');
  assert.equal(nodes.get('postponeBalanceBadge').textContent, '多選 1 天');
  assert.equal(evaluate('calls.length'), 0);
  evaluate("handlePostponeDateClick('2027-01-06')");
  assert.equal(nodes.get('postponeBalanceBadge').textContent, '日期未變更');
  assert.equal(evaluate('calls.length'), 0);
  evaluate("handlePostponeDateClick('2027-01-05')");
  assert.equal(nodes.get('postponeConservationText').textContent, '1 / 2 天');
  assert.equal(nodes.get('postponeBalanceBadge').textContent, '尚缺 1 天');
  assert.equal(evaluate('calls.length'), 0);
  evaluate("handlePostponeDateClick('2027-01-05'); handlePostponeDateClick('2027-01-06'); handlePostponeDateClick('2027-01-05');");
  assert.equal(evaluate('calls.map(call => call.path).join()'), 'preview');
  evaluate(`
    handlePostponeDateClick('2027-01-06');
    handlePostponeDateClick('2027-01-07');
    calls[0].resolve({conflict: false});
  `);
  await settle();
  assert.equal(evaluate('calls[0].signal.aborted'), true);
  assert.equal(nodes.get('postponeSubmitBtn').disabled, true);
  await evaluate('submitPostponeProposal()');
  assert.equal(evaluate('calls.map(call => call.path).join()'), 'preview,preview');

  evaluate('calls[1].resolve({conflict: false})');
  await settle();
  assert.equal(nodes.get('postponeSubmitBtn').disabled, false);
  for (const unavailableContext of ['external', 'utou']) {
    lineContext = unavailableContext;
    await evaluate('submitPostponeProposal()');
    assert.equal(evaluate('calls.map(call => call.path).join()'), 'preview,preview');
    assert.match(nodes.get('postponeActionNotice').textContent, /從原 LINE 案件群組/);
  }
  lineContext = 'group';
  writeScope = false;
  await evaluate('submitPostponeProposal()');
  assert.equal(evaluate('calls.map(call => call.path).join()'), 'preview,preview');
  writeScope = true;
  evaluate(`
    void submitPostponeProposal();
    handlePostponeDateClick('2027-01-07');
    void submitPostponeProposal();
  `);
  assert.equal(evaluate('calls.map(call => call.path).join()'), 'preview,preview,propose');
  assert.equal(evaluate('calls[2].payload.dates[0].new_date'), '2027-01-07');
  assert.equal(nodes.get('postponeSubmitBtn').disabled, true);
  evaluate("calls[2].resolve({conflict: false, case_no: 'TEST', assignment_id: 12, group_message: '延期提案通知'})");
  await settle();
  assert.deepEqual(messages, ['延期提案通知']);
  const originalStatusQuery = JSON.parse(evaluate('JSON.stringify(statusCalls[0])'));
  assert.deepEqual(originalStatusQuery, {
    case_no: 'TEST', assignment_id: 12, idempotency_key: evaluate('calls[2].payload.idempotency_key'),
  });
  if (failSend) {
    assert.equal(nodes.get('postponeSubmitBtn').disabled, false);
    assert.equal(nodes.get('postponeSubmitBtn').textContent, '查詢原提案');
    assert.equal(nodes.get('postponeReturnToGroup').hidden, true);
    assert.equal(evaluate('closeCount'), 0);
    assert.match(nodes.get('postponeActionNotice').textContent, /還不確定.*查詢原提案.*不要再送一次/);
    assert.deepEqual(JSON.parse(storage.get('line-postpone-awaiting-group:TEST')), {
      assignment_id: 12, idempotency_key: originalStatusQuery.idempotency_key,
    });
    evaluate("handlePostponeDateClick('2027-01-07')");
    assert.equal(evaluate("postponeSelectedDates.has('2027-01-07')"), true);

    await evaluate('Promise.all([submitPostponeProposal(), submitPostponeProposal()])');
    assert.equal(nodes.get('postponeSubmitBtn').textContent, '查詢原提案');
    assert.match(nodes.get('postponeActionNotice').textContent, /還不確定/);
    evaluate('groupReceived = true');
    await evaluate('submitPostponeProposal()');
    assert.deepEqual(JSON.parse(evaluate('JSON.stringify(statusCalls)')), [
      originalStatusQuery, originalStatusQuery, originalStatusQuery,
    ]);
    assert.deepEqual(messages, ['延期提案通知']);
    failSend = false;
  }
  assert.equal(storage.size, 0);
  assert.equal(evaluate('calls.map(call => call.path).join()'), 'preview,preview,propose');
  assert.equal(evaluate('closeCount'), 0);
  assert.equal(nodes.get('postponeSubmitBtn').disabled, true);
  assert.equal(nodes.get('postponeReturnToGroup').hidden, false);
  assert.equal(nodes.get('postponeActionNotice').textContent, '延期提案已送到 LINE 群組。請回群組查看。客戶同意後，班表才會改。');
  assert.equal(evaluate("postponeSelectedDates.has('2027-01-07')"), true);
  await evaluate('submitPostponeProposal()');
  evaluate("handlePostponeDateClick('2027-01-07'); handlePostponeDateClick('2027-01-07');");
  assert.equal(nodes.get('postponeSubmitBtn').disabled, true);
  assert.equal(evaluate('calls.length'), 3);

  evaluate("handlePostponeDateClick('2027-01-07'); handlePostponeDateClick('2027-01-09');");
  assert.equal(evaluate('calls[3].path'), 'preview');
  evaluate('calls[3].resolve({conflict: false})');
  await settle();
  assert.equal(nodes.get('postponeSubmitBtn').disabled, false);
  evaluate('void submitPostponeProposal()');
  assert.equal(evaluate('calls[4].path'), 'propose');
  assert.equal(evaluate('calls[4].payload.dates[0].new_date'), '2027-01-09');
  assert.notEqual(evaluate('calls[2].payload.idempotency_key'), evaluate('calls[4].payload.idempotency_key'));
  evaluate("calls[4].resolve({conflict: false, case_no: 'TEST', assignment_id: 12, group_message: '新版延期提案通知'})");
  await settle();
  assert.equal(messages.at(-1), '新版延期提案通知');
  assert.equal(evaluate('closeCount'), 0);

  evaluate("handlePostponeDateClick('2027-01-09'); handlePostponeDateClick('2027-01-10');");
  const staleCode = FAIL_SEND ? 'leave_result_forbidden' : 'leave_result_dates_changed';
  evaluate(`calls[5].reject({httpStatus: 409, code: '${staleCode}'})`);
  await settle();
  assert.equal(nodes.get('postponeSubmitBtn').disabled, true);
  assert.equal(nodes.get('postponeRetryPreview').hidden, false);
  assert.equal(nodes.get('postponeRetryPreview').textContent, '讀取最新排班');
  assert.match(nodes.get('postponeActionNotice').textContent, /請先讀取最新排班/);
  evaluate("let refreshCount = 0; loadPostponeCase = async () => { refreshCount++; };");
  await evaluate('retryPostponeCheck()');
  assert.equal(evaluate('refreshCount'), 1);

  lineContext = 'external';
  await evaluate(`
    requirePostponeGroupReply = false;
    postponeCheck = {status: 'ready', intent: calls[2].payload};
    submitPostponeProposal();
  `);
  assert.equal(evaluate('calls.length'), 6);
  assert.match(nodes.get('postponeActionNotice').textContent, /從原 LINE 案件群組/);
  lineContext = 'group';
  evaluate('void submitPostponeProposal()');
  evaluate("calls[6].resolve({conflict: false, case_no: 'TEST', assignment_id: 12, group_message: '舊入口的新提案'})");
  await settle();
  assert.equal(evaluate('closeCount'), 0);
  assert.equal(messages.at(-1), '舊入口的新提案');
  assert.match(nodes.get('postponeActionNotice').textContent, /延期提案已送到 LINE 群組/);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""".replace("FAIL_SEND", json.dumps(fail_send)).replace("SOURCE", json.dumps(script))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)


def test_postponement_page_distinguishes_order_status_from_role_block() -> None:
    source = (ROOT / "line/static/staff_schedule.html").read_text(encoding="utf-8")
    script = source.split("<script>", 1)[1].split(
        'document.getElementById("loadSchedule").addEventListener', 1
    )[0]
    runner = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const nodes = new Map();
const context = vm.createContext({
  document: {
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, {});
      return nodes.get(id);
    },
  },
});
const evaluate = script => vm.runInContext(script, context);
evaluate(SOURCE);
evaluate(`
  focusCaseNo = 'TEST-ORDER';
  let response;
  let workbench;
  leaveResultPost = async (path, request) => {
    if (path !== 'cases' || request.case_no !== focusCaseNo) throw new Error('case not requested');
    return response;
  };
  setupPostponeWorkbench = async (items) => {
    workbench = items;
    showPostponeSection("postponeWorkbench");
  };
`);

(async () => {
  await evaluate("response = {items: [], availability: {code: 'order_status', order_status: '洽談中'}}; loadPostponeCase()");
  assert.equal(nodes.get('roleBlockedSection').hidden, true);
  assert.equal(nodes.get('postponeUnavailableSection').hidden, false);
  assert.match(nodes.get('postponeUnavailableDescription').textContent, /洽談中.*訂單成立後/);

  await evaluate("response = {items: [], availability: {code: 'not_scheduled'}}; loadPostponeCase()");
  assert.equal(nodes.get('roleBlockedSection').hidden, true);
  assert.equal(nodes.get('postponeUnavailableSection').hidden, false);
  assert.match(nodes.get('postponeUnavailableDescription').textContent, /尚未建立正式服務排班/);

  await evaluate("response = {items: [], availability: {code: 'not_assigned'}}; loadPostponeCase()");
  assert.equal(nodes.get('roleBlockedSection').hidden, false);
  assert.equal(nodes.get('postponeUnavailableSection').hidden, true);
  assert.equal(nodes.get('blockedIdentityText').textContent, '非本案指派月嫂');

  await evaluate("leaveResultPost = async () => { throw Object.assign(new Error('forbidden'), { code: 'line_staff_binding_not_found', httpStatus: 403 }); }; loadPostponeCase()");
  assert.equal(nodes.get('roleBlockedSection').hidden, false);
  assert.equal(nodes.get('blockedIdentityText').textContent, '尚未綁定月嫂身分');

  await evaluate(`leaveResultPost = async (path, request) => {
    if (path !== 'cases' || request.case_no !== focusCaseNo) throw new Error('case not requested');
    return response;
  }; response = {items: []}; loadPostponeCase()`);
  assert.equal(nodes.get('roleBlockedSection').hidden, true);
  assert.equal(nodes.get('postponeUnavailableSection').hidden, false);
  assert.match(nodes.get('postponeUnavailableDescription').textContent, /沒有可調整的服務日/);

  await evaluate("response = {items: [{case_no: 'TEST-ORDER'}], availability: {code: 'eligible'}}; loadPostponeCase()");
  assert.equal(evaluate('workbench[0].case_no'), 'TEST-ORDER');
  assert.equal(nodes.get('postponeWorkbench').hidden, false);
  assert.equal(nodes.get('postponeUnavailableSection').hidden, true);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(script))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)


def test_postponement_page_switches_formal_assignments_before_submit() -> None:
    source = (ROOT / "line/static/staff_schedule.html").read_text(encoding="utf-8")
    script = source.split("<script>", 1)[1].split(
        'document.getElementById("loadSchedule").addEventListener', 1
    )[0]
    runner = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const nodes = new Map();
const storage = new Map();
const node = () => ({
  style: {},
  append() {},
  appendChild() {},
  replaceChildren(...children) { this.children = children; },
});
const context = vm.createContext({
  AbortController, crypto, setTimeout, clearTimeout,
  sessionStorage: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  },
  document: {
    createElement: node,
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, node());
      return nodes.get(id);
    },
  },
  liff: {
    isInClient: () => true,
    getContext: () => ({type: 'group', scope: ['chat_message.write']}),
    sendMessages: async () => {},
  },
});
const evaluate = script => vm.runInContext(script, context);
evaluate(SOURCE);
evaluate(`
  focusCaseNo = 'TEST-ORDER';
  requirePostponeGroupReply = true;
  postponeCalendar = {calendarWeekdays: ['日', '一', '二', '三', '四', '五', '六']};
  initPostponeSwipe = () => {};
  loadPostponeCalendar = async () => {};
  renderPostponeCalendar = () => {};
  const assignments = [
    {case_no: 'TEST-ORDER', assignment_id: 12, service_dates: ['2027-01-05', '2027-01-08']},
    {case_no: 'OTHER-ORDER', assignment_id: 99, service_dates: ['2027-01-11']},
    {case_no: 'TEST-ORDER', assignment_id: 27, service_dates: ['2027-01-12']},
  ];
  const calls = [];
  leaveResultPost = (path, payload, signal) => {
    if (path === 'cases') return Promise.resolve({items: assignments});
    if (path === 'proposal-status') {
      calls.push({path, payload, signal});
      return Promise.resolve({status: 'group_received', ...payload});
    }
    return new Promise(resolve => calls.push({path, payload, signal, resolve}));
  };
`);
const settle = () => new Promise(setImmediate);

(async () => {
  await evaluate('loadPostponeCase()');
  const field = nodes.get('postponeAssignmentField');
  const selector = nodes.get('postponeAssignment');
  assert.equal(field.hidden, false);
  assert.deepEqual(selector.children.map(option => option.value), ['12', '27']);

  evaluate("handlePostponeDateClick('2027-01-12')");
  assert.equal(evaluate("postponeSelectedDates.has('2027-01-12')"), false);
  evaluate("handlePostponeDateClick('2027-01-05'); handlePostponeDateClick('2027-01-07')");
  assert.equal(evaluate('calls[0].payload.assignment_id'), 12);

  evaluate("selectPostponeAssignment('27'); calls[0].resolve({conflict: false})");
  await settle();
  assert.equal(evaluate('calls[0].signal.aborted'), true);
  assert.equal(selector.value, '27');
  assert.equal(nodes.get('postponeSubmitBtn').disabled, true);
  assert.equal(evaluate("[...postponeSelectedDates].join()"), '2027-01-12');

  evaluate("handlePostponeDateClick('2027-01-12'); handlePostponeDateClick('2027-01-14')");
  evaluate('calls[1].resolve({conflict: false})');
  await settle();
  evaluate("void submitPostponeProposal(); selectPostponeAssignment('12')");
  assert.equal(selector.disabled, true);
  assert.equal(evaluate('postponeCase.assignment_id'), 27);
  assert.equal(evaluate('calls[2].path'), 'propose');
  assert.deepEqual(JSON.parse(evaluate('JSON.stringify(calls[2].payload.dates)')), [
    {original_date: '2027-01-12', new_date: '2027-01-14'},
  ]);
  assert.equal(evaluate('calls[2].payload.assignment_id'), 27);
  evaluate("calls[2].resolve({conflict: false, case_no: 'TEST-ORDER', assignment_id: 27, group_message: '延期提案'})");
  await settle();
  assert.equal(evaluate('calls[3].path'), 'proposal-status');
  assert.equal(evaluate('calls[3].payload.assignment_id'), 27);
  assert.equal(evaluate('calls[3].payload.idempotency_key'), evaluate('calls[2].payload.idempotency_key'));
  assert.equal(selector.disabled, false);
  assert.equal(nodes.get('postponeReturnToGroup').hidden, false);

  evaluate('assignments.splice(0, 2)');
  await evaluate('loadPostponeCase()');
  assert.equal(field.hidden, true);
  assert.equal(selector.value, '27');
})().catch((error) => { console.error(error); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(script))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)


def test_staff_baby_log_page_is_retired() -> None:
    assert not (ROOT / "line" / "static" / "staff_baby_log.html").exists()
    assert not hasattr(line_identity, "staff_baby_log_page")
    assert not any(
        getattr(route, "path", None) == "/line-staff-baby-log"
        for route in line_identity.page_router.routes
    )


def test_active_liff_pages_offer_manual_reauthentication_without_url_identity() -> None:
    identity = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")
    assert "重新登入 LINE" in identity
    assert "liff.logout()" in identity
    assert 'liff.login({redirectUri: location.href})' in identity
    assert 'params.get("userId")' not in identity

    targets = {
        "staff_order_search.html": "staff_order_search",
        "staff_schedule.html": "staff_schedule",
        "staff_payout.html": "staff_payout",
    }
    for name, target in targets.items():
        source = (ROOT / "line" / "static" / name).read_text(encoding="utf-8")
        assert "重新登入 LINE" in source
        assert "liff.logout()" in source
        assert 'new URL("/line-identity", location.origin)' in source
        assert f'redirect.searchParams.set("target", "{target}")' in source
        assert "liff.login({redirectUri: redirect.toString()})" in source
        assert "liff.login({redirectUri: location.href})" not in source
        assert 'params.get("userId")' not in source

    mobile_admin = (ROOT / "line" / "static" / "mobile_admin.html").read_text(encoding="utf-8")
    assert "重新登入 LINE" in mobile_admin
    assert "liff.logout()" in mobile_admin
    assert 'new URL("/line-identity", location.origin)' in mobile_admin
    assert 'supportedTargets.includes(target) ? target : targetFromUrl()' in mobile_admin
    assert any(
        fallback in mobile_admin
        for fallback in (
            'supportedTargets.includes(requested) ? requested : "staff_review"',
            'supportedTargets.includes(requested) ? requested : "customer_service"',
        )
    )
    assert "liff.login({redirectUri: redirect.toString()})" in mobile_admin
    assert "liff.login({redirectUri: location.href})" not in mobile_admin
    assert 'params.get("userId")' not in mobile_admin


def test_line_bind_page_route_serves_bind_html() -> None:
    response = line_identity.bind_page()
    assert response.status_code == 200
    assert response.media_type == "text/html"
    assert b'id="bindForm"' in response.body
    assert b"function startIdentityReviewStatus(" in response.body


def test_line_profile_pages_are_retired_and_not_routed() -> None:
    """Customer self-service profile update is fully retired with no routes or files."""
    assert not (ROOT / "line/static/profile_update.html").exists()
    assert not (ROOT / "line/static/profile_guard.html").exists()
    assert not hasattr(line_identity, "profile_update_page")
    assert not hasattr(line_identity, "profile_guard_page")
    routes = {route.path for route in line_identity.page_router.routes}
    assert "/line-profile-update" not in routes
    assert "/line-profile-guard" not in routes


def test_customer_order_update_form_is_retired() -> None:
    assert not (ROOT / "line/static/order_update.html").exists()

    menu = json.loads((ROOT / "config/line_menu.json").read_text(encoding="utf-8"))
    customer = next(item for item in menu["menus"] if item["id"] == "customer_menu")
    assert {"order_update", "profile_update"}.isdisjoint(
        button["id"] for button in customer["buttons"]
    )

    gateway = (ROOT / "line/static/gateway.html").read_text(encoding="utf-8")
    identity = (ROOT / "line/static/identity.html").read_text(encoding="utf-8")
    assert "/line-order-update" not in gateway
    assert "/line-order-update" not in identity


def test_customer_order_change_application_routes_are_retired() -> None:
    from fastapi.routing import iter_route_contexts

    from api.main import app
    from api.nas_apps import line_app
    from api.routes.line_order_change import retired_order_change_ticket_apply

    removed_routes = (
        ("GET", "/line-order-update"),
        ("POST", "/api/v1/line/order-change/query"),
        ("POST", "/api/v1/line/order-change/preview"),
        ("POST", "/api/v1/line/order-change/requests"),
        ("GET", "/api/v1/orders/change-requests"),
        ("GET", "/api/v1/orders/change-requests/legacy"),
        ("POST", "/api/v1/orders/change-requests/{request_id}/complete"),
    )
    for application in (app, line_app()):
        endpoints = {
            (method, route.path): route.endpoint
            for route in iter_route_contexts(application.routes)
            for method in route.methods or ()
        }
        assert set(removed_routes).isdisjoint(endpoints)
        assert endpoints[("POST", "/api/v1/line/order-change/apply")] is retired_order_change_ticket_apply

    with pytest.raises(HTTPException) as retired:
        retired_order_change_ticket_apply()

    assert retired.value.status_code == 410
    error = retired.value.detail["error"]
    assert error["code"] == "order_change_ticket_apply_retired"
    assert "官方帳號聊天室" in error["message"]


def test_new_staff_page_routes_serve_split_assets() -> None:
    payout = line_identity.staff_payout_page()
    assert payout.status_code == 200
    assert payout.path.name == "staff_payout.html"

    assert not hasattr(line_identity, "staff_baby_log_page")


def test_studio_preview_routes_serve_gateway_and_non_citizen_registration() -> None:
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    app = FastAPI()
    app.include_router(line_identity.public_router)
    with TestClient(app) as client:
        gateway = client.get("/api/v1/line/identity/studio-preview/gateway?studio_preview=1")
        assert gateway.status_code == 200
        assert "服務確認入口" in gateway.text

        non_citizen = client.get(
            "/api/v1/line/identity/studio-preview/non-citizen-registration?studio_preview=1"
        )
        assert non_citizen.status_code == 200
        assert '<body data-registration-kind="non_citizen">' in non_citizen.text


def test_studio_preview_pages_resolve_runtime_config_under_prefix() -> None:
    for filename, script_index, pathname, expected in (
        ("gateway.html", 1, "/test/api/v1/line/identity/studio-preview/gateway", "/test/api/config/liff/runtime?page=gateway"),
        ("gateway.html", 1, "/line-gateway", "/api/config/liff/runtime?page=gateway"),
        ("register.html", 1, "/test/api/v1/line/identity/studio-preview/non-citizen-registration", "/test/api/config/liff/runtime?page=non_citizen_registration"),
        ("register.html", 1, "/line-non-citizen-registration", "/api/config/liff/runtime?page=non_citizen_registration"),
    ):
        source = (ROOT / "line" / "static" / filename).read_text(encoding="utf-8")
        assert "studio-preview" in source
        fetched_urls: str = expected
        runner = f"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const calls = [];
const context = vm.createContext({{
  URLSearchParams,
  URL,
  crypto: {{ randomUUID: () => 'uuid-test' }},
  sessionStorage: {{ getItem: () => '', setItem: () => undefined }},
  fetch: async (url) => {{ calls.push(url); return {{ ok: false, status: 500, json: async () => ({{}}) }}; }},
  document: {{
    body: {{ dataset: {{ registrationKind: 'non_citizen' }}, style: {{}}, classList: {{ add: () => undefined }} }},
    documentElement: {{ style: {{ setProperty: () => undefined }} }},
    addEventListener: () => undefined,
    getElementById: () => ({{ style: {{}}, textContent: '', hidden: false, disabled: false, value: '', addEventListener: () => undefined, replaceChildren: () => undefined, previousElementSibling: {{ textContent: '' }} }}),
    querySelectorAll: () => [],
  }},
  window: {{
    location: {{ pathname: {json.dumps(pathname)}, search: '?studio_preview=1', href: {json.dumps(pathname + '?studio_preview=1')} }},
    addEventListener: () => undefined,
  }},
  location: {{ pathname: {json.dumps(pathname)}, search: '?studio_preview=1', href: {json.dumps(pathname + '?studio_preview=1')} }},
  console: {{ error: () => undefined, warn: () => undefined }},
}});
vm.runInContext({json.dumps(source.split('<script>')[script_index].split('</script>', 1)[0])}, context);
(async () => {{
  await (typeof context.initLiff === 'function' ? context.initLiff() : context.initializeLiff());
  assert.equal(calls[0], {json.dumps(fetched_urls)});
}})().catch((error) => {{ console.error(error); process.exit(1); }});
"""
        subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)


def test_root_endpoint_serves_gateway_html_for_purpose_and_schedule_liff_params(monkeypatch) -> None:
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from line import line_bot

    app = FastAPI()
    app.include_router(line_bot.router)
    monkeypatch.setattr(line_bot, "get_db_connection", lambda: type("C", (), {"close": lambda self: None})())

    with TestClient(app) as client:
        for query in (
            "purpose=admin_binding&flow_id=flow-123",
            "purpose=customer_binding&flow_id=flow-456",
            "flow_id=flow-789&case_no=C-2026-01&mode=postpone",
            "case_no=C-2026-01&mode=postpone&group_reply=1",
        ):
            res = client.get(f"/?{query}", headers={"Accept": "*/*"})
            assert res.status_code == 200
            assert "text/html" in res.headers["content-type"]
            assert "og:title" in res.text
            assert '"status":"healthy"' not in res.text

        health = client.get("/", headers={"Accept": "application/json"})
        assert health.status_code == 200
        assert health.json()["status"] == "healthy"

        for params in ({"target": "ai_assistant"}, {"liff.state": "/?target=ai_assistant"}):
            res = client.get("/", params=params)
            assert res.status_code == 410
            assert res.history == []
            assert "常見問題" in res.text
            assert "await liff.init" not in res.text
            assert res.headers["cache-control"] == "no-cache, no-store, must-revalidate"


def test_gateway_and_identity_route_all_guide_targets_without_dropping_context() -> None:
    gateway = (ROOT / "line" / "static" / "gateway.html").read_text(encoding="utf-8")
    identity = (ROOT / "line" / "static" / "identity.html").read_text(encoding="utf-8")

    assert "targetPaths.deposit_payment" in gateway
    assert "registration: '/line-identity?entry=registration'" in gateway
    assert "if (flowPurpose && flowId)" in gateway
    assert "/line-identity?${flowQuery.toString()}" in gateway
    assert "/line-staff-schedule?${scheduleQuery.toString()}" in gateway

    assert 'target === "deposit_payment"' in identity
    assert "`/line-deposit-payment?case_no=${encodeURIComponent(caseNo)}`" in identity
    assert "if (!staffVerification && !purposeParam && flowIdParam && (modeParam || caseNoParam))" in identity
    assert 'if (caseNo) target.searchParams.set("case_no", caseNo);' in identity
    assert 'if (mode) target.searchParams.set("mode", mode);' in identity

    gateway_script = gateway.split("<script>", 1)[1].split("</script>", 1)[0]
    runner = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
async function check(search, retired = false) {
  let redirected = null;
  const nodes = {
    pageLogo: {textContent: ''},
    pageTitle: {textContent: ''},
    pageSubtitle: {textContent: ''},
    loaderOverlay: {style: {display: 'flex'}},
    loaderText: {textContent: ''},
    actionsContainer: {replaceChildren: () => undefined, hasChildNodes: () => false},
    previewDestination: {textContent: ''},
  };
  const ctx = vm.createContext({
    URLSearchParams,
    document: {
      documentElement: {style: {setProperty: () => undefined}},
      body: {style: {}, classList: {add: () => undefined}},
      head: {append: () => undefined},
      getElementById: id => nodes[id] || {style: {}, textContent: ''},
    },
    window: {
      location: {search, href: 'https://example.test/' + search, pathname: '/'},
      addEventListener: () => undefined,
      liff: {init: async () => undefined, isLoggedIn: () => true, getIDToken: () => 'tok'},
    },
    fetch: async (url) => {
      if (url.includes('/api/config/liff/runtime')) {
        return {ok: true, json: async () => ({theme: {}, page: {title: 't', subtitle: 's', content: {}, actions: []}})};
      }
      return {ok: true, json: async () => ({data: {liff_id: '2010579869-5e4mcSmT'}})};
    },
    console: {error: () => undefined},
  });
  Object.defineProperty(ctx.window.location, 'href', {
    get: () => redirected || ('https://example.test/' + search),
    set: (v) => { redirected = v; },
  });
  vm.runInContext(SOURCE, ctx);
  await ctx.initLiff();
  if (retired) assert.match(nodes.loaderText.textContent, /案件群組.*雙方合意延期/);
  return redirected;
}
(async () => {
  assert.equal(await check('?purpose=admin_binding&flow_id=f1'), '/line-identity?purpose=admin_binding&flow_id=f1');
  assert.equal(await check('?liff.state=' + encodeURIComponent('/?purpose=staff_verification&flow_id=f2')), '/line-identity?purpose=staff_verification&flow_id=f2');
  assert.equal(await check('?flow_id=f3&case_no=C-1&mode=postpone'), '/line-staff-schedule?flow_id=f3&case_no=C-1&mode=postpone');
  assert.equal(await check('?flow_id=f3&case_no=C-1&mode=postpone&group_reply=1'), '/line-staff-schedule?flow_id=f3&case_no=C-1&mode=postpone&group_reply=1');
  assert.equal(await check('?case_no=C-1&mode=postpone&group_reply=1'), '/line-staff-schedule?case_no=C-1&mode=postpone&group_reply=1');
  assert.equal(await check('?liff.state=' + encodeURIComponent('/?case_no=C-1&mode=postpone&group_reply=1')), '/line-staff-schedule?case_no=C-1&mode=postpone&group_reply=1');
  assert.equal(await check('?target=staff_schedule&case_no=C-1&mode=postpone'), '/line-identity?target=staff_schedule&case_no=C-1&mode=postpone');
  assert.equal(await check('?target=staff_leave_apply', true), null);
  assert.equal(await check('?liff.state=' + encodeURIComponent('/?target=staff_leave_apply'), true), null);
  assert.equal(await check('?target=deposit_payment&case_no=C-1'), '/line-deposit-payment?case_no=C-1');
  assert.equal(await check('?entry=registration'), '/line-identity?entry=registration');
  assert.equal(await check('?target=staff_verification'), '/line-staff-gateway');
  assert.equal(await check('?target=staff_verification&direct=0'), '/line-staff-gateway');
  assert.equal(await check('?liff.state=' + encodeURIComponent('/line-identity?target=staff_verification')), '/line-staff-gateway');
  assert.equal(await check('?target=staff_entry'), '/line-staff-gateway');
  assert.equal(await check('?target=staff_verification&direct=1'), '/line-identity?target=staff_verification&direct=1');
  assert.equal(await check('?target=staff_verification&flow_id='), '/line-identity?target=staff_verification&flow_id=');
  assert.equal(await check('?target=staff_verification&flow_id=s%2B1'), '/line-identity?target=staff_verification&flow_id=s%2B1');
  assert.equal(await check('?target=staff_verification&purpose=staff_verification'), '/line-identity?target=staff_verification&purpose=staff_verification');
  assert.equal(await check('?target=staff_verification&liff.state=' + encodeURIComponent('/?direct=1&flow_id=f4')), '/line-identity?target=staff_verification&direct=1&flow_id=f4');
})().catch((e) => { console.error(e); process.exit(1); });
""".replace("SOURCE", json.dumps(gateway_script))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)


def test_all_active_liff_pages_reference_existing_routes_and_static_assets() -> None:
    import re
    from api.main import app as main_app
    from api.registration_intake import app as intake_app

    def _collect_routes(routes, prefix: str = "") -> set[str]:
        found: set[str] = set()
        for route in routes:
            ctx = getattr(route, "include_context", None)
            if ctx is not None:
                found |= _collect_routes(route.original_router.routes, prefix + (ctx.prefix or ""))
                continue
            path = getattr(route, "path", None)
            if isinstance(path, str) and path:
                found.add(prefix + path)
        return found

    main_routes = _collect_routes(main_app.routes)
    intake_routes = _collect_routes(intake_app.routes)
    all_routes = main_routes | intake_routes
    route_patterns = [
        (
            route,
            re.compile("^" + re.escape(re.sub(r"\{[^}]+\}", "__PARAM__", route)).replace("__PARAM__", r"[^/]+") + "$"),
        )
        for route in all_routes if route.startswith("/")
    ]
    static_dir = ROOT / "line" / "static"
    static_files = {p.name for p in static_dir.iterdir() if p.is_file()}

    def _route_exists(raw_ref: str, *, allow_prefix: bool = False) -> bool:
        path = re.sub(r"\$\{[^}]+\}", "__PARAM__", raw_ref).split("?", 1)[0].split("#", 1)[0]
        if path.startswith("/static/"):
            rel = path.removeprefix("/static/")
            return rel in static_files or (static_dir / rel).is_file()
        if path.endswith("/"):
            return any(r.startswith(path) for r in all_routes)
        if path in all_routes or any(pattern.match(path) for _, pattern in route_patterns):
            return True
        if "__PARAM__" in path or allow_prefix:
            suffix = "/[^/]+" if allow_prefix else "$"
            ref_pattern = re.compile("^" + re.escape(path).replace("__PARAM__", r"[^/]+") + suffix)
            return any(ref_pattern.match(route) for route in all_routes if route.startswith("/"))
        return False

    literal_re = re.compile(r"""(['"`])(/(?:api|line-|static)/[^'"`\s<>\\]*)\1""")
    base_var_re = re.compile(r"""(?:const|let|var)\s+[A-Za-z_]\w*\s*=\s*(['"`])(/(?:api|line-|static)/[^'"`\s<>\\]*)\1""")
    missing: list[str] = []
    for asset in sorted(static_dir.iterdir()):
        if asset.suffix not in {".html", ".js"} or not asset.is_file():
            continue
        text = asset.read_text(encoding="utf-8")
        base_prefixes = {ref for _, ref in base_var_re.findall(text)}
        for _, ref in literal_re.findall(text):
            if ref.endswith("/static/") or ref.endswith("/api/"):
                continue
            if ref == "/api/v1/line/mobile-admin/notification-task-actions/${command}":
                commands = re.search(r"const command = customerBinding \? '([^']+)' : '([^']+)';", text)
                assert commands is not None, f"{asset.name}: cannot resolve {ref}"
                for command in commands.groups():
                    concrete_ref = ref.replace("${command}", command)
                    if not _route_exists(concrete_ref):
                        missing.append(f"{asset.name}: {concrete_ref}")
                continue
            if not _route_exists(ref, allow_prefix=(ref in base_prefixes)):
                missing.append(f"{asset.name}: {ref}")

    assert missing == []
    for registration_path in (
        "/api/v1/line/identity/registration/passbook",
        "/api/v1/line/identity/registration/preview",
        "/api/v1/line/identity/registration/apply",
        "/api/v1/line/identity/registration/status",
    ):
        assert registration_path in intake_routes
        assert registration_path not in main_routes


def test_runtime_config_exposes_staff_schedule_liff_id_when_configured(monkeypatch) -> None:
    monkeypatch.setenv("LINE_LIFF_ID", "shared-liff-id")
    monkeypatch.delenv("LINE_STAFF_SCHEDULE_LIFF_ID", raising=False)
    assert line_identity.identity_runtime_config().data.staff_schedule_liff_id is None

    monkeypatch.setenv("LINE_STAFF_SCHEDULE_LIFF_ID", "your_liff_id_here")
    assert line_identity.identity_runtime_config().data.staff_schedule_liff_id is None

    monkeypatch.setenv("LINE_STAFF_SCHEDULE_LIFF_ID", "dedicated-schedule-liff-id")
    config = line_identity.identity_runtime_config().data
    assert config.liff_id == "shared-liff-id"
    assert config.staff_schedule_liff_id == "dedicated-schedule-liff-id"


def test_staff_schedule_postpone_uses_dedicated_liff_id_and_reports_missing_write_scope() -> None:
    source = (ROOT / "line/static/staff_schedule.html").read_text(encoding="utf-8")
    assert "config.staff_schedule_liff_id" in source

    script = source.split("<script>", 1)[1].split(
        'document.getElementById("loadSchedule").addEventListener', 1
    )[0]
    runner = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const nodes = new Map();
const node = () => ({ style: {}, append() {}, appendChild() {}, replaceChildren() {}, addEventListener() {} });
const initCalls = [];
const context = vm.createContext({
  AbortController, crypto, setTimeout, clearTimeout,
  URLSearchParams,
  Intl,
  location: { search: '?case_no=C-1&mode=postpone&group_reply=1', origin: 'https://liff.example.test' },
  fetch: async () => ({
    json: async () => ({ data: { liff_id: 'shared-liff', staff_schedule_liff_id: 'schedule-liff' } }),
  }),
  document: {
    head: { append() {} },
    createElement: node,
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, node());
      return nodes.get(id);
    },
  },
  liff: {
    async init(opts) { initCalls.push(opts.liffId); },
    isLoggedIn: () => true,
    getIDToken: () => 'tok-1',
    isInClient: () => true,
    getContext: () => ({ type: 'group', scope: ['openid', 'profile'] }),
    sendMessages: async () => {},
  },
});
const evaluate = (s) => vm.runInContext(s, context);
evaluate(SOURCE);
evaluate(`
  loadPostponeCase = async () => {};
  postponeCheck = { status: 'ready', intent: { case_no: 'C-1', assignment_id: 1, dates: [] } };
`);
(async () => {
  await evaluate('init()');
  assert.deepEqual(initCalls, ['schedule-liff']);
  await evaluate('submitPostponeProposal()');
  assert.match(nodes.get('postponeActionNotice').textContent, /chat_message\.write/);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""".replace("SOURCE", json.dumps(script))
    subprocess.run(["node"], input=runner, text=True, encoding="utf-8", check=True, timeout=10)
