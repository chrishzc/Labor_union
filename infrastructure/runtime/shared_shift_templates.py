"""Versioned shared Orders UI presets on the deployment's persistent storage."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from infrastructure.file.storage_layout import configured_storage_root, is_development_environment


class ShiftTemplateConflict(RuntimeError):
    """The saved list has changed or another writer holds the lock."""


class ShiftTemplateUnavailable(RuntimeError):
    """The authoritative settings could not be read or saved."""


def shift_template_path() -> Path:
    root = configured_storage_root()
    if root is not None:
        return root / ".shared-shift-templates.json"
    if not is_development_environment():
        raise ShiftTemplateUnavailable("Missing persistent storage root")
    return Path("data/runtime/shared-shift-templates.json")


def read_shift_templates(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as source:
            value = json.loads(source.read(65537))
    except FileNotFoundError:
        return {"version": 0, "templates": []}
    if (not isinstance(value, dict) or set(value) != {"version", "templates"}
            or type(value["version"]) is not int or value["version"] < 1):
        raise ShiftTemplateUnavailable("Invalid settings document")
    return value


@contextmanager
def _lock(path: Path):
    with path.with_suffix(".lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        try:
            acquire()
        except OSError as error:
            raise ShiftTemplateConflict("Concurrent settings update") from error
        try:
            yield
        finally:
            release()


def save_shift_templates(path: Path, expected_version: int, templates: list[dict]) -> dict:
    # Production storage is provisioned by the deployment, not by this feature.
    if is_development_environment() and configured_storage_root() is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    with _lock(path):
        current = read_shift_templates(path)
        if current["version"] != expected_version:
            raise ShiftTemplateConflict("Stale settings version")
        value = {"version": expected_version + 1, "templates": templates}
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".shift-templates-",
                suffix=".tmp", delete=False,
            ) as destination:
                temporary = Path(destination.name)
                json.dump(value, destination, ensure_ascii=False)
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return value
