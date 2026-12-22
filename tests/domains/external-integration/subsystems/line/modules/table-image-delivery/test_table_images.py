"""Table picture snapshots, independent actions and the scoped read boundary."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from infrastructure.line.table_image_renderer import render_table_image
from subsystems.line.table_image_contracts import TableDocument, TableSection, information_document
from subsystems.line.table_image_links import image_url, image_claim
from subsystems.line.table_image_messages import with_table_images, DOCUMENTS_KEY
from subsystems.line.table_image_query import LineTableImageQuery, TableImageNotFound
from subsystems.scheduling.matching_line_cards import candidate_contact_information_card, customer_confirmation_card

NOW = datetime(2026, 10, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def configuration(monkeypatch):
    monkeypatch.setenv('LINE_PUBLIC_BASE_URL', 'https://pictures.example.invalid')
    monkeypatch.setenv('LINE_CHANNEL_SECRET', 'table-image-test-key-not-a-production-secret')


def document():
    return TableDocument('訂單資訊－1', 'DEMO-001', (
        TableSection('服務約定', ('項目', '內容'), (('服務日期', '2026-12-09 ～ 2027-01-07'), ('備註', '完整長內容' * 50))),))


def token(key='delivery:demo', index=0):
    return urlsplit(image_url(key, index, NOW)).path.rsplit('/', 1)[-1]


def test_links_hide_source_identity_and_are_authenticated_expiring_and_purpose_bound():
    reference = token('delivery:private-case-reference')
    assert 'private-case-reference' not in reference
    assert image_claim(reference, NOW)['key'] == 'delivery:private-case-reference'
    with pytest.raises(ValueError):
        image_claim(reference, NOW + timedelta(days=7))
    changed = reference[:20] + ('a' if reference[20] != 'a' else 'b') + reference[21:]
    for invalid in (changed, reference.replace('lti_', 'mcf_', 1), 'invalid', 'lti_' + 'a' * 1600):
        with pytest.raises(ValueError):
            image_claim(invalid, NOW)


def test_invalid_link_never_opens_a_database():
    def forbidden():
        pytest.fail('invalid bearer link must be rejected before opening a database')
    with pytest.raises(TableImageNotFound):
        LineTableImageQuery(forbidden, render_table_image, lambda: NOW).read('invalid')


def test_retired_download_key_only_keeps_existing_table_images_working(monkeypatch):
    from subsystems.line.table_image_contracts import TableImageUnavailable

    monkeypatch.delenv('LINE_CHANNEL_SECRET')
    monkeypatch.setenv('MATCHING_CONFIRMATION_DOWNLOAD_TOKEN_SECRET', 'legacy-test-key')
    assert image_claim(token(index=2), NOW)['index'] == 2
    with pytest.raises(TableImageUnavailable):
        token(index=3)


@pytest.mark.parametrize('environment', ['production', 'development'])
def test_picture_links_work_with_internal_cipher_without_env_secret(monkeypatch, environment):
    monkeypatch.setenv('APP_ENV', environment)
    monkeypatch.delenv('MATCHING_CONFIRMATION_DOWNLOAD_TOKEN_SECRET', raising=False)
    monkeypatch.delenv('LINE_CHANNEL_SECRET', raising=False)
    issued = token()
    assert issued.startswith('lti_')


@pytest.mark.parametrize('flow', ['candidate', 'customer'])
def test_send_route_returns_a_closed_unavailable_result_when_image_setup_is_missing(monkeypatch, flow):
    from fastapi import HTTPException
    from subsystems.line.table_image_contracts import TableImageUnavailable
    from subsystems.access.authentication_session import AdminPrincipal
    from api.routes import candidate_contact_pool, matches
    def unavailable(*_, **__): raise TableImageUnavailable('private configuration detail')
    principal = AdminPrincipal(1, 'test', '測試', 'system_admin')
    request = SimpleNamespace(actor='test', info_type=1, event_key='demo', preview_fingerprint='preview', expected_version=0, note='推薦確認')
    if flow == 'candidate':
        monkeypatch.setattr(candidate_contact_pool, '_require_actor', lambda *_: None)
        monkeypatch.setattr(candidate_contact_pool, 'workflow', SimpleNamespace(send_information=unavailable))
        request.resend = False
        operation = lambda: candidate_contact_pool.send_candidate_information('DEMO-001', 1, request, principal)
    else:
        monkeypatch.setattr(matches, '_require_matching_actor', lambda *_: None)
        monkeypatch.setattr(matches, 'matching_notifications', SimpleNamespace(request_customer_confirmation=unavailable))
        operation = lambda: matches.send_matching_plan_customer_confirmation_route(request, 'DEMO-001', 1, principal)
    with pytest.raises(HTTPException) as captured:
        operation()
    assert captured.value.status_code == 503
    assert 'private configuration detail' not in str(captured.value.detail)


def test_transport_logs_redact_picture_capabilities_without_breaking_access_formatting():
    import logging
    import httpx
    from infrastructure.line.table_image_logging import TableImageLinkFilter
    from uvicorn.logging import AccessFormatter
    reference = token()
    path = '/api/v1/line/table-images/' + reference
    access = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s - "%s %s HTTP/%s" %d',
        ('127.0.0.1', 'GET', path, '1.1', 200), None)
    TableImageLinkFilter().filter(access)
    assert reference not in AccessFormatter('%(message)s').format(access)
    assert access.args[-1] == 200
    relay = logging.LogRecord('httpx', logging.INFO, '', 0, 'HTTP Request: %s %s "%s %d %s"',
        ('POST', httpx.URL('https://private.invalid/internal/v1/line-media/table-images/' + reference), 'HTTP/1.1', 200, 'OK'), None)
    TableImageLinkFilter().filter(relay)
    assert reference not in relay.getMessage()


def test_picture_reads_only_the_committed_delivery_snapshot_without_mutation():
    original = document()
    calls = []
    @contextmanager
    def unit():
        def read(key, index):
            calls.append((key, index))
            return original
        # No commit, current-case query, configuration or provider capability.
        yield SimpleNamespace(delivery_tasks=SimpleNamespace(table_image_document=read))
    content = LineTableImageQuery(unit, render_table_image, lambda: NOW).read(token())
    assert calls == [('delivery:demo', 0)]
    image = Image.open(BytesIO(content))
    assert image.format == 'PNG'
    assert 300 < image.width <= 1024
    assert 300 < image.height <= 1024


def test_long_table_image_fits_line_flex_size_without_cropping():
    long_table = TableDocument('訂單資訊－2', 'DEMO-001', (
        TableSection('服務約定', ('項目', '內容'), (('項目', '內容'),) * 32),
    ))
    content = render_table_image(long_table)
    assert len(content) <= 1_000_000
    image = Image.open(BytesIO(content)).convert('RGB')
    assert image.height == 1024
    assert image.width < image.height
    # A complete render keeps the white margin beneath the last row.
    assert image.getpixel((image.width // 2, image.height - 2)) == (255, 255, 255)


def test_candidate_picture_keeps_willingness_actions_in_a_separate_card():
    sections = (('服務約定', (('每日時數', '8'),)),)
    old = json.loads(candidate_contact_information_card('DEMO-001', 1, sections, 'interaction'))
    result = with_table_images(old, (document(),), 'delivery:demo', NOW, candidate=True)
    cards = result['contents']['contents']
    assert len(cards) == 2 and cards[0]['hero']['type'] == 'image'
    assert cards[1]['footer'] == old['contents']['footer']
    assert [node['text'] for node in cards[1]['body']['contents']] == [
        '訂單編號：DEMO-001', '請確認檔期與條件後回覆是否願意承接。', '有疑問請直接聯絡工會。',
    ]
    assert result[DOCUMENTS_KEY][0]['document'] == asdict(document())
    assert '每日時數' not in json.dumps(cards[1], ensure_ascii=False)


def test_clearing_candidate_description_does_not_copy_owner_rows_into_the_action_card():
    from subsystems.line.message_copy_catalog import default_copy_templates, render_copy_payload
    key = 'card-candidate-information-1'
    template = default_copy_templates()[key]
    values = json.loads(template['content'])
    field = next(field for field in template['copy_fields'] if field['kind'] == 'body')
    values[field['id']] = ''
    payload = json.loads(candidate_contact_information_card('DEMO-001', 1,
        (('月嫂薪資', (('預估總薪資', 'NT$ 50,000'),)),), 'interaction'))
    updated = render_copy_payload({'templates': []}, key, payload, {'case_no': 'DEMO-001'}, json.dumps(values))
    result = with_table_images(updated, (document(),), 'delivery:demo', NOW, candidate=True)
    action = result['contents']['contents'][-1]
    assert action['footer'] == payload['contents']['footer']
    assert [node['text'] for node in action['body']['contents']] == [
        '訂單編號：DEMO-001', '有疑問請直接聯絡工會。',
    ]
    assert 'NT$ 50,000' not in str(action)


def test_weekly_picture_has_no_spurious_action_card():
    old = json.loads(candidate_contact_information_card('DEMO-001', 3, (('每週服務', (('週一', '8'),)),), 'interaction'))
    result = with_table_images(old, (document(),), 'delivery:demo', NOW, candidate=True)
    assert len(result['contents']['contents']) == 1


@pytest.mark.parametrize('key', [None, 'delivery:demo'], ids=['preview', 'delivery'])
def test_formal_package_keeps_customer_actions_in_a_separate_card(key):
    old = json.loads(customer_confirmation_card('DEMO-001', ({'id': 1, 'name': '範例月嫂'},), (), (), (), 'interaction', '確認說明'))
    result = with_table_images(old, (document(), document(), document()), key, NOW)
    cards = result['contents']['contents']
    assert [card['hero']['type'] for card in cards[:-1]] == ['image'] * 3
    assert '範例月嫂' not in str(cards)
    assert cards[-1] == old['contents']['contents'][-1]
    assert len(result[DOCUMENTS_KEY]) == 3


@pytest.mark.parametrize('profile_count', [1, 4])
def test_formal_composition_enqueues_one_snapshot_whose_capabilities_resolve_its_documents(profile_count):
    from infrastructure.line.messaging_api_adapter import _request_body
    from subsystems.line.message_copy_catalog import default_copy_templates
    from domains.line.identities import LineUserId
    from domains.scheduling.matching_communication import MatchingPlanReference, MatchingNotificationKind
    from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
    from subsystems.scheduling.matching_notification_application import MatchingNotificationApplication
    pending = []
    repository = SimpleNamespace(append_notification_intent=lambda **_: 17,
        open_interaction=lambda **_: None, project_intent=lambda *_: None)
    def enqueue(request):
        pending.append(request)
        return SimpleNamespace(task_id=23)
    unit = SimpleNamespace(matching_notifications=repository,
        delivery_tasks=SimpleNamespace(enqueue=enqueue))
    template = default_copy_templates()['card-customer-confirmation']
    values = json.loads(template['content'])
    description = next(field for field in template['copy_fields'] if field['kind'] == 'body')
    values[description['id']] = '本案 {case_no} 的額外說明。\n\n請先核對服務日期。'
    unit.configurations = SimpleNamespace(get=lambda _: SimpleNamespace(revision=SimpleNamespace(value=1),
        definition_json=json.dumps({'templates': [{**template, 'content': json.dumps(values)}]})))
    command = SimpleNamespace(plan=MatchingPlanReference('DEMO-001', 1, 0),
        idempotency_key=IdempotencyKey('demo-confirmation'), fingerprint=SimpleNamespace(value='preview'),
        actor=ActorContext('test'), correlation_id=CorrelationId('demo-confirmation'))
    profile_ids = list(range(1, profile_count + 1))
    snapshot = dict(package_type='customer_confirmation', staff_web_profile_ids=profile_ids, order_information_1=({'line_sections': (
        {'title': '客戶付款約定', 'rows': (('客戶應付總額', 'NT$ 99,999'),)},)},),
        order_information_2=(), weekly_service_rows=())
    profiles = tuple({'id': profile_id, 'name': f'範例月嫂 {profile_id}',
                      'staff_web_url': f'https://pictures.example.invalid/staff/{profile_id}'}
                     for profile_id in profile_ids)
    payload = customer_confirmation_card('DEMO-001', profiles, (), (), (), 'interaction', '確認說明')
    application = MatchingNotificationApplication(None, lambda: NOW, availability_validator=lambda _: None)
    application._append_notification(unit, command, LineUserId('U-demo'), None,
        MatchingNotificationKind.CUSTOMER_PROFILES, snapshot, payload, 'interaction', 'customer_decision')
    assert len(pending) == 1
    delivery = pending[0]
    result = json.loads(delivery.payload_json)
    cards = result['contents']['contents']
    assert len(result[DOCUMENTS_KEY]) == 3
    for index, card in enumerate(cards[profile_count:-1]):
        claim = image_claim(urlsplit(card['hero']['url']).path.rsplit('/', 1)[-1], NOW)
        assert (claim['key'], claim['index']) == (delivery.idempotency_key.value, index)
    original = json.loads(payload)['contents']['contents'][-1]
    assert cards[-1]['footer'] == original['footer']
    assert cards[-1]['body']['contents'][:-1] == original['body']['contents']
    assert cards[-1]['body']['contents'][-1]['text'] == '本案 DEMO-001 的額外說明。\n\n請先核對服務日期。'
    assert 'NT$ 99,999' in str(result[DOCUMENTS_KEY])
    profile_message, first, second, weekly_message, decision_message = json.loads(_request_body(delivery))['messages']
    profile_links = [bubble['footer']['contents'][0]['action']['uri']
                     for bubble in profile_message['contents']['contents']]
    assert profile_links == [profile['staff_web_url'] for profile in profiles]
    assert [first['type'], second['type'], weekly_message['type']] == ['image'] * 3
    assert weekly_message['originalContentUrl'] == cards[-2]['hero']['url']
    assert decision_message['contents']['contents'] == [cards[-1]]


def test_snapshot_repository_uses_parameterized_key_and_closed_document_index():
    from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
    calls = []
    payload = {DOCUMENTS_KEY: [{'document': asdict(document())}]}
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, values): calls.append((sql, values))
        def fetchone(self): return {'payload_snapshot': json.dumps(payload)}
    repository = MySqlLineDeliveryTaskRepository(SimpleNamespace(cursor=Cursor))
    assert repository.table_image_document('delivery:demo', 0) == document()
    assert calls[0] == ('SELECT payload_snapshot FROM line_delivery_tasks WHERE idempotency_key=%s', ('delivery:demo',))
    with pytest.raises(LookupError):
        repository.table_image_document('delivery:demo', 1)


def test_compact_service_and_payment_layout_keeps_owner_values_without_recalculating_totals():
    result = information_document('訂單資訊－1', 'DEMO-001', ({'line_sections': (
        {'title': '服務約定', 'rows': (('案件編號', 'DEMO-001'), ('預計服務開始日', '2026-12-09'), ('每日服務時數', '8'))},
        {'title': '客戶付款約定', 'rows': (('訂金金額', 'NT$ 6,000'), ('預計訂金繳款日', '2026-11-25'), ('客戶應付總額', 'NT$ 99,999'))},
    )},), info_type=1)
    visible = str(asdict(result))
    for value in ('DEMO-001', '2026-12-09', '8', 'NT$ 6,000', '2026-11-25', 'NT$ 99,999'):
        assert value in visible


@pytest.mark.parametrize('candidate', [True, False], ids=['candidate', 'customer'])
def test_provider_sends_package_in_one_push_with_the_expected_native_images(candidate):
    from unittest.mock import Mock
    from api.routes import line_table_images as routes
    from infrastructure.line.messaging_api_adapter import LineMessagingApiAdapter, _request_body
    from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
    from shared_kernel.identities import IdempotencyKey
    from subsystems.line.table_image_contracts import weekly_document
    if candidate:
        card = candidate_contact_information_card('DEMO-001', 1, (('服務約定', (('每日時數', '8'),)),), 'interaction')
    else:
        card = customer_confirmation_card('DEMO-001', ({'id': 1, 'name': '範例月嫂'},), (), (), (), 'interaction', '確認說明')
    weekly = weekly_document('DEMO-001', ({
        'week_number': 1, 'week_start_date': '2026-12-09', 'week_end_date': '2026-12-15',
        'service_hours_per_day': 8, 'weekly_work_days': 5, 'weekly_hours': 40,
        'special_leave_text': '2026-12-10 區間假日',
    },))
    result = with_table_images(json.loads(card), (document(), document(), weekly), 'delivery:demo', NOW, candidate=candidate)
    request = SimpleNamespace(
        payload_json=json.dumps(result), idempotency_key=IdempotencyKey('delivery:demo'),
        recipient=SimpleNamespace(identity=SimpleNamespace(value='U-demo')),
    )
    session = Mock()
    session.post.return_value = SimpleNamespace(status_code=200, headers={'x-line-request-id': 'demo-request'})
    LineMessagingApiAdapter('fixture-token', session=session).send(request)
    session.post.assert_called_once()
    assert session.post.call_args.args == ('https://api.line.me/v2/bot/message/push',)
    wire = json.loads(session.post.call_args.kwargs['data'])
    assert wire['to'] == 'U-demo'
    *images, remaining = wire['messages']
    assert len(images) == 3
    for index, message in enumerate(images):
        url = result[DOCUMENTS_KEY][index]['url']
        assert message == {'type': 'image', 'originalContentUrl': url, 'previewImageUrl': url}
        claim = image_claim(urlsplit(url).path.rsplit('/', 1)[-1], NOW)
        assert (claim['key'], claim['index']) == ('delivery:demo', index)
    assert remaining['type'] == 'flex'
    assert remaining['contents']['contents'] == result['contents']['contents'][len(images):]
    assert 'footer' in remaining['contents']['contents'][-1]
    assert DOCUMENTS_KEY not in json.dumps(wire)
    assert '完整長內容' not in json.dumps(wire, ensure_ascii=False)
    snapshot = json.loads(request.payload_json)[DOCUMENTS_KEY]
    assert snapshot[2]['document']['sections'][0]['rows'][0][1].splitlines()[1] == '2026-12-10 區間假日'
    from subsystems.line.table_image_messages import admin_picture_payload
    display = admin_picture_payload(request.payload_json)
    assert DOCUMENTS_KEY not in display
    assert '/table-images/lti_' not in display
    assert DOCUMENTS_KEY in request.payload_json  # Original committed request is unchanged.

    @contextmanager
    def cursor():
        yield SimpleNamespace(execute=lambda *_: None, fetchone=lambda: {'payload_snapshot': request.payload_json})

    @contextmanager
    def unit():
        yield SimpleNamespace(delivery_tasks=MySqlLineDeliveryTaskRepository(SimpleNamespace(cursor=cursor)))

    now = NOW
    query = LineTableImageQuery(unit, render_table_image, lambda: now)
    web = FastAPI()
    web.include_router(routes.router)
    web.dependency_overrides[routes.get_table_image_query] = lambda: query
    with TestClient(web) as client:
        for message in images:
            response = client.get(urlsplit(message['previewImageUrl']).path)
            assert response.status_code == 200
            assert response.headers['content-type'] == 'image/png'
            assert len(response.content) <= 1_000_000
            assert max(Image.open(BytesIO(response.content)).size) <= 1024
        now += timedelta(days=7)
        assert client.get(urlsplit(images[0]['originalContentUrl']).path).status_code == 404

    # A job with two native images keeps its committed format on retry.
    del result[DOCUMENTS_KEY][2]['standalone']
    if not candidate:
        cards = result['contents']['contents']
        decision = cards.pop()
        cards[-1]['body']['contents'].extend(decision['body']['contents'][1:])
        cards[-1]['footer'] = decision['footer']
    request.payload_json = json.dumps(result)
    previous = json.loads(_request_body(request))['messages']
    assert previous[:2] == images[:2]
    assert previous[2]['contents']['contents'] == result['contents']['contents'][2:]

    # A job created before native images keeps the same wire format on retry.
    for item in result[DOCUMENTS_KEY]:
        item.pop('standalone', None)
    request.payload_json = json.dumps(result)
    assert json.loads(_request_body(request))['messages'] == [
        {key: value for key, value in result.items() if key != DOCUMENTS_KEY},
    ]


def test_confirmation_pdf_pages_reuse_committed_image_read_and_single_push():
    from domains.line.canonical_payload import canonical_line_payload_json
    from infrastructure.line.messaging_api_adapter import _request_body
    from infrastructure.line.table_image_renderer import render_resume_pages
    from infrastructure.mysql.line_delivery_task_repository import MySqlLineDeliveryTaskRepository
    from subsystems.line.table_image_messages import with_resume_images

    pdf = BytesIO()
    Image.new('RGB', (90, 140), 'red').save(pdf, 'PDF', save_all=True,
                                            append_images=[Image.new('RGB', (140, 90), 'blue')])
    pages = render_resume_pages(pdf.getvalue(), 4)
    assert len(pages) == 2
    assert Image.open(BytesIO(pages[0])).height == 1024
    assert Image.open(BytesIO(pages[1])).width == 1024
    with pytest.raises(ValueError, match='四頁'):
        render_resume_pages(pdf.getvalue(), 1)
    with pytest.raises(ValueError, match='重新上傳'):
        render_resume_pages(b'not a PDF', 4)

    payload = json.loads(customer_confirmation_card('DEMO-001', ({'id': 1},), (), (), (), 'token', '確認'))
    pictured = with_table_images(payload, (document(), document(), document()), 'delivery:demo', NOW)
    stored = canonical_line_payload_json(with_resume_images(pictured, pages, 'delivery:demo', NOW))
    request = SimpleNamespace(payload_json=stored, recipient=SimpleNamespace(identity=SimpleNamespace(value='U-demo')))
    messages = json.loads(_request_body(request))['messages']
    assert [message['type'] for message in messages] == ['flex', 'image', 'image', 'image', 'flex']
    slides = messages[0]['contents']['contents']
    assert len(slides) == 2
    assert all(slide['hero']['type'] == 'image' for slide in slides)
    assert messages[-1]['contents']['contents'][-1]['footer'] == payload['contents']['contents'][-1]['footer']
    assert DOCUMENTS_KEY not in messages[0]
    assert '下載履歷' not in json.dumps(messages, ensure_ascii=False)

    @contextmanager
    def cursor():
        yield SimpleNamespace(execute=lambda *_: None, fetchone=lambda: {'payload_snapshot': stored})

    @contextmanager
    def unit():
        yield SimpleNamespace(delivery_tasks=MySqlLineDeliveryTaskRepository(SimpleNamespace(cursor=cursor)))

    query = LineTableImageQuery(unit, render_table_image, lambda: NOW)
    for slide, page in zip(slides[:2], pages, strict=True):
        url = slide['hero']['url']
        assert slide['hero']['action']['uri'] == url
        assert query.read(url.rsplit('/', 1)[1]) == page

    previous = json.loads(stored)
    for item in previous[DOCUMENTS_KEY][:3]:
        del item['standalone']
    previous['contents']['contents'] = [payload['contents']['contents'][0], *previous['contents']['contents'][2:]]
    request.payload_json = canonical_line_payload_json(previous)
    previous_messages = json.loads(_request_body(request))['messages']
    assert previous_messages == [
        {key: value for key, value in previous.items() if key != DOCUMENTS_KEY},
        *[{'type': 'image', 'originalContentUrl': slide['hero']['url'], 'previewImageUrl': slide['hero']['url']}
          for slide in slides[:2]],
    ]


@pytest.mark.parametrize('info_type', [1, 2])
def test_initial_picture_projection_stays_redacted_while_formal_sheet_retains_its_fields(info_type):
    from subsystems.orders.order_information import build_case_information, build_formal_information_sections
    facts = {'case_no': 'DEMO-001', 'client_name': '客戶私密姓名', 'address': '客戶私密地址', 'phone': '客戶私密電話'}
    candidate = build_case_information('DEMO-001', info_type, facts, {})
    initial = information_document('資訊', 'DEMO-001', ({'line_sections': tuple(asdict(section) for section in candidate.line_sections)},))
    formal = build_formal_information_sections(info_type, facts, {})
    initial_text = str(asdict(initial))
    assert '客戶私密姓名' not in initial_text and '客戶私密電話' not in initial_text
    assert ('客戶私密地址' in initial_text) == (info_type == 1)
    assert '客戶私密姓名' in str(formal) and '客戶私密地址' in str(formal)


def test_staff_and_customer_information_one_have_distinct_financial_documents():
    from subsystems.line.message_preview_samples import PublicPreviewReader
    reader = PublicPreviewReader()
    staff = reader.card(None, None, 'card-candidate-information-1').table_documents_json
    customer = json.loads(reader.card(None, None, 'card-customer-confirmation').table_documents_json)[0]
    assert '月嫂薪資' in staff and '薪資單價' in staff and '預估總薪資' in staff and '預計付款日' in staff
    for field in ('客戶付款約定', '訂金金額', '第一期金額', '第二期金額', '客戶應付總額'):
        assert field not in staff
    assert '客戶付款約定' in str(customer)
    assert '月嫂薪資' not in str(customer) and '預估總薪資' not in str(customer)


@pytest.mark.parametrize('key', ['card-customer-confirmation', 'card-candidate-information-1', 'card-candidate-information-2'])
def test_existing_action_wording_is_preserved_when_image_body_copy_is_retired(key):
    from subsystems.line.message_copy import copy_fields
    from subsystems.line.message_copy_catalog import _card_defaults, default_copy_templates, effective_copy_definition
    old_fields = copy_fields(_card_defaults()[key])
    values = {field['id']: field['content'] for field in old_fields}
    current = default_copy_templates()[key]
    action = next(field['id'] for field in current['copy_fields'] if field['id'].endswith('/action/label'))
    values[action] = '我的原有按鈕文案'
    saved = {'templates': [{**current, 'content': json.dumps(values, ensure_ascii=False)}]}
    effective = effective_copy_definition(saved)['templates'][0]
    assert json.loads(effective['content'])[action] == '我的原有按鈕文案'
    assert len(effective['copy_fields']) < len(old_fields)
    assert set(json.loads(effective['content'])) == {field['id'] for field in effective['copy_fields']}
    assert json.loads(saved['templates'][0]['content']) == values


def test_png_routes_fail_closed_with_cache_and_referrer_headers():
    from api.routes import line_table_images as routes
    web = FastAPI()
    web.include_router(routes.router)
    query = SimpleNamespace(read=lambda reference: render_table_image(document()))
    web.dependency_overrides[routes.get_table_image_query] = lambda: query
    with TestClient(web) as client:
        response = client.get('/api/v1/line/table-images/' + token())
        assert response.status_code == 200 and response.headers['content-type'] == 'image/png'
        assert response.headers['cache-control'] == 'private, no-store'
        assert response.headers['referrer-policy'] == 'no-referrer'
        assert response.content.startswith(b'\x89PNG')
        query.read = lambda _: (_ for _ in ()).throw(TableImageNotFound())
        assert client.get('/api/v1/line/table-images/' + token()).status_code == 404
