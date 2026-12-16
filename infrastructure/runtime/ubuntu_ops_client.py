"""Low-privilege native operations boundary; never accesses host configuration."""

import json
import os
import socket
import stat
import sys
from pathlib import Path

STATUS_ROOT = Path("/var/lib/union/ops-status")
SOCKET_PATH = "/run/union-ops/helper.sock"
_LIMIT = 128 * 1024


class OpsUnavailable(Exception):
    pass


class OpsRejected(Exception):
    pass


def available() -> bool:
    return sys.platform == "linux" and os.getenv("UNION_NATIVE_OPS") == "1"


def _decode(raw: bytes) -> dict:
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError()
    return result


def status_snapshot(name: str) -> dict:
    if name not in {"backup", "updater"}:
        raise ValueError("unsupported status name")
    try:
        fd = os.open(STATUS_ROOT / f"{name}-status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o640:
                raise ValueError()
            raw = source.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise ValueError()
        return _decode(raw)
    except (OSError, ValueError):
        raise OpsUnavailable() from None


def invoke(action: str, payload: dict) -> dict:
    try:
        raw = json.dumps({"action": action, "payload": payload}, separators=(",", ":")).encode()
        if len(raw) > _LIMIT:
            raise ValueError()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(45 if action in {"updater.check", "updater.schedule"} else 20)
            conn.connect(SOCKET_PATH)
            conn.sendall(raw + b"\n")
            conn.shutdown(socket.SHUT_WR)
            with conn.makefile("rb") as stream:
                reply = stream.readline(_LIMIT + 1)
        if len(reply) > _LIMIT or not reply.endswith(b"\n"):
            raise ValueError()
        result = _decode(reply)
        if set(result) == {"ok", "result"} and result["ok"] is True and isinstance(result["result"], dict):
            return result["result"]
        if set(result) == {"ok", "error"} and result["ok"] is False and isinstance(result["error"], str):
            raise OpsRejected(result["error"])
        raise ValueError()
    except (OSError, ValueError):
        raise OpsUnavailable() from None
