"""Verify optional LINE profile names never disrupt administrative binding readback."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_line_identity_binding_reader
from api.routes import line_identity_management as routes

_BINDINGS_PATH = "/api/v1/line/identity-bindings"


@pytest.fixture
def binding_http_client(monkeypatch):
    """Exercise the administrative transport against a synthetic owner."""
    def item(user_id, subject_type="customer"):
        return {
            "line_user_id": user_id, "subject_type": subject_type, "status": "bound",
            "version": 1, "subject_reference": "1", "subject_name": "測試對象",
        }

    def list_bindings(query):
        items = [item("U-shared"), item("U-other")]
        return {"items": items[:query.page_size], "total": len(items), "page": query.page,
                "page_size": query.page_size}

    def detail(line_user_id, subject_type=None):
        return item(line_user_id.value, subject_type or "customer")

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_line_identity_binding_reader] = lambda: object()
    monkeypatch.setattr(routes, "_application", lambda: SimpleNamespace(list=list_bindings, detail=detail))
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REGISTRATION_REDIS_URL", raising=False)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "synthetic-token")
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("first_read", ["list", "detail"])
def test_binding_display_name_cache_only_reads_returned_accounts(
    monkeypatch, binding_http_client, first_read,
):
    from infrastructure.line import binding_display_names as profiles

    class Cache:
        def __init__(self):
            self.values = {}
            self.ttls = []

        def mget(self, keys):
            return [self.values.get(key) for key in keys]

        def pipeline(self, *, transaction):
            assert not transaction
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def set(self, key, value, *, ex):
            assert "U-shared" not in key and "U-other" not in key
            self.values[key] = value
            self.ttls.append(ex)

        def execute(self):
            pass

    cache = Cache()
    monkeypatch.setenv("REDIS_URL", "redis://main-cache.invalid/0")
    monkeypatch.setenv("REGISTRATION_REDIS_URL", "redis://not-the-main-cache.invalid/0")

    def cached(url):
        assert url == "redis://main-cache.invalid/0"
        return cache

    monkeypatch.setattr(profiles, "_cache_client", cached)
    provider_calls = []

    def names(self, ids):
        assert self._timeout_seconds <= 2
        provider_calls.append(ids)
        return {user_id: "客戶 LINE 暱稱" if user_id == "U-shared" else None for user_id in ids}

    monkeypatch.setattr(profiles.LineMessagingApiAdapter, "display_names", names)
    list_path = _BINDINGS_PATH + "?search=已綁客戶&page_size=1"
    detail_path = _BINDINGS_PATH + "/U-shared?subject_type=staff"
    reads = [list_path, detail_path] if first_read == "list" else [detail_path, list_path]
    for path in reads:
        response = binding_http_client.get(path)
        assert response.status_code == 200
        body = response.json()["data"]
        item = body["items"][0] if path == list_path else body
        assert item["line_display_name"] == "客戶 LINE 暱稱"
    assert provider_calls == [("U-shared",)]
    assert cache.ttls == [7200]

    # Repeated blocked/unavailable profiles are cached for less time than real names.
    for _ in range(2):
        response = binding_http_client.get(_BINDINGS_PATH + "/U-other")
        assert response.status_code == 200
        assert response.json()["data"]["line_display_name"] is None
    assert provider_calls == [("U-shared",), ("U-other",)]
    assert cache.ttls == [7200, 600]


@pytest.mark.parametrize("failure", ["timeout", "blocked", "no_token", "redis_unavailable"])
def test_binding_list_and_detail_remain_available_without_line_profile(
    monkeypatch, binding_http_client, failure,
):
    from redis.exceptions import ConnectionError as RedisConnectionError
    from requests import Timeout

    from infrastructure.line import binding_display_names as profiles
    from infrastructure.line import messaging_api_adapter

    class Session:
        def get(self, *args, **kwargs):
            if failure == "no_token":
                pytest.fail("LINE was contacted without a token")
            if failure == "timeout":
                raise Timeout
            return SimpleNamespace(status_code=404)

    monkeypatch.setattr(messaging_api_adapter.requests, "Session", Session)
    if failure == "no_token":
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN")
    if failure == "redis_unavailable":
        monkeypatch.setenv("REDIS_URL", "redis://unavailable.invalid")

        def unavailable(url):
            raise RedisConnectionError

        monkeypatch.setattr(profiles, "_cache_client", unavailable)
    for path in (_BINDINGS_PATH, _BINDINGS_PATH + "/U-shared?subject_type=staff"):
        response = binding_http_client.get(path)
        assert response.status_code == 200
        data = response.json()["data"]
        items = data["items"] if path == _BINDINGS_PATH else [data]
        assert items and all(item["line_display_name"] is None for item in items)


def test_profile_read_budget_does_not_wait_for_a_stalled_socket():
    from threading import Event
    from time import monotonic

    from infrastructure.line.messaging_api_adapter import LineMessagingApiAdapter

    started, release, finished = Event(), Event(), Event()

    class Session:
        def get(self, *args, **kwargs):
            started.set()
            try:
                release.wait(2)
                return SimpleNamespace(status_code=404)
            finally:
                finished.set()

    adapter = LineMessagingApiAdapter("synthetic-token", session=Session(), timeout_seconds=0.15)
    before = monotonic()
    try:
        assert adapter.display_names(("U-stalled",)) == {}
        assert started.is_set()
        assert not finished.is_set()
        assert monotonic() - before < 1.0
    finally:
        release.set()
        if started.is_set():
            assert finished.wait(2)
