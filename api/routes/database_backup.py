"""Authenticated transport for the local Windows NAS backup schedule only."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from api.dependencies.admin_auth import require_admin, require_persisted_admin
from api.error_contracts import typed_http_error
from api.schemas.base import BaseResponse
from api.routes import ubuntu_ops
from infrastructure.runtime import ubuntu_ops_client
from scripts.nas_database_maintenance import MaintenanceBlocked, ScheduleConflict, backup_status, configure_daily_backup
from subsystems.access.authentication_session import AdminPrincipal

router = APIRouter(prefix="/api/v1/system/database-backup", tags=["Database Backup"])


class LastBackupResult(BaseModel):
    status: Literal["passed", "failed"]
    time: str
    message: str | None = None


class BackupStatus(BaseModel):
    configured: bool
    storage_ready: bool
    storage_message: str
    disaster_recovery_ready: bool
    enabled: bool
    time: str
    version: int
    last_backup: str | None
    last_result: LastBackupResult | None


class SaveBackupSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    expected_version: int = Field(ge=0)


def native_backup_status() -> BackupStatus:
    raw = ubuntu_ops.snapshot("backup")
    state = ubuntu_ops.BackupStatus.model_validate(raw)
    drive = raw.get("drive") or {}
    latest = state.recent_backups[0] if state.recent_backups else None
    return BackupStatus(
        configured=raw.get("configured") is True, storage_ready=raw.get("storage_ready") is True,
        storage_message="Ubuntu 原生備份",
        disaster_recovery_ready=bool(drive.get("last_upload")),
        enabled=state.enabled, time=state.time, version=state.version,
        last_backup=latest.created_at if latest else None,
        last_result=LastBackupResult(
            status="passed" if state.last_run.status == "succeeded" else "failed",
            time=state.last_run.finished_at,
        ) if state.last_run else None,
    )


@router.get("", response_model=BaseResponse[BackupStatus])
def read_backup_status(_: AdminPrincipal = Depends(require_admin)):
    if ubuntu_ops_client.available():
        return BaseResponse(data=native_backup_status())
    return BaseResponse(data=BackupStatus(**backup_status()))


@router.put("/schedule", response_model=BaseResponse[BackupStatus])
def save_backup_schedule(body: SaveBackupSchedule, principal: AdminPrincipal = Depends(require_persisted_admin)):
    if ubuntu_ops_client.available():
        if not principal.is_root:
            raise ubuntu_ops.ops_error(403, "native_ops_root_required")
        ubuntu_ops.command("backup.schedule", {"enabled": True, **body.model_dump()})
        return BaseResponse(data=native_backup_status())
    try:
        configure_daily_backup(body.time, expected_version=body.expected_version)
    except ScheduleConflict as error:
        raise typed_http_error(409, "conflict", "backup_schedule_stale", str(error), "nas-backup-schedule") from None
    except MaintenanceBlocked as error:
        raise typed_http_error(409, "domain_blocked", "backup_schedule_unavailable", str(error), "nas-backup-schedule") from None
    except Exception:
        raise typed_http_error(503, "unavailable", "backup_schedule_unavailable", "備份時間暫時無法儲存，請通知維護人員。", "nas-backup-schedule") from None
    return BaseResponse(data=BackupStatus(**backup_status()))
