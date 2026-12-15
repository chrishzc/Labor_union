"""Read-only readiness checks for the native registration Redis service."""

from hashlib import sha256
from pathlib import Path
import socket

ACL_FILE = Path("/etc/redis/union-registration-users.acl")
SECRET_DIR = Path("/etc/union/secrets")
INTAKE = b"registration-intake"
ADMIN = b"registration-admin"
PROBE_KEY = b"staff_application:processing"


class RedisReadinessError(Exception):
    pass


def render_acl(template: bytes, intake_password: bytes, admin_password: bytes, backup_password: bytes | None = None) -> bytes:
    if b"@BACKUP@" in template:
        if not backup_password:
            raise RedisReadinessError("registration snapshot credential missing")
        template = template.replace(b"@BACKUP@", sha256(backup_password).hexdigest().encode())
    return template.replace(b"@INTAKE@", sha256(intake_password).hexdigest().encode()).replace(
        b"@ADMIN@", sha256(admin_password).hexdigest().encode()
    )


def credentials(secret_dir: Path) -> tuple[bytes, bytes]:
    return (
        (secret_dir / "reg-intake-redis-pass").read_bytes(),
        (secret_dir / "reg-admin-redis-pass").read_bytes(),
    )


def _send(connection, command: tuple[bytes, ...]) -> None:
    wire = b"*%d\r\n" % len(command)
    wire += b"".join(b"$%d\r\n" % len(item) + item + b"\r\n" for item in command)
    connection.sendall(wire)


def _array(reply, minimum: int, maximum: int, *, numeric: bool = False) -> bool:
    header = reply.readline(24)
    try:
        if not header.startswith(b"*") or not header.endswith(b"\r\n"):
            return False
        size = int(header[1:-2])
        if not minimum <= size <= maximum:
            return False
        for _ in range(size):
            item = reply.readline(24)
            if not item.startswith(b"$") or not item.endswith(b"\r\n"):
                return False
            length = int(item[1:-2])
            if not 0 <= length <= 1024:
                return False
            data = reply.read(length + 2)
            if len(data) != length + 2 or not data.endswith(b"\r\n"):
                return False
            if numeric and not data[:-2].isdigit():
                return False
    except ValueError:
        return False
    return True


def probe(port: int, user: bytes | None = None, password: bytes | None = None) -> None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as connection:
            with connection.makefile("rb") as reply:
                if user is not None:
                    if not password:
                        raise RedisReadinessError("Redis registration credential is empty")
                    _send(connection, (b"AUTH", user, password))
                    if reply.readline(256) != b"+OK\r\n":
                        raise RedisReadinessError("Redis registration authentication failed")
                _send(connection, (b"PING",))
                if reply.readline(256) != b"+PONG\r\n":
                    raise RedisReadinessError("Redis PING failed")
                if user == ADMIN:
                    _send(connection, (b"TIME",))
                    if not _array(reply, 2, 2, numeric=True):
                        raise RedisReadinessError("Redis registration-admin TIME failed")
                    _send(connection, (b"ZRANGE", PROBE_KEY, b"0", b"0"))
                    if not _array(reply, 0, 1):
                        raise RedisReadinessError("Redis registration-admin staff_application read failed")
    except OSError:
        raise RedisReadinessError("Redis loopback connection failed") from None


def require_candidate_acl(candidate: Path, acl_file: Path, secret_dir: Path) -> None:
    template = candidate / "deploy/linux/configs/redis-registration-users.acl.tmpl"
    try:
        intake_password, admin_password = credentials(secret_dir)
        source = template.read_bytes()
        backup_password = (secret_dir / "reg-backup-redis-pass").read_bytes() if b"@BACKUP@" in source else None
        expected = render_acl(source, intake_password, admin_password, backup_password)
        actual = acl_file.read_bytes()
    except OSError:
        raise RedisReadinessError("signed or installed registration Redis ACL inputs unavailable") from None
    if actual.split() != expected.split():
        raise RedisReadinessError("installed registration Redis ACL differs from the signed template")
    probe(6380, INTAKE, intake_password)
    probe(6380, ADMIN, admin_password)
