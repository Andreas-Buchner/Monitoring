import http.server
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watchdog  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_GET(self):
        code = {"/ok": 200, "/missing": 404, "/boom": 502}.get(self.path, 200)
        self.send_response(code); self.end_headers(); self.wfile.write(b"x")

    def do_POST(self):
        Handler.requests.append((self.path, self.rfile.read(int(self.headers.get("Content-Length", 0)))))
        self.send_response(200); self.end_headers()

    def log_message(self, *args):
        pass


class WatchdogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_http_status_rules(self):
        self.assertIsNone(watchdog.check_http(self.url("/ok"), {200}))
        self.assertIn("404", watchdog.check_http(self.url("/missing"), {200}))
        self.assertIsNone(watchdog.check_http(self.url("/missing"), "<500"))   # "any answer" for apps without /health
        self.assertIn("502", watchdog.check_http(self.url("/boom"), "<500"))   # Cloudflare's origin-down answer
        self.assertIn("nicht erreichbar", watchdog.check_http("http://127.0.0.1:9/", {200}))

    def test_tcp(self):
        self.assertIsNone(watchdog.check_tcp(self.port))
        self.assertIn("nimmt keine Verbindung", watchdog.check_tcp(9))

    def test_codex_daemon_is_restarted_once(self):
        with tempfile.TemporaryDirectory() as d:
            state, codex = Path(d) / "status", Path(d) / "codex"
            codex.write_text(f'#!/bin/sh\necho "{{\\"status\\":\\"$(cat {state})\\"}}"\n'); codex.chmod(0o755)
            restarts = []
            state.write_text("running")
            self.assertIsNone(watchdog.check_codex(codex, lambda: restarts.append(1)))
            self.assertEqual(restarts, [])
            state.write_text("stopped")                       # crashed, a restart brings it back
            with mock.patch("sys.stdout"):
                self.assertIsNone(watchdog.check_codex(codex, lambda: (restarts.append(1), state.write_text("running"))))
            self.assertEqual(restarts, [1])
            state.write_text("stopped")                       # restart does not help -> failure
            self.assertIn("Neustart half nicht", watchdog.check_codex(codex, lambda: restarts.append(1)))
            self.assertIn("fehlt", watchdog.check_codex(Path(d) / "nope"))

    def test_thresholds(self):
        self.assertIsNone(watchdog.check_disk("/", 101))
        self.assertIn("voll", watchdog.check_disk("/", 0.0001))
        self.assertIsNone(watchdog.check_mem(0))
        self.assertIn("Arbeitsspeicher", watchdog.check_mem(101))
        self.assertIn("°C", watchdog.check_temp(-1) or "°C")

    def test_media_folder(self):
        self.assertIsNone(watchdog.check_media(str(Path(__file__).resolve().parent)))          # exists, not empty
        self.assertIn("nicht lesbar", watchdog.check_media("/nonexistent/medien"))
        with tempfile.TemporaryDirectory() as empty:
            self.assertIn("leer", watchdog.check_media(empty))

    def test_maintenance_flag_skips_a_group_and_expires(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(watchdog, "MAINT_DIR", Path(d)):
                self.assertFalse(watchdog.in_maintenance("x"))
                (Path(d) / "x").touch()
                self.assertTrue(watchdog.in_maintenance("x"))
                self.assertFalse(watchdog.in_maintenance("x", now=time.time() + 13 * 3600))   # forgotten flag expires

    def test_a_crashing_test_is_a_failure(self):
        with mock.patch.dict(watchdog.CHECKS, {"tcp": lambda port: 1 / 0}):
            self.assertIn("abgestürzt", watchdog.run_test(("tcp", 1)))

    def test_alert_only_after_two_failures_in_a_row(self):
        self.assertEqual(watchdog.decide([], 5), ("ok", 0))
        self.assertEqual(watchdog.decide(["x"], 0), ("wait", 1))
        self.assertEqual(watchdog.decide(["x"], 1), ("fail", 2))
        self.assertEqual(watchdog.decide(["x"], 7), ("fail", 8))

    def harness(self, groups, host="homeboy", online=True, peer=({}, None), urls=None):
        """Run watchdog.run() with fake groups, network and partner; returns (sent pings, state, run)."""
        sent, state = [], {}
        urls = urls or {**{k: f"https://hc.example/{k}" for k in groups}, "online": "https://hc.example/online",
                        "reach-homebigboy": "https://hc.example/reach-homebigboy",
                        "reach-homeboy": "https://hc.example/reach-homeboy"}
        net = {"online": online, "peer": peer}
        patches = [mock.patch.object(watchdog, "GROUPS", groups), mock.patch.object(watchdog, "HOST", host),
                   mock.patch.object(watchdog, "internet_ok", lambda: net["online"]),
                   mock.patch.object(watchdog, "read_peer", lambda h: net["peer"]),
                   mock.patch.object(watchdog, "in_maintenance", lambda key, now=None: False),
                   mock.patch.object(watchdog, "load", lambda path: urls if path == watchdog.CHECKS_FILE else dict(state)),
                   mock.patch.object(watchdog, "ping", lambda url, body=None: sent.append((url, body))),
                   mock.patch.object(Path, "write_text", lambda self, text: state.update(json.loads(text)))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        def run(now=1_000_000):
            sent.clear()
            watchdog.run(now=now)
            return sorted(sent)
        return net, state, run

    def test_run_pings_success_or_fail_with_reasons(self):
        net, state, run = self.harness({"a": ("A", []), "b": ("B", [("tcp", 9)])})
        sent = run()
        self.assertIn(("https://hc.example/a", None), sent)
        self.assertIn(("https://hc.example/online", None), sent)            # heartbeat of the home network
        self.assertFalse([u for u, _ in sent if "/b" in u])                  # b failed once: quiet
        sent = run()
        fail = [(u, b) for u, b in sent if u == "https://hc.example/b/fail"]  # failed twice: alert with reason
        self.assertEqual(len(fail), 1)
        self.assertIn("Port 9", fail[0][1])

    def test_without_internet_nothing_is_pinged_and_public_urls_rest(self):
        groups = {"a": ("A", [("public", "http://127.0.0.1:9/", {200})])}
        net, state, run = self.harness(groups, online=False)
        self.assertEqual(run(now=1000), [])
        self.assertEqual(run(now=1060), [])
        self.assertEqual(state["a"], 0)                                      # the dead public URL did not count
        net["online"] = True
        self.assertIn(("https://hc.example/a", None), run(now=1120))        # back, tunnel still settling: not judged
        run(now=1180)
        sent = run(now=1120 + watchdog.NET_SETTLE)                          # settled: now it counts (1st failure)
        self.assertFalse([u for u, _ in sent if u.startswith("https://hc.example/a")])
        self.assertIn("https://hc.example/a/fail", [u for u, _ in run(now=1180 + watchdog.NET_SETTLE)])

    def test_all_public_urls_down_is_one_tunnel_alarm(self):
        dead = ("public", "http://127.0.0.1:9/", {200})
        groups = {"a": ("A", [dead]), "b": ("B", [dead]), "homeboy": ("Homeboy", [])}
        net, state, run = self.harness(groups)
        run()
        sent = dict(run())
        self.assertIn("https://hc.example/a", sent)                          # the apps stay quiet
        self.assertIn("https://hc.example/b", sent)
        self.assertIn("Tunnel", sent["https://hc.example/homeboy/fail"])     # one alarm for the cause
        self.assertTrue(state["tunnel_down"])

    def test_one_public_url_down_is_that_apps_alarm(self):
        groups = {"a": ("A", [("public", "http://127.0.0.1:9/", {200})]),
                  "b": ("B", [("public", f"http://127.0.0.1:{self.port}/ok", {200})]), "homeboy": ("Homeboy", [])}
        net, state, run = self.harness(groups)
        run()
        urls = [u for u, _ in run()]
        self.assertIn("https://hc.example/a/fail", urls)
        self.assertIn("https://hc.example/homeboy", urls)

    def test_other_host_unreachable_alarms_after_ten_minutes(self):
        net, state, run = self.harness({"homeboy": ("Homeboy", [])}, peer=(None, "homebigboy nicht erreichbar"))
        for minute in range(watchdog.PEER_FAILS - 1):
            self.assertNotIn("https://hc.example/reach-homebigboy/fail", [u for u, _ in run(now=10_000 + 60 * minute)])
        sent = dict(run(now=10_000 + 60 * watchdog.PEER_FAILS))
        self.assertIn("nicht erreichbar", sent["https://hc.example/reach-homebigboy/fail"])
        net["peer"] = ({}, None)
        self.assertIn("https://hc.example/reach-homebigboy", dict(run(now=20_000)))

    def test_inky_may_be_gone_ten_minutes(self):
        net, state, run = self.harness({"inky": ("inky", [("tcp", 9)])})
        for minute in range(watchdog.GROUP_FAILS["inky"] - 1):
            self.assertNotIn("https://hc.example/inky/fail", [u for u, _ in run(now=10_000 + 60 * minute)])
        self.assertIn("https://hc.example/inky/fail", [u for u, _ in run(now=20_000)])

    def test_thinkcentre_skips_its_public_url_while_the_pi_is_gone(self):
        groups = {"fizalpin": ("FIZ Alpin 27", [("public", "http://127.0.0.1:9/", {200})])}
        net, state, run = self.harness(groups, host="homebigboy", peer=(None, "homeboy nicht erreichbar"))
        run(); sent = run()
        self.assertIn(("https://hc.example/fizalpin", None), sent)          # not judged, the Pi alarm covers it
        net["peer"] = ({"tunnel_down": True}, None)
        run(); self.assertIn(("https://hc.example/fizalpin", None), run())  # Pi reports its tunnel down: same
        net["peer"] = ({}, None)
        run(); self.assertIn("https://hc.example/fizalpin/fail", [u for u, _ in run()])

    def test_ping_without_a_configured_check_is_harmless(self):
        with mock.patch.object(watchdog, "load", lambda path: {}):
            self.assertEqual(watchdog.main(["ping", "backup-nope"]), 0)



class SmartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(watchdog, "SMART_DIR", Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def disk(reallocated=0, passed=True, celsius=40):
        return lambda device: {"smart_status": {"passed": passed}, "temperature": {"current": celsius},
                               "ata_smart_attributes": {"table": [
                                   {"id": 5, "name": "Reallocated_Sector_Ct", "value": 100, "thresh": 50,
                                    "raw": {"value": reallocated}}]}}

    def test_healthy_disk_and_hourly_cache(self):
        self.assertIsNone(watchdog.check_smart("/dev/x", "SSD", 60, now=1000, reader=self.disk()))
        # within the hour the disk is not read again
        self.assertIsNone(watchdog.check_smart("/dev/x", "SSD", 60, now=2000, reader=self.disk(passed=False)))

    def test_growing_counter_alarms_once(self):
        watchdog.check_smart("/dev/x", "SSD", 60, now=0, reader=self.disk(0))
        msg = watchdog.check_smart("/dev/x", "SSD", 60, now=4000, reader=self.disk(3))
        self.assertIn("von 0 auf 3", msg)
        self.assertIsNone(watchdog.check_smart("/dev/x", "SSD", 60, now=8000, reader=self.disk(3)))

    def test_failing_hot_unreadable_and_asleep(self):
        self.assertIn("ausfällt", watchdog.check_smart("/dev/a", "SSD", 60, now=0, reader=self.disk(passed=False)))
        self.assertIn("70 °C", watchdog.check_smart("/dev/b", "SSD", 60, now=0, reader=self.disk(celsius=70)))

        def broken(device):
            raise RuntimeError("weg")
        self.assertIn("nicht lesbar", watchdog.check_smart("/dev/c", "SSD", 60, now=0, reader=broken))
        self.assertIsNone(watchdog.check_smart("/dev/d", "HDD", 60, now=0, reader=lambda d: None))

    def test_nvme_health_log(self):
        nvme = lambda errors=0, warn=0, used=2: (lambda d: {"smart_status": {"passed": True}, "temperature": {"current": 40},
            "nvme_smart_health_information_log": {"media_errors": errors, "critical_warning": warn, "percentage_used": used}})
        self.assertIsNone(watchdog.check_smart("/dev/n1", "SSD", 70, now=0, reader=nvme()))
        self.assertIn("Medienfehler", watchdog.check_smart("/dev/n1", "SSD", 70, now=4000, reader=nvme(errors=1)))
        self.assertIn("kritische", watchdog.check_smart("/dev/n2", "SSD", 70, now=0, reader=nvme(warn=1)))
        self.assertIn("abgenutzt", watchdog.check_smart("/dev/n3", "SSD", 70, now=0, reader=nvme(used=95)))

if __name__ == "__main__":
    unittest.main()
