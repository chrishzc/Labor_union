"""Private receipt-driven staging seam; no restore or installation side effects."""
import http.client
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import gcs_auth


@dataclass(frozen=True)
class RestorePlan:
    bucket: str
    archive: str
    object_name: str
    generation: str
    size: int
    sha256: str
    service_account_path: Path | None = field(default=None, repr=False)
    token_path: Path | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DriveRestorePlan:
    drive_id: str
    folder_id: str
    archive: str
    file_id: str
    size: int
    sha256: str
    token_path: Path = field(repr=False)


def drive_plan(*, receipt, remote_config, token_path, uploader, backend):
    if token_path is None:
        raise ValueError("provide the independent Shared Drive read token")
    provider, ids = uploader["remote_destination"](remote_config, None, None, backend)
    if provider != "gdrive":
        raise ValueError("restore receipt requires a Shared Drive destination")
    archive, file_id, size, digest = uploader["verified_drive_receipt"](backend, receipt, *ids)
    gcs_auth.load_token_file(token_path)
    return DriveRestorePlan(*ids, archive, file_id, size, digest, token_path)


def plan(*, receipt, remote_config, service_account_path, token_path, uploader, backend):
    if bool(service_account_path) == bool(token_path):
        raise ValueError("provide exactly one GCS read credential")
    bucket, prefix = uploader["remote_settings"](remote_config, None, None, backend)
    archive, name, generation, size, digest = uploader["verified_receipt"](backend, receipt, bucket, prefix)
    if service_account_path is not None:
        gcs_auth.validate_service_account_file(service_account_path)
    else:
        gcs_auth.load_token_file(token_path)
    return RestorePlan(bucket, archive, name, generation, size, digest, service_account_path, token_path)


@contextmanager
def staged_archive(plan, *, staging_root, backup_key_file, uploader, backend,
                   media_connect=http.client.HTTPSConnection,
                   oauth_connect=http.client.HTTPSConnection, verify_archive=True):
    root = backend["checked_path"](staging_root, directory=True)
    info = root.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("restore staging root must be owned mode 0700")
    if plan.size > shutil.disk_usage(root).free // 2:
        raise ValueError("insufficient disk space to download and verify the backup")
    key = backend["read_key"](backup_key_file) if verify_archive else None
    drive = isinstance(plan, DriveRestorePlan)
    if not drive and plan.service_account_path is not None:
        token = gcs_auth.access_token(gcs_auth.load_service_account(plan.service_account_path),
                                      purpose="restore", connect=oauth_connect)
    else:
        token = gcs_auth.load_token_file(plan.token_path)
    with tempfile.TemporaryDirectory(prefix=".remote-restore-", dir=root) as scratch:
        path = Path(scratch) / plan.archive
        try:
            if drive:
                uploader["fetch_drive_media"](plan.file_id, plan.size, plan.sha256, token, path, media_connect)
            else:
                uploader["fetch_media"](plan.bucket, plan.object_name, plan.generation, plan.size,
                                        plan.sha256, token, path, media_connect)
            if verify_archive:
                backend["verify"](path, key)
        except Exception:
            raise ValueError("remote backup download or archive verification failed; restore not started") from None
        finally:
            del token
        yield path
