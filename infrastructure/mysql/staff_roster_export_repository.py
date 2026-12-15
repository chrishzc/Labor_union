"""Full staff roster read; only bounded batches pass to the qualification owner."""

from collections.abc import Iterator
from datetime import date, datetime
from typing import Any

from domains.staff.retirement import StaffLifecycleState
from infrastructure.mysql.staff_qualification_master_repository import MySqlStaffQualificationMasterRepository
from shared_kernel.performance import MAXIMUM_PAGE_SIZE
from subsystems.staff.staff_roster_export import StaffRosterExportRow


_STAFF_EXPORT_PAGE = """
SELECT s.id, s.union_no, s.name, s.identity_card, s.birthday, s.registered_at, s.phone,
       s.tel, s.tel_ext, s.email, s.zip_code, s.city, s.address, s.education,
       s.emergency_contact_name, s.emergency_contact_phone, s.admin_notes, s.has_massage_cert,
       COALESCE(l.lifecycle_state, 'active') AS lifecycle_state,
       CASE WHEN b.bank_code REGEXP '^[0-9]{3}$' AND b.branch_code REGEXP '^[0-9]{4}$'
            THEN CONCAT(b.bank_code, b.branch_code) END AS bank_and_branch_code,
       b.account_no
FROM staff s
LEFT JOIN staff_lifecycle_states l ON l.staff_id=s.id
LEFT JOIN staff_bank_accounts b ON b.id=(
    SELECT id FROM staff_bank_accounts
    WHERE staff_id=s.id AND is_active=1 AND is_primary=1
    ORDER BY id LIMIT 1
)
WHERE s.id > %s
ORDER BY s.id
LIMIT %s
"""


class MySqlStaffRosterExportRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def fetch_export_rows(self) -> Iterator[StaffRosterExportRow]:
        owner = MySqlStaffQualificationMasterRepository(self._connection)
        after = 0
        while True:
            with self._connection.cursor() as cursor:
                cursor.execute(_STAFF_EXPORT_PAGE, (after, MAXIMUM_PAGE_SIZE))
                rows = cursor.fetchall()
                if not rows:
                    return
                staff_ids = tuple(int(row["id"]) for row in rows)
                placeholders = ",".join(["%s"] * len(staff_ids))
                cursor.execute(
                    f"SELECT staff_id,certification_type FROM staff_certifications WHERE staff_id IN ({placeholders}) "
                    "ORDER BY staff_id,certification_type",
                    staff_ids,
                )
                certifications: dict[int, list[str]] = {identity: [] for identity in staff_ids}
                for item in cursor.fetchall():
                    certifications[item["staff_id"]].append(item["certification_type"])
            profiles = owner.fetch_service_profiles(staff_ids)
            for row in rows:
                yield StaffRosterExportRow(
                    name=row["name"], lifecycle_state=StaffLifecycleState(row["lifecycle_state"]),
                    service_profile=profiles[row["id"]], union_no=row["union_no"], identity_card=row["identity_card"],
                    birthday=row["birthday"] if isinstance(row["birthday"], date) else None,
                    registered_at=row["registered_at"] if isinstance(row["registered_at"], datetime) else None,
                    phone=row["phone"], tel=row["tel"], tel_ext=row["tel_ext"], email=row["email"],
                    zip_code=row["zip_code"], city=row["city"], address=row["address"], education=row["education"],
                    emergency_contact_name=row["emergency_contact_name"], emergency_contact_phone=row["emergency_contact_phone"],
                    bank_and_branch_code=row["bank_and_branch_code"], account_no=row["account_no"],
                    certifications=tuple(certifications[row["id"]]),
                    has_massage_cert=bool(row["has_massage_cert"]), admin_notes=row["admin_notes"],
                )
            if len(staff_ids) < MAXIMUM_PAGE_SIZE:
                return
            after = staff_ids[-1]
