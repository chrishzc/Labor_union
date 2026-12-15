"""MySQL read-only adapter for full-database staff-roster XLSX export."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from domains.staff.case_preference_manual import READ_ONLY_RELATION_SPECS, RELATION_SPECS
from shared_kernel.performance import MAXIMUM_PAGE_SIZE
from subsystems.staff.staff_roster_export import StaffRelationEntry, StaffRosterExportRow


class MySqlStaffRosterExportRepository:
    """Read all staff master, lifecycle, primary bank, certifications, and relations in bounded batches."""

    def __init__(self, connection: Any, *, batch_size: int = MAXIMUM_PAGE_SIZE) -> None:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= MAXIMUM_PAGE_SIZE:
            raise ValueError("staff roster export batch_size is outside bounded policy")
        self._connection = connection
        self._batch_size = batch_size

    def query_all_staff_roster_rows(self) -> tuple[StaffRosterExportRow, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT s.id,s.union_no,s.name,s.registered_at,s.identity_card,"
                "s.phone,s.tel,s.tel_ext,s.email,s.birthday,s.city,s.zip_code,"
                "s.address,s.education,s.emergency_contact_name,s.emergency_contact_phone,"
                "s.admin_notes,s.care_babies,s.has_massage_cert,"
                "COALESCE(ls.lifecycle_state,'active') AS lifecycle_state "
                "FROM staff s LEFT JOIN staff_lifecycle_states ls ON ls.staff_id=s.id "
                "ORDER BY (s.union_no IS NULL),s.union_no ASC,s.id ASC"
            )
            staff_rows = tuple(cursor.fetchall() or ())
            if not staff_rows:
                return ()

            staff_ids = tuple(int(row["id"]) for row in staff_rows)
            primary_banks: dict[int, Mapping[str, Any]] = {}
            certifications: dict[int, list[str]] = {sid: [] for sid in staff_ids}
            relations: dict[str, dict[int, list[StaffRelationEntry]]] = {
                key: {sid: [] for sid in staff_ids}
                for key in (*RELATION_SPECS, *READ_ONLY_RELATION_SPECS)
            }

            all_relation_specs = {**RELATION_SPECS, **READ_ONLY_RELATION_SPECS}
            for offset in range(0, len(staff_ids), self._batch_size):
                chunk = staff_ids[offset:offset + self._batch_size]
                placeholders = ",".join("%s" for _ in chunk)

                cursor.execute(
                    "SELECT staff_id,bank_code,branch_code,account_no "
                    f"FROM staff_bank_accounts WHERE staff_id IN ({placeholders}) AND is_active=1 "
                    "ORDER BY staff_id,is_primary DESC,id ASC",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    sid = int(row["staff_id"])
                    if sid not in primary_banks:
                        primary_banks[sid] = row

                cursor.execute(
                    "SELECT staff_id,certification_type FROM staff_certifications "
                    f"WHERE staff_id IN ({placeholders}) ORDER BY staff_id,certification_type",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    sid = int(row["staff_id"])
                    cert_type = _clean_text(row.get("certification_type"))
                    if cert_type:
                        certifications[sid].append(cert_type)

                for key, (table, value_field, detail_field) in all_relation_specs.items():
                    detail_projection = f",{detail_field}" if detail_field else ""
                    cursor.execute(
                        f"SELECT staff_id,{value_field}{detail_projection} FROM {table} "
                        f"WHERE staff_id IN ({placeholders}) ORDER BY staff_id,{value_field}",
                        chunk,
                    )
                    for row in cursor.fetchall() or ():
                        sid = int(row["staff_id"])
                        val = _clean_text(row.get(value_field))
                        if not val:
                            continue
                        detail = _clean_text(row.get(detail_field)) if detail_field else None
                        relations[key][sid].append(StaffRelationEntry(value=val, detail=detail))

        result: list[StaffRosterExportRow] = []
        for row in staff_rows:
            sid = int(row["id"])
            bank = primary_banks.get(sid, {})
            result.append(StaffRosterExportRow(
                staff_id=sid,
                union_no=_clean_text(row.get("union_no")),
                name=str(row.get("name") or ""),
                lifecycle_state=_clean_text(row.get("lifecycle_state")) or "active",
                identity_card=_clean_text(row.get("identity_card")),
                birthday=row.get("birthday"),
                registered_at=row.get("registered_at"),
                phone=_clean_text(row.get("phone")),
                tel=_clean_text(row.get("tel")),
                tel_ext=_clean_text(row.get("tel_ext")),
                email=_clean_text(row.get("email")),
                zip_code=_clean_text(row.get("zip_code")),
                city=_clean_text(row.get("city")),
                address=_clean_text(row.get("address")),
                education=_clean_text(row.get("education")),
                emergency_contact_name=_clean_text(row.get("emergency_contact_name")),
                emergency_contact_phone=_clean_text(row.get("emergency_contact_phone")),
                primary_bank_code=_clean_text(bank.get("bank_code")),
                primary_branch_code=_clean_text(bank.get("branch_code")),
                primary_account_no=_clean_text(bank.get("account_no")),
                service_regions=tuple(relations["service_regions"][sid]),
                service_periods=tuple(relations["service_periods"][sid]),
                cooking_skills=tuple(relations["cooking_skills"][sid]),
                rest_schedule=tuple(relations["rest_schedule"][sid]),
                baby_types=tuple(relations["baby_types"][sid]),
                care_babies=row.get("care_babies"),
                holiday_availability=tuple(relations["holiday_availability"][sid]),
                transportation=tuple(relations["transportation"][sid]),
                certifications=tuple(certifications[sid]),
                has_massage_cert=bool(row.get("has_massage_cert")),
                admin_notes=_clean_text(row.get("admin_notes")),
            ))
        return tuple(result)


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = ["MySqlStaffRosterExportRepository"]
