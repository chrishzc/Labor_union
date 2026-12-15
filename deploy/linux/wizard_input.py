"""Terminal interaction for the native installation and recovery wizard."""
from dataclasses import dataclass, field
import getpass
import os
from pathlib import Path
import re
import stat
import warnings


class WizardAborted(ValueError):
    pass


class InvalidInput(ValueError):
    pass


@dataclass(frozen=True)
class Input:
    read: object = field(default=input, repr=False)
    read_secret: object = field(default=getpass.getpass, repr=False)
    say: object = field(default=print, repr=False)

    def line(self, prompt, *, secret=False):
        try:
            if not secret:
                return self.read(prompt)
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                return self.read_secret(prompt)
        except (EOFError, KeyboardInterrupt):
            raise WizardAborted("精靈輸入已中止；未寫入設定。") from None
        except (getpass.GetPassWarning, OSError):
            raise WizardAborted("無法安全讀取輸入；未寫入設定。") from None

    def ask(self, label, example, *, normalize=str, optional=False, default="", secret=False):
        suffix = f"；Enter 沿用 {default}" if default else "；Enter 略過" if optional else ""
        requirement = "選填" if optional or default else "必填"
        while True:
            value = self.line(f"{label}〔{requirement}；格式：{example}{suffix}〕：", secret=secret)
            value = value if secret else value.strip()
            if not value:
                if default or optional:
                    return default
            else:
                try:
                    return normalize(value)
                except (InvalidInput, OSError):
                    pass
            self.say("格式不符，請重新輸入。")

    def yes(self, label):
        return self.ask(label, "y 或 n", normalize=one_of("y", "n"), default="n") == "y"


def one_of(*choices):
    def validate(value):
        value = value.lower()
        if value not in choices:
            raise InvalidInput
        return value
    return validate


def matches(pattern):
    def validate(value):
        if not re.fullmatch(pattern, value):
            raise InvalidInput
        return value
    return validate


def read_file(value, *, private, limit=None, owner=None):
    path = Path(value).absolute()
    if ".." in path.parts or any(item.is_symlink() for item in (path, *path.parents)):
        raise InvalidInput
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        mode = stat.S_IMODE(info.st_mode)
        private_owner = os.geteuid() if owner is None else owner
        if (not stat.S_ISREG(info.st_mode) or not info.st_size
                or (info.st_uid != private_owner or mode != 0o600 if private
                    else info.st_uid not in (0, os.geteuid()) or bool(mode & 0o022))):
            raise InvalidInput
        if limit is None:
            return str(path)
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise InvalidInput
        return data


def private_file(value):
    return read_file(value, private=True)


def trusted_file(value):
    return read_file(value, private=False)


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    example: str
    secret: bool = False


SITE_FIELDS = (
    Field("ALLOWED_ORIGINS", "管理端 HTTPS origin", "https://portal.example.test"),
    Field("LINE_PUBLIC_BASE_URL", "LINE 公開 HTTPS origin", "https://line.example.test"),
)
BANK = Field("CLIENT_DEPOSIT_BANK_CODE", "訂金銀行代碼", "807（三位數）")
INTEGRATIONS = (
    Field("LINE_CHANNEL_SECRET", "LINE Channel Secret", "LINE Developers 密鑰", True),
    Field("LINE_CHANNEL_ACCESS_TOKEN", "LINE Channel Access Token", "LINE Developers 權杖", True),
    Field("LINE_LIFF_ID", "LINE LIFF ID", "1234567890-app"),
    Field("LINE_LOGIN_CHANNEL_ID", "LINE Login Channel ID", "1234567890"),
    Field("LINE_STAFF_SCHEDULE_LIFF_ID", "月嫂排班 LIFF ID", "1234567890-schedule"),
    Field("LINE_STAFF_ENTRY_LIFF_ID", "月嫂入口 LIFF ID", "1234567890-entry"),
    Field("LINE_STAFF_APPLICATION_LIFF_ID", "新月嫂申請 LIFF ID", "1234567890-apply"),
    Field("GOOGLE_MAPS_ROUTES_API_KEY", "Google Maps Routes API Key", "Google Cloud API 金鑰", True),
)
ALL_FIELDS = (*SITE_FIELDS, BANK, *INTEGRATIONS)
TIME = matches(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
DIGEST = matches(r"[0-9a-f]{64}")
ENV_VALUE = matches(r"[A-Za-z0-9_.:/?=%@,+~-]*")


@dataclass(frozen=True)
class Backup:
    drive_id: str
    folder_id: str
    key_mode: str
    key_file: str = field(repr=False)
    account_file: str = field(repr=False)
    enable_schedule: bool
    schedule_time: str


@dataclass(frozen=True)
class Update:
    origin: str
    channel: str
    public_key: str = field(repr=False)
    schedule_time: str
    download_key_file: str = field(default="", repr=False)


@dataclass(frozen=True)
class InstallPlan:
    external: dict = field(repr=False)
    backup: Backup | None
    update: Update | None
    tunnel_review: bool


def collect_install(io, supplied, installer, provider):
    errors = (installer.InstallBlocked, ValueError, OSError, provider.TimeoutExpired)

    def checked(fn):
        def validate(value):
            try:
                return fn(value)
            except errors:
                raise InvalidInput from None
        return validate

    values = installer.external_config(dict(supplied))

    def read_external(item, default=""):
        if item.key in values:
            return
        value = io.ask(item.label, item.example, normalize=checked(
            lambda raw: installer.external_config({item.key: ENV_VALUE(raw)})[item.key]),
            optional=True, default=default, secret=item.secret)
        if value:
            values[item.key] = value

    io.say("1. 站點與公開來源")
    for item in SITE_FIELDS:
        read_external(item)
    io.say("2. LINE 與外部整合")
    read_external(BANK, default="807")
    if any(item.key not in values for item in INTEGRATIONS) and io.yes("設定 LINE 與 Google Maps？"):
        for item in INTEGRATIONS:
            read_external(item)

    io.say("3. Google Workspace 共用雲端硬碟自動備份")
    backup = None
    if io.yes("設定共用雲端硬碟自動備份？"):
        drive_id = io.ask("共用雲端硬碟 ID", "Shared_Drive_Example", normalize=provider.drive_id)
        folder_id = io.ask("私人備份資料夾 ID", "Backup_Folder_Example", normalize=provider.drive_id)
        key_mode = io.ask("備份金鑰來源（1 自動產生、2 匯入）", "1 或 2",
                          normalize=one_of("1", "2"), default="1")
        def validated_path(validate, path):
            path = private_file(path)
            validate(path)
            return path
        key_file = io.ask("原備份金鑰檔", "/offline/backup.key（0600）",
                          normalize=checked(lambda path: validated_path(provider.backup_key, path))) if key_mode == "2" else ""
        account = io.ask("共用雲端硬碟 Contributor 上傳帳號 JSON", "/offline/write-sa.json（0600）",
                         normalize=checked(lambda path: validated_path(provider.service_account, path)))
        enable = io.yes("啟用每日備份？")
        at = io.ask("每日備份時間（Asia/Taipei）", "02:30", normalize=TIME, default="02:30")
        backup = Backup(drive_id, folder_id, key_mode, key_file, account, enable, at)

    io.say("4. 簽章更新來源")
    update = None
    if io.yes("設定簽章更新來源？"):
        origin = io.ask("發布站 HTTPS origin", "https://updates.example.test", normalize=checked(installer.origin))
        channel = io.ask("發布通道（目前僅 stable）", "stable", normalize=one_of("stable"))
        def trust_anchor(value):
            path = trusted_file(value)
            provider.updater_key(path)
            return path
        key = io.ask("離線 Ed25519 簽章公鑰檔", "/offline/release.pub", normalize=checked(trust_anchor))
        def download_credential(value):
            path = str(Path(value).absolute())
            provider.updater_download_key(path)
            return path
        download_key = io.ask("私有更新網域憑證檔", "/offline/download.key（root，0600）",
                              normalize=checked(download_credential), optional=True)
        at = io.ask("每日檢查時間（只預備，預設停用）", "02:30", normalize=TIME, optional=True)
        update = Update(origin, channel, key, at, download_key)

    io.say("5. Cloudflare Tunnel 登記入口")
    tunnel = False
    if io.yes("預覽選用的 Cloudflare Tunnel 路徑？"):
        if "LINE_PUBLIC_BASE_URL" not in values:
            read_external(SITE_FIELDS[1])
        tunnel = "LINE_PUBLIC_BASE_URL" in values
    return InstallPlan(values, backup, update, tunnel)


def render_install_plan(plan, routes, files, destinations):
    rows = ["6. 設定預覽（設定路徑與權限）", *files]
    for item in ALL_FIELDS:
        value = plan.external.get(item.key, "")
        if item.secret and value:
            value = "***（已設定）"
        rows.append(f"{item.key}={value or '未設定'}")
    rows.extend(f"/{name} {mode:04o}" for name, mode in destinations.items())
    if plan.backup:
        backup = plan.backup
        rows.extend((
            f"共用雲端硬碟 ID={backup.drive_id}，資料夾 ID={backup.folder_id}",
            "備份金鑰：待自動產生；請另行離線保存並核對雜湊。" if backup.key_mode == "1" else "備份金鑰：***（待匯入）",
            f"備份排程：{'通過前檢後啟用' if backup.enable_schedule else '停用'}，{backup.schedule_time}（Asia/Taipei）",
        ))
    if plan.update:
        rows.append("私有更新網域憑證：已設定（遮罩）" if plan.update.download_key_file
                    else "私有更新網域憑證：未設定")
        rows.extend((f"更新來源：{plan.update.origin}，通道：{plan.update.channel}",
                     f"更新排程：停用；檢查時間 {plan.update.schedule_time or '未設定'}。"
                     "通過 unionctl update --check 後才能啟用。"))
    if plan.external.get("LINE_PUBLIC_BASE_URL"):
        rows.append("/etc/union/cloudflared.yml.review 0640（僅供檢閱）")
    if plan.tunnel_review:
        rows.extend(("Tunnel 只預覽、不啟用：", *routes,
                     "管理 UI／API、MySQL、SSH 不公開。先通過本機健康檢查，再使用 union-tunnel 顯式啟用。"))
    else:
        rows.append("Tunnel：不啟用。")
    return "\n".join(rows)


def confirm(io, text):
    return io.line(f"輸入 {text} 才繼續：") == text


def restore_digest(value):
    if re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    try:
        return DIGEST(read_file(value, private=False, limit=66).decode("ascii").rstrip("\r\n"))
    except UnicodeError:
        raise InvalidInput from None


def collect_restore(io):
    mode = io.ask("備份來源（1 共用雲端硬碟依收據取回、2 本機檔案）", "1 或 2", normalize=one_of("1", "2"))
    if mode == "1":
        args = {
            "restore_receipt": io.ask("上傳收據", "/offline/upload-receipt.json", normalize=trusted_file),
            "remote_config": io.ask("共用雲端硬碟設定檔", "/offline/remote.json", normalize=trusted_file),
            "gdrive_read_token_file": io.ask("唯讀 Viewer 短效 OAuth token 檔",
                                             "/offline/read-token（0600）", normalize=private_file),
        }
    else:
        args = {
            "backup_file": io.ask("加密備份檔", "/offline/archive.backup", normalize=trusted_file),
            "archive_sha256": io.ask("備份 SHA-256", "64 碼小寫十六進位", normalize=DIGEST),
        }
    args.update({
        "backup_key_file": io.ask("備份金鑰檔", "/offline/backup.key（0600）", normalize=private_file),
        "totp_key_file": io.ask("原 TOTP 金鑰檔", "/offline/totp-key（0600）", normalize=private_file),
        "receipt_hmac_key_file": io.ask("原收據 HMAC 金鑰檔", "/offline/account-receipt-hmac-key（0600）",
                                        normalize=private_file),
        "receipt_hmac_sha256": io.ask("收據 HMAC 金鑰的獨立 SHA-256", "64 碼小寫十六進位或只含雜湊的檔案路徑",
                                       normalize=restore_digest),
    })
    return mode, args
