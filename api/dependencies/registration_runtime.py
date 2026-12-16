"""
File: registration_runtime.py
Description: 內部主機生命週期管理，負責維護共用或專用 Redis 待審註冊的逾期與世代重寫。
"""
from contextlib import contextmanager
import logging
import os
from threading import Event, Thread


@contextmanager
def registration_maintenance_runtime():
    from api.dependencies.registration_applications import get_registration_review_application, get_registration_staging_repository
    from api.dependencies.line_identity import get_line_identity_application
    from api.dependencies.staff_applications import staff_application_review
    from infrastructure.redis.registration_maintenance import RegistrationAofMaintenance
    from subsystems.case_import.registration_maintenance import RegistrationMaintenanceRunner
    from api.dependencies.line_runtime import publish_line_wakeup_best_effort
    # Startup synchronizes SQL's issued high-water mark into Redis namespace.
    stopped = Event()
    def maintain():
        runner = None
        while not stopped.is_set():
            try:
                if runner is None:
                    staging = get_registration_staging_repository()
                    staging.initialize(get_line_identity_application().registration_id_high_water(), shared_instance=True)
                    runner = RegistrationMaintenanceRunner(staging, get_registration_review_application(), RegistrationAofMaintenance(staging),
                        after_recovery=publish_line_wakeup_best_effort)
                if not runner.tick():
                    logging.getLogger(__name__).warning("registration_maintenance_incomplete")
            except Exception as e:
                # Registration fails closed while unrelated management functions stay available.
                logging.getLogger(__name__).warning("registration_maintenance_unavailable: %s", e)
            try:
                if staff_application_review().maintain():
                    publish_line_wakeup_best_effort()
            except Exception:
                logging.getLogger(__name__).warning("staff_application_maintenance_unavailable")
            try:
                if has_due_menu_outbox_work():
                    publish_line_wakeup_best_effort()
            except Exception as error:
                logging.getLogger(__name__).warning("line_menu_outbox_sweep_unavailable: %s", type(error).__name__)
            stopped.wait(60)
    thread = Thread(target=maintain, name="registration-maintenance", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join(timeout=10)


def has_due_menu_outbox_work() -> bool:
    from infrastructure.mysql.mysql_adapter import get_connection
    from subsystems.line.outbox_contracts import IDENTITY_MENU_RESET_INTENT, RICH_MENU_BINDING_INTENT

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM line_domain_outbox "
                "WHERE intent_type IN (%s,%s) AND ("
                "(processing_status='pending' AND (next_attempt_at_utc IS NULL OR next_attempt_at_utc<=UTC_TIMESTAMP(6))) "
                "OR (processing_status='processing' AND lease_expires_at_utc<=UTC_TIMESTAMP(6))"
                ") LIMIT 1",
                (RICH_MENU_BINDING_INTENT, IDENTITY_MENU_RESET_INTENT),
            )
            return cursor.fetchone() is not None
    finally:
        connection.close()
