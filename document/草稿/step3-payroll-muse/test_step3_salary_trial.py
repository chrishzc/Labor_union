"""第三步薪資試算合成自測：只用本檔合成資料，不連任何外部系統。"""

import unittest
from datetime import date, timedelta
from decimal import Decimal

from step3_salary_trial import (
    FullCaseData,
    FullCaseDataError,
    Holiday,
    InquiryMode,
    RateSlice,
    SegmentData,
    SegmentDataError,
    ServiceDay,
    TrialInputError,
    calculate_trial,
    prepare_inquiry,
    preview_estimate,
    resolve_trial_input,
    send_inquiry,
)

START = date(2026, 1, 5)
DATES = tuple(START + timedelta(days=i) for i in range(5))


def flat_day(day_date, hours=8, rate=320):
    return ServiceDay(day_date, (RateSlice(hours, rate),))


def flat_days(dates, hours=8, rate=320):
    return tuple(flat_day(d, hours, rate) for d in dates)


def applicable_holiday(day_date):
    return Holiday(day_date, enabled=True, applicable_to_case=True)


class SalaryTrialTests(unittest.TestCase):
    def test_full_case_estimate_matches_synthetic_example(self):
        prepared = prepare_inquiry(
            InquiryMode.FULL_CASE,
            full_case=FullCaseData(flat_days(DATES), Decimal("500")),
            holidays=(applicable_holiday(DATES[2]),),
        )
        result = prepared.trial_result
        self.assertEqual(result.base_salary, Decimal("12800"))
        self.assertEqual(result.holiday_bonus, Decimal("2560"))
        self.assertEqual(result.floor_fee, Decimal("500"))
        self.assertEqual(result.total_estimate, Decimal("15860"))
        self.assertEqual(result.responsible_day_count, 5)
        self.assertEqual(result.responsible_hours, Decimal("40"))
        self.assertEqual(result.holiday_bonus_dates, (DATES[2],))

    def test_two_caregivers_asked_full_case_each_get_full_estimate(self):
        full_case = FullCaseData(flat_days(DATES), Decimal("500"))
        holidays = (applicable_holiday(DATES[0]),)
        totals = [
            preview_estimate(
                prepare_inquiry(
                    InquiryMode.FULL_CASE,
                    full_case=full_case,
                    holidays=holidays,
                    caregiver_id=cid,
                )
            )
            for cid in ("caregiver-a", "caregiver-b")
        ]
        self.assertEqual(totals, [Decimal("15860"), Decimal("15860")])

    def test_candidate_count_does_not_decide_mode(self):
        # 只有一位候選人時，明示分段模式仍用分段，不因人數改用全案。
        prepared = prepare_inquiry(
            InquiryMode.SAVED_SEGMENT,
            segment=SegmentData(
                "caregiver-a", flat_days(DATES[:3]), Decimal("300"), 3
            ),
            holidays=(applicable_holiday(DATES[1]),),
        )
        self.assertEqual(prepared.trial_result.total_estimate, Decimal("10540"))

    def test_split_segments_and_holiday_swap_keeps_total(self):
        seg_a = SegmentData("caregiver-a", flat_days(DATES[:3]), Decimal("300"), 3)
        seg_b = SegmentData("caregiver-b", flat_days(DATES[3:]), Decimal("200"), 2)

        holiday_in_a = (applicable_holiday(DATES[1]),)
        a1 = prepare_inquiry(
            InquiryMode.SAVED_SEGMENT, segment=seg_a, holidays=holiday_in_a
        ).trial_result
        b1 = prepare_inquiry(
            InquiryMode.SAVED_SEGMENT, segment=seg_b, holidays=holiday_in_a
        ).trial_result
        self.assertEqual(a1.total_estimate, Decimal("10540"))
        self.assertEqual(b1.total_estimate, Decimal("5320"))
        self.assertEqual(a1.total_estimate + b1.total_estimate, Decimal("15860"))

        holiday_in_b = (applicable_holiday(DATES[4]),)
        a2 = prepare_inquiry(
            InquiryMode.SAVED_SEGMENT, segment=seg_a, holidays=holiday_in_b
        ).trial_result
        b2 = prepare_inquiry(
            InquiryMode.SAVED_SEGMENT, segment=seg_b, holidays=holiday_in_b
        ).trial_result
        self.assertEqual(a2.total_estimate, Decimal("7980"))
        self.assertEqual(b2.total_estimate, Decimal("7880"))
        self.assertEqual(a2.total_estimate + b2.total_estimate, Decimal("15860"))
        self.assertEqual(a2.base_salary, a1.base_salary)
        self.assertEqual(b2.base_salary, b1.base_salary)

    def test_inapplicable_or_disabled_holiday_adds_no_bonus(self):
        full_case = FullCaseData(flat_days(DATES), Decimal("500"))
        cases = {
            "not_applicable": Holiday(
                DATES[2], enabled=True, applicable_to_case=False
            ),
            "disabled": Holiday(
                DATES[2], enabled=False, applicable_to_case=True
            ),
            "not_a_responsible_date": applicable_holiday(date(2026, 2, 1)),
        }
        for name, holiday in cases.items():
            with self.subTest(name=name):
                result = prepare_inquiry(
                    InquiryMode.FULL_CASE,
                    full_case=full_case,
                    holidays=(holiday,),
                ).trial_result
                self.assertEqual(result.holiday_bonus, Decimal("0"))
                self.assertEqual(result.total_estimate, Decimal("13300"))

    def test_cross_tier_holiday_bonus_uses_corresponding_rate(self):
        # 假日在低費率日：加成只用該日費率，不用後段高費率。
        days = (
            flat_day(DATES[0], 8, 300),
            flat_day(DATES[1], 8, 300),
            flat_day(DATES[2], 8, 400),
        )
        result = prepare_inquiry(
            InquiryMode.FULL_CASE,
            full_case=FullCaseData(days, Decimal("0")),
            holidays=(applicable_holiday(DATES[0]),),
        ).trial_result
        self.assertEqual(result.base_salary, Decimal("8000"))
        self.assertEqual(result.holiday_bonus, Decimal("2400"))
        self.assertEqual(result.total_estimate, Decimal("10400"))

    def test_holiday_day_spanning_tier_boundary(self):
        # 假日當天跨級距：加成逐切片對應，不重置級距。
        spanning = ServiceDay(
            DATES[0], (RateSlice(4, 320), RateSlice(4, 360))
        )
        days = (spanning, flat_day(DATES[1], 8, 360))
        result = prepare_inquiry(
            InquiryMode.FULL_CASE,
            full_case=FullCaseData(days, Decimal("100")),
            holidays=(applicable_holiday(DATES[0]),),
        ).trial_result
        self.assertEqual(result.base_salary, Decimal("5600"))
        self.assertEqual(result.holiday_bonus, Decimal("2720"))
        self.assertEqual(result.total_estimate, Decimal("8420"))

    def test_floor_fee_is_not_doubled_by_holiday(self):
        result = prepare_inquiry(
            InquiryMode.FULL_CASE,
            full_case=FullCaseData(flat_days(DATES[:1]), Decimal("500")),
            holidays=(applicable_holiday(DATES[0]),),
        ).trial_result
        self.assertEqual(result.base_salary, Decimal("2560"))
        self.assertEqual(result.holiday_bonus, Decimal("2560"))
        self.assertEqual(result.total_estimate, Decimal("5620"))

    def test_missing_segment_is_rejected_without_fallback(self):
        full_case = FullCaseData(flat_days(DATES), Decimal("500"))
        with self.assertRaises(SegmentDataError):
            resolve_trial_input(
                InquiryMode.SAVED_SEGMENT, full_case=full_case, segment=None
            )

    def test_inconsistent_segment_is_rejected(self):
        full_case = FullCaseData(flat_days(DATES), Decimal("500"))
        bad_segments = {
            "missing_floor_share": SegmentData(
                "caregiver-a", flat_days(DATES[:3]), None, 3
            ),
            "missing_days": SegmentData(
                "caregiver-a", None, Decimal("300"), 3
            ),
            "empty_days": SegmentData("caregiver-a", (), Decimal("300"), 0),
            "declared_count_mismatch": SegmentData(
                "caregiver-a", flat_days(DATES[:3]), Decimal("300"), 2
            ),
            "duplicate_dates": SegmentData(
                "caregiver-a",
                (flat_day(DATES[0]), flat_day(DATES[0])),
                Decimal("300"),
                2,
            ),
            "date_outside_full_case": SegmentData(
                "caregiver-a",
                (flat_day(date(2026, 3, 2)),),
                Decimal("300"),
                1,
            ),
            "missing_caregiver": SegmentData(
                None, flat_days(DATES[:3]), Decimal("300"), 3
            ),
        }
        for name, segment in bad_segments.items():
            with self.subTest(name=name):
                with self.assertRaises(SegmentDataError):
                    resolve_trial_input(
                        InquiryMode.SAVED_SEGMENT,
                        full_case=full_case,
                        segment=segment,
                    )

    def test_segment_caregiver_mismatch_is_rejected(self):
        with self.assertRaises(SegmentDataError):
            resolve_trial_input(
                InquiryMode.SAVED_SEGMENT,
                segment=SegmentData(
                    "caregiver-a", flat_days(DATES[:3]), Decimal("300"), 3
                ),
                caregiver_id="caregiver-b",
            )

    def test_missing_full_case_data_is_rejected(self):
        with self.assertRaises(FullCaseDataError):
            resolve_trial_input(InquiryMode.FULL_CASE, full_case=None)
        with self.assertRaises(FullCaseDataError):
            resolve_trial_input(
                InquiryMode.FULL_CASE,
                full_case=FullCaseData(flat_days(DATES), None),
            )
        with self.assertRaises(FullCaseDataError):
            resolve_trial_input(
                InquiryMode.FULL_CASE,
                full_case=FullCaseData((), Decimal("500")),
            )

    def test_preview_and_send_consume_same_prepared_inquiry(self):
        prepared = prepare_inquiry(
            InquiryMode.SAVED_SEGMENT,
            segment=SegmentData(
                "caregiver-a", flat_days(DATES[:3]), Decimal("300"), 3
            ),
            holidays=(applicable_holiday(DATES[1]),),
        )
        sent = []

        def fake_sender(item):
            sent.append(item)
            return item.trial_result.total_estimate

        preview_total = preview_estimate(prepared)
        sent_total = send_inquiry(prepared, fake_sender)
        self.assertEqual(preview_total, Decimal("10540"))
        self.assertEqual(sent_total, preview_total)
        self.assertEqual(len(sent), 1)
        self.assertIs(sent[0], prepared)
        self.assertIs(sent[0].trial_input, prepared.trial_input)
        self.assertIs(sent[0].trial_result, prepared.trial_result)

    def test_prepare_is_deterministic(self):
        kwargs = dict(
            full_case=FullCaseData(flat_days(DATES), Decimal("500")),
            holidays=(applicable_holiday(DATES[3]),),
        )
        first = prepare_inquiry(InquiryMode.FULL_CASE, **kwargs)
        second = prepare_inquiry(InquiryMode.FULL_CASE, **kwargs)
        self.assertEqual(first.trial_result, second.trial_result)
        self.assertEqual(
            calculate_trial(first.trial_input), first.trial_result
        )

    def test_invalid_rate_slices_are_rejected(self):
        with self.assertRaises(TrialInputError):
            ServiceDay(DATES[0], ())
        with self.assertRaises(TrialInputError):
            RateSlice(0, 320)
        with self.assertRaises(TrialInputError):
            RateSlice(8, -1)
        with self.assertRaises(TrialInputError):
            RateSlice(8.0, 320)

    def test_conflicting_holiday_flags_are_rejected(self):
        with self.assertRaises(TrialInputError):
            prepare_inquiry(
                InquiryMode.FULL_CASE,
                full_case=FullCaseData(flat_days(DATES), Decimal("500")),
                holidays=(
                    Holiday(DATES[0], enabled=True, applicable_to_case=True),
                    Holiday(DATES[0], enabled=False, applicable_to_case=True),
                ),
            )


if __name__ == "__main__":
    unittest.main()
