from __future__ import annotations

import json
from infrastructure.mysql.nas_mutations import call_mutation


class AdminCommandRepository:
    def __init__(self, connection):
        self._connection = connection

    def load_holiday(self, holiday_date, *, for_update=False):
        return self._load_one("SELECT holiday_name, is_double_pay_default FROM holidays WHERE holiday_date = %s", holiday_date, for_update)

    def load_client_name(self, case_no, *, for_update=False):
        return self._load_one("SELECT name FROM clients WHERE case_no = %s", case_no, for_update)

    def _load_one(self, statement, value, for_update):
        suffix = " FOR UPDATE" if for_update else ""
        with self._connection.cursor() as cursor:
            cursor.execute(statement + suffix, (value,))
            return cursor.fetchone()

    def claim_receipt(self, family, key, request_fingerprint):
        """Serialize same-key commands before any business writes."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO application_command_claims "
                "(idempotency_key,command_family,aggregate_identity,command_fingerprint,correlation_id) "
                "VALUES (%s,%s,%s,%s,%s)",
                (key, family, request_fingerprint, request_fingerprint, key),
            )
            if cursor.rowcount == 1:
                return "created"
            cursor.execute(
                "SELECT command_family,command_fingerprint FROM application_command_claims "
                "WHERE idempotency_key=%s FOR SHARE", (key,),
            )
            row = cursor.fetchone()
        if row and row["command_family"] == family and row["command_fingerprint"] == request_fingerprint:
            return "replay"
        return "conflict"

    def load_receipt(self, family, key):
        with self._connection.cursor() as cursor:
            cursor.execute("SELECT request_fingerprint, result_snapshot FROM admin_command_receipts WHERE command_family = %s AND idempotency_key = %s FOR UPDATE", (family, key))
            return cursor.fetchone()

    def save_receipt(self, family, key, request_fingerprint, preview_fingerprint, actor, reason, result):
        with self._connection.cursor() as cursor:
            cursor.execute("INSERT INTO admin_command_receipts (command_family, idempotency_key, request_fingerprint, preview_fingerprint, actor, reason, result_snapshot) VALUES (%s, %s, %s, %s, %s, %s, %s)", (family, key, request_fingerprint, preview_fingerprint, actor, reason, json.dumps(result, ensure_ascii=False)))

    def upsert_holiday(self, holiday_date, holiday_name, double_pay):
        with self._connection.cursor() as cursor:
            cursor.execute("INSERT INTO holidays (holiday_date, holiday_name) VALUES (%s, %s) ON DUPLICATE KEY UPDATE holiday_name = VALUES(holiday_name)", (holiday_date, holiday_name))

    def delete_holiday(self, holiday_date):
        with self._connection.cursor() as cursor:
            call_mutation(cursor, "lu_nas_delete_holiday_v1", holiday_date)

    def update_client_name(self, case_no, client_name):
        with self._connection.cursor() as cursor:
            cursor.execute("UPDATE clients SET name = %s WHERE case_no = %s", (client_name, case_no))
