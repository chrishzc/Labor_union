"""Verify that slow upload processing does not monopolize the request event loop."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request, UploadFile

from api.routes import client_beclass_import, historical_order_adoption, line_rich_menus


@pytest.mark.parametrize("route", [client_beclass_import, historical_order_adoption])
def test_workbook_upload_can_yield_while_sync_workflow_is_running(route, monkeypatch):
    async def scenario():
        loop = asyncio.get_running_loop()
        request_thread = get_ident()
        started = asyncio.Event()
        release = Event()
        uploaded = []
        write = route.write_uploaded_workbook

        def tracked_write(*args):
            assert get_ident() != request_thread
            return write(*args)

        def operation(path):
            assert get_ident() != request_thread
            uploaded.append(path)
            assert path.read_bytes() == b"synthetic workbook"
            loop.call_soon_threadsafe(started.set)
            assert release.wait(4), "the event loop could not release the worker"
            return SimpleNamespace(as_dict=lambda: {"ok": True})

        monkeypatch.setattr(route, "write_uploaded_workbook", tracked_write)
        task = asyncio.create_task(route._with_workbook(
            UploadFile(file=BytesIO(b"synthetic workbook"), filename="sample.xlsx"),
            operation, "done", "upload-thread-check",
        ))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert not task.done()
        finally:
            release.set()
        result = await task
        assert result.data == {"ok": True}
        assert len(uploaded) == 1 and not uploaded[0].exists()

    asyncio.run(scenario())


def test_rich_menu_config_and_image_storage_run_off_request_thread(monkeypatch):
    async def scenario():
        request_thread = get_ident()
        stages = []

        def menu(menu_id):
            assert get_ident() != request_thread
            assert menu_id == "staff"
            stages.append("configuration")
            return SimpleNamespace(size=SimpleNamespace(width=2500, height=843))

        def store(content, **options):
            assert get_ident() != request_thread
            assert content == b"synthetic image" and options["created_by_admin_user_id"] == 17
            stages.append("storage")
            return {"id": 1, "mime_type": "image/jpeg", "file_size": 15, "sha256": "a" * 64,
                    "width": 2500, "height": 843, "created_at": datetime(2026, 9, 1, tzinfo=UTC)}

        monkeypatch.setattr(line_rich_menus, "_menu", menu)
        monkeypatch.setattr(line_rich_menus, "store_uploaded_rich_menu_image", store)
        request = Request({"type": "http", "headers": []})
        request.state.admin_principal = SimpleNamespace(id=17)
        response = await line_rich_menus.upload_rich_menu_image(
            "staff", request, UploadFile(file=BytesIO(b"synthetic image"), filename="sample.jpg"),
        )
        assert response.data.id == 1 and request.state.audit_resource_id == "1"
        assert stages == ["configuration", "storage"]

    asyncio.run(scenario())


def test_unknown_rich_menu_returns_404_before_reading_upload(monkeypatch):
    class UnreadableUpload:
        async def read(self, _size):
            pytest.fail("unknown menu must not read the uploaded file")

    def missing_menu(_menu_id):
        raise HTTPException(status_code=404, detail="找不到 Rich Menu")

    monkeypatch.setattr(line_rich_menus, "_menu", missing_menu)
    request = Request({"type": "http", "headers": []})
    with pytest.raises(HTTPException, match="找不到 Rich Menu") as error:
        asyncio.run(line_rich_menus.upload_rich_menu_image("missing", request, UnreadableUpload()))
    assert error.value.status_code == 404
