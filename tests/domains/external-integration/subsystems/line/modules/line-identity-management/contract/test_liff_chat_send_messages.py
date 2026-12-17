"""Contract tests for LIFF chat sendMessages() across register, identity, and staff application pages."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())


def _run_node(harness: str) -> dict:
    result = subprocess.run(
        ["node"],
        input=harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _run_register(
    *,
    kind: str = "subsidy",
    action: str = "apply",
    identity_status: str = "pending_approval",
    in_client: bool = True,
    context_type: str = "utou",
    scope: tuple[str, ...] = ("chat_message.write",),
    send_error: bool = False,
    custom_messages: dict[str, str] | None = None,
) -> dict:
    source = (ROOT / "line/static/register.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    settings = json.dumps({
        "kind": kind,
        "action": action,
        "identity_status": identity_status,
        "in_client": in_client,
        "context_type": context_type,
        "scope": list(scope),
        "send_error": send_error,
        "custom_messages": custom_messages,
    })
    harness = r"""
const vm = require('node:vm');
const settings = SETTINGS;
const elements = new Map();
class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.disabled = false; this.hidden = false;
    this.style = { display: 'none' };
    this.dataset = {};
    this.classList = { add(){}, remove(){}, toggle(){} };
  }
  closest() { return this; }
  querySelector() { return new Element(); }
  appendChild() {}
  focus() {}
  addEventListener() {}
  reset() {}
}
const body = new Element();
body.dataset.registrationKind = settings.kind;
const get = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
const statusEl = get('statusMessage');
const successCard = get('successCard');
const messages = [];
const context = vm.createContext({
  settings,
  document: {
    body,
    addEventListener(){},
    getElementById: get,
    querySelector: () => new Element(),
    querySelectorAll: () => [],
    createElement: () => new Element(),
  },
  window: { addEventListener(){}, location: { search: '', origin: 'https://line.example.test', pathname: '/line-registration', href: 'https://line.example.test/line-registration' } },
  location: { search: '', origin: 'https://line.example.test', pathname: '/line-registration', replace(){} },
  URL, URLSearchParams, console, AbortController,
  setTimeout: cb => { cb(); return 1; }, clearTimeout(){},
  crypto: { randomUUID: () => '11111111-1111-4111-8111-111111111111' },
  sessionStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  liff: {
    isInClient: () => settings.in_client,
    getContext: () => ({ type: settings.context_type, scope: settings.scope }),
    sendMessages: async values => { if (settings.send_error) throw new Error('send failed'); messages.push(values); },
  },
  fetch: async (url) => {
    if (url.endsWith('/registration/apply') || url.endsWith('/registration/status')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          data: {
            registration_id: 2026,
            identity_status: settings.identity_status,
            status: settings.identity_status === 'pending_approval' ? 'pending' : settings.identity_status,
            client_id: null,
            beclass_record_id: null,
            case_no: settings.identity_status === 'approved' ? 'A115009' : null,
          },
        }),
      };
    }
    throw new Error('Unexpected fetch: ' + url);
  },
});
vm.runInContext(SOURCE, context);
(async () => {
  await vm.runInContext(`(async () => {
    currentIdToken = 'id-token';
    runtimePage = { success_description: '' };
    if (settings.custom_messages) {
      liffChatMessages = { ...DEFAULT_LIFF_CHAT_MESSAGES, ...settings.custom_messages };
    }
    if (settings.action === 'apply') {
      await applyRegistration({ submissionId: 'sub-1', body: '{}' });
    } else {
      await queryRegistrationStatus({ fromCompletion: false });
    }
  })()`, context);
  process.stdout.write(JSON.stringify({ messages, successDisplay: successCard.style.display, statusText: statusEl.textContent }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SETTINGS", settings).replace("SOURCE", json.dumps(source))
    return _run_node(harness)


def _run_identity(
    *,
    purpose: str = "staff_verification",
    apply_status: str = "bound",
    action: str = "submit",
    in_client: bool = True,
    context_type: str = "utou",
    scope: tuple[str, ...] = ("chat_message.write",),
    send_error: bool = False,
    case_no: str | None = "A115001",
    custom_messages: dict[str, str] | None = None,
) -> dict:
    source = (ROOT / "line/static/identity.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    settings = json.dumps({
        "purpose": purpose,
        "apply_status": apply_status,
        "action": action,
        "in_client": in_client,
        "context_type": context_type,
        "scope": list(scope),
        "send_error": send_error,
        "case_no": case_no,
        "custom_messages": custom_messages,
    })
    harness = r"""
const vm = require('node:vm');
const settings = SETTINGS;
const elements = new Map();
class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.disabled = false; this.hidden = true;
    this.className = '';
    this.style = {};
    this.classList = { add(){}, remove(){}, toggle(){} };
  }
  querySelector() { return new Element(); }
  append() {}
  focus() {}
  addEventListener() {}
  reset() {}
}
const get = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
const storage = new Map();
const messages = [];
class FakeFormData {
  entries() { return [['name', '王月嫂'], ['phone', '0900000000']].values(); }
}
const context = vm.createContext({
  settings,
  FormData: FakeFormData,
  document: {
    getElementById: get,
    querySelector: () => new Element(),
    querySelectorAll: () => [],
    createElement: () => new Element(),
  },
  window: { location: { search: '', origin: 'https://line.example.test' } },
  location: { search: '', hash: '', origin: 'https://line.example.test', replace(){}, assign(){} },
  URL, URLSearchParams, console, AbortController,
  setTimeout: cb => { cb(); return 1; }, clearTimeout(){},
  crypto: { randomUUID: () => 'attempt-1' },
  sessionStorage: { getItem: k => storage.get(k) || null, setItem: (k,v) => storage.set(k,v), removeItem: k => storage.delete(k) },
  liff: {
    isInClient: () => settings.in_client,
    getContext: () => ({ type: settings.context_type, scope: settings.scope }),
    sendMessages: async values => { if (settings.send_error) throw new Error('send failed'); messages.push(values); },
  },
  fetch: async (url) => {
    if (url.endsWith('/preview')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          data: {
            status: 'matched',
            expected_version: 3,
            preview_fingerprint: 'a'.repeat(64),
            candidate: settings.case_no ? { currently_bound: false, case_no: settings.case_no } : { currently_bound: false },
          },
        }),
      };
    }
    if (url.endsWith('/apply') || url.endsWith('/binding-result')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          data: {
            status: settings.apply_status,
            receipt_identity: 'rec-1',
            preview_fingerprint: 'a'.repeat(64),
            case_no: settings.case_no,
          },
        }),
      };
    }
    throw new Error('Unexpected fetch: ' + url);
  },
});
vm.runInContext(SOURCE, context);
(async () => {
  await vm.runInContext(`(async () => {
    idToken = 'id-token';
    flowId = 'flow-1';
    if (settings.custom_messages) {
      liffChatMessages = { ...DEFAULT_LIFF_CHAT_MESSAGES, ...settings.custom_messages };
    }
    const def = definitions[settings.purpose];
    const previewBox = document.getElementById('identity-preview');
    const button = document.createElement('button');
    if (settings.action === 'submit') {
      await submitForm({ preventDefault(){}, target: { reset(){} } }, def, button, previewBox);
    } else {
      pendingBinding = { flow_id: flowId, purpose: def.purpose, attempt_id: 'attempt-1' };
      await readBindingResult(def, previewBox);
    }
  })()`, context);
  const previewBox = get('identity-preview');
  process.stdout.write(JSON.stringify({ messages, previewHidden: previewBox.hidden, msgText: get('message').textContent }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SETTINGS", settings).replace("SOURCE", json.dumps(source))
    return _run_node(harness)


def _run_staff_application(
    *,
    status: str = "pending",
    notify_chat: bool = True,
    in_client: bool = True,
    context_type: str = "utou",
    scope: tuple[str, ...] = ("chat_message.write",),
    send_error: bool = False,
    custom_messages: dict[str, str] | None = None,
) -> dict:
    source = (ROOT / "line/static/staff_application.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
    settings = json.dumps({
        "status": status,
        "notify_chat": notify_chat,
        "in_client": in_client,
        "context_type": context_type,
        "scope": list(scope),
        "send_error": send_error,
        "custom_messages": custom_messages,
    })
    harness = r"""
const vm = require('node:vm');
const settings = SETTINGS;
const elements = new Map();
class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.disabled = false; this.hidden = true;
    this.open = false; this.checked = false; this.validity = { valid: true };
    this.className = '';
  }
  querySelector() { return new Element(); }
  querySelectorAll() { return []; }
  append() {}
  replaceChildren() {}
  addEventListener() {}
  close() { this.open = false; }
  showModal() { this.open = true; }
  reset() {}
}
const get = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
const messages = [];
const context = vm.createContext({
  settings,
  document: {
    getElementById: get,
    createElement: () => new Element(),
  },
  window: {
    addEventListener(){},
    scrollTo(){},
    location: { href: 'https://line.example.test/line-staff-application' },
    sessionStorage: { getItem: () => null, setItem(){} },
    localStorage: { getItem: () => null, setItem(){} },
  },
  console,
  liff: {
    isInClient: () => settings.in_client,
    getContext: () => ({ type: settings.context_type, scope: settings.scope }),
    sendMessages: async values => { if (settings.send_error) throw new Error('send failed'); messages.push(values); },
  },
  fetch: async () => ({
    ok: false,
    json: async () => ({}),
  }),
});
vm.runInContext(SOURCE, context);
(async () => {
  await vm.runInContext(`(async () => {
    if (settings.custom_messages) {
      liffChatMessages = { ...DEFAULT_LIFF_CHAT_MESSAGES, ...settings.custom_messages };
    }
    updateScreen({ status: settings.status, application_id: 'app-99' }, { notifyChat: settings.notify_chat });
  })()`, context);
  process.stdout.write(JSON.stringify({ messages, receiptHidden: get('screen-receipt').hidden, title: get('receipt-title').textContent }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""".replace("SETTINGS", settings).replace("SOURCE", json.dumps(source))
    return _run_node(harness)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("subsidy", "已完成市民需求調查填寫。"),
        ("non_citizen", "已完成非市民到宅月子服務申請。"),
    ],
)
def test_register_page_sends_liff_chat_message_once_on_pending_approval(kind, expected):
    result = _run_register(kind=kind)
    assert result["successDisplay"] == "block"
    assert result["messages"] == [[{"type": "text", "text": expected}]]


def test_register_page_expands_registration_id_and_skips_reopen_or_ineligible():
    custom = _run_register(
        kind="subsidy",
        custom_messages={"liff-registration-submitted-citizen": "已收到需求 {registration_id}"},
    )
    assert custom["messages"] == [[{"type": "text", "text": "已收到需求 2026"}]]

    for kwargs in (
        {"action": "status"},
        {"identity_status": "approved"},
        {"in_client": False},
        {"context_type": "group"},
        {"scope": ()},
        {"send_error": True},
    ):
        res = _run_register(**kwargs)
        assert res["successDisplay"] == "block"
        assert res["messages"] == []


@pytest.mark.parametrize(
    ("purpose", "expected"),
    [
        ("customer_binding", "已完成客戶 LINE 身分綁定。"),
        ("staff_verification", "已完成月嫂 LINE 身分綁定。"),
        ("admin_binding", "已完成工會帳號 LINE 綁定。"),
    ],
)
def test_identity_page_sends_liff_chat_message_for_each_role_when_bound(purpose, expected):
    res = _run_identity(purpose=purpose)
    assert res["previewHidden"] is False
    assert res["messages"] == [[{"type": "text", "text": expected}]]


def test_identity_page_skips_existing_recheck_or_ineligible_and_never_blocks():
    for kwargs in (
        {"apply_status": "existing"},
        {"action": "read"},
        {"in_client": False},
        {"context_type": "room"},
        {"scope": ()},
        {"send_error": True},
    ):
        res = _run_identity(**kwargs)
        assert res["previewHidden"] is False
        assert res["messages"] == []


def test_staff_application_page_sends_only_on_first_pending_submission():
    sent = _run_staff_application(status="pending", notify_chat=True)
    assert sent["receiptHidden"] is False
    assert sent["messages"] == [[{"type": "text", "text": "已送出新月嫂加入申請。"}]]

    for kwargs in (
        {"notify_chat": False},
        {"status": "approving"},
        {"in_client": False},
        {"context_type": "group"},
        {"scope": ()},
        {"send_error": True},
    ):
        res = _run_staff_application(**kwargs)
        assert res["receiptHidden"] is False
        assert res["messages"] == []
