import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fan  # noqa: E402

LOUD, QUIET = {"rpm": 5870, "duty": 100}, {"rpm": 2030, "duty": 43}
START = 1_800_000_000


class FanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.kinds = Path(tmp.name), []
        for name, value in (("FAN_DIR", self.dir), ("EVENTS", self.dir / "events")):
            patch = mock.patch.object(fan, name, value)
            patch.start(); self.addCleanup(patch.stop)
        self.recorder = fan.Recorder(lambda: {"cpu_busy": 1, "top": "x 1%"},
                                     lambda kind, at, row, history: self.kinds.append((at - START, kind)))

    def feed(self, first, last, values, cpu=39):
        for second in range(first, last, 5):
            self.recorder.add({"at": START + second, "cpu_c": cpu, **values})

    def rows(self):
        with next(self.dir.glob("*.csv")).open(newline="") as f:
            return list(csv.DictReader(f))

    def test_snapshots_at_start_after_15_minutes_and_at_the_end(self):
        self.feed(0, 100, QUIET)
        self.feed(100, 1200, LOUD)
        self.feed(1200, 1300, QUIET)
        self.feed(1300, 1310, LOUD)
        self.assertEqual(self.kinds, [(100, "laut"), (1000, "anhaltend"), (1200, "leise"), (1300, "laut")])

    def test_short_burst_shows_in_the_minute(self):
        self.feed(0, 20, QUIET); self.feed(20, 30, LOUD, cpu=81); self.feed(30, 65, QUIET)
        rows = self.rows()
        self.assertEqual((len(rows), rows[0]["rpm"], rows[0]["rpm_max"], rows[0]["duty_max"], rows[0]["cpu_max"]),
                         (1, "2030", "5870", "100", "81"))

    def test_unreadable_still_logs_the_rest(self):
        self.feed(0, 65, {"error": "weg"})
        self.assertEqual((self.rows()[0]["rpm"], self.rows()[0]["cpu_c"], self.kinds), ("", "39", []))

    def test_snapshot_file(self):
        with mock.patch.object(fan, "output", lambda *command: f"<{command[0]}>"):
            fan.snapshot("laut", 1_800_000_000, {"rpm": 5870}, [{"at": 1_800_000_000, "cpu_c": 40, **LOUD}])
        text = next((self.dir / "events").glob("*-laut.txt")).read_text()
        self.assertIn("rpm: 5870", text); self.assertIn("<ps>", text); self.assertIn("5870 U/min  100 %", text)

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
