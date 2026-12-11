"""Behavior tests for Staff onboarding values and legacy holiday readbacks."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace

from domains.staff.case_preference_manual import RELATION_KEYS, normalize_relations, validate_proposed_relations
from domains.staff.onboarding_application import (
    StaffOnboardingValidationError,
    normalize_staff_onboarding_application,
)
from domains.staff.profile import StaffProfileValidationError, normalize_staff_profile_changes
from subsystems.staff.case_preference_summary_query import (
    PreferenceTopicFacts,
    StaffCasePreferenceFacts,
    StaffCasePreferenceSummaryQueryApplication,
)
from subsystems.staff.qualification_master_query import StaffQualificationSourceRecord, _service_profile


def application():
    return {
        "profile": {
            "name": "測試人員",
            "identity_card": "  ａ８００００００００  ",
            "birthday": "1991-06-11",
            "phone": "0900000000",
            "email": "test@example.invalid",
            "city": "新竹市",
            "address": "測試地址",
        },
        "bank": {
            "bank_code": "000", "branch_code": "0001", "account_no": "0000001", "account_holder": "測試人員",
        },
        "preferences": {
            "service_regions": ["北區", "竹北市"],
            "service_hours": [8, 4],
            "preferred_start_times": ["8:00", "09:30"],
            "min_days": 5, "max_days": 20,
            "rest_schedule": ["周休一日"], "baby_types": ["雙胞胎", "單胞胎"],
            "holiday_availability": ["農曆春節", "中秋"], "transportation": ["機車"],
        },
    }


class ApplicationTests(unittest.TestCase):
    def test_onboarding_canonical_payload_round_trips_with_leading_zero(self):
        candidate = normalize_staff_onboarding_application(application())
        self.assertEqual(candidate.profile.identity_card, "A800000000")
        self.assertEqual(candidate.bank.account_no, "0000001")
        self.assertEqual(candidate.preferences.rest_schedule, ("週休一日",))
        self.assertEqual(candidate.preferences.preferred_start_times, ("08:00", "09:30"))
        self.assertEqual(candidate.preferences.service_hours, (4, 8))
        self.assertEqual(candidate, normalize_staff_onboarding_application(json.loads(json.dumps(candidate.canonical_payload()))))

    def test_identity_rules_share_new_and_existing_formats(self):
        for supplied, expected in [
            ("a123456789", "A123456789"), ("a800000000", "A800000000"),
            ("ab12345678", "AB12345678"), (" Ａｂ１２３４５６７８ ", "AB12345678"),
        ]:
            with self.subTest(supplied=supplied):
                self.assertEqual(normalize_staff_profile_changes({"identity_card": supplied})["identity_card"], expected)
        for invalid in ("短測試不是證件", "A1234", "ABCDE_123", "ß12345"):
            with self.assertRaises(StaffProfileValidationError):
                normalize_staff_profile_changes({"identity_card": invalid})

    def test_holiday_required_and_exclusive(self):
        for selected, code in [
            ([], "staff_application_selection_required"),
            (["國定假日必休", "國定假日"], "staff_application_holidays_conflict"),
        ]:
            values = application()
            values["preferences"]["holiday_availability"] = selected
            with self.assertRaises(StaffOnboardingValidationError) as caught:
                normalize_staff_onboarding_application(values)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(caught.exception.field, "preferences.holiday_availability")
        values = application()
        values["preferences"]["holiday_availability"] = ["國定假日必休"]
        self.assertEqual(
            normalize_staff_onboarding_application(values).preferences.holiday_availability, ("國定假日必休",),
        )

    def test_rejects_wrong_day_range_and_numeric_account(self):
        values = application()
        values["preferences"]["min_days"] = 25
        with self.assertRaises(StaffOnboardingValidationError) as caught:
            normalize_staff_onboarding_application(values)
        self.assertEqual(caught.exception.field, "preferences.max_days")
        values = application()
        values["bank"]["account_no"] = 100000
        with self.assertRaises(StaffOnboardingValidationError) as caught:
            normalize_staff_onboarding_application(values)
        self.assertEqual(caught.exception.field, "bank.account_no")

    def test_manual_options_include_new_labels_and_preserve_legacy(self):
        initial = {key: [] for key in RELATION_KEYS}
        initial["holiday_availability"] = [{"value": "年節農曆過年初一"}]
        proposed = {**initial, "holiday_availability": [
            {"value": "年節農曆過年初一"}, {"value": "農曆春節"}, {"value": "國定假日"},
        ]}
        validate_proposed_relations(normalize_relations(initial), normalize_relations(proposed))

    def test_roster_summary_merges_legacy_and_current_labels(self):
        blank = PreferenceTopicFacts()
        holidays = PreferenceTopicFacts((
            "年節農曆過年初一", "農曆春節", "年節農曆過年初二", "年節農曆過年初三", "端午節", "中秋節",
        ))
        facts = StaffCasePreferenceFacts(1, blank, blank, blank, blank, holidays, blank)

        class Repository:
            def fetch(self, staff_id: int) -> StaffCasePreferenceFacts:
                return replace(facts, staff_id=staff_id)

        result = StaffCasePreferenceSummaryQueryApplication(Repository()).get(1)
        assert result is not None
        self.assertEqual(result.holiday_availability.values, ("農曆春節", "端午", "中秋"))
        self.assertEqual(len(facts.holiday_availability.values), 6)

    def test_qualification_read_merges_holiday_values_and_keeps_details(self):
        source = StaffQualificationSourceRecord(
            staff_id=1, staff_name="測試人員", staff_source_version=None, special_skills=(), cooking_skills=(),
            massage_certified=None, certifications=(), care_babies=None, service_regions=(),
            service_time_slots=(), transportation=(), holiday_availability=(
                ("年節農曆過年初一", "上午"), ("年節農曆過年初二", "下午"), ("農曆春節", "上午"),
                ("端午節", None), ("中秋節", None),
            ), weekly_rest=(), baby_types=(), unavailability_source_available=False,
            unavailability_source_reason="source_not_ready", unavailability_blocks=(),
        )
        result = _service_profile(source)
        self.assertEqual(tuple((item.value, item.detail) for item in result.holiday_availability), (
            ("農曆春節", "上午；下午"), ("端午", None), ("中秋", None),
        ))
