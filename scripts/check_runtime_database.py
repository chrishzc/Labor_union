"""Read-only MySQL readiness for the single-host and development runtime."""

from __future__ import annotations

import argparse
import json
import os

import pymysql

from infrastructure.mysql.mysql_adapter import _database_config_from_environment
from scripts.nas_database_maintenance import MaintenanceBlocked, restore_startup_blocked
from scripts import update_local_database as updater
from scripts.matching_lifecycle_audit import read_matching_lifecycle_violations


LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class RuntimeDatabaseBlocked(RuntimeError):
    """A bounded message that never includes connection credentials."""


class ReadOnlyRuntimeConfig:
    """Use the application's connection settings for canonical schema reads."""

    def __init__(self, settings: dict) -> None:
        self._settings = dict(settings)
        self.host = settings["host"]
        self.port = settings["port"]

    def connect(self, database=None, *, timeout_seconds=None):
        settings = dict(self._settings)
        settings.pop("database", None)
        if database is not None:
            settings["database"] = database
        settings["init_command"] = "SET SESSION time_zone = '+00:00', SESSION transaction_read_only = ON"
        timeout = min(float(timeout_seconds or 30), 30)
        return pymysql.connect(
            **settings,
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,
            connect_timeout=min(timeout, 5),
            read_timeout=timeout,
            write_timeout=timeout,
        )


def configured_database(*, require_remote: bool = False, windows_production: bool = False):
    # mysql_adapter loads .env with the same process-over-file precedence as API.
    environment = os.getenv("APP_ENV", "development").strip().lower()
    if windows_production:
        if environment != "production" or require_remote:
            raise RuntimeDatabaseBlocked("Windows production readiness requires APP_ENV=production and local MySQL")
    elif environment not in {"development", "local", "test", "testing"}:
        raise RuntimeDatabaseBlocked("development launcher requires APP_ENV=development")
    if any(not os.getenv(key, "").strip() for key in (
        "DB_HOST", "DB_USER", "DB_PASSWORD", "DB_DATABASE",
    )):
        raise RuntimeDatabaseBlocked("set DB_HOST, DB_USER, DB_PASSWORD and DB_DATABASE in .env")
    settings = _database_config_from_environment()
    host = settings["host"].strip().casefold().rstrip(".")
    if not host or host in {"0.0.0.0", "::"}:
        raise RuntimeDatabaseBlocked("DB_HOST must identify a MySQL server")
    if require_remote and host in LOCAL_HOSTS:
        raise RuntimeDatabaseBlocked("NAS launcher requires a remote DB_HOST, not localhost")
    if windows_production and host not in LOCAL_HOSTS:
        raise RuntimeDatabaseBlocked("Windows production launcher requires a loopback DB_HOST")
    database = settings["database"]
    if (
        not updater.migration.IDENTIFIER.fullmatch(database)
        or len(database) > 64
        or database.casefold() in updater.migration.LOCAL_ADDITIVE_SYSTEM_DATABASES
    ):
        raise RuntimeDatabaseBlocked("DB_DATABASE must name an application database")
    if not 1 <= settings["port"] <= 65535:
        raise RuntimeDatabaseBlocked("DB_PORT must be between 1 and 65535")
    return ReadOnlyRuntimeConfig(settings), database


def check_staff_application_intake_config() -> None:
    """Verify staff_application_intake() resolves its Redis client config without logging secrets."""
    from fastapi import HTTPException
    from api.dependencies.staff_applications import staff_application_intake
    from infrastructure.redis.registration_connection import RegistrationRedisConfigurationError

    try:
        staff_application_intake()
    except (RegistrationRedisConfigurationError, HTTPException):
        raise RuntimeDatabaseBlocked(
            "staff_application_intake Redis credential is not configured; "
            "verify REGISTRATION_REDIS_INTAKE_PASSWORD_FILE and union-app.service LoadCredential"
        ) from None


def check_database(
    *,
    dry_run: bool = False,
    require_remote: bool = False,
    windows_production: bool = False,
    check_staff_application_intake: bool = False,
):
    config, database = configured_database(require_remote=require_remote, windows_production=windows_production)
    if check_staff_application_intake:
        check_staff_application_intake_config()
    try:
        blocked = restore_startup_blocked(config.host, config.port, database)
    except (MaintenanceBlocked, OSError) as error:
        raise RuntimeDatabaseBlocked("MySQL restore state could not be verified") from error
    if blocked:
        raise RuntimeDatabaseBlocked("MySQL restore has not finished verifying the configured database")
    if dry_run:
        result = {"status": "configured", "connection": "not_run", "schema": "not_run"}
        if check_staff_application_intake:
            result["staff_application_intake"] = "configured"
        return result
    preview = updater.build_additive_preview(
        config, database, updater.DEFAULT_RECEIPT_ROOT,
    )
    if preview.get("status") != "current":
        raise RuntimeDatabaseBlocked(
            "MySQL schema is not current; provision or upgrade the target database separately"
        )
    updater.require_current_database(preview)
    violations = read_matching_lifecycle_violations(config, database)
    if violations:
        return {
            "status": "blocked", "connection": "passed", "schema": "current",
            "matching_lifecycle": "failed", "violations": violations,
        }
    result = {"status": "passed", "connection": "passed", "schema": "current",
              "matching_lifecycle": "passed"}
    if check_staff_application_intake:
        result["staff_application_intake"] = "configured"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--windows-production", action="store_true")
    parser.add_argument("--check-staff-application-intake", action="store_true")
    args = parser.parse_args()
    try:
        result = check_database(
            dry_run=args.dry_run,
            windows_production=args.windows_production,
            check_staff_application_intake=args.check_staff_application_intake,
        )
    except RuntimeDatabaseBlocked as error:
        result = {"status": "blocked", "error": str(error)}
    except Exception:
        # Driver/provider errors may contain user names, paths or credentials.
        result = {"status": "blocked", "error": "MySQL readiness failed; check connection, permissions, TLS and schema"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"configured", "passed"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
