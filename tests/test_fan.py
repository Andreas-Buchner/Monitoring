import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fan  # noqa: E402

LOUD, QUIET, STOPPED = {"rpm": 5870, "duty": 100}, {"rpm": 2030, "duty": 43}, {"rpm": 0, "duty": 43}


def system(cpu=39, busy=1):
    return lambda: {"cpu_c": cpu, "nvme_c": 30, "cpu_busy": busy, "load1": 0.1, "top": "x 1%"}


class FanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("FAN_DIR", Path(tmp.name)), ("STATE", Path(tmp.name) / "state.json")):
            patch = mock.patch.object(fan, name, value)
            patch.start(); self.addCleanup(patch.stop)

    def minutes(self, first, last, values, sys_=system()):
        def read():
            if isinstance(values, Exception):
                raise values
            return dict(values)
        return [fan.check(1_800_000_000 + m * 60, read, sys_) for m in range(first, last + 1)]

    def test_flat_out_without_load_alarms_after_15_minutes_and_ends(self):
        result = self.minutes(0, 16, LOUD)
        self.assertEqual(result[:15], [None] * 15)
        self.assertIn("seit 15 min ohne Last auf Anschlag", result[15])
        self.assertEqual(self.minutes(17, 18, QUIET), [None, None])
        self.assertEqual(self.minutes(19, 25, LOUD), [None] * 7)

    def test_flat_out_under_load_or_hot_is_fine(self):
        self.assertEqual(set(self.minutes(0, 30, LOUD, system(cpu=80, busy=100))), {None})
        self.assertEqual(set(self.minutes(31, 60, LOUD, system(cpu=70, busy=2))), {None})

    def test_gap_starts_again(self):
        self.minutes(0, 10, LOUD)
        self.assertEqual(set(self.minutes(30, 40, LOUD)), {None})

    def test_standing_fan(self):
        self.assertEqual(self.minutes(0, 0, STOPPED), [None])
        self.assertIn("steht", self.minutes(1, 1, STOPPED, system(cpu=65))[0])

    def test_unreadable_is_logged_and_alarms_late(self):
        result = self.minutes(0, 15, RuntimeError("weg"))
        self.assertEqual(result[:15], [None] * 15)
        self.assertIn("nicht lesbar (weg)", result[15])
        with next(fan.FAN_DIR.glob("*.csv")).open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual((len(rows), rows[0]["rpm"], rows[0]["cpu_c"]), (16, "", "39"))

    def test_parse_top_uses_second_screen(self):
        head = "  PID USER PR NI VIRT RES SHR S %CPU %MEM TIME+ COMMAND\n"
        out = ("top - 1\n%Cpu(s): 90.0 us, 0.0 sy, 0.0 ni, 10.0 id, 0.0 wa\n\n" + head +
               "top - 2\n%Cpu(s): 25.0 us, 0.0 sy, 0.0 ni, 75.0 id, 0.0 wa\n\n" + head +
               "1 a 20 0 1 1 1 R 200.0 0.1 0:01 cargo build\n2 a 20 0 1 1 1 R 9.0 0.1 0:01 top\n")
        self.assertEqual(fan.parse_top(out, 8), (25, "cargo build 25%"))

    def test_rpm(self):
        self.assertEqual((fan.rpm(115), fan.rpm(0xFFFF)), (5869, 0))


if __name__ == "__main__":
    unittest.main()
