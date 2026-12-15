"""Request-scoped construction for the Staff roster XLSX export."""

from __future__ import annotations

from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.staff_roster_export_repository import MySqlStaffRosterExportRepository
from subsystems.staff.staff_roster_export import StaffRosterExportApplication


def get_staff_roster_export_application():
    connection = get_connection()
    try:
        yield StaffRosterExportApplication(MySqlStaffRosterExportRepository(connection))
    finally:
        connection.close()


__all__ = ["get_staff_roster_export_application"]
