"""Case-centered client registry read composition contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Literal, Protocol

from domains.case_import.beclass_correction import VALID_MULTI_BIRTH_COUNTS
from domains.case_import.import_field_issues import ImportFieldIssue
from subsystems.case_import.beclass_correction_workflow import BeClassBirthCountCorrectionMode
from subsystems.client_profile.registry_filters import (
    FIELD_KINDS, RegistryColumnFilter, RegistryFilterField, RegistryFilterOptions,
    normalize_column_filters,
)


ClientRegistrySortBy = Literal["case_no", "customer_name", "service_days", "expected_start_date"]
ClientRegistrySortOrder = Literal["asc", "desc"]


class ClientRegistryNotFound(LookupError):
    pass


class ClientRegistryContractError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ClientRegistrySummary:
    client_id: int
    case_no: str
    imported_virtual_accounts: tuple[str, ...]
    built_in_virtual_account: str | None
    name: str | None
    phone: str | None
    city: str | None
    district: str | None
    multi_birth_count: str | None
    service_days: int | None
    requires_cooking: bool | None
    planned_start_date: object | None
    order_status: str | None
    staff_payment_due_date: object | None = None
    client_obligation_dates: tuple[Mapping[str, Any], ...] = ()
    staff_obligation_dates: tuple[Mapping[str, Any], ...] = ()
    claim_application_year: int | None = None
    claim_application_month: int | None = None
    estimated_self_funded_staff_due_date: date | None = None
    estimated_subsidy_payment_date: date | None = None
    service_type: str | None = None
    identity_status: str | None = None
    effective_virtual_account: str | None = None
    birth_date: str | None = None
    refund_bank_code: str | None = None
    refund_account_no: str | None = None


@dataclass(frozen=True, slots=True)
class ClientRegistryPage:
    items: tuple[ClientRegistrySummary, ...]
    next_cursor: str | None
    next_offset: int | None = None


@dataclass(frozen=True, slots=True)
class ClientRegistryClientProfile:
    client_id: int
    version: int
    values: Mapping[str, str | None]


@dataclass(frozen=True, slots=True)
class ClientRegistryBeClass:
    status: str
    record_id: int | None
    source_kind: str | None
    version: int | None
    values: Mapping[str, str | bool | None] | None
    birth_count_correction_mode: BeClassBirthCountCorrectionMode = BeClassBirthCountCorrectionMode.STANDARD


@dataclass(frozen=True, slots=True)
class ClientRegistryOrderInformation:
    status: str
    values: Mapping[str, object] | None
    field_issues: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ClientRegistryFinance:
    status: str
    code: str | None
    values: Mapping[str, object] | None


@dataclass(frozen=True, slots=True)
class ClientRegistryDetail:
    case_no: str
    client: ClientRegistryClientProfile
    beclass: ClientRegistryBeClass
    order_information: ClientRegistryOrderInformation
    finance: ClientRegistryFinance
    service_type: str | None = None
    order_dates: Mapping[str, object] | None = None
    identity_change_available: bool = False
    import_field_issues: tuple[ImportFieldIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class ClientRegistryChangeHistoryItem:
    sequence: int
    event_type: str
    label: str
    reason: str
    actor: str
    occurred_at: datetime


class ClientRegistryRepository(Protocol):
    def list_page(
        self,
        *,
        query: str | None,
        multi_birth_count: str | None,
        order_status: str | None,
        requires_cooking: bool | None,
        sort_by: ClientRegistrySortBy | None,
        sort_order: ClientRegistrySortOrder | None,
        limit: int,
        after: str | None,
        offset: int,
        column_filters: tuple[RegistryColumnFilter, ...] = (),
    ) -> tuple[tuple[Mapping[str, Any], ...], str | None, int | None]: ...
    def filter_options(self, *, field: RegistryFilterField, search: str | None, limit: int, offset: int) -> RegistryFilterOptions: ...
    def load_detail(self, case_no: str, *, include_refund_account: bool = True) -> Mapping[str, Any] | None: ...
    def load_change_history(self, case_no: str) -> tuple[Mapping[str, Any], ...]: ...


class ImportFieldIssuesQueryPort(Protocol):
    def query_case(self, case_no: str) -> tuple[ImportFieldIssue, ...]: ...


class ClientRegistryQueryApplication:
    def __init__(self, repository: ClientRegistryRepository, import_field_issues: ImportFieldIssuesQueryPort | None = None) -> None:
        self._repository = repository
        self._import_field_issues = import_field_issues

    def list(
        self,
        *,
        query: str | None,
        multi_birth_count: str | None = None,
        order_status: str | None = None,
        requires_cooking: bool | None = None,
        sort_by: ClientRegistrySortBy | None = None,
        sort_order: ClientRegistrySortOrder | None = None,
        limit: int,
        after: str | None,
        offset: int = 0,
        column_filters: tuple[RegistryColumnFilter, ...] = (),
    ) -> ClientRegistryPage:
        if limit < 1 or limit > 100:
            raise ValueError("client_registry_limit_invalid")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("client_registry_offset_invalid")
        normalized_query = _optional_text(query, 100)
        normalized_after = _optional_text(after, 50)
        normalized_multi_birth_count = _optional_text(multi_birth_count, 20)
        if normalized_multi_birth_count is not None and normalized_multi_birth_count not in VALID_MULTI_BIRTH_COUNTS:
            raise ValueError("client_registry_multi_birth_count_invalid")
        normalized_order_status = _optional_text(order_status, 50)
        normalized_requires_cooking = _optional_bool(requires_cooking, "client_registry_requires_cooking_invalid")
        normalized_sort_by, normalized_sort_order = _normalize_sort(sort_by, sort_order)
        cursor_supported = (normalized_sort_by is None or normalized_sort_by == "case_no") and normalized_sort_order in {None, "asc"}
        if normalized_after is not None and not cursor_supported:
            raise ValueError("client_registry_cursor_sort_unsupported")
        if normalized_after is not None and offset:
            raise ValueError("client_registry_pagination_ambiguous")
        predicates = normalize_column_filters(column_filters)
        rows, next_cursor, next_offset = self._repository.list_page(
            query=normalized_query,
            multi_birth_count=normalized_multi_birth_count,
            order_status=normalized_order_status,
            requires_cooking=normalized_requires_cooking,
            sort_by=normalized_sort_by,
            sort_order=normalized_sort_order,
            limit=limit,
            after=normalized_after,
            offset=offset,
            **({"column_filters": predicates} if predicates else {}),
        )
        items = tuple(_summary(row) for row in rows)
        if cursor_supported and next_cursor is not None and (not items or next_cursor != items[-1].case_no):
            raise ClientRegistryContractError("client_registry_cursor_invalid")
        if next_offset is not None and next_offset != offset + limit:
            raise ClientRegistryContractError("client_registry_offset_invalid")
        if normalized_after is not None and next_offset is not None:
            raise ClientRegistryContractError("client_registry_pagination_ambiguous")
        return ClientRegistryPage(
            items,
            next_cursor if cursor_supported else None,
            next_offset if normalized_after is None else None,
        )

    def filter_options(self, *, field: RegistryFilterField, search: str | None = None, limit: int = 100, offset: int = 0) -> RegistryFilterOptions:
        if field not in FIELD_KINDS:
            raise ValueError("client_registry_filter_field_invalid")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("client_registry_limit_invalid")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("client_registry_offset_invalid")
        return self._repository.filter_options(field=field, search=_optional_text(search, 100), limit=limit, offset=offset)

    def approved_pending_case_citizens(
        self,
        *,
        query: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> Mapping[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("client_registry_limit_invalid")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("client_registry_offset_invalid")
        normalized_query = _optional_text(query, 100)
        return self._repository.list_approved_pending_case_citizens(
            query=normalized_query,
            limit=limit,
            offset=offset,
        )

    def query(self, case_no: str, *, include_refund_account: bool = True) -> ClientRegistryDetail:
        identity = _required_text(case_no, 50, "client_registry_case_no_invalid")
        try:
            row = self._repository.load_detail(identity, include_refund_account=include_refund_account)
        except TypeError:
            row = self._repository.load_detail(identity)
        if row is None:
            raise ClientRegistryNotFound("client_registry_not_found")
        if str(row.get("case_no")) != identity:
            raise ClientRegistryContractError("client_registry_identity_mismatch")
        client_values = row.get("client_values")
        if not isinstance(client_values, Mapping):
            raise ClientRegistryContractError("client_registry_profile_invalid")
        beclass_status = str(row.get("beclass_status") or "")
        if beclass_status not in {"ready", "unbound", "duplicate_binding"}:
            raise ClientRegistryContractError("client_registry_beclass_status_invalid")
        beclass_source_kind = row.get("beclass_source_kind")
        if (
            beclass_status == "ready"
            and beclass_source_kind not in {"imported", "admin_manual"}
        ):
            raise ClientRegistryContractError("client_registry_beclass_source_kind_invalid")
        beclass_values = row.get("beclass_values")
        if beclass_status == "ready" and not isinstance(beclass_values, Mapping):
            raise ClientRegistryContractError("client_registry_beclass_invalid")
        order_information_values = row.get("order_information_values")
        order_information_issues = row.get("order_information_issues")
        if beclass_status == "ready" and not isinstance(order_information_values, Mapping):
            raise ClientRegistryContractError("client_registry_order_information_invalid")
        if not isinstance(order_information_issues, Mapping):
            raise ClientRegistryContractError("client_registry_order_information_issues_invalid")
        finance_status = str(row.get("finance_status") or "not_ready")
        if finance_status not in {"ready", "not_ready"}:
            raise ClientRegistryContractError("client_registry_finance_status_invalid")
        finance_values = row.get("finance_values")
        if finance_status == "ready" and not isinstance(finance_values, Mapping):
            raise ClientRegistryContractError("client_registry_finance_invalid")
        return ClientRegistryDetail(
            identity,
            ClientRegistryClientProfile(
                int(row["client_id"]),
                int(row.get("client_profile_version") or 0),
                {str(key): _nullable_text(value) for key, value in client_values.items()},
            ),
            ClientRegistryBeClass(
                beclass_status,
                int(row["beclass_record_id"]) if row.get("beclass_record_id") is not None else None,
                str(beclass_source_kind) if beclass_source_kind is not None else None,
                int(row.get("beclass_version") or 0) if beclass_status == "ready" else None,
                ({str(key): (_nullable_bool(value, "client_registry_requires_cooking_invalid") if key == "requires_cooking" else _nullable_text(value)) for key, value in beclass_values.items()}
                 if isinstance(beclass_values, Mapping) else None),
                BeClassBirthCountCorrectionMode(row["beclass_birth_count_correction_mode"]),
            ),
            ClientRegistryOrderInformation(
                beclass_status,
                ({str(key): value for key, value in order_information_values.items()}
                 if isinstance(order_information_values, Mapping) else None),
                {str(key): str(value) for key, value in order_information_issues.items()},
            ),
            ClientRegistryFinance(
                finance_status,
                _nullable_text(row.get("finance_code")),
                (
                    {str(key): value for key, value in finance_values.items()}
                    if isinstance(finance_values, Mapping)
                    else None
                ),
            ),
            service_type=_nullable_text(row.get("service_type")),
            order_dates=row.get("order_dates"),
            identity_change_available=bool(row.get("identity_change_available")),
            import_field_issues=self._import_field_issues.query_case(identity) if self._import_field_issues is not None else (),
        )

    def history(self, case_no: str) -> tuple[ClientRegistryChangeHistoryItem, ...]:
        identity = _required_text(case_no, 50, "client_registry_case_no_invalid")
        rows = self._repository.load_change_history(identity)
        result: list[ClientRegistryChangeHistoryItem] = []
        for sequence, row in enumerate(rows, start=1):
            occurred_at = row.get("occurred_at")
            if not isinstance(occurred_at, datetime):
                raise ClientRegistryContractError("client_registry_history_occurred_at_invalid")
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=timezone.utc)
            result.append(ClientRegistryChangeHistoryItem(
                sequence=sequence,
                event_type=_required_text(row.get("event_type"), 100, "client_registry_history_event_type_invalid"),
                label=_required_text(row.get("label"), 100, "client_registry_history_label_invalid"),
                reason=_history_note(row.get("reason")),
                actor=_required_text(row.get("actor"), 191, "client_registry_history_actor_invalid"),
                occurred_at=occurred_at,
            ))
        return tuple(result)


def _summary(row: Mapping[str, Any]) -> ClientRegistrySummary:
    client_id = row.get("client_id")
    if isinstance(client_id, bool) or not isinstance(client_id, int) or client_id <= 0:
        raise ClientRegistryContractError("client_registry_client_id_invalid")
    return ClientRegistrySummary(
        client_id,
        _required_text(row.get("case_no"), 50, "client_registry_case_no_invalid"),
        tuple(
            account
            for value in row.get("imported_virtual_accounts", ())
            if (account := _nullable_text(value)) is not None
        ),
        _nullable_text(row.get("built_in_virtual_account")),
        _nullable_text(row.get("name")),
        _nullable_text(row.get("phone")),
        _nullable_text(row.get("city")),
        _nullable_text(row.get("district")),
        _nullable_text(row.get("multi_birth_count")),
        _nullable_positive_int(row.get("service_days"), "client_registry_summary_service_days_invalid"),
        _nullable_bool(row.get("requires_cooking"), "client_registry_summary_requires_cooking_invalid"),
        row.get("planned_start_date"),
        _nullable_text(row.get("order_status")),
        row.get("staff_payment_due_date"),
        tuple(row.get("client_obligation_dates", ())),
        tuple(row.get("staff_obligation_dates", ())),
        row.get("claim_application_year"),
        row.get("claim_application_month"),
        estimated_self_funded_staff_due_date=row.get("estimated_self_funded_staff_due_date"),
        estimated_subsidy_payment_date=row.get("estimated_subsidy_payment_date"),
        service_type=_nullable_text(row.get("service_type")),
        identity_status=_nullable_text(row.get("identity_status")),
        effective_virtual_account=_nullable_text(row.get("effective_virtual_account")),
        birth_date=_nullable_text(row.get("birth_date")),
        refund_bank_code=_nullable_text(row.get("refund_bank_code")),
        refund_account_no=_nullable_text(row.get("refund_account_no")),
    )


def _optional_text(value: object, maximum: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > maximum:
        raise ValueError("client_registry_query_invalid")
    return text


def _history_note(value: object) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise ClientRegistryContractError("client_registry_history_reason_invalid")
    return value.strip()


def _required_text(value: object, maximum: int, code: str) -> str:
    text = _optional_text(value, maximum)
    if text is None:
        raise ClientRegistryContractError(code)
    return text


def _nullable_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_bool(value: object, code: str) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(code)


def _nullable_bool(value: object, code: str) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    raise ClientRegistryContractError(code)


def _optional_positive_int(value: object, code: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(code)
    return value


def _nullable_positive_int(value: object, code: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ClientRegistryContractError(code)
    return value


def _normalize_sort(
    sort_by: object,
    sort_order: object,
) -> tuple[ClientRegistrySortBy | None, ClientRegistrySortOrder | None]:
    if sort_by is None:
        if sort_order is not None:
            raise ValueError("client_registry_sort_order_without_field")
        return None, None
    if sort_by not in {"case_no", "customer_name", "service_days", "expected_start_date"}:
        raise ValueError("client_registry_sort_by_invalid")
    if sort_order is None:
        return sort_by, "asc"
    if sort_order not in {"asc", "desc"}:
        raise ValueError("client_registry_sort_order_invalid")
    return sort_by, sort_order


__all__ = [
    "ClientRegistryChangeHistoryItem",
    "ClientRegistryContractError",
    "ClientRegistryDetail",
    "ClientRegistryNotFound",
    "ClientRegistryPage",
    "ClientRegistryQueryApplication",
]
