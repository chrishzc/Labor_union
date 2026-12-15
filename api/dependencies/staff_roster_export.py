"""Request-scoped composition for the full staff roster export."""

from infrastructure.mysql.mysql_adapter import get_connection
from infrastructure.mysql.staff_roster_export_repository import MySqlStaffRosterExportRepository
from subsystems.staff.staff_roster_export import StaffRosterExportApplication


def get_staff_roster_export_application():
    connection = get_connection()
    try:
        # Keep every page and its qualification rows on the same database
        # snapshot without changing the next user's pooled session defaults.
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        yield StaffRosterExportApplication(MySqlStaffRosterExportRepository(connection))
    finally:
        connection.close()
