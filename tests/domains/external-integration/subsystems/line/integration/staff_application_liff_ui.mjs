import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const file = name => readFileSync('line/static/' + name + '.html', 'utf8');
const script = source => source.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
const tick = () => new Promise(resolve => setImmediate(resolve));
const store = (map = new Map()) => ({
  getItem: key => map.get(key) ?? null,
  setItem: (key, value) => map.set(key, value),
  removeItem: key => map.delete(key),
});
async function launch(name, respond, {sessionStorage = store(), localStorage = store()} = {}) {
  const markup = file(name);
  const page = {reads: [], navigation: [], focused: null};
  class Element {
    children = [];
    events = {};
    attributes = {};
    value = '';
    valid = true;
    validity = {valid: true};
    checked = false;
    disabled = false;
    hidden = false;
    open = false;
    textContent = '';
    addEventListener(key, callback) { this.events[key] = callback; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
    querySelector() { return this.children[0].children[0]; }
    querySelectorAll(selector) {
      const fields = Object.values(nodes).flatMap(node => node.children.map(label => label.children[0])).filter(Boolean);
      const name = selector.match(/name="([^"]+)"/)?.[1];
      if (name) return fields.filter(field => field.name === name && field.checked);
      if (selector === '.field-error') return Object.entries(nodes).filter(([key]) => key.startsWith('err-')).map(([, val]) => val);
      return [...fields, ...Object.values(nodes)].filter(field => field.attributes?.['aria-invalid']);
    }
    focus() { page.focused = this; }
    closest() { return this; }
    scrollIntoView() {}
    showModal() { this.open = true; }
    close() { this.open = false; this.events.close?.(); }
    reset() {
      for (const [id, node] of Object.entries(nodes)) {
        if (id.startsWith('f-')) node.value = '';
      }
      for (const label of Object.values(nodes).flatMap(node => node.children).filter(x => x.className === 'pill-item')) {
        label.children[0].checked = false;
      }
    }
  }
  const nodes = {};
  for (const match of markup.matchAll(/<[a-z][a-z0-9]*\b[^>]*\bid="([^"]+)"[^>]*>/gi)) {
    const [, id] = match;
    assert.ok(!nodes[id], 'duplicate element id: ' + id);
    nodes[id] = new Element();
    nodes[id].hidden = /\shidden(?:\s|>)/.test(match[0]);
    nodes[id].disabled = /\sdisabled(?:\s|>)/.test(match[0]);
  }
  page.nodes = nodes;
  let finishInit;
  const window = {
    sessionStorage, localStorage, scrollTo() {},
    addEventListener(key, callback) { page[key] = callback; },
    location: {href: 'https://isolated.test', assign(path) { page.navigation.push(path); }},
  };
  const liff = {
    init: () => new Promise(resolve => { finishInit = resolve; }),
    isLoggedIn: () => true,
    getIDToken: () => 'isolated-id-token',
  };
  vm.runInNewContext(script(markup), {
    window,
    document: {
      getElementById: id => nodes[id],
      createElement: () => new Element(),
      head: {
        append(element) {
          assert.equal(element.src, 'https://static.line-scdn.net/liff/edge/2/sdk.js');
          window.liff = liff;
          element.onload();
        },
      },
    },
    fetch: async (path, request) => {
      page.reads.push([path, request]);
      if (path === '/api/v1/line/identity/runtime-config') {
        assert.equal(request.cache, 'no-store');
        return {ok: true, json: async () => ({data: {liff_id: 'isolated'}})};
      }
      const body = JSON.parse(request.body);
      assert.equal(request.method, 'POST');
      assert.equal(body.id_token, 'isolated-id-token');
      assert.ok(!('line_user_id' in body));
      const result = await respond(path, body);
      return {ok: true, json: async () => ({data: result})};
    },
    crypto,
  }, {filename: name + '.html'});
  await tick();
  page.completeIdentity = async () => { finishInit(); await tick(); };
  return page;
}

test('gateway shows exactly two inert cards before LIFF initialization', async () => {
  assert.match(file('gateway'), /staff_entry: '\/line-staff-gateway'/);
  assert.match(file('gateway'), /staff_application: '\/line-staff-application'/);
  assert.doesNotMatch(file('staff_gateway'), /查詢審核進度/);
  const {nodes, completeIdentity, navigation} = await launch('staff_gateway', () => assert.fail('unexpected API'));
  assert.ok(nodes['go-new-staff'].disabled && nodes['go-existing-bind'].disabled);
  nodes['go-new-staff'].events.click();
  assert.deepEqual(navigation, []);
  await completeIdentity();
  assert.ok(!nodes['go-new-staff'].disabled && !nodes['go-existing-bind'].disabled);
  nodes['go-new-staff'].events.click();
  nodes['go-existing-bind'].events.click();
  assert.deepEqual(navigation, ['/line-staff-application', '/line-identity?target=staff_verification&direct=1']);
});

test('app validates before submit, masks preview and replays a lost response on the same UUID', async () => {
  const submissions = [];
  const preflights = [];
  const respond = (path, body) => {
    if (path.endsWith('/preflight')) {
      preflights.push(body);
      return submissions.length ? {status: 'pending', application_id: '1042'} : {status: 'eligible'};
    }
    assert.ok(path.endsWith('/submit'), path);
    submissions.push(body);
    if (submissions.length === 1) throw new Error('response lost after commit');
    return {status: 'pending', application_id: '1042'};
  };
  const sessionStorage = store();
  const localStorage = store();
  const page = await launch('staff_application', respond, {sessionStorage, localStorage});
  const n = page.nodes;
  const submit = () => n['staff-reg-form'].events.submit({preventDefault() {}});
  assert.ok(n['staff-reg-form'].hidden);
  await page.completeIdentity();
  assert.ok(!n['staff-reg-form'].hidden);
  submit();
  assert.equal(page.focused, n['f-name']);
  assert.ok(!n['err-name'].hidden);
  assert.equal(submissions.length, 0);
  assert.doesNotMatch(file('staff_application'), /type="file"|下廚料理能力/);
  assert.equal(n['group-regions'].children.length, 16);
  for (const [id, value] of Object.entries({name: '隔離測試', 'identity-card': 'ｚｚ０００１１１',
    birthday: '1990-01-01', phone: '0900000000', email: 'example@example.invalid', city: '其他',
    address: '隔離地址', 'bank-branch': '0010002', 'account-no': '0000123456', 'min-days': '4', 'max-days': '28'})) {
    n['f-' + id].value = value;
  }
  n['copy-name'].checked = true;
  n['copy-name'].events.change();
  n['f-name'].value = '隔離測試更新';
  n['f-name'].events.input();
  assert.equal(n['f-account-name'].value, '隔離測試更新');
  function check(group, index) {
    const target = n['group-' + group].children[index].children[0];
    target.checked = true;
    n['staff-reg-form'].events.change({target});
    return target;
  }
  check('rest', 0);
  check('babies', 0);
  const regular = check('holidays-yes', 0);
  const off = check('holidays-no', 0);
  assert.equal(regular.checked, false);
  check('holidays-yes', 1);
  assert.equal(off.checked, false);
  submit();
  assert.ok(n['confirm-modal'].open);
  const summary = n['confirm-summary'].children.flatMap(row => row.children.map(child => child.textContent)).join(' ');
  assert.match(summary, /•••• 3456/);
  assert.doesNotMatch(summary, /0000123456/);
  const first = n['btn-final-submit'].events.click();
  await n['btn-final-submit'].events.click();
  await first;
  assert.equal(submissions.length, 1);
  assert.ok(!n['confirm-error'].hidden);
  await n['btn-final-submit'].events.click();
  assert.equal(submissions.length, 2);
  assert.equal(submissions[0].submission_id, submissions[1].submission_id);
  assert.equal(submissions[0].profile.identity_card, 'ZZ000111');
  assert.deepEqual(submissions[0].bank, {bank_code: '001', branch_code: '0002', account_no: '0000123456', account_holder: '隔離測試更新'});
  assert.deepEqual(submissions[0].preferences.holiday_availability, ['農曆春節']);
  assert.equal(n['receipt-app-id'].textContent, '#1042');
  const reopened = await launch('staff_application', respond, {localStorage});
  await reopened.completeIdentity();
  assert.equal(preflights.at(-1).submission_id, submissions[0].submission_id);
  assert.equal(reopened.nodes['receipt-app-id'].textContent, '#1042');
  assert.ok(reopened.nodes['staff-reg-form'].hidden);
  assert.equal(submissions.length, 2);
});

test('preflight blocks existing LINE bindings before the form opens', async () => {
  const {nodes, completeIdentity} = await launch('staff_application', path => {
    assert.ok(path.endsWith('/preflight'));
    return {status: 'already_bound'};
  });
  await completeIdentity();
  assert.ok(nodes['staff-reg-form'].hidden && nodes['screen-receipt'].hidden);
  assert.match(nodes['identity-status'].textContent, /已綁定/);
});
