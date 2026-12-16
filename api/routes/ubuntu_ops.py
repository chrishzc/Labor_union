"""Authenticated native Ubuntu maintenance API."""

from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from api.error_contracts import typed_http_error
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from api.dependencies.admin_auth import get_access_control_connection_factory, require_admin, require_root
from infrastructure.runtime import ubuntu_ops_client as ops
from subsystems.access.authentication_session import AdminPrincipal, ConnectionFactory
from subsystems.access.root_step_up import consume_root_totp

class SecretSafeRoute(APIRoute):
    """Do not return untrusted field names or values from sensitive request bodies."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def dispatch(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise ops_error(422, "invalid_request") from None

        return dispatch


router = APIRouter(prefix="/api/v1/system/ubuntu-ops", tags=["Ubuntu Operations"], route_class=SecretSafeRoute)
TIME = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
VERSION = r"^v?(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})$"
DriveId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{10,128}$")]
Version = Annotated[str, Field(pattern=VERSION)]
Hook = Literal["snapshot", "schema_gate", "restart", "readiness"]


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ScheduleInput(StrictInput):
    time: str = Field(pattern=TIME)
    enabled: bool
    expected_version: int = Field(ge=0, le=(1 << 52) - 1)


class DriveInput(StrictInput):
    drive_id: DriveId
    folder_id: DriveId
    expected_version: int = Field(ge=0, le=(1 << 52) - 1)


class ServiceAccount(StrictInput):
    type: Literal["service_account"]
    client_email: str = Field(max_length=254, pattern=r"^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$")
    private_key: SecretStr = Field(max_length=8192)
    token_uri: Literal["https://oauth2.googleapis.com/token"]
    project_id: str = Field(default="", max_length=255)
    private_key_id: str = Field(default="", max_length=255)
    client_id: str = Field(default="", max_length=255)
    auth_uri: str = Field(default="", max_length=512)
    auth_provider_x509_cert_url: str = Field(default="", max_length=512)
    client_x509_cert_url: str = Field(default="", max_length=512)
    universe_domain: Literal["googleapis.com"] = "googleapis.com"


class CredentialsInput(StrictInput):
    credentials: ServiceAccount
    expected_version: int = Field(ge=0, le=(1 << 52) - 1)


class ApplyInput(StrictInput):
    target_version: Version
    expected_current_version: Version
    totp_code: SecretStr = Field(min_length=6, max_length=6)

    @field_validator("totp_code")
    @classmethod
    def validate_totp(cls, value: SecretStr) -> SecretStr:
        code = value.get_secret_value()
        if not (code.isascii() and code.isdigit()):
            raise ValueError("invalid TOTP format")
        return value


class Outcome(BaseModel):
    status: Literal["succeeded", "failed"]
    finished_at: str


class Archive(BaseModel):
    archive: str
    bytes: int
    created_at: str
    uploaded: bool


class BackupStatus(BaseModel):
    enabled: bool
    time: str
    timezone: Literal["Asia/Taipei"]
    retention: int
    version: int
    last_run: Outcome | None
    recent_backups: list[Archive]


class DriveCheck(BaseModel):
    version: int
    status: Literal["succeeded", "failed"]
    checked_at: str
    error: str | None


class DriveStatus(BaseModel):
    configured: bool
    provider: Literal["gdrive"]
    drive_id: DriveId | None
    folder_id: DriveId | None
    credential_configured: bool
    client_email: str | None
    last_upload: Archive | None
    last_test: DriveCheck | None
    version: int


class UpdateCheck(BaseModel):
    status: Literal["available", "current", "failed"]
    target_version: Version | None
    checked_at: str


class UpdateOperation(BaseModel):
    operation_id: str
    status: Literal["running", "succeeded", "rolled_back", "failed"]
    target_version: Version
    expected_current_version: Version | None = None
    started_at: str
    finished_at: str | None
    error: str | None


class UpdaterStatus(BaseModel):
    current: Version | None
    previous: Version | None
    configured: bool
    base_url: str | None
    channel: str | None
    mode: str | None
    public_key_ready: bool
    download_key_ready: bool
    hooks_ready: bool
    missing_hooks: list[Hook]
    enabled: bool
    time: str
    timezone: Literal["Asia/Taipei"]
    version: int
    check_fresh: bool
    last_check: UpdateCheck | None
    operation: UpdateOperation | None


class AcceptedUpdate(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    target_version: Version


class AcceptedBackup(BaseModel):
    accepted: Literal[True] = True


def ops_error(status: int, code: str) -> HTTPException:
    category = {403: "forbidden", 404: "not_found", 409: "conflict", 422: "validation"}.get(status, "unavailable")
    return typed_http_error(status, category, code, "Ubuntu 維護作業未完成。", uuid4().hex)


def require_native() -> None:
    if not ops.available():
        raise ops_error(404, "native_ops_not_available")


_ERRORS = {
    "invalid_request": 422, "invalid_credentials": 422, "forbidden": 403,
    "conflict": 409, "version_conflict": 409, "stale_version": 409,
    "busy": 409, "not_ready": 409, "hooks_missing": 409,
    "target_not_available": 409, "update_not_ready": 409,
    "current_version_mismatch": 409, "operation_in_progress": 409,
    "drive_unavailable": 503, "check_failed": 503, "unavailable": 503,
    "updater_not_configured": 409, "different_backup_provider": 409,
    "permission_denied": 403, "service_command_failed": 503,
    "operation_failed": 503, "dispatch_unknown": 503,
    "drive_not_configured": 409, "access_denied": 409,
    "destination_mismatch": 409, "credentials_invalid": 422,
}


def command(action: str, payload: dict) -> dict:
    try:
        return ops.invoke(action, payload)
    except ops.OpsRejected as exc:
        code = str(exc)
        raise ops_error(_ERRORS.get(code, 503), code if code in _ERRORS else "ops_helper_unavailable") from None
    except ops.OpsUnavailable:
        raise ops_error(503, "ops_helper_unavailable") from None


def snapshot(name: str) -> dict:
    require_native()
    try:
        return ops.status_snapshot(name)
    except ops.OpsUnavailable:
        raise ops_error(503, "ops_status_unavailable") from None


@router.get("")
def available(_: AdminPrincipal = Depends(require_admin)) -> dict[str, bool]:
    return {"available": ops.available()}


@router.get("/backup", response_model=BackupStatus)
def read_backup(_: AdminPrincipal = Depends(require_admin)):
    return snapshot("backup")


@router.put("/backup", response_model=BackupStatus)
def save_backup(body: ScheduleInput, _: AdminPrincipal = Depends(require_root)):
    require_native()
    command("backup.schedule", body.model_dump())
    return snapshot("backup")


@router.post("/backup/run", status_code=202, response_model=AcceptedBackup)
def run_backup(_: AdminPrincipal = Depends(require_root)):
    require_native()
    command("backup.run", {})
    return AcceptedBackup()


def drive_snapshot() -> dict:
    drive = snapshot("backup").get("drive")
    if not isinstance(drive, dict):
        raise ops_error(503, "ops_status_unavailable")
    return drive


@router.get("/drive", response_model=DriveStatus)
def read_drive(_: AdminPrincipal = Depends(require_admin)):
    return drive_snapshot()


@router.put("/drive", response_model=DriveStatus)
def configure_drive(body: DriveInput, _: AdminPrincipal = Depends(require_root)):
    require_native()
    command("drive.configure", body.model_dump())
    return drive_snapshot()


@router.post("/drive/credentials", response_model=DriveStatus)
def install_credentials(body: CredentialsInput, _: AdminPrincipal = Depends(require_root)):
    require_native()
    credentials = body.credentials.model_dump(exclude_unset=True)
    credentials["private_key"] = body.credentials.private_key.get_secret_value()
    command("drive.credentials", {"credentials": credentials, "expected_version": body.expected_version})
    return drive_snapshot()


@router.post("/drive/check", response_model=DriveStatus)
def check_drive(_: AdminPrincipal = Depends(require_root)):
    require_native()
    command("drive.check", {})
    return drive_snapshot()


@router.get("/updater", response_model=UpdaterStatus)
def read_updater(_: AdminPrincipal = Depends(require_admin)):
    return snapshot("updater")


@router.put("/updater", response_model=UpdaterStatus)
def save_updater(body: ScheduleInput, _: AdminPrincipal = Depends(require_root)):
    require_native()
    command("updater.schedule", body.model_dump())
    return snapshot("updater")


@router.post("/updater/check", response_model=UpdaterStatus)
def check_update(_: AdminPrincipal = Depends(require_root)):
    require_native()
    command("updater.check", {})
    return snapshot("updater")


@router.post("/updater/apply", status_code=202, response_model=AcceptedUpdate)
def apply_update(
    body: ApplyInput,
    principal: AdminPrincipal = Depends(require_root),
    connect: ConnectionFactory = Depends(get_access_control_connection_factory),
):
    require_native()
    try:
        outcome = consume_root_totp(connect, principal, body.totp_code.get_secret_value())
    except Exception:
        raise ops_error(503, "root_totp_unavailable") from None
    if outcome != "succeeded":
        status = 429 if outcome == "rate_limited" else 403
        raise ops_error(status, "root_totp_rate_limited" if status == 429 else "root_totp_rejected")
    result = command("updater.apply", body.model_dump(exclude={"totp_code"}))
    if result.get("target_version") != body.target_version:
        raise ops_error(503, "ops_helper_unavailable")
    return result
