"""Real MySQL: ordered payment readback and canonical client-id joins."""
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import runpy
from uuid import uuid4

import pymysql
import pytest

from domains.client_finance.ordered_service_pricing import ServicePricingPlan
from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
from domains.client_finance.reconciliation import PaymentStage
from infrastructure.mysql.client_deposit_skip_repository import MySqlClientDepositSkipRepository
from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms, query_case_payment_terms_batch
from infrastructure.mysql.pricing_configuration_repository import _append_case_pricing_event, ordered_plans_payload
from subsystems.client_finance.accounting_source_query import load_case_accounting_source_with_cursor
from subsystems.client_finance.deposit_skip_workflow import DepositSkipSelection


_DISPOSABLE = runpy.run_path(str(Path(__file__).with_name("test_historical_detail_payroll_mysql.py")))
disposable_database = _DISPOSABLE["disposable_database"]
_START = date(2027, 7, 1)
_SUBSIDY = CasePricingTerms(
    "補助市民", IdentityRule.SOCIAL, Decimal(120),
    HourlyRates(300, 400), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8),
)
_SELF_PAY = CasePricingTerms(
    "非市民", IdentityRule.NON_CITIZEN, Decimal(0),
    HourlyRates(0, 350), HourlyRates(0, 320),
)


def _payment_terms(cursor, case_no):
    cursor.execute("INSERT INTO client_finance_accounts(case_no,aggregate_version) VALUES(%s,1)", (case_no,))
    key = case_no + ":terms"
    cursor.execute(
        "INSERT INTO client_payment_terms_events(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,expected_account_version,"
        "source_event_identity,idempotency_key,actor,reason) "
        "VALUES(%s,'synthetic',300,0,%s,%s,%s,0,%s,%s,'synthetic','fixture')",
        (case_no, _START, _START, _START + timedelta(days=15), key, key),
    )
    cursor.execute(
        "INSERT INTO client_payment_terms(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,"
        "deposit_due_date,first_payment_due_date,second_payment_due_date,current_event_id) "
        "VALUES(%s,'synthetic',300,0,%s,%s,%s,%s)",
        (case_no, _START, _START, _START + timedelta(days=15), cursor.lastrowid),
    )


def _seed_order(cursor, mode, status):
    case_no = "SYNTH-PAY-" + uuid4().hex[:12]
    if mode == "full":
        plans = (ServicePricingPlan(5, Decimal(4), _SUBSIDY), ServicePricingPlan(6, Decimal(8), _SUBSIDY))
    elif mode == "mixed-under-cap":
        plans = (ServicePricingPlan(2, Decimal(3), _SELF_PAY), ServicePricingPlan(4, Decimal(8), _SUBSIDY))
    else:
        plans = (ServicePricingPlan(24, Decimal(13), _SELF_PAY), ServicePricingPlan(20, Decimal(8), _SUBSIDY))
    count = sum(plan.service_days for plan in plans)
    end = _START + timedelta(days=count - 1)
    completed = status == "訂單完成"

    cursor.execute("INSERT INTO clients(case_no,name,identity_status,service_type) "
                   "VALUES(%s,'Synthetic payment client','補助市民','連續服務')", (case_no,))
    cursor.execute("INSERT INTO orders(case_no,client_id,status,lifecycle_version,start_date,end_date,"
                   "actual_start_date,actual_end_date,service_days,service_hours_per_day,requires_cooking,"
                   "floor_fee,service_start_time,service_end_time,service_end_day_offset) "
                   "VALUES(%s,%s,%s,1,%s,%s,%s,%s,%s,%s,0,0,'08:00:00',%s,0)",
                   (case_no, cursor.lastrowid, status, _START, end, _START if completed else None,
                    end if completed else None, count, plans[0].daily_hours,
                    f"{8 + int(plans[0].daily_hours):02d}:00:00"))
    _append_case_pricing_event(cursor, case_no, 0, ordered_plans_payload(_SUBSIDY, plans),
                               "synthetic", "Ordered payment terms fixture", terms_order_version=1)
    _payment_terms(cursor, case_no)
    if completed:
        cursor.execute("INSERT INTO scheduling_generations(case_no,generation_number,resulting_aggregate_version,"
                       "status,effective_marker,created_by,change_reason) VALUES(%s,1,1,'effective',1,'synthetic','fixture')",
                       (case_no,))
        generation = cursor.lastrowid
        cursor.execute("INSERT INTO scheduling_aggregates(case_no,aggregate_version,generation_counter,effective_generation_id) "
                       "VALUES(%s,1,1,%s)", (case_no, generation))
        cursor.execute("INSERT INTO staff(name,status) VALUES('Synthetic payment caregiver','active')")
        staff = cursor.lastrowid
        cursor.execute("INSERT INTO case_staff_assignments(case_no,generation_id,staff_id,assignment_sequence,"
                       "assigned_start_date,assigned_end_date,status) VALUES(%s,%s,%s,1,%s,%s,'completed')",
                       (case_no, generation, staff, _START, end))
        assignment = cursor.lastrowid
        cursor.executemany("INSERT INTO staff_schedule(case_no,staff_id,assignment_id,generation_id,work_date,"
                           "is_work_day,effective_marker) VALUES(%s,%s,%s,%s,%s,1,1)",
                           [(case_no, staff, assignment, generation, _START + timedelta(days=i)) for i in range(count)])
    return case_no


def test_segmented_payment_terms_single_and_batch_read_identical_agreed_volume(disposable_database):
    expected = {
        "full": (68, 20_400, {PaymentStage.DEPOSIT, PaymentStage.FIRST, PaymentStage.SECOND}, True),
        "mixed-under-cap": (38, 11_700, {PaymentStage.DEPOSIT, PaymentStage.SECOND}, False),
        "mixed-44": (472, 161_200, {PaymentStage.DEPOSIT}, False),
    }
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            cases = {
                _seed_order(cursor, mode, status): expected[mode]
                for mode in expected for status in ("訂單成立", "訂單完成")
            }
        connection.commit()
        batch = query_case_payment_terms_batch(connection, tuple(cases))
        for case_no, (hours, gross, zero_stages, full) in cases.items():
            single = query_case_payment_terms(connection, case_no)
            assert batch[case_no] == single
            assert single.funding.service_hours == Decimal(hours)
            assert single.funding.total_ntd == gross
            assert single.full_subsidy_eligibility is full
            assert single.funding.full_subsidy is full
            assert single.zero_stages == frozenset(zero_stages)


@pytest.mark.parametrize("owner_case", [None, "older"])
def test_accounting_reads_canonical_owner_even_when_case_no_fk_has_another_client(disposable_database, owner_case):
    case_no = "SYNTH-OWNER-" + uuid4().hex[:12]
    canonical_case_no = None if owner_case is None else "SYNTH-OLD-" + uuid4().hex[:12]
    with closing(pymysql.connect(**disposable_database)) as connection:
        with connection.cursor() as cursor:
            # Both schema FKs remain enabled: the legacy case number can exist
            # on one client while orders.client_id identifies a different owner.
            cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic wrong owner','一般市民')",
                           (case_no,))
            cursor.execute("INSERT INTO clients(case_no,name,identity_status) VALUES(%s,'Synthetic canonical owner','補助市民')",
                           (canonical_case_no,))
            owner_id = cursor.lastrowid
            cursor.execute("INSERT INTO orders(case_no,client_id,status,service_days,service_hours_per_day) "
                           "VALUES(%s,%s,'訂單成立',20,8)", (case_no, owner_id))
            _payment_terms(cursor, case_no)
            source = load_case_accounting_source_with_cursor(cursor, case_no)
        connection.commit()
        deposit_repository = MySqlClientDepositSkipRepository(connection)
        selection = DepositSkipSelection(case_no)
        read = deposit_repository.load(selection, for_update=False)
        locked = deposit_repository.load(selection, for_update=True)
        assert locked == read
        assert source["client"]["client_id"] == owner_id
        assert source["client"]["client_name"] == "Synthetic canonical owner"
        assert source["client"]["identity_status"] == read.identity_status == "補助市民"
        assert read.account_version == 1
        assert read.deposit_required_ntd == 0
