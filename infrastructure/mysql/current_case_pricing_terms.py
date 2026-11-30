from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, TypeAdapter

from domains.client_finance.pricing_policy import CasePricingTerms, PricingPolicy
from infrastructure.mysql import pricing_configuration_repository as pricing_repository


@dataclass(frozen=True, slots=True)
class CurrentCasePricingTerms:
    case_no: str
    status: Literal['current', 'historical', 'not_current', 'missing']
    pricing: CasePricingTerms | None = None
    invalid: bool = False


class _ReadCursor(Protocol):
    def execute(self, statement: str, params: tuple[str, ...]) -> object: ...
    def fetchall(self) -> Sequence[Mapping[str, object]]: ...


class PricingTermsConnection(Protocol):
    def cursor(self) -> AbstractContextManager[_ReadCursor]: ...


class _PricingRow(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    case_no: str
    status: str
    pricing_policy_id: int | None
    pricing_override_event_id: int | None
    client_identity_status: str | None
    bound_policy_id: int | None
    policy_json: object
    override_event_id: int | None
    pricing_json: object
    client_hourly_rate_ntd: int | None


class _BirthRow(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    request_index: int
    source_count: int
    survey_details: object
    effective_values_json: object


_case_ids = TypeAdapter(tuple[str, ...])


def query_current_case_pricing_terms(
    connection: PricingTermsConnection, case_nos: tuple[str, ...], *,
    include_legacy_rate: bool = True, include_historical: bool = False,
) -> dict[str, CurrentCasePricingTerms]:
    """Borrow exact bound sources in at most two SELECTs for at most 100 cases."""
    case_nos = _case_ids.validate_python(case_nos, strict=True)
    if len(case_nos) > 100:
        raise ValueError('current_pricing_terms_batch_too_large')
    if not case_nos:
        return {}
    if (any(not case_no.strip() or case_no != case_no.strip() for case_no in case_nos)
            or len(set(case_nos)) != len(case_nos)):
        raise ValueError('current_pricing_terms_case_ids_invalid')
    placeholders = ','.join('%s' for _ in case_nos)
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT STRAIGHT_JOIN o.case_no,o.status,o.pricing_policy_id,o.pricing_override_event_id,'
            'c.identity_status AS client_identity_status,p.id AS bound_policy_id,p.policy_json,'
            'e.id AS override_event_id,e.pricing_json,t.client_hourly_rate_ntd '
            'FROM orders o FORCE INDEX (PRIMARY) '
            'JOIN clients c FORCE INDEX (case_no) ON c.case_no=o.case_no '
            'LEFT JOIN accounting_pricing_policies p FORCE INDEX (PRIMARY) ON p.id=o.pricing_policy_id '
            'LEFT JOIN case_pricing_events e FORCE INDEX (PRIMARY) '
            'ON e.id=o.pricing_override_event_id AND e.case_no=o.case_no '
            'LEFT JOIN client_payment_terms t FORCE INDEX (PRIMARY) ON t.case_no=o.case_no '
            f'WHERE o.case_no IN ({placeholders})', case_nos,
        )
        parsed = (_PricingRow.model_validate(raw) for raw in cursor.fetchall())
        rows = {row.case_no: row for row in parsed}

    result: dict[str, CurrentCasePricingTerms] = {}
    policies: dict[str, PricingPolicy] = {}
    for case_no in case_nos:
        row = rows.get(case_no)
        if row is None:
            result[case_no] = CurrentCasePricingTerms(case_no, 'missing')
            continue
        historical = row.status.startswith('歷史')
        if historical and not include_historical:
            result[case_no] = CurrentCasePricingTerms(case_no, 'not_current')
            continue
        result[case_no] = CurrentCasePricingTerms(case_no, 'historical' if historical else 'current')
        try:
            pricing = pricing_repository.resolve_case_pricing_terms_from_sources(
                row.model_dump(), include_legacy_rate=include_legacy_rate,
            )
            if isinstance(pricing, PricingPolicy):
                policies[case_no] = pricing
            else:
                result[case_no] = replace(result[case_no], pricing=pricing)
        except ValueError:
            result[case_no] = replace(result[case_no], invalid=True)

    if not policies:
        return result
    policy_cases = tuple(policies)
    limited_sources = ' UNION ALL '.join(
        f'SELECT {index} AS request_index,limited_{index}.id FROM ('
        'SELECT source_record.id FROM beclass_records source_record '
        'FORCE INDEX (idx_beclass_bound_case) '
        'WHERE source_record.bound_case_no=%s ORDER BY source_record.id LIMIT 2'
        f') limited_{index}' for index in range(len(policy_cases))
    )
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT source.request_index,source.source_count,'
            'payload_record.survey_details,payload_correction.effective_values_json FROM ('
            'SELECT bounded.request_index,COUNT(*) AS source_count,MIN(bounded.id) AS source_id '
            f'FROM ({limited_sources}) bounded GROUP BY bounded.request_index'
            ') source LEFT JOIN beclass_records payload_record '
            'ON payload_record.id=CASE WHEN source.source_count=1 THEN source.source_id END '
            'LEFT JOIN beclass_record_correction_states payload_correction '
            'ON payload_correction.beclass_record_id=payload_record.id', policy_cases,
        )
        parsed_births = (_BirthRow.model_validate(raw) for raw in cursor.fetchall())
        births = {birth.request_index: birth for birth in parsed_births}
    for index, case_no in enumerate(policy_cases):
        birth = births.get(index)
        try:
            terms = pricing_repository.resolve_case_pricing_policy_birth(
                policies[case_no], str(rows[case_no].client_identity_status),
                birth.model_dump() if birth is not None else {'source_count': 0},
            )
            result[case_no] = replace(result[case_no], pricing=terms)
        except ValueError:
            result[case_no] = replace(result[case_no], invalid=True)
    return result
