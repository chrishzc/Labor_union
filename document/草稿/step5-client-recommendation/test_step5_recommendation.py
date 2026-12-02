import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from step5_recommendation import (
    Estimate, EstimateInput, NationalHoliday, estimate, line_send_text,
    read_contract_note, save_contract_note, special_leave_text,
)

D = Decimal


class StepFiveReferenceTests(unittest.TestCase):
    def test_standard_example_and_floor_fee_once(self):
        actual = estimate(EstimateInput((D(2400),) * 22, 5, D(500)))
        self.assertEqual(actual, Estimate(D(12500), D(36000), D(4800)))
        self.assertEqual(actual.total, D(53300))

    def test_owner_resolved_waiver_all_payments_zero(self):
        self.assertEqual(estimate(EstimateInput((D(0),) * 22, 0, D(0))), Estimate(D(0), D(0), D(0)))

    def test_no_deposit_does_not_mean_all_installments_are_waived(self):
        self.assertEqual(estimate(EstimateInput((D(2400),) * 22, 0, D(0))), Estimate(D(0), D(36000), D(16800)))

    def test_owner_supplied_mixed_day_prices(self):
        self.assertEqual(estimate(EstimateInput((D(60), D(100), D(200)), 1, D(20))), Estimate(D(80), D(300), D(0)))

    def test_short_period_uses_only_existing_service_days(self):
        self.assertEqual(estimate(EstimateInput((D(60),) * 3, 5, D(20))), Estimate(D(200), D(0), D(0)))

    def test_bad_values_fail_not_zero(self):
        with self.assertRaises(ValueError):
            estimate(EstimateInput((D("NaN"),), 1, D(0)))
        with self.assertRaises(ValueError):
            estimate(EstimateInput((D(100),), -1, D(0)))

    def test_holiday_notice_cross_year_includes_disabled_double_pay(self):
        current_leave = ("原特殊休假",)
        text = special_leave_text(date(2026, 12, 31), date(2027, 1, 2), current_leave, [
            NationalHoliday(date(2027, 1, 1), "元旦", False),
            NationalHoliday(date(2027, 1, 3), "區間外", True),
        ])
        self.assertEqual(text[0], current_leave[0])
        self.assertEqual(len(text), 2)
        self.assertIn("2027-01-01 元旦", text[1])
        self.assertIn("是否服務依雙方議定", text[1])

    def test_edit_clear_and_line_independence(self):
        row = SimpleNamespace(existing_contract_note="A")
        self.assertEqual(read_contract_note(row), "A")
        save_contract_note(row, "B")
        self.assertEqual(row.existing_contract_note, "B")
        self.assertEqual(line_send_text("LINE"), "LINE")
        self.assertEqual(read_contract_note(row), "B")
        save_contract_note(row, "")
        self.assertEqual(read_contract_note(row), "")
