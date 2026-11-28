"""Project committed picture data into one LINE Push."""
from base64 import b64encode
from copy import deepcopy
from dataclasses import asdict
import json
from itertools import groupby
from struct import unpack

from subsystems.line.table_image_links import image_url

DOCUMENTS_KEY = '_table_documents'


def table_image_bubble(document, url):
    return {'type': 'bubble', 'hero': {'type': 'image', 'url': url, 'size': 'full',
            'aspectMode': 'fit', 'action': {'type': 'uri', 'uri': url}},
            'body': {'type': 'box', 'layout': 'vertical', 'contents': [
                {'type': 'text', 'text': document.title, 'weight': 'bold', 'wrap': True}]}}


def candidate_action_bubble(container):
    action = deepcopy(container)
    content = action['body']['contents']
    action['body']['contents'] = [content[0], *(node for node in content[1:] if node.get('type') == 'text')]
    return action


def with_table_images(payload, documents, key=None, now=None, *, candidate=False, customer_profile_count=0):
    result = deepcopy(payload)
    links = [image_url(key, index, now) if key is not None else f'https://preview.invalid/table/{index}'
             for index in range(len(documents))]
    pictures = [table_image_bubble(document, url) for document, url in zip(documents, links)]
    container = result['contents']
    if candidate:
        # Preserve the already-configured title, explanation and actual actions.
        actions = [candidate_action_bubble(container)] if container.get('footer') else []
        result['contents'] = {'type': 'carousel', 'contents': pictures + actions}
    else:
        cards = container['contents']
        decision = cards[-1]
        pictures[-1]['body']['contents'].extend(decision['body']['contents'][1:])
        if decision.get('footer'):
            pictures[-1]['footer'] = decision['footer']
        result['contents']['contents'] = cards[:customer_profile_count] + pictures
    result[DOCUMENTS_KEY] = [{'url': url, 'document': asdict(document)} for document, url in zip(documents, links)]
    if key is not None and len(documents) == 3:
        for order_information in result[DOCUMENTS_KEY][:2]:
            order_information['standalone'] = True
    return result


def provider_message(payload):
    result = deepcopy(payload)
    result.pop(DOCUMENTS_KEY, None)
    return result


def with_resume_images(payload, pages, key, now):
    documents = payload[DOCUMENTS_KEY]
    bubbles = []
    for page in pages:
        url = image_url(key, len(documents), now)
        width, height = unpack('>II', page[16:24])
        bubbles.append({'type': 'bubble', 'hero': {
            'type': 'image', 'url': url, 'size': 'full', 'aspectMode': 'fit',
            'aspectRatio': f'{width}:{min(height, width * 3)}',
            'action': {'type': 'uri', 'uri': url},
        }})
        documents.append({'url': url, 'png': b64encode(page).decode('ascii')})
    payload['contents']['contents'][:0] = bubbles
    return payload


def _image_message(url):
    return {'type': 'image', 'originalContentUrl': url, 'previewImageUrl': url}


def provider_messages(payload):
    message = provider_message(payload)
    documents = payload.get(DOCUMENTS_KEY, ())
    standalone_urls = {document['url'] for document in documents if document.get('standalone')}
    contents = message.get('contents', {})
    carousel = contents.get('contents', ()) if isinstance(contents, dict) and contents.get('type') == 'carousel' else ()
    if standalone_urls:
        messages = []
        def is_standalone(bubble):
            return bubble.get('hero', {}).get('url') in standalone_urls

        for standalone, bubbles in groupby(carousel, key=is_standalone):
            if standalone:
                messages.extend(_image_message(bubble['hero']['url']) for bubble in bubbles)
            else:
                messages.append({**message, 'contents': {**contents, 'contents': list(bubbles)}})
        return messages

    # Keep the original provider request for jobs already committed before
    # resumes moved into the carousel, including retries with the same key.
    embedded = {bubble.get('hero', {}).get('url') for bubble in carousel}
    return [message, *(
        _image_message(image['url']) for image in documents if 'png' in image and image['url'] not in embedded
    )]


def admin_picture_payload(payload_json):
    payload = json.loads(payload_json)
    if not isinstance(payload, dict) or DOCUMENTS_KEY not in payload:
        return payload_json
    documents = payload.pop(DOCUMENTS_KEY)
    result = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    for item in documents:
        result = result.replace(item['url'], '[圖片連結已隱藏]')
    return result
