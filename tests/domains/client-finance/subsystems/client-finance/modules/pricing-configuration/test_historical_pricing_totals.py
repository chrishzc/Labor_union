"""Historical T parity against specs 04 §2.2 and 27 §3.2/6.3 at c5694b8."""

from copy import deepcopy

import pytest

from infrastructure.mysql.pricing_configuration_repository import (
    query_case_pricing_total,
    query_historical_case_pricing_totals,
)


def _terms(rate=300, excess=400):
    return {'identity_name': '一般市民', 'rule': 'citizen', 'subsidy_hours': 40,
            'client': {'covered': rate, 'excess': excess},
            'payroll': {'covered': rate, 'excess': excess}}


def _policy():
    return {
        'effective_on': '2026-01-01',
        'identities': [
            _terms(),
            {**_terms(350, 300), 'identity_name': '補助市民', 'rule': 'social', 'subsidy_hours': 120},
            {**_terms(0, 320), 'identity_name': '非市民', 'rule': 'non_citizen', 'subsidy_hours': 0},
        ],
        'twins_client': {'covered': 450, 'excess': 420},
        'twins_payroll': {'covered': 450, 'excess': 410},
    }


def _row(case_no='H', **changes):
    return {
        'case_no': case_no, 'status': '歷史訂單－服務完成',
        'service_days': 10, 'service_hours_per_day': 8, 'floor_fee': 100,
        'pricing_policy_id': None, 'pricing_override_event_id': None,
        'bound_policy_id': None, 'policy_json': None,
        'override_event_id': None, 'pricing_json': None,
        'client_identity_status': '一般市民', 'client_hourly_rate_ntd': 200,
        'historical_volume_event_id': None, 'total_actual_service_hours': None,
        'total_actual_service_days': None,
        'historical_floor_fee_ntd': None, 'has_adoption': 1,
        **changes,
    }


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params):
        self.connection.statements.append((sql, params))
        if self.connection.error:
            raise self.connection.error
        if self.connection.single is None:
            if len(self.connection.statements) == 1:
                self.rows = self.connection.rows
            else:
                self.rows = []
                for index, case_no in enumerate(params):
                    sources = [row for row in self.connection.births if row['case_no'] == case_no]
                    if not sources:
                        continue
                    self.rows.append({'case_no': case_no, 'request_index': index, 'source_count': min(len(sources), 2),
                                      **(sources[0] if len(sources) == 1 else {})})
            return
        row = self.connection.single
        if 'FROM orders o JOIN clients ON clients.case_no=o.case_no' in sql:
            self.rows = [row]
        elif sql.startswith('SELECT pricing_json FROM case_pricing_events'):
            self.rows = [] if row['override_event_id'] is None else [{'pricing_json': row['pricing_json']}]
        elif sql.startswith('SELECT policy_json FROM accounting_pricing_policies'):
            self.rows = [] if row['bound_policy_id'] is None else [{'policy_json': row['policy_json']}]
        elif 'FROM beclass_records b' in sql:
            self.rows = self.connection.births
        elif sql.startswith('SELECT client_hourly_rate_ntd FROM client_payment_terms'):
            self.rows = [{'client_hourly_rate_ntd': row['client_hourly_rate_ntd']}]
        elif 'FROM historical_service_day_projections p JOIN historical_service_day_events e' in sql:
            self.rows = [] if row['historical_volume_event_id'] is None else [{
                'total_actual_service_hours': row['total_actual_service_hours'],
                'total_actual_service_days': row['total_actual_service_days'],
                'historical_floor_fee_ntd': row['historical_floor_fee_ntd'],
            }]
        elif sql.startswith('SELECT id FROM historical_order_adoption_receipts'):
            self.rows = [{'id': 1}] if row['has_adoption'] else []
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    def __init__(self, rows=(), births=(), *, single=None, error=None):
        self.rows = rows
        self.births = births
        self.single = single
        self.error = error
        self.statements = []

    def cursor(self):
        return _Cursor(self)


def _assert_parity(rows, expected, births=()):
    before = deepcopy(rows)
    connection = _Connection(rows, births)
    result = query_historical_case_pricing_totals(connection, tuple(row['case_no'] for row in rows))
    for row in rows:
        case_no = row['case_no']
        single = _Connection(single=row, births=[birth for birth in births if birth['case_no'] == case_no])
        assert query_case_pricing_total(single, case_no) == expected[case_no]
        assert result[case_no].status == 'historical'
        assert result[case_no].total_ntd == expected[case_no]
    assert rows == before
    assert 1 <= len(connection.statements) <= 2
    assert all(sql.lstrip().startswith('SELECT') and 'FOR UPDATE' not in sql for sql, _ in connection.statements)
    return connection


def test_historical_total_batch_binding_and_manual_precedence_match_single_case():
    bound = dict(pricing_policy_id=1, bound_policy_id=1, policy_json=_policy())
    manual = dict(pricing_override_event_id=2, override_event_id=2, pricing_json=_terms(250, 500))
    legacy = {**_terms(900, 900), 'historical_accounting': {'rate_authority': 'legacy'}}
    rows = [
        _row('policy', **bound), _row('manual', **manual), _row('manual-policy', **bound, **manual),
        _row('missing-event', pricing_override_event_id=9), _row('missing-policy', pricing_policy_id=9),
        _row('manual-missing-policy', pricing_policy_id=9, **manual),
        _row('manual-invalid-identity', **bound, **manual, client_identity_status='未確認'),
        _row('unbound'),
        _row('legacy-policy', **bound, pricing_override_event_id=2, override_event_id=2, pricing_json=legacy),
        _row('legacy-unbound', pricing_override_event_id=2, override_event_id=2, pricing_json=legacy),
    ]
    _assert_parity(rows, {'policy': 28100, 'manual': 30100, 'manual-policy': 30100,
                         'missing-event': None, 'missing-policy': None, 'manual-missing-policy': None,
                         'manual-invalid-identity': None, 'unbound': 16100,
                         'legacy-policy': 28100, 'legacy-unbound': 16100})


@pytest.mark.parametrize('case_no,changes,expected', [
    ('formal', {'historical_volume_event_id': 7, 'total_actual_service_hours': 3.5,
                'total_actual_service_days': 7, 'historical_floor_fee_ntd': 90}, 770),
    ('formal-accounting-completed', {'status': '歷史訂單－帳務完成', 'historical_volume_event_id': 7,
                                     'total_actual_service_hours': 3.5, 'total_actual_service_days': 7,
                                     'historical_floor_fee_ntd': 90}, 770),
    ('formal-in-service', {'status': '歷史訂單－服務中', 'historical_volume_event_id': 7,
                           'total_actual_service_hours': 3.5, 'total_actual_service_days': 7,
                           'historical_floor_fee_ntd': 90}, 790),
    ('formal-zero', {'historical_volume_event_id': 7, 'total_actual_service_hours': 0,
                     'total_actual_service_days': 1, 'historical_floor_fee_ntd': 90, 'floor_fee': 0}, 0),
    ('formal-invalid-days', {'historical_volume_event_id': 7, 'total_actual_service_hours': 3.5,
                             'total_actual_service_days': 0, 'historical_floor_fee_ntd': 90}, None),
    ('formal-missing-hours', {'historical_volume_event_id': 7, 'historical_floor_fee_ntd': 70}, None),
    ('formal-missing-floor', {'historical_volume_event_id': 7, 'total_actual_service_hours': 4}, None),
    ('no-formal-adopted', {}, 16100), ('no-adoption', {'has_adoption': 0}, None),
    ('incomplete-adoption-days', {'service_days': None}, None),
    ('incomplete-adoption-hours', {'service_hours_per_day': None}, None),
    ('incomplete-adoption-floor', {'floor_fee': None}, None),
    ('adopted-zero', {'service_days': 0, 'floor_fee': 0}, 0),
    ('no-legacy-rate', {'client_hourly_rate_ntd': None}, None),
    ('invalid-legacy-rate', {'client_hourly_rate_ntd': -1}, None),
])
def test_historical_total_batch_volume_and_unknown_match_single_case(case_no, changes, expected):
    _assert_parity([_row(case_no, **changes)], {case_no: expected})


def test_historical_total_batch_twins_corrections_and_ambiguity_match_single_case():
    bound = dict(pricing_policy_id=1, bound_policy_id=1, policy_json=_policy())
    rows = [_row(case_no, **bound) for case_no in ('single', 'twins', 'corrected', 'ambiguous')]
    rows.append(_row('manual-ambiguous', **bound, pricing_override_event_id=2, override_event_id=2,
                     pricing_json=_terms(250, 500)))
    births = [
        {'case_no': 'single', 'survey_details': {'特殊計費:胎數': '單胞胎'}, 'effective_values_json': None},
        {'case_no': 'twins', 'survey_details': {'特殊計費:胎數': '雙胞胎'}, 'effective_values_json': None},
        {'case_no': 'corrected', 'survey_details': {'特殊計費:胎數': '單胞胎'},
         'effective_values_json': {'multi_birth_count': '雙胞胎'}},
    ]
    for case_no in ('ambiguous', 'manual-ambiguous'):
        births.extend({'case_no': case_no, 'survey_details': {}, 'effective_values_json': None} for _ in range(2))
    _assert_parity(rows, {'single': 28100, 'twins': 34900, 'corrected': 34900,
                        'ambiguous': None, 'manual-ambiguous': 30100}, births)


def test_historical_total_batch_empty_invalid_and_scope_states_do_not_leak():
    connection = _Connection()
    assert query_historical_case_pricing_totals(connection, ()) == {}
    for cases, message in [
        (tuple(f'H-{i}' for i in range(101)), 'historical_pricing_batch_too_large'),
        (('H', 'H'), 'historical_pricing_case_ids_invalid'),
        (('',), 'historical_pricing_case_ids_invalid'),
    ]:
        with pytest.raises(ValueError, match=message):
            query_historical_case_pricing_totals(connection, cases)
    assert connection.statements == []
    connection = _Connection([_row('historical'), _row('current', status='服務中')])
    result = query_historical_case_pricing_totals(connection, ('historical', 'current', 'missing'))
    assert result['historical'].total_ntd == 16100
    assert result['current'].status == 'not_historical' and result['current'].total_ntd is None
    assert result['missing'].status == 'missing' and result['missing'].total_ntd is None
    assert tuple(result) == ('historical', 'current', 'missing')


def test_historical_total_batch_100_cases_has_bounded_reads_and_propagates_db_failure():
    rows = [_row(f'H-{i}', pricing_policy_id=1, bound_policy_id=1, policy_json=_policy()) for i in range(100)]
    connection = _assert_parity(rows, {row['case_no']: 28100 for row in rows})
    assert len(connection.statements) == 2
    assert all(len(params) <= 100 for _, params in connection.statements)
    with pytest.raises(RuntimeError, match='database_unavailable'):
        query_historical_case_pricing_totals(_Connection(error=RuntimeError('database_unavailable')), ('H',))


def test_historical_birth_index_release_uses_minimal_exact_nonunique_contract():
    import hashlib
    import json
    from pathlib import Path
    from scripts import migrate_preserved_database_additive_schema as migration
    from shared_kernel.migration_release import load_migration_release_manifest

    root = Path(__file__).resolve().parents[7]
    manifest_path = root / 'db/migration_releases/labor_union_2026_11_30_beclass_bound_case_lookup_v1.json'
    manifest = load_migration_release_manifest(manifest_path, root)
    raw = json.loads(manifest_path.read_text(encoding='utf-8'))
    artifact = raw['artifacts'][0]
    assert artifact['data_effect'] == 'schema_only' and raw['backfills'] == []
    assert hashlib.sha256((root / artifact['relative_path']).read_bytes()).hexdigest() == artifact['sha256']
    descriptor = manifest.owned_object_descriptors(root)[artifact['name']]
    canonical = migration._canonical_artifact_descriptor(artifact['name'])
    assert descriptor['indexes'] == canonical['indexes'] == {
        ('beclass_records', 'idx_beclass_bound_case'): {'non_unique': 1, 'columns': ('bound_case_no',)},
    }
    assert not descriptor['tables'] and not descriptor['parent_columns']
    snapshot = {'columns': [], 'indexes': [], 'constraints': [], 'key_columns': [],
                'foreign_keys': [], 'triggers': [], 'views': []}
    state = lambda: migration.local_additive_descriptor_state(snapshot, canonical, artifact['name'])
    assert state() == 'absent'
    snapshot['indexes'] = [{'table_name': 'beclass_records', 'index_name': 'idx_beclass_bound_case',
                            'non_unique': 1, 'columns': 'bound_case_no'}]
    assert state() == 'exact'
    snapshot['indexes'][0]['non_unique'] = 0
    assert state() == 'drift'
    snapshot['indexes'][0].update(non_unique=1, columns='client_id,bound_case_no')
    assert state() == 'drift'


@pytest.mark.parametrize('mutation', [None, 'missing', 'statement', 'order', 'status', 'shape', 'ddl'],
                         ids=['exact', 'missing-journal', 'wrong-hash', 'wrong-order', 'unverified', 'wrong-index', 'wrong-ddl'])
def test_historical_birth_index_successor_preserves_prior_guard_boundary(mutation):
    from pathlib import Path
    from scripts import migrate_preserved_database_additive_schema as migration

    name = '1089_beclass_bound_case_lookup.sql'
    part = Path(__file__).resolve().parents[7] / 'db/schema_parts' / name
    (statement,) = migration.split_sql(part.read_text(encoding='utf-8'))
    create = {'part': '1088_faq_permanent_delete_guard.sql', 'index': 2, 'status': 'exact'}
    applied = {'part': name, 'index': 1, 'status': 'exact', 'verification_status': 'exact',
               'before_part_state': 'absent', 'after_part_state': 'exact',
               'statement_sha256': migration._sha256_bytes(statement.encode('utf-8'))}
    row = {'table_name': 'beclass_records', 'index_name': 'idx_beclass_bound_case',
           'non_unique': 1, 'columns': 'bound_case_no'}
    neighbour = {**row, 'index_name': 'retained_existing_index', 'columns': 'id'}
    ddl = ('CREATE TABLE `beclass_records` (\n  `id` int NOT NULL,\n  PRIMARY KEY (`id`),'
           '\n  KEY `idx_beclass_bound_case` (`bound_case_no`),\n  KEY `retained_existing_index` (`id`)\n) ENGINE=InnoDB;')
    snapshot = {'columns': [], 'indexes': [row, neighbour], 'constraints': [], 'key_columns': [],
                'foreign_keys': [], 'triggers': [], 'views': [], 'show_create_tables': {'beclass_records': ddl}}
    plan = {'source_objects': {name: 'absent'}}
    receipt = {'schema_steps': [create, applied]}
    if mutation == 'missing': receipt['schema_steps'].pop()
    if mutation == 'statement': applied['statement_sha256'] = 'a' * 64
    if mutation == 'order': receipt['schema_steps'].reverse()
    if mutation == 'status': applied['verification_status'] = 'pending_part_completion'
    if mutation == 'shape': row['columns'] = 'client_id,bound_case_no'
    if mutation == 'ddl': snapshot['show_create_tables']['beclass_records'] = ddl.replace('(`bound_case_no`)', '(`bound_case_no`) INVISIBLE')
    original = deepcopy(snapshot)
    if mutation:
        with pytest.raises(migration.UpgradeBlocked):
            migration._faq_guard_before_case_lookup(snapshot, plan, receipt, create)
    else:
        before = migration._faq_guard_before_case_lookup(snapshot, plan, receipt, create)
        assert before['indexes'] == [neighbour]
        assert before['show_create_tables']['beclass_records'] == ddl.replace('\n  KEY `idx_beclass_bound_case` (`bound_case_no`),', '')
        assert before['views'] == snapshot['views'] and before['triggers'] == snapshot['triggers']
        assert migration._faq_guard_before_case_lookup(snapshot, {'source_objects': {name: 'exact'}}, receipt, create) == snapshot
    assert snapshot == original
