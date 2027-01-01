import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import titan_core


class CoreQuotaTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_database = titan_core.DATABASE
        self.old_access = titan_core.ACCESS_SECONDS
        self.old_rest = titan_core.REST_SECONDS
        titan_core.DATABASE = Path(self.tempdir.name) / "quota.sqlite3"
        titan_core.ACCESS_SECONDS = 2
        titan_core.REST_SECONDS = 3
        titan_core.initialize_db()

    def tearDown(self):
        titan_core.DATABASE = self.old_database
        titan_core.ACCESS_SECONDS = self.old_access
        titan_core.REST_SECONDS = self.old_rest
        self.tempdir.cleanup()

    def test_usage_accumulates_and_cooldown_resets(self):
        with mock.patch.object(titan_core.time, "time", return_value=1000):
            session = titan_core.create_session("quota-user", "cyber-rider")
        with mock.patch.object(titan_core.time, "time", return_value=1001):
            stopped = titan_core.stop_session("quota-user", session["id"])
        self.assertEqual(stopped["status"], "stopped")

        with mock.patch.object(titan_core.time, "time", return_value=1002):
            session = titan_core.create_session("quota-user", "cyber-rider")
        with mock.patch.object(titan_core.time, "time", return_value=1003):
            with titan_core.connect_db() as db:
                account = titan_core.account_view(db, "quota-user", 1003)
        self.assertFalse(account["can_start"])
        self.assertEqual(account["used_seconds"], 2)
        self.assertEqual(account["rest_remaining_seconds"], 3)

        with titan_core.connect_db() as db:
            recovered = titan_core.account_view(db, "quota-user", 1006)
        self.assertTrue(recovered["can_start"])
        self.assertEqual(recovered["remaining_seconds"], 2)
        self.assertEqual(session["status"], "active")

    def test_only_one_active_test_record_per_account(self):
        with mock.patch.object(titan_core.time, "time", return_value=2000):
            titan_core.create_session("one-session", "cyber-rider")
            with self.assertRaises(titan_core.APIError) as error:
                titan_core.create_session("one-session", "cyber-rider")
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.code, "active_session_exists")

    def test_catalog_includes_pubg_mobile_but_cannot_launch(self):
        pubg = next(game for game in titan_core.GAMES if game["id"] == "pubg-mobile")
        self.assertEqual(pubg["title"], "PUBG MOBILE")
        self.assertFalse(pubg["launchable"])
        self.assertIn("APK", pubg["note"])

    def test_pci_gpu_detection_does_not_invent_model_or_telemetry(self):
        device = Path(self.tempdir.name) / "0000:01:00.0"
        device.mkdir()
        (device / "class").write_text("0x030000", encoding="ascii")
        (device / "vendor").write_text("0x10de", encoding="ascii")
        (device / "device").write_text("0x2684", encoding="ascii")
        with (
            mock.patch.object(Path, "is_dir", return_value=True),
            mock.patch.object(Path, "iterdir", return_value=[device]),
        ):
            detected = titan_core.detect_pci_gpus()
        self.assertEqual(detected[0]["name"], "NVIDIA PCI display device (10de:2684)")
        self.assertIsNone(detected[0]["memory_total_mb"])
        self.assertIsNone(detected[0]["utilization_percent"])


class CoreHttpTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_database = titan_core.DATABASE
        titan_core.DATABASE = Path(self.tempdir.name) / "http.sqlite3"
        titan_core.initialize_db()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), titan_core.TitanHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        titan_core.DATABASE = self.old_database
        self.tempdir.cleanup()

    def request_json(self, path, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def test_api_exposes_status_catalog_and_zero_cost_plan(self):
        status, core = self.request_json("/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(core["game_execution"])
        self.assertFalse(core["remote_streaming"])
        self.assertEqual(core["plans"]["PREMIUM"]["price"], 0)

        status, games = self.request_json("/api/games")
        self.assertEqual(status, 200)
        self.assertIn("PUBG MOBILE", [game["title"] for game in games["games"]])
        self.assertTrue(all(not game["launchable"] for game in games["games"]))

        status, plan = self.request_json(
            "/api/plan",
            "POST",
            {"user_id": "http-user", "plan": "PREMIUM"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(plan["billing"], "none")
        self.assertEqual(plan["plan"], "PREMIUM")

    def test_session_routes_create_list_and_stop_record_only(self):
        status, created = self.request_json(
            "/api/sessions",
            "POST",
            {"user_id": "session-user", "game_id": "cyber-rider"},
        )
        self.assertEqual(status, 201)
        self.assertFalse(created["game_started"])
        self.assertFalse(created["stream_started"])

        status, active = self.request_json("/api/sessions?user_id=session-user")
        self.assertEqual(status, 200)
        self.assertEqual(active["sessions"][0]["id"], created["id"])

        status, stopped = self.request_json(
            f"/api/sessions/{created['id']}?user_id=session-user",
            "DELETE",
        )
        self.assertEqual(status, 200)
        self.assertEqual(stopped["status"], "stopped")

    def test_invalid_identity_and_unknown_game_are_rejected(self):
        status, response = self.request_json(
            "/api/sessions",
            "POST",
            {"user_id": "../bad", "game_id": "cyber-rider"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(response["error"], "invalid_user_id")
        status, response = self.request_json(
            "/api/sessions",
            "POST",
            {"user_id": "valid-user", "game_id": "unlicensed-game"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(response["error"], "unknown_game")

    def test_server_only_serves_public_web_files(self):
        status, _ = self.request_json("/titan_core.py")
        self.assertEqual(status, 404)

    def test_html_loads_titan_app_without_legacy_script(self):
        html = (titan_core.ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script src="titan-app.js"></script>', html)
        self.assertNotIn('<script src="app.js"></script>', html)


if __name__ == "__main__":
    unittest.main()
