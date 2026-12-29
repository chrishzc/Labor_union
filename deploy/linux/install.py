"""Prepare a native Ubuntu install without changing an existing Windows deployment."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cloudflare  # noqa: E402
import registration_redis  # noqa: E402
import wizard_input  # noqa: E402
import wizard_settings  # noqa: E402
CORE_UNITS = (
    "mysql.service", "redis-server@main.service", "redis-server@registration.service",
    "union-app.service", "union-worker.service", "union-reg-verifier.service", "union-reg-intake.service",
)
FIXED_PORTS = (3306, 6379, 6380, 8000, 8080, 8081)
HOSTNAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
VERSION = re.compile(r"v?((?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8}))")
VALUE = re.compile(r"[A-Za-z0-9_.:/?=%@,+~-]*")
SENSITIVE_EXTERNAL_VALUES = frozenset({"LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN", "GOOGLE_MAPS_ROUTES_API_KEY"})
EXTERNAL_VALUES = {
    "ALLOWED_ORIGINS", "LINE_PUBLIC_BASE_URL", "LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN",
    "LINE_LIFF_ID", "LINE_LOGIN_CHANNEL_ID", "CLIENT_DEPOSIT_BANK_CODE", "GOOGLE_MAPS_ROUTES_API_KEY",
    "LINE_STAFF_SCHEDULE_LIFF_ID", "LINE_STAFF_ENTRY_LIFF_ID", "LINE_STAFF_APPLICATION_LIFF_ID",
}
HOST_TOOLS = ("systemctl", "mysql", "mysqld", "redis-server", "getent", "useradd", "ss", "openssl")
REQUIRED_PACKAGES = ("python3", "mysql-server", "redis-server", "iproute2", "openssl")
HTTP = build_opener(ProxyHandler({}))
DB_SQL = """
SELECT SCHEMA_NAME FROM information_schema.SCHEMATA
WHERE SCHEMA_NAME NOT IN ('information_schema','mysql','performance_schema','sys');
SELECT COUNT(*) FROM mysql.user WHERE User='union_app' AND Host='127.0.0.1';
"""


class InstallBlocked(RuntimeError):
    """Operator-facing phase error; never include a secret or subprocess output."""


def local_path(root: Path, name: str) -> Path:
    """Reject shifted directories, even when a stale prefix contains a symlink."""
    current = root
    for piece in Path(name).parts:
        current /= piece
        if current.is_symlink():
            raise InstallBlocked("filesystem：部署路徑含符號連結，未套用。")
    return current


def bound_mkdir(root: Path, name: str, mode: int) -> Path:
    path = local_path(root, name)
    try:
        path.mkdir(mode=mode, parents=True)
    except FileExistsError:
        pass
    else:
        path.chmod(mode)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise InstallBlocked("filesystem：部署目錄須由執行者管理，不可由其他帳號寫入。")
    if mode == 0o755 and info.st_mode & 0o055 != 0o055:
        raise InstallBlocked("filesystem：部署目錄必須允許非特權服務帳號讀取與穿越。")
    return path


def create_file(root: Path, name: str, contents: bytes, mode: int, *, preserve=False, group=None) -> Path:
    path = local_path(root, name)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    except FileExistsError:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or (group is not None and info.st_gid != group)
                or stat.S_IMODE(info.st_mode) != mode
                or (not preserve and path.read_bytes() != contents)):
            raise InstallBlocked(f"filesystem：已有不同的 {path.name}，不會覆寫。") from None
    else:
        with os.fdopen(fd, "wb") as stream:
            if group is not None:
                os.fchown(stream.fileno(), -1, group)
            os.fchmod(stream.fileno(), mode)
            stream.write(contents)
    return path


def parse_config(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise InstallBlocked("configuration：--config 必須是非 symlink 的私有檔案（0600）。")
    values = {}
    for original in path.read_text(encoding="utf-8").splitlines():
        if not original or original.startswith("#"):
            continue
        key, sep, value = original.partition("=")
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key in values or not VALUE.fullmatch(value):
            raise InstallBlocked("configuration：只接受單行 KEY=VALUE、無 shell 展開或重複鍵。")
        values[key] = value
    return values


def origin(value: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or not HOSTNAME.fullmatch(parts.hostname)
            or parts.netloc != parts.hostname or parts.path not in {"", "/"} or parts.query or parts.fragment):
        raise InstallBlocked("configuration：公開端只能填 HTTPS hostname，不含路徑、查詢或帳密。")
    return value.rstrip("/")


def external_config(values: dict[str, str]) -> dict[str, str]:
    if values.keys() - EXTERNAL_VALUES:
        raise InstallBlocked("configuration：匯入檔不得覆寫資料庫、本機綁定、認證或服務設定。")
    values = {key: value for key, value in values.items() if value}
    if values.get("LINE_PUBLIC_BASE_URL"):
        values["LINE_PUBLIC_BASE_URL"] = origin(values["LINE_PUBLIC_BASE_URL"])
    if values.get("ALLOWED_ORIGINS"):
        values["ALLOWED_ORIGINS"] = ",".join(dict.fromkeys(
            origin(item) for item in values["ALLOWED_ORIGINS"].split(",")
        ))
    if values.get("CLIENT_DEPOSIT_BANK_CODE") and not re.fullmatch(r"[0-9]{3}", values["CLIENT_DEPOSIT_BANK_CODE"]):
        raise InstallBlocked("configuration：銀行代碼須為三位數。")
    return values


def print_config_plan(values: dict[str, str]) -> None:
    print("設定預覽：管理認證及本機綁定由安裝器固定；所有匯入欄位皆選填。")
    for key in sorted(EXTERNAL_VALUES):
        value = values.get(key)
        if value:
            shown = "<已設定，已遮罩>" if key in SENSITIVE_EXTERNAL_VALUES else value
        else:
            shown = "<未設定>"
        print(f"{key}={shown}")
    if line_url := values.get("LINE_PUBLIC_BASE_URL"):
        host = urlsplit(line_url).hostname
        assert host
        print(cloudflare.review_ingress(host), end="")
    print("不會建立或啟用公開 Tunnel。")


def secret(root: Path, name: str) -> str:
    path = create_file(root, "etc/union/secrets/" + name, secrets.token_urlsafe(32).encode(), 0o600, preserve=True)
    result = path.read_text(encoding="ascii")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", result):
        raise InstallBlocked("configuration：既有秘密格式有誤，保留原檔並停止。")
    return result


def write_env(root: Path, name: str, values: dict[str, str], mode: int) -> None:
    if any(not VALUE.fullmatch(value) for value in values.values()):
        raise InstallBlocked("configuration：環境設定含不支援的字元。")
    contents = "".join(f"{name}={value}\n" for name, value in values.items())
    create_file(root, "etc/union/" + name, contents.encode(), mode)


OPS_STATUS = "var/lib/union/ops-status"
OPS_STATE = "var/lib/union/ops-private"
OPS_SOCKET = "union-ops-helper.socket"
UPDATE_HOOK_DIR = "usr/local/libexec/union-hooks"
UPDATE_HOOKS = ("snapshot", "schema-migrate", "schema-gate", "restart", "readiness")
BACKUP_DIRS = ("var/lib/union/backups", "var/lib/union/backup-staging")
OPS_ASSETS = {
    "bin/union-ops-helper": ("opt/union/bin/union-ops-helper", 0o755),
    **{f"systemd/{name}": (f"etc/systemd/system/{name}", 0o644) for name in
       (OPS_SOCKET, "union-ops-helper@.service", "union-ops-apply.service", "union-ops-state.service")},
    **{f"ops-dropins/{name}.conf": (f"etc/systemd/system/{name}.service.d/40-union-ops.conf", 0o644)
       for name in ("union-app", "union-updater", "union-backup")},
}

RUNTIME_FAILURE_LOG_DIR = "var/lib/union/logs/runtime-failures"

NATIVE_SECRET_NAMES = ("db-password", "reg-intake-redis-pass", "reg-admin-redis-pass",
                       "internal-shared-key", "totp-key", "account-receipt-hmac-key", "reg-backup-redis-pass")
NATIVE_CONFIG_FILES = (
        ("99-union-mysql.cnf", "etc/mysql/mysql.conf.d/99-union-mysql.cnf"),
        ("redis-main.conf", "etc/redis/redis-main.conf"),
        ("journald-union.conf", "etc/systemd/journald.conf.d/80-union.conf"),
        ("registration-hosts", "etc/union/registration-hosts"),
    )


def wizard_native_files():
    return (
        "/etc/union/union.env 0600", "/etc/union/worker.env 0600", "/etc/union/registration.env 0640",
        *(f"/etc/union/secrets/{name} 0600（自動產生）" for name in NATIVE_SECRET_NAMES),
        *(f"/{target} 0644" for _, target in NATIVE_CONFIG_FILES),
        "/etc/redis/union-registration-users.acl 0640", "/etc/redis/redis-registration.conf 0644",
        *(f"/etc/systemd/system/{unit.name} 0644" for unit in sorted((HERE / "systemd").iterdir())),
        "/opt/union/bin/unionctl 0755", "/opt/union/bin/union-runtime 0755",
        *(f"/{path} {mode:04o}" for path, mode in OPS_ASSETS.values()
          if not path.startswith("etc/systemd/system/union-ops-")),
        f"/{OPS_STATUS}/ 0750", f"/{OPS_STATE}/ 0700",
        *(f"/{UPDATE_HOOK_DIR}/{name} 0755" for name in UPDATE_HOOKS),
        *(f"/{name}/ 0700" for name in BACKUP_DIRS),
    )


def native_text_assets() -> dict[str, bytes]:
    """Read bootstrap assets before any write and keep their validated bytes."""
    contents = {}
    for directory in ("bin", "systemd", "configs", "ops-dropins", "hooks"):
        for source in sorted((HERE / directory).iterdir()):
            name = f"{directory}/{source.name}"
            data = source.read_bytes()
            if b"\r" in data:
                raise InstallBlocked(f"installer：{name} 含 CR／CRLF；請重新取得 LF 版 Linux 安裝包。")
            contents[name] = data
    return contents


def install_ops_assets(root: Path, assets: dict[str, bytes]) -> None:
    # Refuse modified static assets before writing, including on a repeated upgrade.
    for source, (target, mode) in OPS_ASSETS.items():
        path = local_path(root, target)
        if path.exists():
            create_file(root, target, assets[source], mode)
    bound_mkdir(root, OPS_STATUS, 0o750)
    bound_mkdir(root, OPS_STATE, 0o700)
    for name in BACKUP_DIRS:
        path = bound_mkdir(root, name, 0o700)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise InstallBlocked("filesystem：備份目錄權限不符。")
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    bound_mkdir(root, UPDATE_HOOK_DIR, 0o755)
    for name in UPDATE_HOOKS:
        group = 0 if name == "schema-migrate" and os.geteuid() == 0 else None
        create_file(root, f"{UPDATE_HOOK_DIR}/{name}", assets[f"hooks/{name}"], 0o755, preserve=True, group=group)
    for source, (target, mode) in OPS_ASSETS.items():
        bound_mkdir(root, str(Path(target).parent), 0o755)
        create_file(root, target, assets[source], mode)


def set_ops_ownership(root: Path, group: int) -> None:
    for name, mode, owner_group in ((OPS_STATUS, 0o750, group), (OPS_STATE, 0o700, 0)):
        path = bound_mkdir(root, name, mode)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise InstallBlocked("filesystem：維護狀態目錄權限不符。")
            os.fchown(fd, 0, owner_group)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)


def upgrade_ops() -> None:
    root = Path("/")
    opt = root / "opt/union"
    # Only the active, previously installed release, not an exported or user-writable copy.
    current = opt / "current"
    releases = local_path(root, "opt/union/releases")
    if os.geteuid() != 0 or not current.is_symlink():
        raise InstallBlocked("ops：請由 root 在目前已驗證的正式版本執行。")
    release = current.resolve()
    if (release.parent != releases or not VERSION.fullmatch(release.name)
            or HERE != release / "deploy/linux" or not (HERE / "native_ops.py").is_file()):
        raise InstallBlocked("ops：目前版本未提供維護元件。")
    for path in (opt, releases, release, release / "deploy", HERE, HERE / "native_ops.py"):
        info = path.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise InstallBlocked("ops：目前版本的維護元件權限不符。")
    for name in (*OPS_ASSETS, *(f"hooks/{hook}" for hook in UPDATE_HOOKS)):
        source = local_path(root, str((HERE / name).relative_to(root)))
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise InstallBlocked("ops：目前版本的維護資產權限不符。")
    app = pwd.getpwnam("union-app")
    install_ops_assets(root, native_text_assets())
    set_ops_ownership(root, app.pw_gid)
    run("ops systemd reload", ["systemctl", "daemon-reload"])
    run("ops socket activation", ["systemctl", "enable", "--now", OPS_SOCKET])
    run("initial maintenance status", ["/opt/union/bin/union-ops-helper", "refresh-status"])
    print("維護元件已安裝；備份與更新排程未啟用或變更排程時間。")


def prepare(root: Path, external: dict[str, str], *, recovery_keys=None) -> None:
    assets = native_text_assets()
    for name, mode in (
        ("etc/union", 0o750), ("etc/union/secrets", 0o700), ("opt/union", 0o755),
        ("opt/union/releases", 0o755), ("opt/union/bin", 0o755), ("var/lib/union", 0o755),
        ("var/lib/union/storage", 0o750), ("var/lib/union/runtime", 0o750),
        ("var/lib/union/runtime/line-config", 0o750), ("var/lib/union/runtime/line-ai", 0o750),
        ("var/lib/union/runtime/secrets", 0o700),
        ("var/lib/union/logs", 0o755), (RUNTIME_FAILURE_LOG_DIR, 0o750),
        ("var/lib/union/backups", 0o700), ("var/lib/union/backup-staging", 0o700), ("var/lib/redis-main", 0o750), ("var/lib/redis-registration", 0o750),
    ):
        bound_mkdir(root, name, mode)
    recovery_keys = recovery_keys or {}
    private = {}
    for name in NATIVE_SECRET_NAMES:
        if name in recovery_keys:
            value = recovery_keys[name]
            create_file(root, "etc/union/secrets/" + name, value.encode("ascii"), 0o600)
            private[name] = value
        else:
            private[name] = secret(root, name)
    values = {
        "APP_ENV": "production", "ACCESS_CONTROL_PROFILE": "production", "ENABLE_ADMIN_AUTH": "true",
        "LIFF_REQUIRE_ID_TOKEN": "true",
        "DB_HOST": "127.0.0.1", "DB_PORT": "3306", "DB_USER": "union_app",
        "DB_DATABASE": "union_db", "DB_PASSWORD": private["db-password"],
        "DB_POOL_MAX_IDLE": "10", "DB_POOL_MAX_AGE_SECONDS": "300", "DB_POOL_PING_IDLE_SECONDS": "15",
        "REDIS_PORT": "6379", "REDIS_URL": "redis://127.0.0.1:6379/0",
        "REGISTRATION_REDIS_HOST": "127.0.0.1", "REGISTRATION_REDIS_PORT": "6380",
        "REGISTRATION_INTAKE_PORT": "8080",
        "INTERNAL_API_BASE_URL": "http://127.0.0.1:8000", "INTERNAL_SERVICE_AUTH_MODE": "local_shared_key",
        "INTERNAL_SERVICE_SHARED_KEY": private["internal-shared-key"],
        "ACCESS_CONTROL_TOTP_KEYRING": "v1:" + private["totp-key"] + "=",
        "ACCESS_CONTROL_TOTP_ACTIVE_KEY_VERSION": "v1",
        "ACCESS_CONTROL_ACCOUNT_RECEIPT_HMAC_KEY": private["account-receipt-hmac-key"] + "=",
        "CONTROLLED_FILE_STORAGE_ROOT": "/var/lib/union/storage",
        "UNION_RUNTIME_FAILURE_LOG_DIR": f"/{RUNTIME_FAILURE_LOG_DIR}",
        "ADMIN_ENTRY_TARGET_STATE_PATH": "/var/lib/union/runtime/admin-entry-targets.json",
        "LINE_CONFIG_ROOT": "/var/lib/union/runtime/line-config",
        "LINE_AI_QA_CATALOG_PATH": "/var/lib/union/runtime/line-ai/ai_qa_catalog.jsonl",
        "LINE_NAVIGATION_ALIASES_PATH": "/var/lib/union/runtime/line-ai/navigation_aliases.json",
        "GEMINI_API_KEY_FILE": "/var/lib/union/runtime/secrets/gemini_api_key",
        "REACT_ADMIN_CURRENT_ARTIFACT_DIR": "/opt/union/current/ui_react/dist",
        "REACT_ADMIN_PREVIOUS_ARTIFACT_DIR": "/opt/union/previous/ui_react/dist",
        "REACT_ADMIN_ACTIVE_SELECTOR": "current",
        "KNOWLEDGE_RETRIEVAL_RUNTIME_ENABLED": "false", "UNION_ENABLE_LINE_WORKER": "false",
        "CLIENT_DEPOSIT_BANK_CODE": "807",
        **external,
    }
    write_env(root, "union.env", values, 0o600)
    write_env(root, "worker.env", {
        "APP_ENV": "production", "INTERNAL_API_BASE_URL": "http://127.0.0.1:8000",
        "UI_HEALTH_URL": "http://127.0.0.1:8000/admin/",
        "INTERNAL_SERVICE_AUTH_MODE": "local_shared_key", "UNION_ENABLE_LINE_WORKER": "false",
        "KNOWLEDGE_RETRIEVAL_RUNTIME_ENABLED": "false",
    }, 0o600)
    write_env(root, "registration.env", {
        "APP_ENV": "production", "LINE_LOGIN_CHANNEL_ID": external.get("LINE_LOGIN_CHANNEL_ID", ""),
        "REGISTRATION_REDIS_HOST": "127.0.0.1", "REGISTRATION_REDIS_PORT": "6380",
    }, 0o640)
    for name, destination in NATIVE_CONFIG_FILES:
        create_file(root, destination, assets[f"configs/{name}"], 0o644)
    acl_text = registration_redis.render_acl(
        assets["configs/redis-registration-users.acl.tmpl"], private["reg-intake-redis-pass"].encode(),
        private["reg-admin-redis-pass"].encode(),
        private["reg-backup-redis-pass"].encode()
    )
    create_file(root, "etc/redis/union-registration-users.acl", acl_text, 0o640)
    config = assets["configs/redis-registration.conf"]
    create_file(root, "etc/redis/redis-registration.conf", config + b"aclfile /etc/redis/union-registration-users.acl\n", 0o644)
    for source, data in assets.items():
        if source.startswith("systemd/") and source not in OPS_ASSETS:
            create_file(root, "etc/systemd/system/" + source.removeprefix("systemd/"), data, 0o644)
    for name in ("unionctl", "union-runtime"):
        create_file(root, "opt/union/bin/" + name, assets[f"bin/{name}"], 0o755)
    install_ops_assets(root, assets)
    if external.get("LINE_PUBLIC_BASE_URL"):
        host = urlsplit(external["LINE_PUBLIC_BASE_URL"]).hostname
        assert host
        review = "# Review only: no Tunnel has been activated.\n" + cloudflare.review_ingress(host)
        create_file(root, "etc/union/cloudflared.yml.review", review.encode(), 0o640)


def run(phase: str, args, *, cwd=None, env=None, capture=False, input_text=None,
        timeout=300, kill_group_on_timeout=False) -> str:
    child_env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "HOME") if key in os.environ}
    if env is not None:
        child_env.update(env)
    options = dict(text=True, stdout=subprocess.PIPE if capture else None,
                   stderr=subprocess.PIPE, cwd=cwd, env=child_env)
    try:
        if kill_group_on_timeout:
            # The scoped importer spawns a mysql client. An outer timeout
            # must not leave that client alive after the temporary grant revocation.
            with subprocess.Popen(args, **options, start_new_session=True,
                                  stdin=subprocess.PIPE if input_text is not None else None) as worker:
                try:
                    stdout, stderr = worker.communicate(input=input_text, timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(worker.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    worker.communicate()
                    raise
                proc = subprocess.CompletedProcess(args, worker.returncode, stdout, stderr)
        else:
            proc = subprocess.run(args, **options, input=input_text, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise InstallBlocked(phase + "：無法執行或逾時。") from None
    if proc.returncode:
        raise InstallBlocked(f"{phase}：失敗（exit {proc.returncode}），請先檢查本機權限、日誌及設定。")
    return proc.stdout if capture else ""


def host_preflight() -> None:
    system = Path("/etc/os-release").read_text()
    if os.geteuid() != 0 or not re.search(r'^ID="?ubuntu"?$', system, re.M) or "LTS" not in system:
        raise InstallBlocked("host preflight：只支援 Ubuntu LTS 上由 root 明確執行。")
    if shutil.disk_usage("/").free < 2 * 1024**3:
        raise InstallBlocked("host preflight：根檔案系統可用空間須至少有 2 GiB。")
    ram = re.search(r"^MemTotal:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M)
    if not ram or int(ram[1]) < 2 * 1024 * 1024:
        raise InstallBlocked("host preflight：實體記憶體須至少有 2 GiB（僅前置檢查，非效能保證）。")
    missing_tools = [tool for tool in HOST_TOOLS if not shutil.which(tool)]
    if missing_tools:
        missing = "、".join(missing_tools)
        raise InstallBlocked(f"host preflight：缺少 {missing}；先從已信任的 Ubuntu 套件庫安裝必要套件。")
    version = run("mysql version", ["mysqld", "--version"], capture=True)
    if not re.search(r"\b8\.0\.\d+\b", version) or "mariadb" in version.lower():
        raise InstallBlocked("host preflight：需要 MySQL 8.0；不支援 MariaDB 或未核可版本。")
    listeners = run("loopback ports", ["ss", "-ltnH"], capture=True)
    for row in listeners.splitlines():
        fields = row.split()
        if len(fields) < 5:
            raise InstallBlocked("host preflight：無法解析監聽狀態，拒絕接管。")
        address = fields[3]
        port = address.rsplit(":", 1)[-1]
        if port.isdecimal() and int(port) in FIXED_PORTS and address != "127.0.0.1:3306":
            raise InstallBlocked(f"host preflight：埠 {port} 已佔用；不接管既有服務。")
    schemas = run("mysql existing database inventory",
                  ["mysql", "--no-defaults", "--protocol=socket", "--batch", "--skip-column-names", "--user=root"],
                  capture=True, input_text=DB_SQL).splitlines()
    if schemas != ["0"]:
        raise InstallBlocked("host preflight：MySQL 已有其他業務 schema 或 union_app；不接管、不重新初始化。")


def release_directory_name(version: object) -> str:
    match = VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise InstallBlocked("release：無法核對 VERSION。")
    return "v" + match[1]


def get_version(release: Path) -> str:
    return release_directory_name((release / "VERSION").read_text().strip())


def stage_release(path: Path, pubkey: Path, stage: Path) -> tuple[str, Path]:
    manifest = path / "manifest.json"
    with manifest.open("rb") as signed_manifest:
        encoded = signed_manifest.read(65537)
    if len(encoded) > 65536:
        raise InstallBlocked("release：manifest 大小超過上限。")
    metadata = json.loads(encoded)
    if not isinstance(metadata, dict):
        raise InstallBlocked("release：manifest 內容不符。")
    candidate = release_directory_name(metadata.get("version"))
    # The unsigned name is used only to select a safe staging path. The
    # verify helper checks the manifest's exact bytes before opening a package.
    new_dir = stage / candidate
    tarballs = list(path.glob("*.tar.gz"))
    if len(tarballs) != 1 or not (HERE / "bin/union-update").is_file():
        raise InstallBlocked("release：需要已簽章的 manifest.json、manifest.json.sig 與單一 .tar.gz；缺少驗證工具時停止。")
    run("signed release verification", [
        sys.executable, str(HERE / "bin/union-update"), "verify", "--manifest", str(path / "manifest.json"),
        "--signature", str(path / "manifest.json.sig"), "--artifact", str(tarballs[0]),
        "--public-key", str(pubkey), "--prepare-dir", str(new_dir),
    ])
    if get_version(new_dir) != candidate:
        raise InstallBlocked("release：套件與 manifest 的版本不相符。")
    return candidate, new_dir


def passwd_account(name: str) -> pwd.struct_passwd:
    try:
        record = pwd.getpwnam(name)
    except KeyError:
        run("dedicated service user", ["useradd", "--system", "--user-group", "--no-create-home",
            "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", name])
        record = pwd.getpwnam(name)
    if record.pw_uid == 0 or not record.pw_shell.endswith("/nologin"):
        raise InstallBlocked("systemd：服務專用帳號具有登入權限，未啟動。")
    return record


def set_runtime_ownership() -> None:
    app = passwd_account("union-app")
    passwd_account("union-worker")
    passwd_account("union-intake")
    passwd_account("union-verifier")
    redis = pwd.getpwnam("redis")
    for path in (
        "/var/lib/union/storage",
        "/var/lib/union/runtime",
        "/var/lib/union/runtime/line-config",
        "/var/lib/union/runtime/line-ai",
        "/var/lib/union/runtime/secrets",
    ):
        os.chown(path, app.pw_uid, app.pw_gid)
    set_failure_log_ownership(Path("/"), app.pw_uid, app.pw_gid)
    set_ops_ownership(Path("/"), app.pw_gid)
    for path in ("/var/lib/redis-main", "/var/lib/redis-registration"):
        os.chown(path, redis.pw_uid, redis.pw_gid)
    set_registration_acl_group(Path("/etc/redis/union-registration-users.acl"), redis.pw_gid)


def set_failure_log_ownership(root: Path, owner: int, group: int) -> None:
    bound_mkdir(root, "var/lib/union", 0o755)
    bound_mkdir(root, "var/lib/union/logs", 0o755)
    path = local_path(root, RUNTIME_FAILURE_LOG_DIR)
    try:
        path.mkdir(mode=0o750, exist_ok=True)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid not in {os.geteuid(), owner} or info.st_mode & 0o022:
                raise InstallBlocked("filesystem：執行錯誤日誌目錄權限不符，未啟動服務。")
            os.fchmod(fd, 0o750)
            os.fchown(fd, owner, group)
        finally:
            os.close(fd)
    except OSError:
        raise InstallBlocked("filesystem：無法安全設定執行錯誤日誌目錄，未啟動服務。") from None


def set_registration_acl_group(path: Path, group: int) -> None:
    # /etc/redis may be Redis-owned on Ubuntu. Never follow a replaceable
    # name for privileged ownership changes, and keep publisher mode checks.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o640):
                raise InstallBlocked("filesystem：Redis ACL 權限不符，未啟動服務。")
            os.fchown(fd, 0, group)
        finally:
            os.close(fd)
    except OSError:
        raise InstallBlocked("filesystem：無法安全核對 Redis ACL，未啟動服務。") from None


def install_database(release: Path, values: dict[str, str]) -> None:
    # Use the release's canonical initializer through the existing MySQL root
    # socket. The owner checks that the schema is absent under its SQL lock.
    bootstrap = (
        "from scripts.initialize_nas_schema import initialize, schema_plan;"
        "cfg=dict(host='localhost',port=3306,user='root',unix_socket='/run/mysqld/mysqld.sock',"
        "database='union_db',charset='utf8mb4');"
        "res=initialize(cfg,schema_plan(),apply=True,create_missing=True,confirm_create=lambda _: True);"
        "assert res['status']=='passed'"
    )
    python = str(release / "runtime/bin/python3")
    env = {**values, "PYTHONPATH": f"{release}:{release}/vendor", "PYTHONDONTWRITEBYTECODE": "1"}
    run("canonical fresh schema", [python, "-c", bootstrap], cwd=release, env=env, capture=True)
    # Quote-safe generated tokens only; never pass a password in argv or stdout.
    password = values["DB_PASSWORD"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", password):
        raise InstallBlocked("database：資料庫密碼格式不符，未建立應用帳號。")
    sql = (
        f"CREATE USER 'union_app'@'127.0.0.1' IDENTIFIED BY '{password}';"
        "GRANT SELECT,INSERT,UPDATE,DELETE,SHOW VIEW,TRIGGER,EXECUTE,CREATE ROUTINE,ALTER ROUTINE "
        "ON `union_db`.* TO 'union_app'@'127.0.0.1';"
    )
    run("scoped application DB grants", ["mysql", "--protocol=socket", "--user=root", "--batch"],
        input_text=sql, capture=True)
    run("canonical read-only schema gate", [python, "-m", "scripts.check_runtime_database", "--windows-production"],
        cwd=release, env=env, capture=True)


def probe_core() -> None:
    for unit in CORE_UNITS:
        run("systemd readiness " + unit, ["systemctl", "is-active", "--quiet", unit])
    try:
        intake, admin = registration_redis.credentials(registration_redis.SECRET_DIR)
        registration_redis.probe(6379)
        registration_redis.probe(6380, registration_redis.INTAKE, intake)
        registration_redis.probe(6380, registration_redis.ADMIN, admin)
    except registration_redis.RedisReadinessError as exc:
        raise InstallBlocked(f"readiness：{exc}。") from None
    probe_writer_endpoints(CORE_UNITS)


def probe_writer_endpoints(active) -> None:
    """Check local endpoints only for the set of services expected to run."""
    if "union-reg-verifier.service" in active:
        try:
            with socket.create_connection(("127.0.0.1", 8081), timeout=2):
                pass
        except OSError:
            raise InstallBlocked("readiness：本機登記驗證器未就緒。") from None
    for unit, target, address in (
        ("union-app.service", "主站健康端點", "http://127.0.0.1:8000/health"),
        ("union-reg-intake.service", "登記服務健康端點", "http://127.0.0.1:8080/health"),
        ("union-app.service", "管理入口", "http://127.0.0.1:8000/admin/"),
    ):
        if unit not in active:
            continue
        try:
            with HTTP.open(address, timeout=2) as response:
                if response.status != 200:
                    raise InstallBlocked(f"readiness：{target}異常。")
                if target == "管理入口" and b'id="root"' not in response.read(262144):
                    raise InstallBlocked("readiness：管理入口沒有有效 React 內容。")
        except OSError:
            raise InstallBlocked(f"readiness：無法連到本機{target}。") from None


def verify_release_runtime(release: Path) -> None:
    # Both staged versions must load their compiled dependencies on this CPU.
    python = release / "runtime/bin/python3"
    try:
        run(
            "portable runtime dependency gate", [str(python), "-c", "import numpy, pandas"],
            cwd=release, env={"PYTHONPATH": str(release / "vendor"), "PYTHONDONTWRITEBYTECODE": "1"},
            capture=True,
        )
    except InstallBlocked:
        raise InstallBlocked(
            "套件相容性：無法載入隨附 Python 依賴；請確認 x86-64-v2 CPU 與套件相容。未建立資料庫或啟動服務。"
        ) from None

    # Databases with an existing root read this tracked catalog at every app
    # startup. A clean DB alone cannot exercise or validate that dependency.
    run("bundled startup QA catalog", [str(python), "-c",
        "from api.dependencies.line_ai_qa_catalog import load_line_ai_qa_catalog;"
        "assert load_line_ai_qa_catalog()",
    ], cwd=release, env={"PYTHONPATH": str(release / "vendor"), "PYTHONDONTWRITEBYTECODE": "1"}, capture=True)


def first_install_preflight() -> None:
    """Check the same read-only host and first-install boundaries for both entry points."""
    host_preflight()
    opt = Path("/opt/union")
    if any((opt / name).exists() or (opt / name).is_symlink() for name in ("current", "previous")):
        raise InstallBlocked("release：已有 current/previous，不適用首次安裝；改由 unionctl update 或受控復原處理。")


def verified_releases(arguments, folder: Path, opt: Path):
    if not arguments.release or not arguments.previous_release or not arguments.public_key:
        raise InstallBlocked("release：現行正式 gate 需要兩個不同的已簽版本及離線信任公鑰。")
    cv, package = stage_release(arguments.release, arguments.public_key, folder)
    pv, previous = stage_release(arguments.previous_release, arguments.public_key, folder)
    if cv == pv or any((opt / "releases" / v).exists() for v in (cv, pv)):
        raise InstallBlocked("release：兩版本必須不同，且不覆寫已存在的版本。")
    for verified in (package, previous):
        verify_release_runtime(verified)
    test_env = {
        "APP_ENV": "production", "ACCESS_CONTROL_PROFILE": "production", "ENABLE_ADMIN_AUTH": "true",
        "REACT_ADMIN_ACTIVE_SELECTOR": "current", "PYTHONPATH": f"{package}:{package}/vendor",
        "PYTHONDONTWRITEBYTECODE": "1",
        "REACT_ADMIN_CURRENT_ARTIFACT_DIR": str(package / "ui_react/dist"),
        "REACT_ADMIN_PREVIOUS_ARTIFACT_DIR": str(previous / "ui_react/dist"),
    }
    run("dual artifact manifest gate", [
        str(package / "runtime/bin/python3"), "-c",
        "from infrastructure.runtime.react_admin_artifact import load_react_admin_runtime_from_environment; "
        "assert load_react_admin_runtime_from_environment() is not None",
    ], cwd=package, env=test_env, capture=True)
    return cv, package, pv, previous


def publish_releases(opt: Path, releases) -> None:
    cv, package, pv, previous = releases
    for source, version in ((package, cv), (previous, pv)):
        source.rename(opt / "releases" / version)
    (opt / "previous").symlink_to("releases/" + pv)
    (opt / "current").symlink_to("releases/" + cv)


def activate_local(*, verify_recovery=None) -> None:
    if not Path("/usr/local/bin/unionctl").exists() and not Path("/usr/local/bin/unionctl").is_symlink():
        Path("/usr/local/bin/unionctl").symlink_to("/opt/union/bin/unionctl")
    run("systemd reload", ["systemctl", "daemon-reload"])
    try:
        run("local core start", ["systemctl", "start", *CORE_UNITS])
        deadline = time.monotonic() + 30
        while True:
            try:
                probe_core()
                break
            except (InstallBlocked, OSError) as error:
                if time.monotonic() >= deadline:
                    reason = str(error) if isinstance(error, InstallBlocked) else type(error).__name__
                    raise InstallBlocked(f"readiness：本機服務未在限時內通過探測；未啟用開機自動啟動。{reason}") from None
                time.sleep(1)
        if verify_recovery is not None:
            verify_recovery()
    except InstallBlocked:
        try:
            # Only services admitted by this fresh deployment, never the host
            # MySQL or another instance. Preserve the DB and signed releases.
            run("stop unready local deployment", ["systemctl", "stop", *CORE_UNITS[1:]])
        except InstallBlocked:
            print("readiness：受管服務停機未確認，請用 unionctl status 查核。", file=sys.stderr)
        raise
    run("local core boot registration", ["systemctl", "enable", *CORE_UNITS])
    if (Path("/opt/union/current/deploy/linux") / "native_ops.py").is_file():
        run("ops socket activation", ["systemctl", "enable", "--now", OPS_SOCKET])
        run("initial maintenance status", ["/opt/union/bin/union-ops-helper", "refresh-status"])


def apply(arguments, values, *, wizard_plan=None) -> None:
    if not arguments.release or not arguments.previous_release or not arguments.public_key:
        raise InstallBlocked("release：現行正式 gate 需要兩個不同的已簽版本及離線信任公鑰。")
    if arguments.confirm_fresh != "INSTALL union_db":
        raise InstallBlocked("database：明確確認 --confirm-fresh 'INSTALL union_db' 才允許空庫寫入。")
    native_text_assets()
    first_install_preflight()
    opt = Path("/opt/union")
    bound_mkdir(Path("/"), "opt/union", 0o755)
    releases = bound_mkdir(Path("/"), "opt/union/releases", 0o755)
    with tempfile.TemporaryDirectory(dir=releases, prefix=".bootstrap-") as tmp:
        staged = verified_releases(arguments, Path(tmp), opt)
        if wizard_plan is None:
            prepare(Path("/"), values)
        else:
            wizard_settings.publish(Path("/"), values, wizard_plan, sys.modules[__name__])
        prod = parse_config(Path("/etc/union/union.env"))
        set_runtime_ownership()
        run("mysql native configuration", ["systemctl", "restart", "mysql.service"])
        install_database(staged[1], prod)
        publish_releases(opt, staged)
    activate_local()
    print("本機核心就緒：http://127.0.0.1:8000/admin/。未啟用公開 Tunnel 或變更 SSH。")
    if wizard_plan and wizard_plan.backup and wizard_plan.backup.enable_schedule:
        try:
            run("backup schedule verification and enable", ["/opt/union/bin/unionctl", "backup", "schedule", "on"])
        except InstallBlocked:
            raise InstallBlocked("本機安裝已完成；備份排程未能確認啟用。請執行 unionctl backup schedule status 核對，勿重裝。") from None
        print("每日備份排程已通過設定檢查並啟用。")
    print("下一步：執行 unionctl status，並在本機驗證首次最高管理員登入。")
    print("離線保存 /etc/union/secrets 的 totp-key、account-receipt-hmac-key 及 backup.key（如有）；不會列印金鑰。")
    if wizard_plan and wizard_plan.update:
        print("更新排程仍停用；可在通過 unionctl update --check 後執行 unionctl schedule on。")


def wizard_restore(args, supplied, io):
    from native_restore import RESTORE_WRITES, drive_identity, drive_plan, keys_for, restore
    paths = ("backup_file", "backup_key_file", "totp_key_file", "receipt_hmac_key_file",
             "restore_receipt", "remote_config", "gcs_read_sa_file", "gcs_read_token_file", "gdrive_read_token_file")
    if any(getattr(args, key) is not None for key in
           (*paths, "archive_sha256", "receipt_hmac_sha256", "confirm_restore")):
        raise InstallBlocked("restore：互動復原不可混用來源、金鑰或預先確認參數。")
    installer = sys.modules[__name__]
    mode, entries = wizard_input.collect_restore(io)
    for key, value in entries.items():
        setattr(args, key, Path(value) if key in paths else value)
    keys_for(args)
    wizard_settings.backup_key(args.backup_key_file)
    source = drive_identity(drive_plan(args, installer)) if mode == "1" else {"sha256": args.archive_sha256}
    io.say(json.dumps({"status": "configuration_preview", "source": "gdrive" if mode == "1" else "local",
                       **source, "target": "union_db", "writes": RESTORE_WRITES,
                       "download_verified": False, "restored": False}, ensure_ascii=False))
    if not wizard_input.confirm(io, "RESTORE union_db"):
        io.say("已取消；未寫入設定或資料。")
        return
    if args.root_password_file is None:
        args.root_password_file = Path(io.ask("原最高管理員密碼檔", "/offline/root-password（0600）",
                                             normalize=wizard_input.private_file))
    args.confirm_restore = "RESTORE union_db"
    restore(args, supplied, installer)


def cli(argv=None, *, wizard_io=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-host", action="store_true", help="check fresh-install host requirements without writes")
    mode.add_argument("--plan-config", action="store_true", help="show validated, masked configuration without writes")
    mode.add_argument("--prepare-only", action="store_true", help="populate a disposable FHS prefix without using systemd")
    mode.add_argument("--apply", action="store_true", help="explicitly provision a newly prepared dedicated Ubuntu host")
    mode.add_argument("--restore", action="store_true", help="verify or restore an encrypted backup on a dedicated blank host")
    mode.add_argument("--upgrade-ops", action="store_true", help="install native maintenance units from the active release")
    parser.add_argument("--root", type=Path, help="existing isolated prefix; only used by --prepare-only")
    parser.add_argument("--config", type=Path, help="private KEY=VALUE file; never a shell script")
    parser.add_argument("--wizard", action="store_true", help="interactively plan native configuration or restore")
    parser.add_argument("--release", type=Path, help="signed local release bundle directory")
    parser.add_argument("--previous-release", type=Path, help="distinct previous signed bundle directory")
    parser.add_argument("--public-key", type=Path, help="operator's established offline trust anchor")
    parser.add_argument("--confirm-fresh")
    from native_restore import RestoreBlocked, add_restore_arguments, restore, validate_restore_mode
    add_restore_arguments(parser)
    args = parser.parse_args(argv)
    try:
        validate_restore_mode(args)
        if args.upgrade_ops:
            if args.wizard or any(value is not None for value in (
                    args.root, args.config, args.release, args.previous_release, args.public_key, args.confirm_fresh)):
                raise InstallBlocked("ops：--upgrade-ops 不接受安裝或設定選項。")
            upgrade_ops()
            return 0
        if args.check_host:
            if any(value is not None for value in (args.root, args.config, args.release, args.previous_release,
                                                    args.public_key, args.confirm_fresh)) or args.wizard:
                raise InstallBlocked("host preflight：--check-host 不可搭配安裝或設定選項。")
            first_install_preflight()
            print("主機前置檢查通過；未寫入設定或資料、未啟動服務，尚未驗證簽章套件。")
            return 0
        supplied = parse_config(args.config)
        installer = sys.modules[__name__]
        io = wizard_io or wizard_input.Input(read=input)
        plan = None
        if args.wizard and args.restore:
            if args.root is not None or args.confirm_fresh is not None:
                raise InstallBlocked("restore：不接受 prefix 或首裝確認。")
            wizard_restore(args, external_config(supplied), io)
            return 0
        if args.wizard:
            if not (args.plan_config or args.prepare_only or args.apply):
                raise InstallBlocked("wizard：需選擇 --plan-config、--prepare-only 或 --apply；未開始安裝。")
            plan = wizard_input.collect_install(io, supplied, installer, wizard_settings)
            supplied = plan.external
        values = external_config(supplied)
        if args.plan_config and any(value is not None for value in
                                    (args.root, args.release, args.previous_release, args.public_key, args.confirm_fresh)):
            raise InstallBlocked("plan：--plan-config 不接受安裝或目標選項。")
        target = Path("/")
        if args.prepare_only:
            if args.root is None or args.root.is_symlink() or not args.root.is_dir() or args.root.resolve() == Path("/"):
                raise InstallBlocked("plan：--prepare-only 需要非系統根目錄的獨立資料夾。")
            target = args.root.resolve()
        if args.apply and args.root is not None:
            raise InstallBlocked("apply：不接受 prefix；測試請用 --prepare-only。")
        if plan is not None:
            if not args.plan_config:
                wizard_settings.preflight(target, plan, installer)
            io.say(wizard_input.render_install_plan(plan, cloudflare.registration_routes(),
                                                   wizard_native_files(), wizard_settings.destinations(plan)))
            if args.plan_config:
                return 0
            if not wizard_input.confirm(io, "INSTALL union_db"):
                io.say("已取消；未寫入設定或資料。")
                return 0
            if args.apply:
                args.confirm_fresh = "INSTALL union_db"
        if args.plan_config:
            print_config_plan(values)
            return 0
        if args.restore:
            if args.root is not None or args.confirm_fresh is not None:
                raise InstallBlocked("restore：不接受 prefix 或首裝確認。")
            restore(args, values, installer)
        elif args.prepare_only:
            if plan is None:
                prepare(target, values)
            else:
                wizard_settings.publish(target, values, plan, installer)
            print("已準備隔離配置；未安裝系統套件、未連線、未啟服務。")
        elif args.apply:
            if plan is None and args.config is not None:
                print_config_plan(values)
            apply(args, values, wizard_plan=plan)
        else:
            print("計畫：Ubuntu LTS + MySQL 8.0、雙 Redis、包內 Python/React、systemd；不使用 Docker、Node、uv。")
            print("常用前置套件：" + ", ".join(REQUIRED_PACKAGES) + "；公開 Tunnel 不在首裝範圍。")
            print("驗收端口：" + ", ".join(map(str, FIXED_PORTS)) + "，限本機。")
            print("正式啟動前需要兩個不同已簽版本、可信公鑰、專用空 MySQL 與明確 apply 確認。")
            print("此模式零變更，沒有連線、部署、發送告警或啟用排程。")
    except (InstallBlocked, RestoreBlocked, wizard_input.WizardAborted, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(str(error) if isinstance(error, (InstallBlocked, RestoreBlocked, wizard_input.WizardAborted)) else "本機檔案、設定或連線無法核對；已停止。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
