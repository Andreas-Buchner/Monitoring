import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fan  # noqa: E402

LOUD, QUIET = {"rpm": 5870, "duty": 100}, {"rpm": 2030, "duty": 43}


class FanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.kinds = Path(tmp.name), []
        for name, value in (("FAN_DIR", self.dir), ("STATE", self.dir / "state.json"), ("EVENTS", self.dir / "events")):
            patch = mock.patch.object(fan, name, value)
            patch.start(); self.addCleanup(patch.stop)

    def minutes(self, first, last, values):
        def read():
            if isinstance(values, Exception):
                raise values
            return dict(values)
        for m in range(first, last + 1):
            fan.record(1_800_000_000 + m * 60, read, lambda: {"cpu_c": 39, "cpu_busy": 1, "top": "x 1%"},
                       lambda kind, now, row: self.kinds.append((m, kind)))

    def test_snapshots_at_start_after_15_minutes_and_at_the_end(self):
        self.minutes(0, 4, QUIET)
        self.minutes(5, 40, LOUD)
        self.minutes(41, 45, QUIET)
        self.minutes(46, 47, LOUD)
        self.assertEqual(self.kinds, [(5, "laut"), (20, "anhaltend"), (41, "leise"), (46, "laut")])

    def test_unreadable_still_logs_the_rest(self):
        self.minutes(0, 2, RuntimeError("weg"))
        with next(self.dir.glob("*.csv")).open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual((len(rows), rows[0]["rpm"], rows[0]["cpu_c"], self.kinds), (3, "", "39", []))

    def test_snapshot_file(self):
        with mock.patch.object(fan, "output", lambda *command: f"<{command[0]}>"):
            fan.snapshot("laut", 1_800_000_000, {"rpm": 5870})
        text = next((self.dir / "events").glob("*-laut.txt")).read_text()
        self.assertIn("rpm: 5870", text); self.assertIn("<ps>", text)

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
