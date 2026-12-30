"""
File: client_registry_query_repository.py
Description: 提供案件中心客戶名冊查詢、訂單條件與歷史帳務投影之讀取配接。
"""

from __future__ import annotations
from domains.case_import.registration_details import (
    REGISTRATION_DETAIL_FIELDS,
    normalize_id_number,
    project_birth_order,
    project_registration_details,
)

import json
import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from subsystems.client_profile.registry_filters import (
    FIELD_KINDS, RegistryColumnFilter, RegistryFilterField, RegistryFilterOptions,
)

from domains.case_import.order_information import (
    ORDER_INFORMATION_KEYS,
    is_unset_multi_birth_count,
    project_order_information,
)
from domains.clients.profile import can_reclassify_client
from infrastructure.mysql.accounting_due_date import effective_end_date_sql
from infrastructure.mysql.effective_case_service_rate import BIRTH_COUNT_JOINS, BIRTH_COUNT_SQL
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from subsystems.case_import.beclass_correction_workflow import (
    allows_manual_beclass_source,
    beclass_birth_count_correction_mode,
)
from domains.client_finance.virtual_account import allows_case_account_edit, allows_historical_non_citizen_account
from subsystems.client_finance.virtual_account_resolution import (
    resolve_case_virtual_account,
    resolve_formula_case_virtual_account,
)
from domains.client_finance.obligation_planning import build_client_finance_terms_candidate
from domains.client_finance.order_amount_calculation import _claim_schedule
from domains.case_import.refund_account import mask_refund_values, effective_refund_account
from domains.client_finance.subsidy_coverage import normalize_subsidy_policy_identity
from domains.client_finance.pricing_policy import IdentityRule
from domains.client_finance.subsidy_advance import subsidy_advance_due_date
from domains.payroll.payment_due_date import calculate_staff_payment_due_date
from domains.payroll.tiered_rates import funding_due_date
from infrastructure.mysql.order_terms_read_model import (
    load_calculable_client_finance_facts,
    load_contract_client_finance_facts,
    select_order,
)
from subsystems.client_profile.client_roster_export import (
    ClientPersonalInfoExportRow,
    ClientRosterExportData,
)
from subsystems.client_profile.order_accounting_export import (
    OrderAccountingExportQuery,
    OrderAccountingExportRow,
)


_CLIENT_FIELDS = (
    "name", "gender", "phone", "email", "city", "district", "address", "residence_type",
    "delivery_type", "baby_info", "notes", "due_month", "reject_reason", "service_type", "identity_status", "admin_notes",
)
_BECLASS_FIELDS = (
    "name", "email", "phone", "tel", "ext", "city", "zip_code", "address", "admin_notes", "birth_date", "refund_bank_code", "refund_account_no",
)
_SORT_COLUMNS = {
    "case_no": "o.case_no",
    "customer_name": "c.name",
    "service_days": "o.service_days",
    "expected_start_date": "o.start_date",
}


class MySqlClientRegistryQueryRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def list_page(
        self,
        *,
        query: str | None,
        multi_birth_count: str | None,
        order_status: str | None,
        requires_cooking: bool | None,
        sort_by: str | None,
        sort_order: str | None,
        limit: int,
        after: str | None,
        offset: int,
        column_filters: tuple[RegistryColumnFilter, ...] = (),
    ):
        where, parameters = _registry_filters(
            query=query,
            multi_birth_count=multi_birth_count,
            order_status=order_status,
            requires_cooking=requires_cooking,
            after=after,
            column_filters=column_filters,
        )
        if sort_by is None:
            order_by = "o.case_no ASC"
        else:
            column = _SORT_COLUMNS[sort_by]
            direction = "DESC" if sort_order == "desc" else "ASC"
            order_by = f"{column} {direction}"
            if column != "o.case_no":
                order_by += ", o.case_no ASC"
        parameters.extend((limit + 1, offset))
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.id AS client_id,o.case_no,c.name,c.phone,c.city,c.district,c.address,"
                + BIRTH_COUNT_SQL + " AS multi_birth_count,"
                "o.service_days,o.requires_cooking,c.service_type,"
                "o.start_date AS planned_start_date,o.status AS order_status,"
                "o.staff_payment_due_date,o.actual_end_date,o.end_date AS planned_end_date,"
                f"{effective_end_date_sql('o')} AS effective_end_date,c.identity_status "
                "FROM orders o JOIN clients c ON c.id=o.client_id "
                + BIRTH_COUNT_JOINS + "WHERE "
                + " AND ".join(where)
                + " ORDER BY " + order_by + " LIMIT %s OFFSET %s",
                tuple(parameters),
            )
            rows = tuple(cursor.fetchall() or ())
            visible_case_nos = tuple(str(row["case_no"]) for row in rows[:limit])
            imported_virtual_accounts = _load_imported_virtual_accounts(
                cursor, visible_case_nos
            )
            formula_accounts = _load_registry_formula_accounts(cursor, visible_case_nos)
            effective_accounts = {
                case_no: resolve_case_virtual_account(cursor, case_no)["virtual_account"]
                for case_no, accounts in imported_virtual_accounts.items()
                if accounts and allows_historical_non_citizen_account(case_no)
            }
            obligation_dates = _load_obligation_dates(
                cursor, visible_case_nos
            )
            beclass_summary = _load_list_beclass_summary(
                cursor, visible_case_nos
            )
        visible = tuple({
            **row,
            "imported_virtual_accounts": imported_virtual_accounts[str(row["case_no"])],
            "built_in_virtual_account": formula_accounts[str(row["case_no"])],
            "effective_virtual_account": effective_accounts.get(str(row["case_no"])),
            "district": str(row.get("district") or "").strip() or None,
            **beclass_summary[str(row["case_no"])],
            **obligation_dates[str(row["case_no"])],
            **_claim_application_month(row),
            **_registry_payment_estimates(row),
        } for row in rows[:limit])
        next_cursor = str(visible[-1]["case_no"]) if len(rows) > limit and visible else None
        next_offset = offset + limit if len(rows) > limit and after is None else None
        return visible, next_cursor, next_offset

    def filter_options(self, *, field: RegistryFilterField, search: str | None, limit: int, offset: int) -> RegistryFilterOptions:
        expression, extra_join = _filter_option_source(field)
        value_sql = f"CAST({expression} AS CHAR)"
        parameters: list[object] = []
        search_sql = ""
        if search is not None:
            search_sql = f" AND {value_sql} LIKE %s ESCAPE '!'"
            parameters.append(_like_literal(search, "contains"))
        parameters.extend((limit + 1, offset))
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT " + value_sql + " AS value FROM orders o JOIN clients c ON c.id=o.client_id "
                + BIRTH_COUNT_JOINS
                + extra_join + " WHERE o.case_no IS NOT NULL" + search_sql
                + " ORDER BY value IS NOT NULL,value ASC LIMIT %s OFFSET %s",
                tuple(parameters),
            )
            rows = tuple(cursor.fetchall() or ())
        return RegistryFilterOptions(
            tuple(str(row["value"]) if row["value"] is not None else None for row in rows[:limit]),
            offset + limit if len(rows) > limit else None,
        )

    def list_approved_pending_case_citizens(
        self,
        *,
        query: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        conditions = [
            "NOT EXISTS (SELECT 1 FROM orders o WHERE o.client_id=c.id AND o.case_no IS NOT NULL)",
            "(c.case_no IS NULL OR c.case_no='')",
            "COALESCE(c.identity_status,'')<>'非市民'",
            "(c.created_at IS NOT NULL "
            "OR EXISTS (SELECT 1 FROM provisional_client_registrations p WHERE p.client_id=c.id) "
            "OR EXISTS (SELECT 1 FROM beclass_records b WHERE b.client_id=c.id))",
        ]
        parameters: list[object] = []
        if query:
            literal = _like_literal(query, "contains")
            conditions.append("(c.name LIKE %s ESCAPE '!' OR c.phone LIKE %s ESCAPE '!')")
            parameters.extend((literal, literal))
        where_sql = " AND ".join(conditions)
        with self._connection.cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) AS total FROM clients c WHERE {where_sql}", tuple(parameters))
            total = int((cursor.fetchone() or {}).get("total") or 0)
            cursor.execute(
                "SELECT c.id AS client_id, c.name, c.phone, c.identity_status, c.created_at, "
                "EXISTS(SELECT 1 FROM line_identity_role_bindings b WHERE b.subject_type='customer' "
                "AND b.binding_status='bound' "
                "AND b.subject_reference=CAST(c.id AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_unicode_ci "
                "AND b.line_user_id=c.line_user_id) AS line_bound, "
                "(SELECT MAX(p.id) FROM provisional_client_registrations p WHERE p.client_id=c.id) AS registration_id, "
                "(SELECT MAX(p.approved_at_utc) FROM provisional_client_registrations p WHERE p.client_id=c.id) AS approved_at_utc, "
                "EXISTS(SELECT 1 FROM beclass_records b WHERE b.client_id=c.id) AS has_questionnaire "
                f"FROM clients c WHERE {where_sql} ORDER BY c.id DESC LIMIT %s OFFSET %s",
                (*parameters, limit + 1, offset),
            )
            rows = tuple(cursor.fetchall() or ())
        items = tuple(
            {
                "client_id": int(row["client_id"]),
                "registration_id": int(row["registration_id"]) if row.get("registration_id") is not None else None,
                "name": str(row["name"]).strip() if row.get("name") else None,
                "phone": str(row["phone"]).strip() if row.get("phone") else None,
                "identity_status": str(row["identity_status"]).strip() if row.get("identity_status") else None,
                "created_at": row.get("created_at"),
                "approved_at": row.get("approved_at_utc"),
                "has_questionnaire": bool(row.get("has_questionnaire")),
                "line_bound": bool(row["line_bound"]),
            }
            for row in rows[:limit]
        )
        return {
            "items": items,
            "total": total,
            "next_offset": offset + limit if len(rows) > limit else None,
        }


    def query_order_accounting_rows(
        self, selection: OrderAccountingExportQuery
    ) -> tuple[OrderAccountingExportRow, ...]:
        where, parameters = _registry_filters(
            query=selection.query,
            multi_birth_count=selection.multi_birth_count,
            order_status=selection.order_status,
            requires_cooking=selection.requires_cooking,
            after=None,
            column_filters=selection.column_filters,
        )
        if selection.sort_by is None:
            order_by = "o.case_no ASC"
        else:
            column = _SORT_COLUMNS[selection.sort_by]
            direction = "DESC" if selection.sort_order == "desc" else "ASC"
            order_by = f"{column} {direction}"
            if column != "o.case_no":
                order_by += ", o.case_no ASC"
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.seq_num,o.case_no,c.name,c.identity_status,c.service_time,"
                "c.due_month,c.service_start_date," + BIRTH_COUNT_SQL + " AS multi_birth_count,o.status AS order_status,"
                "o.service_days,o.service_hours_per_day,o.requires_cooking,o.floor_fee,"
                "o.start_date AS planned_start_date,o.end_date AS planned_end_date,"
                "o.actual_start_date,o.actual_end_date,o.staff_payment_due_date,"
                f"{effective_end_date_sql('o')} AS effective_end_date,"
                "terms.deposit_due_date,terms.first_payment_due_date,terms.second_payment_due_date,"
                "deposit_ledger.occurred_on AS deposit_settled_on "
                "FROM orders o JOIN clients c ON c.id=o.client_id "
                "LEFT JOIN client_payment_terms terms ON terms.case_no=o.case_no "
                "LEFT JOIN client_deposit_settlement_projection deposit_projection "
                "ON deposit_projection.case_no=o.case_no "
                "LEFT JOIN client_ledger_entries deposit_ledger "
                "ON deposit_ledger.id=deposit_projection.latest_ledger_entry_id "
                + BIRTH_COUNT_JOINS + "WHERE "
                + " AND ".join(where)
                + " ORDER BY " + order_by,
                tuple(parameters),
            )
            base_rows = tuple(cursor.fetchall() or ())
            case_nos = tuple(str(row["case_no"]) for row in base_rows)
            imported_virtual_accounts = _load_imported_virtual_accounts(cursor, case_nos)
            formula_accounts = _load_registry_formula_accounts(cursor, case_nos)
        return tuple(
            self._order_accounting_row(
                row,
                imported_virtual_accounts[str(row["case_no"])],
                formula_accounts[str(row["case_no"])],
            )
            for row in base_rows
        )

    def _order_accounting_row(
        self,
        row: Mapping[str, Any],
        imported_virtual_accounts: tuple[str, ...],
        formula_account: str | None,
    ) -> OrderAccountingExportRow:
        case_no = str(row["case_no"])
        finance_status, _, finance = _finance_values(self._connection, case_no)
        values = finance if finance_status == "ready" and finance is not None else {}
        from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
        subsidy_amount = query_case_subsidy_amount(self._connection, case_no).amount_ntd
        service_end = row.get("effective_end_date")
        order_status_text = str(row.get("order_status") or "")
        cancelled_or_unserved = (
            "取消" in order_status_text
            or order_status_text in {"成立後未服務", "歷史訂單－未服務"}
        )
        staff_payment_due_date = row.get("staff_payment_due_date")
        estimated_staff_payment_due_date = None
        customer_payable = values.get("customer_payable_total_ntd")
        if (
            not cancelled_or_unserved
            and staff_payment_due_date is None
            and isinstance(service_end, date)
            and customer_payable is not None
        ):
            payable_amount = Decimal(str(customer_payable))
            is_full_subsidy = (
                normalize_subsidy_policy_identity(str(row.get("identity_status") or ""))
                in {"補助市民", "原住民"}
                and payable_amount == 0
            )
            if payable_amount > 0 or is_full_subsidy:
                estimated_staff_payment_due_date = calculate_staff_payment_due_date(
                    service_end,
                    customer_payable,
                    is_full_subsidy,
                )
        claim = _claim_application_month(row)
        return OrderAccountingExportRow(
            seq_num=row.get("seq_num"),
            case_no=case_no,
            name=row.get("name"),
            identity_status=row.get("identity_status"),
            service_time=row.get("service_time"),
            due_month=row.get("due_month"),
            hcm_service_start_date=row.get("service_start_date"),
            multi_birth_count=row.get("multi_birth_count"),
            order_status=row.get("order_status"),
            imported_virtual_accounts=imported_virtual_accounts,
            built_in_virtual_account=formula_account,
            service_days=row.get("service_days"),
            service_hours_per_day=row.get("service_hours_per_day"),
            service_hours=values.get("service_hours"),
            requires_cooking=row.get("requires_cooking"),
            floor_fee_ntd=row.get("floor_fee"),
            service_unit_price_ntd=values.get("service_unit_price_ntd"),
            customer_payable_total_ntd=values.get("customer_payable_total_ntd"),
            deposit_amount_ntd=values.get("deposit_amount_ntd"),
            first_payment_amount_ntd=values.get("first_payment_amount_ntd"),
            second_payment_amount_ntd=values.get("second_payment_amount_ntd"),
            received_total_ntd=values.get("received_total_ntd"),
            customer_balance_ntd=values.get("customer_balance_ntd"),
            subsidy_return_amount_ntd=values.get('subsidy_return_amount_ntd'),
            subsidy_amount_ntd=subsidy_amount,
            planned_start_date=row.get("planned_start_date"),
            planned_end_date=row.get("planned_end_date"),
            actual_start_date=row.get("actual_start_date"),
            actual_end_date=row.get("actual_end_date"),
            deposit_due_date=row.get("deposit_due_date"),
            first_payment_due_date=row.get("first_payment_due_date"),
            second_payment_due_date=row.get("second_payment_due_date"),
            deposit_settled_on=row.get("deposit_settled_on"),
            subsidy_return_due_date=values.get('subsidy_return_due_date'),
            subsidy_return_status=values.get('subsidy_return_status'),
            staff_payment_due_date=staff_payment_due_date,
            estimated_staff_payment_due_date=estimated_staff_payment_due_date,
            claim_application_year=claim["claim_application_year"],
            claim_application_month=claim["claim_application_month"],
        )

    def query_client_roster_export(self) -> ClientRosterExportData:
        """Read full-database client personal info + order accounting in identical case_no order."""
        order_rows = self.query_order_accounting_rows(OrderAccountingExportQuery())
        if not order_rows:
            return ClientRosterExportData(personal_rows=(), order_accounting_rows=())
        case_nos = tuple(row.case_no for row in order_rows)
        client_rows_by_case: dict[str, Mapping[str, Any]] = {}
        staff_names_by_case: dict[str, list[str]] = {case_no: [] for case_no in case_nos}
        beclass_groups: dict[str, list[Mapping[str, Any]]] = {}

        with self._connection.cursor() as cursor:
            for chunk in _chunk_values(case_nos, 500):
                placeholders = ",".join("%s" for _ in chunk)
                cursor.execute(
                    "SELECT o.case_no,o.status AS order_status,o.service_days AS order_service_days,"
                    "o.requires_cooking,c.name,c.gender,c.phone,c.email,c.city,c.district,c.address,"
                    "c.identity_status,c.residence_type,c.delivery_type,c.baby_info,c.due_month,"
                    "c.service_start_date,c.service_days AS client_service_days,c.service_time,"
                    "c.service_type,c.created_at,c.notes,c.admin_notes "
                    f"FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no IN ({placeholders})",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    client_rows_by_case[str(row["case_no"])] = row

                cursor.execute(
                    "SELECT a.case_no,s.name FROM case_staff_assignments a "
                    "JOIN staff s ON s.id=a.staff_id "
                    "LEFT JOIN scheduling_aggregates g ON g.case_no=a.case_no "
                    f"WHERE a.case_no IN ({placeholders}) AND a.status NOT IN ('cancelled','replaced') "
                    "AND ((a.generation_id IS NULL AND g.effective_generation_id IS NULL) "
                    "OR a.generation_id=g.effective_generation_id) "
                    "ORDER BY a.case_no,a.assignment_sequence,a.id",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    case_no = str(row["case_no"])
                    staff_name = _clean_text(row.get("name"))
                    if staff_name and staff_name not in staff_names_by_case[case_no]:
                        staff_names_by_case[case_no].append(staff_name)

                cursor.execute(
                    "SELECT id,bound_case_no,name,email,birth_date,phone,tel,ext,city,zip_code,"
                    "address,refund_bank_code,refund_account_no,survey_details,admin_notes "
                    f"FROM beclass_records WHERE bound_case_no IN ({placeholders}) ORDER BY bound_case_no,id",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    bound_case_no = str(row["bound_case_no"])
                    beclass_groups.setdefault(bound_case_no, []).append(row)

            historical_statuses = {
                "歷史訂單－未服務",
                "歷史訂單－服務中",
                "歷史訂單－服務完成",
                "歷史訂單－帳務完成",
            }
            historical_fallback_cases = tuple(
                order_row.case_no
                for order_row in order_rows
                if not staff_names_by_case[order_row.case_no]
                and _first_text(
                    client_rows_by_case.get(order_row.case_no, {}).get("order_status"),
                    order_row.order_status,
                ) in historical_statuses
            )
            for chunk in _chunk_values(historical_fallback_cases, 500):
                placeholders = ",".join("%s" for _ in chunk)
                cursor.execute(
                    "SELECT r.case_no,s.name "
                    "FROM historical_order_adoption_receipts r "
                    "JOIN historical_order_pairing_evidence p ON p.receipt_id=r.id "
                    "JOIN staff s ON s.id=p.staff_id "
                    f"WHERE r.case_no IN ({placeholders}) "
                    "AND r.id=("
                    "SELECT MAX(lr.id) FROM historical_order_adoption_receipts lr "
                    "WHERE lr.case_no=r.case_no AND lr.outcome='adopted'"
                    ") "
                    "AND p.staff_id IS NOT NULL "
                    "AND p.resolution IN ('evidence_only','assignment_candidate','assignment_reused') "
                    "ORDER BY r.case_no,p.caregiver_ordinal,p.id",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    case_no = str(row["case_no"])
                    staff_name = _clean_text(row.get("name"))
                    if staff_name and staff_name not in staff_names_by_case[case_no]:
                        staff_names_by_case[case_no].append(staff_name)

            single_bound_records = {
                case_no: records[0]
                for case_no, records in beclass_groups.items()
                if len(records) == 1
            }
            correction_states_by_record_id: dict[int, dict[str, Any]] = {}
            record_ids = tuple(int(record["id"]) for record in single_bound_records.values())
            for chunk in _chunk_values(record_ids, 500):
                placeholders = ",".join("%s" for _ in chunk)
                cursor.execute(
                    "SELECT beclass_record_id,effective_values_json "
                    f"FROM beclass_record_correction_states WHERE beclass_record_id IN ({placeholders})",
                    chunk,
                )
                for row in cursor.fetchall() or ():
                    correction_states_by_record_id[int(row["beclass_record_id"])] = _decode(
                        row.get("effective_values_json")
                    )

        personal_rows: list[ClientPersonalInfoExportRow] = []
        for order_row in order_rows:
            case_no = order_row.case_no
            client_row = client_rows_by_case.get(case_no, {})
            beclass_record = single_bound_records.get(case_no)
            effective_values = (
                correction_states_by_record_id.get(int(beclass_record["id"]), {})
                if beclass_record is not None
                else {}
            )
            beclass_values: dict[str, Any] = {}
            multi_birth_count: str | None = None
            id_number: str | None = None
            if beclass_record is not None:
                beclass_values = {field: beclass_record.get(field) for field in _BECLASS_FIELDS}
                beclass_values.update({
                    field: effective_values[field]
                    for field in _BECLASS_FIELDS
                    if field in effective_values
                })
                projected = project_order_information(
                    beclass_record.get("survey_details"),
                    effective_values,
                )
                raw_birth_count = projected.values.get("multi_birth_count")
                multi_birth_count = _clean_text(raw_birth_count)
                registration = project_registration_details(beclass_record.get("survey_details"))
                try:
                    id_number = normalize_id_number(effective_values.get("id_number", registration["id_number"]))
                except ValueError:
                    id_number = None

            desired_service_days = client_row.get("client_service_days")
            if desired_service_days is None:
                desired_service_days = client_row.get("order_service_days")

            personal_rows.append(ClientPersonalInfoExportRow(
                case_no=case_no,
                name=_first_text(client_row.get("name"), beclass_values.get("name"), order_row.name),
                order_status=_first_text(client_row.get("order_status"), order_row.order_status),
                assigned_staff_names=tuple(staff_names_by_case.get(case_no, ())),
                gender=_clean_text(client_row.get("gender")),
                birth_date=beclass_values.get("birth_date"),
                phone=_first_text(client_row.get("phone"), beclass_values.get("phone")),
                tel=_clean_text(beclass_values.get("tel")),
                ext=_clean_text(beclass_values.get("ext")),
                email=_first_text(client_row.get("email"), beclass_values.get("email")),
                zip_code=_clean_text(beclass_values.get("zip_code")),
                city=_first_text(client_row.get("city"), beclass_values.get("city")),
                district=_clean_text(client_row.get("district")),
                address=_first_text(client_row.get("address"), beclass_values.get("address")),
                identity_status=_first_text(client_row.get("identity_status"), order_row.identity_status),
                residence_type=_clean_text(client_row.get("residence_type")),
                delivery_type=_clean_text(client_row.get("delivery_type")),
                multi_birth_count=multi_birth_count,
                baby_info=_clean_text(client_row.get("baby_info")),
                due_month=_first_text(client_row.get("due_month"), order_row.due_month),
                service_start_date=_first_text(client_row.get("service_start_date"), order_row.hcm_service_start_date),
                desired_service_days=desired_service_days,
                service_time=_first_text(client_row.get("service_time"), order_row.service_time),
                service_type=_clean_text(client_row.get("service_type")),
                requires_cooking=client_row.get("requires_cooking"),
                refund_bank_code=_clean_text(beclass_values.get("refund_bank_code")),
                refund_account_no=_clean_text(beclass_values.get("refund_account_no")),
                created_at=client_row.get("created_at"),
                notes=_clean_text(client_row.get("notes")),
                admin_notes=_merge_notes(client_row.get("admin_notes"), beclass_values.get("admin_notes")),
                id_number=id_number,
            ))

        return ClientRosterExportData(
            personal_rows=tuple(personal_rows),
            order_accounting_rows=order_rows,
        )

    def load_detail(self, case_no: str, *, include_refund_account: bool = True) -> Mapping[str, Any] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.id AS client_id,o.case_no,o.status AS order_status,o.requires_cooking,c.client_profile_version,"
                "o.start_date AS planned_start_date,o.end_date AS planned_end_date,o.actual_start_date,o.actual_end_date,"
                "EXISTS(SELECT 1 FROM order_service_data_locks service_lock "
                "WHERE service_lock.case_no=o.case_no) AS service_data_locked,"
                + ",".join(f"c.{field}" for field in _CLIENT_FIELDS)
                + " FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.case_no=%s LIMIT 1",
                (case_no,),
            )
            client = cursor.fetchone()
            if client is None:
                return None
            cursor.execute(
                "SELECT id AS beclass_record_id,record_origin,survey_details," + ",".join(_BECLASS_FIELDS)
                + " FROM beclass_records WHERE bound_case_no=%s ORDER BY id LIMIT 2",
                (case_no,),
            )
            beclass_rows = tuple(cursor.fetchall() or ())
            state = None
            if len(beclass_rows) == 1:
                cursor.execute(
                    "SELECT aggregate_version,effective_values_json "
                    "FROM beclass_record_correction_states WHERE beclass_record_id=%s",
                    (int(beclass_rows[0]["beclass_record_id"]),),
                )
                state = cursor.fetchone()
        effective_values: dict[str, Any] = {}
        if not beclass_rows and allows_manual_beclass_source(client.get("order_status")):
            beclass_status = "ready"
            beclass_record_id = None
            beclass_source_kind = "admin_manual"
            beclass_values = {field: None for field in _BECLASS_FIELDS}
        elif not beclass_rows:
            beclass_status = "unbound"
            beclass_record_id = None
            beclass_source_kind = None
            beclass_values = None
        elif len(beclass_rows) > 1:
            beclass_status = "duplicate_binding"
            beclass_record_id = None
            beclass_source_kind = None
            beclass_values = None
        else:
            beclass_status = "ready"
            source = beclass_rows[0]
            beclass_record_id = int(source["beclass_record_id"])
            beclass_source_kind = str(source.get("record_origin") or "imported")
            effective_values = _decode((state or {}).get("effective_values_json"))
            beclass_values = {field: source.get(field) for field in _BECLASS_FIELDS}
            beclass_values.update({
                field: effective_values[field]
                for field in _BECLASS_FIELDS
                if field in effective_values
            })
        if beclass_status == "ready":
            raw_survey = beclass_rows[0].get("survey_details") if beclass_rows else None
            registration = project_registration_details(raw_survey)
            registration.update({field: effective_values[field] for field in REGISTRATION_DETAIL_FIELDS if field in effective_values})
            beclass_values.update(registration)
            beclass_values["requires_cooking"] = None if client.get("requires_cooking") is None else bool(client["requires_cooking"])
            if "birth_order" in effective_values:
                beclass_values["birth_order"] = effective_values["birth_order"]
            else:
                birth_order = project_birth_order(raw_survey)
                beclass_values["birth_order"] = str(birth_order) if birth_order is not None else None
            order_information = project_order_information(
                beclass_rows[0].get("survey_details") if beclass_rows else None
            )
            order_information_values = {field: order_information.values[field] for field in ORDER_INFORMATION_KEYS}
            order_information_issues = (
                {} if beclass_source_kind == "admin_manual"
                else {field: order_information.issues[field] for field in ORDER_INFORMATION_KEYS
                      if field in order_information.issues}
            )
            for field in order_information_values:
                if field in effective_values:
                    if field == "multi_birth_count" and is_unset_multi_birth_count(effective_values[field]):
                        continue
                    order_information_values[field] = effective_values[field]
                    order_information_issues.pop(field, None)
            beclass_values["multi_birth_count"] = order_information_values.get("multi_birth_count")
            if beclass_values.get("birth_date") is not None:
                beclass_values["birth_date"] = str(beclass_values["birth_date"])
            beclass_values["refund_account_status"] = (
                "complete" if effective_refund_account(beclass_values, {}) else "incomplete"
            )
            if not include_refund_account:
                beclass_values = mask_refund_values(beclass_values)
        else:
            order_information_values = None
            order_information_issues = {}
        finance_status, finance_code, finance_values = _finance_values(
            self._connection, case_no
        )
        return {
            "case_no": str(client["case_no"]),
            "service_type": client.get("service_type"),
            "client_id": int(client["client_id"]),
            "client_profile_version": int(client.get("client_profile_version") or 0),
            "identity_change_available": can_reclassify_client(
                client.get("identity_status"), client.get("order_status"),
                client.get("actual_start_date"), client.get("actual_end_date"),
            ),
            "client_values": {field: client.get(field) for field in _CLIENT_FIELDS},
            "order_dates": {key: client.get(key) for key in ("planned_start_date", "planned_end_date", "actual_start_date", "actual_end_date")},
            "beclass_status": beclass_status,
            "beclass_record_id": beclass_record_id,
            "beclass_source_kind": beclass_source_kind,
            "beclass_version": int((state or {}).get("aggregate_version") or 0),
            "beclass_values": beclass_values,
            "beclass_birth_count_correction_mode": beclass_birth_count_correction_mode(
                str(client.get("order_status") or ""),
                service_data_locked=bool(client.get("service_data_locked")),
            ),
            "order_information_values": order_information_values,
            "order_information_issues": order_information_issues,
            "finance_status": finance_status,
            "finance_code": finance_code,
            "finance_values": finance_values,
        }

    def load_change_history(self, case_no: str) -> tuple[Mapping[str, Any], ...]:
        """Read primary user-confirmed reasons without duplicating derived projections."""
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT event_type,label,reason,actor,occurred_at FROM ("
                "SELECT 'client_profile' AS event_type,'客戶主檔變更' AS label,e.reason,e.actor_id AS actor,"
                "e.created_at_utc AS occurred_at,1 AS source_order,e.id AS event_id "
                "FROM client_profile_admin_change_events e JOIN orders o ON o.client_id=e.client_id WHERE o.case_no=%s "
                "UNION ALL SELECT 'beclass_correction','BeClass 資料修正',e.reason,e.actor_id,e.created_at_utc,2,e.id "
                "FROM beclass_record_correction_events e JOIN beclass_records r ON r.id=e.beclass_record_id WHERE r.bound_case_no=%s "
                "UNION ALL SELECT 'order_terms','訂單條件變更',e.reason,e.actor,e.created_at,3,e.id "
                "FROM order_terms_change_events e WHERE e.case_no=%s "
                "UNION ALL SELECT 'service_dates','正式服務日期確認',v.reason,v.confirmed_by_actor_id,v.confirmed_at_utc,4,v.id "
                "FROM confirmed_service_date_versions v WHERE v.case_no=%s AND NULLIF(TRIM(v.reason),'') IS NOT NULL "
                "UNION ALL SELECT 'actual_start','實際開始日確認',e.reason,e.actor,e.created_at,5,e.id "
                "FROM order_actual_start_events e WHERE e.case_no=%s "
                "UNION ALL SELECT 'cancellation','訂單取消',e.reason,e.actor,e.created_at,6,e.id "
                "FROM order_cancellation_events e WHERE e.case_no=%s "
                "UNION ALL SELECT 'reopen','訂單重啟',e.reason,e.actor,e.created_at,7,e.id "
                "FROM order_reopen_events e WHERE e.case_no=%s "
                "UNION ALL SELECT 'hcm_review_disposition','匯入警示人工略過',e.reason,e.actor,e.created_at,8,e.id "
                "FROM case_import_hcm_correction_events e WHERE e.case_no=%s "
                "AND (JSON_CONTAINS(e.adopted_field_paths,JSON_QUOTE('review.skip_missing_reject_reason')) "
                "OR JSON_SEARCH(e.adopted_field_paths,'one','review.skip_field:%%') IS NOT NULL) "
                "UNION ALL SELECT 'service_before_replacement','服務前更換月嫂',e.replacement_reason,e.actor_id,e.created_at,9,e.id "
                "FROM scheduling_service_before_replacement_events e WHERE e.case_no=%s"
                ") history ORDER BY occurred_at,source_order,event_id",
                (case_no,) * 9,
            )
            return tuple(cursor.fetchall() or ())



def _load_list_beclass_summary(
    cursor, case_nos: tuple[str, ...],
) -> dict[str, dict[str, str | None]]:
    result: dict[str, dict[str, str | None]] = {
        case_no: {"birth_date": None, "refund_bank_code": None, "refund_account_no": None}
        for case_no in case_nos
    }
    if not case_nos:
        return result
    placeholders = ",".join(("%s",) * len(case_nos))
    cursor.execute(
        "SELECT id,bound_case_no,birth_date,refund_bank_code,refund_account_no "
        f"FROM beclass_records WHERE bound_case_no IN ({placeholders}) ORDER BY bound_case_no,id",
        case_nos,
    )
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in cursor.fetchall() or ():
        groups.setdefault(str(row["bound_case_no"]), []).append(row)
    single_records = {
        case_no: records[0] for case_no, records in groups.items() if len(records) == 1
    }
    corrections_by_id: dict[int, dict[str, Any]] = {}
    record_ids = tuple(int(rec["id"]) for rec in single_records.values())
    if record_ids:
        rec_placeholders = ",".join(("%s",) * len(record_ids))
        cursor.execute(
            "SELECT beclass_record_id,effective_values_json "
            f"FROM beclass_record_correction_states WHERE beclass_record_id IN ({rec_placeholders})",
            record_ids,
        )
        for row in cursor.fetchall() or ():
            corrections_by_id[int(row["beclass_record_id"])] = _decode(row.get("effective_values_json"))
    for case_no, record in single_records.items():
        effective = corrections_by_id.get(int(record["id"]), {})
        raw_birth = effective["birth_date"] if "birth_date" in effective else record.get("birth_date")
        raw_bank = effective["refund_bank_code"] if "refund_bank_code" in effective else record.get("refund_bank_code")
        raw_acc = effective["refund_account_no"] if "refund_account_no" in effective else record.get("refund_account_no")
        result[case_no] = {
            "birth_date": str(raw_birth).strip() or None if raw_birth is not None else None,
            "refund_bank_code": _clean_text(raw_bank),
            "refund_account_no": _clean_text(raw_acc),
        }
    return result

def _load_imported_virtual_accounts(cursor, case_nos: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    result: dict[str, list[str]] = {case_no: [] for case_no in case_nos}
    case_nos = tuple(case_no for case_no in case_nos if allows_case_account_edit(case_no))
    if not case_nos:
        return {case_no: () for case_no in result}
    placeholders = ",".join(("%s",) * len(case_nos))
    cursor.execute(
        "SELECT case_no,virtual_account FROM client_legacy_virtual_accounts "
        "WHERE case_no IN (" + placeholders + ") ORDER BY case_no,virtual_account",
        case_nos,
    )
    for row in cursor.fetchall():
        result[str(row["case_no"])].append(str(row["virtual_account"]))
    return {case_no: tuple(accounts) for case_no, accounts in result.items()}


def _load_registry_formula_accounts(cursor, case_nos: tuple[str, ...]) -> dict[str, str | None]:
    return {
        case_no: resolve_formula_case_virtual_account(cursor, case_no)
        for case_no in case_nos
    }


def _decode(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _registry_filters(
    *,
    query: str | None,
    multi_birth_count: str | None,
    order_status: str | None,
    requires_cooking: bool | None,
    after: str | None,
    column_filters: tuple[RegistryColumnFilter, ...] = (),
) -> tuple[list[str], list[object]]:
    where = ["o.case_no IS NOT NULL"]
    parameters: list[object] = []
    if after is not None:
        where.append("o.case_no > %s")
        parameters.append(after)
    if query is not None:
        clean_query = re.sub(r"^(?:HC|hc)\s*", "", query).strip()
        if clean_query and clean_query != query:
            where.append(
                "(CONCAT_WS(' ',o.case_no,COALESCE(c.name,''),COALESCE(c.phone,'')) LIKE %s "
                "OR o.case_no LIKE %s)"
            )
            parameters.extend((f"%{query}%", f"%{clean_query}%"))
        else:
            where.append("CONCAT_WS(' ',o.case_no,COALESCE(c.name,''),COALESCE(c.phone,'')) LIKE %s")
            parameters.append(f"%{query}%")
    if multi_birth_count is not None:
        where.append(f"{BIRTH_COUNT_SQL} = %s")
        parameters.append(multi_birth_count)
    if order_status is not None:
        where.append("o.status = %s")
        parameters.append(order_status)
    if requires_cooking is not None:
        where.append("o.requires_cooking = %s")
        parameters.append(requires_cooking)
    for predicate in column_filters:
        condition, values = _column_filter_sql(predicate)
        where.append(condition)
        parameters.extend(values)
    return where, parameters


_OBLIGATION_FILTER_STAGES = {
    "deposit_due_date": "deposit", "first_due_date": "first", "second_due_date": "second",
    "subsidy_return_due_date": "subsidy_return",
}


def _scalar_filter_expression(field: str) -> str:
    columns = {
        "case_no": "o.case_no", "name": "c.name", "identity_status": "c.identity_status", "phone": "c.phone",
        "order_status": "o.status", "service_type": "c.service_type",
        "multi_birth_count": BIRTH_COUNT_SQL, "service_days": "o.service_days",
        "planned_start_date": "o.start_date", "staff_payment_due_date": "o.staff_payment_due_date",
        "requires_cooking": "CASE WHEN o.requires_cooking=1 THEN 'true' WHEN o.requires_cooking=0 THEN 'false' END",
        "district": "c.district",
    }
    expression = columns[field]
    return f"NULLIF(TRIM({expression}),'')" if FIELD_KINDS[field] == "text" else expression


def _obligation_scope(field: str, alias: str) -> str:
    stage = _OBLIGATION_FILTER_STAGES[field]
    direction = "payable_to_client" if stage == "subsidy_return" else "receivable_from_client"
    return (
        f"{alias}.case_no=o.case_no AND {alias}.status<>'cancelled' "
        f"AND {alias}.obligation_type='{stage}' AND {alias}.direction='{direction}'"
    )


def _filter_option_source(field: str) -> tuple[str, str]:
    if field in _OBLIGATION_FILTER_STAGES:
        return "fo.due_date", "LEFT JOIN client_obligations fo ON " + _obligation_scope(field, "fo")
    return _scalar_filter_expression(field), ""


def _like_literal(value: str, operator: str) -> str:
    escaped = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return ("%" if operator == "contains" else "") + escaped + "%"


def _value_predicate(expression: str, predicate: RegistryColumnFilter) -> tuple[str, list[object]]:
    operator = predicate.operator
    values = [int(value) if FIELD_KINDS[predicate.field] == "number" and value is not None else value for value in predicate.values]
    if operator == "blank":
        return f"{expression} IS NULL", []
    if operator == "not_in":
        included = RegistryColumnFilter(predicate.field, "in", predicate.values)
        excluded, parameters = _value_predicate(expression, included)
        return f"({expression} IS NOT NULL AND NOT {excluded})" if None in values else f"({expression} IS NULL OR NOT {excluded})", parameters
    if operator == "in":
        present = [value for value in values if value is not None]
        clauses = [f"{expression} IN (" + ",".join("%s" for _ in present) + ")"] if present else []
        if None in values:
            clauses.append(f"{expression} IS NULL")
        return "(" + " OR ".join(clauses) + ")" if clauses else "1=0", present
    if operator in {"contains", "starts_with"}:
        return f"{expression} LIKE %s ESCAPE '!'", [_like_literal(values[0], operator)]
    if operator == "between":
        return f"{expression} BETWEEN %s AND %s", values
    comparison = {"equals": "=", "gt": ">", "lt": "<"}[operator]
    return f"{expression} {comparison} %s", values


def _column_filter_sql(predicate: RegistryColumnFilter) -> tuple[str, list[object]]:
    if predicate.field not in _OBLIGATION_FILTER_STAGES:
        return _value_predicate(_scalar_filter_expression(predicate.field), predicate)
    scope = _obligation_scope(predicate.field, "cf")
    condition, values = _value_predicate("cf.due_date", predicate)
    if predicate.operator == "not_in":
        excluded, parameters = _value_predicate("cf.due_date", RegistryColumnFilter(predicate.field, "in", predicate.values))
        result = f"NOT EXISTS(SELECT 1 FROM client_obligations cf WHERE {scope} AND {excluded})"
        if None in predicate.values:
            result += f" AND EXISTS(SELECT 1 FROM client_obligations cf WHERE {scope})"
        return "(" + result + ")", parameters
    exists = f"EXISTS(SELECT 1 FROM client_obligations cf WHERE {scope} AND {condition})"
    if predicate.operator == "blank" or (predicate.operator == "in" and None in predicate.values):
        exists = f"({exists} OR NOT EXISTS(SELECT 1 FROM client_obligations cf WHERE {scope}))"
    return exists, values


def _load_obligation_dates(cursor, case_nos: tuple[str, ...]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Read stored dates for this page; do not calculate amounts or filter by month."""
    result = {
        case_no: {"client_obligation_dates": [], "staff_obligation_dates": []}
        for case_no in case_nos
    }
    if not case_nos:
        return result
    placeholders = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT case_no,obligation_identity,obligation_type,due_date "
        "FROM client_obligations WHERE case_no IN (" + placeholders + ") "
        "AND status<>'cancelled' AND ("
        "(direction='receivable_from_client' AND obligation_type IN ('deposit','first','second')) "
        "OR (direction='payable_to_client' AND obligation_type='subsidy_return')) "
        "ORDER BY case_no,obligation_type,obligation_identity",
        case_nos,
    )
    for row in cursor.fetchall():
        result[str(row["case_no"])]["client_obligation_dates"].append({
            "obligation_identity": row["obligation_identity"],
            "obligation_type": row["obligation_type"],
            "due_date": row["due_date"],
        })
    cursor.execute(
        "SELECT DISTINCT obligations.case_no,obligations.obligation_identity,"
        "obligations.obligation_kind,obligations.due_date,obligations.staff_id,"
        "installment.obligation_identity AS installment_identity,installment.due_date AS installment_due_date,"
        "staff.name AS staff_name FROM staff_obligations obligations "
        "LEFT JOIN staff_obligation_installments installment ON installment.obligation_identity=obligations.obligation_identity "
        "LEFT JOIN staff ON staff.id=obligations.staff_id "
        "WHERE obligations.case_no IN (" + placeholders + ") "
        "AND obligations.direction='payable_to_staff' AND obligations.status<>'cancelled' "
        "AND (installment.obligation_identity IS NULL OR installment.amount_ntd>0) "
        "ORDER BY obligations.case_no,obligations.staff_id,obligations.obligation_identity,installment_due_date",
        case_nos,
    )
    for row in cursor.fetchall():
        result[str(row["case_no"])]["staff_obligation_dates"].append({
            "obligation_identity": row["obligation_identity"],
            "obligation_kind": row["obligation_kind"],
            "due_date": row["installment_due_date"] if row["installment_identity"] is not None else row["due_date"],
            "staff_id": row["staff_id"],
            "staff_name": row["staff_name"],
        })
    return result


def load_registry_payment_estimates(cursor, case_nos: tuple[str, ...]) -> dict[str, dict[str, date | None]]:
    if not case_nos:
        return {}
    placeholders = ",".join("%s" for _ in case_nos)
    cursor.execute(
        "SELECT o.case_no,o.status AS order_status,o.actual_end_date,"
        "o.end_date AS planned_end_date,"
        f"{effective_end_date_sql('o')} AS effective_end_date,c.identity_status "
        "FROM orders o JOIN clients c ON c.id=o.client_id "
        f"WHERE o.case_no IN ({placeholders})",
        case_nos,
    )
    return {str(row["case_no"]): _registry_payment_estimates(row) for row in cursor.fetchall()}


def _registry_payment_estimates(row) -> dict[str, date | None]:
    cancelled = "取消" in str(row.get("order_status") or "")
    service_end = row.get("effective_end_date")
    if cancelled or not isinstance(service_end, date):
        return {"estimated_self_funded_staff_due_date": None, "estimated_subsidy_payment_date": None}
    eligible = normalize_subsidy_policy_identity(
        str(row.get("identity_status") or "")
    ) in {"一般市民", "補助市民"}
    return {
        "estimated_self_funded_staff_due_date": funding_due_date(service_end, directly_subsidized=False),
        "estimated_subsidy_payment_date": subsidy_advance_due_date(service_end) if eligible else None,
    }


def _claim_application_month(row) -> dict[str, int | None]:
    eligible = normalize_subsidy_policy_identity(
        str(row.get("identity_status") or "")
    ) in {"一般市民", "補助市民"}
    service_end = row.get("actual_end_date")
    if service_end is None and "取消" not in str(row.get("order_status") or ""):
        service_end = row.get("effective_end_date")
    schedule = _claim_schedule(service_end if eligible else None)
    return {
        "claim_application_year": schedule["claim_application_year"],
        "claim_application_month": schedule["claim_application_month"],
    }


def _case_virtual_account(connection, case_no):
    with connection.cursor() as cursor:
        return resolve_case_virtual_account(cursor, case_no)["virtual_account"]


def _finance_values(connection, case_no):
    try:
        with connection.cursor() as cursor:
            order_row = select_order(cursor, case_no, lock=False)
            status = str(order_row.get("status") or "")
            historical_completed = status in ("歷史訂單－服務完成", "歷史訂單－帳務完成")
            if historical_completed:
                facts = load_contract_client_finance_facts(cursor, order_row, lock=False, historical_registry=True)
            elif status.startswith("歷史") or status in ("訂單取消", "訂單完成", "成立後未服務"):
                facts = load_contract_client_finance_facts(cursor, order_row, lock=False)
            else:
                facts, _ = load_calculable_client_finance_facts(cursor, order_row, lock=False)
            received_total = _client_service_received_total(cursor, case_no)
            cursor.execute(
                "SELECT co.amount_due_ntd,co.due_date,"
                "CASE WHEN co.status='open' AND NOT ("
                + root_obligation_is_open_sql("co.case_no", "co.obligation_identity", include_legacy=True)
                + ") THEN 'settled' ELSE co.status END AS status "
                "FROM client_obligations co "
                "WHERE co.case_no=%s AND co.obligation_type='subsidy_return' "
                "AND co.direction='payable_to_client' ORDER BY co.obligation_identity",
                (case_no,),
            )
            subsidy_rows = tuple(cursor.fetchall() or ())
            cursor.execute(
                "SELECT o.obligation_type,o.direction,o.amount_due_ntd,c.effective_ntd,e.after_amount_ntd AS nominal_ntd,"
                "COALESCE((SELECT SUM(n.amount_ntd) FROM client_finance_noncash_events n "
                "WHERE n.target_identity=o.obligation_identity AND n.action='reduce_service_fee'),0) "
                "AS service_reduction_ntd,"
                f"NOT ({root_obligation_is_open_sql('o.case_no', 'o.obligation_identity', include_legacy=True)}) AS root_settled "
                "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
                "LEFT JOIN client_finance_amount_controls c "
                "ON c.obligation_identity=o.obligation_identity "
                "WHERE o.case_no=%s AND o.status<>'cancelled' "
                "AND o.obligation_type IN ('deposit','first','second','adjustment','refund')",
                (case_no,),
            )
            current_rows = tuple(cursor.fetchall() or ())
        if len(subsidy_rows) > 1:
            return "not_ready", "client_subsidy_return_ambiguous", None
        use_historical_installments = historical_completed and (
            any(row["obligation_type"] in ("deposit", "first", "second") for row in current_rows)
            or (facts.pricing.rule is IdentityRule.SOCIAL if facts.pricing is not None
                else normalize_subsidy_policy_identity(facts.identity_status or "") == "補助市民")
        )
        if not use_historical_installments and len(facts.charge_days) >= facts.payment_terms.deposit_service_days:
            candidate = build_client_finance_terms_candidate(
                facts, f"client-registry:{case_no}"
            )
            stages = {item.payment_stage.value: item for item in candidate.stage_plans}
            customer_payable = sum(item.amount.amount for item in candidate.stage_plans)
            deposit_amount = stages["deposit"].amount.amount
            first_payment_amount = stages["first"].amount.amount
            second_payment_amount = stages["second"].amount.amount
            service_hours = (
                len(facts.charge_days) * facts.service_hours_per_day if status.startswith("歷史")
                else float(facts.total_charge_hours)
            )
        else:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT obligation_identity,obligation_type,direction,amount_due_ntd,status,source_obligation_identity "
                    "FROM client_obligations WHERE case_no=%s ORDER BY obligation_identity",
                    (case_no,),
                )
                obligation_rows = tuple(cursor.fetchall() or ())
                historical_projection = None
                if status.startswith("歷史"):
                    cursor.execute(
                        "SELECT total_actual_service_days,total_actual_service_hours "
                        "FROM historical_service_day_projections WHERE case_no=%s",
                        (case_no,),
                    )
                    historical_projection = cursor.fetchone()

            receivable_rows = tuple(
                r for r in obligation_rows if r.get("direction") == "receivable_from_client"
                and (not use_historical_installments or r["status"] != "cancelled")
            )
            if any(r.get("obligation_type") in ("deposit", "first", "second")
                   and not str(r["obligation_identity"]).startswith("historical-floor-fee-deposit:")
                   for r in receivable_rows):
                receivable_rows = tuple(
                    r
                    for r in receivable_rows
                    if not str(r.get("obligation_identity", "")).startswith("historical-service:")
                )
            if use_historical_installments:
                stage_identities = {r["obligation_identity"] for r in receivable_rows
                                    if r["obligation_type"] in ("deposit", "first", "second")}
                # The source's effective stage amount already includes its
                # linked corrections, even when a settled source stays frozen.
                receivable_rows = tuple(r for r in receivable_rows
                                        if r.get("source_obligation_identity") not in stage_identities)
            deposit_amount = sum(
                int(r["amount_due_ntd"]) for r in receivable_rows if r.get("obligation_type") == "deposit"
            )
            first_payment_amount = sum(
                int(r["amount_due_ntd"]) for r in receivable_rows if r.get("obligation_type") == "first"
            )
            second_payment_amount = sum(
                int(r["amount_due_ntd"]) for r in receivable_rows if r.get("obligation_type") == "second"
            )
            if status.startswith("歷史"):
                if historical_projection is not None:
                    actual_days = int(historical_projection.get("total_actual_service_days") or 0)
                    service_hours = float(historical_projection.get("total_actual_service_hours") or 0)
                else:
                    actual_days = int(order_row.get("service_days") or 0)
                    service_hours = float(Decimal(str(actual_days)) * Decimal(str(facts.service_hours_per_day)))

                if receivable_rows:
                    customer_payable = sum(int(r["amount_due_ntd"]) for r in receivable_rows)
                elif actual_days > 0 and facts.payment_terms.client_hourly_rate.amount > 0:
                    from domains.client_finance.historical_obligation_calculation import (
                        build_historical_client_obligation_candidate,
                    )
                    candidate = build_historical_client_obligation_candidate(
                        identity_status=str(facts.identity_status or "非市民"),
                        client_policy_version="historical-baseline",
                        client_hourly_rate=facts.payment_terms.client_hourly_rate,
                        actual_service_days=actual_days,
                        service_hours_per_day=facts.service_hours_per_day,
                        historical_floor_fee=facts.floor_fee,
                    )
                    customer_payable = candidate.total_receivable.amount
                else:
                    customer_payable = 0
            else:
                service_hours = float(facts.total_charge_hours) if facts.charge_days else 0.0
                customer_payable = sum(int(r["amount_due_ntd"]) for r in receivable_rows)

        stage_amounts = {"deposit": deposit_amount, "first": first_payment_amount, "second": second_payment_amount}
        historical_stage_amounts = dict.fromkeys(stage_amounts, 0)
        for row in current_rows:
            stage = row["obligation_type"]
            if stage in stage_amounts:
                if use_historical_installments:
                    if row["direction"] == "receivable_from_client":
                        effective = row["effective_ntd"] if row["effective_ntd"] is not None else row["nominal_ntd"]
                        historical_stage_amounts[stage] += max(0, int(effective) - int(row["service_reduction_ntd"]))
                    continue
                effective = max(0, (int(row["effective_ntd"]) if row["effective_ntd"] is not None
                                    else stage_amounts[stage]) - int(row["service_reduction_ntd"]))
                customer_payable += effective - stage_amounts[stage]
                stage_amounts[stage] = effective
            elif row["obligation_type"] == "adjustment" and row["direction"] == "receivable_from_client":
                customer_payable -= int(row["service_reduction_ntd"])
        if use_historical_installments:
            customer_payable += sum(historical_stage_amounts.values()) - sum(stage_amounts.values())
            stage_amounts = historical_stage_amounts
        root_settled_net = sum(
            int(row["amount_due_ntd"]) * (
                1 if row["direction"] == "receivable_from_client" else -1
            )
            for row in current_rows
            if row.get("root_settled")
        )
        balance = customer_payable - received_total - root_settled_net
        if current_rows and not status.startswith("歷史"):
            balance = sum(
                0
                if row.get("root_settled")
                else int(row["amount_due_ntd"]) * (
                    1 if row["direction"] == "receivable_from_client" else -1
                )
                for row in current_rows
            )
        subsidy = subsidy_rows[0] if subsidy_rows else None
        from infrastructure.mysql.government_subsidy_period_repository import query_case_subsidy_amount
        subsidy_amount = query_case_subsidy_amount(connection, case_no).amount_ntd
        return "ready", None, {
            "virtual_account": _case_virtual_account(connection, case_no),
            "service_unit_price_ntd": facts.payment_terms.client_hourly_rate.amount,
            "service_hours": service_hours,
            "customer_payable_total_ntd": customer_payable,
            "deposit_amount_ntd": stage_amounts["deposit"],
            "first_payment_amount_ntd": stage_amounts["first"],
            "second_payment_amount_ntd": stage_amounts["second"],
            "received_total_ntd": received_total,
            "customer_balance_ntd": balance,
            "subsidy_amount_ntd": subsidy_amount,
            "subsidy_return_amount_ntd": (
                int(subsidy["amount_due_ntd"]) if subsidy is not None else None
            ),
            "subsidy_return_due_date": (
                subsidy["due_date"] if subsidy is not None else None
            ),
            "subsidy_return_status": (
                str(subsidy["status"]) if subsidy is not None else None
            ),
        }
    except (ValueError, StopIteration) as error:
        return "not_ready", str(error), None


def _client_service_received_total(cursor, case_no: str) -> int:
    """Return net client cash allocated to all service receivables."""
    cursor.execute(
        "SELECT COALESCE(SUM(CASE ledger.entry_type "
        "WHEN 'receipt' THEN allocation.amount_ntd "
        "WHEN 'adjustment' THEN allocation.amount_ntd "
        "WHEN 'refund' THEN -allocation.amount_ntd "
        "WHEN 'reversal' THEN -allocation.amount_ntd END),0) "
        "AS received_total_ntd FROM client_obligations obligation "
        "JOIN client_ledger_obligation_allocations allocation "
        "ON allocation.obligation_identity=obligation.obligation_identity "
        "JOIN client_ledger_entries ledger ON ledger.id=allocation.ledger_entry_id "
        "WHERE obligation.case_no=%s "
        "AND obligation.direction='receivable_from_client' "
        "AND obligation.obligation_type IN ('deposit','first','second','adjustment')",
        (case_no,),
    )
    row = cursor.fetchone()
    return int(row["received_total_ntd"] or 0) if row is not None else 0


def _chunk_values(values: tuple[Any, ...], size: int) -> list[tuple[Any, ...]]:
    return [values[idx:idx + size] for idx in range(0, len(values), size)]


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first_text(*values: object) -> str | None:
    for value in values:
        cleaned = _clean_text(value)
        if cleaned is not None:
            return cleaned
    return None


def _merge_notes(client_notes: object, beclass_notes: object) -> str | None:
    left = _clean_text(client_notes)
    right = _clean_text(beclass_notes)
    if left and right:
        return left if left == right else f"{left}\n{right}"
    return left or right


__all__ = ["MySqlClientRegistryQueryRepository"]
