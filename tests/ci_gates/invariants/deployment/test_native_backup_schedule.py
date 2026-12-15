from pathlib import Path
import tempfile
import unittest

from deploy.linux.backup_schedule import set_timer_override


class ScheduleTests(unittest.TestCase):
    def test_apply_then_reject_bad_time_without_touching_saved_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "timer.d"
            output = set_timer_override(folder, "02:30")
            expected = b"[Timer]\nOnCalendar=\nOnCalendar=*-*-* 02:30:00 Asia/Taipei\n"
            self.assertEqual(output.read_bytes(), expected)
            self.assertEqual(output.stat().st_mode & 0o777, 0o644)
            for invalid in ("24:00", "01:60", "1:30", "02:30\nOnCalendar=daily"):
                with self.assertRaises(ValueError):
                    set_timer_override(folder, invalid)
                self.assertEqual(output.read_bytes(), expected)
            self.assertEqual(list(folder.iterdir()), [output])

    def test_target_symlink_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            private = folder / "sentinel"
            private.write_bytes(b"unchanged")
            (folder / "10-schedule.conf").symlink_to(private)
            with self.assertRaises(PermissionError):
                set_timer_override(folder, "03:15")
            self.assertEqual(private.read_bytes(), b"unchanged")
