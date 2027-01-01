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
        self.server.allow_guest_auth = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.token = self.guest_token()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        titan_core.DATABASE = self.old_database
        self.tempdir.cleanup()

    def request_json(self, path, method="GET", body=None, token=None, extra_headers=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        auth_token = self.token if token is None and hasattr(self, "token") else token
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        headers.update(extra_headers or {})
        request = Request(
            self.base + path,
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def guest_token(self):
        status, response = self.request_json(
            "/api/auth/guest", "POST", {}, token="", extra_headers={}
        )
        self.assertEqual(status, 201)
        return response["token"]

    def test_api_exposes_status_catalog_and_zero_cost_plan(self):
        status, core = self.request_json("/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(core["game_execution"])
        self.assertFalse(core["remote_streaming"])
        self.assertTrue(core["signaling_available"])
        self.assertEqual(core["plans"]["PREMIUM"]["price"], 0)
        self.assertIn("cpu_cores", core["host_resources"])

        status, games = self.request_json("/api/games")
        self.assertEqual(status, 200)
        self.assertIn("PUBG MOBILE", [game["title"] for game in games["games"]])
        self.assertTrue(all(not game["launchable"] for game in games["games"]))

        status, plan = self.request_json(
            "/api/plan",
            "POST",
            {"plan": "PREMIUM"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(plan["billing"], "none")
        self.assertEqual(plan["plan"], "PREMIUM")

    def test_session_routes_create_list_and_stop_record_only(self):
        status, created = self.request_json(
            "/api/sessions",
            "POST",
            {"game_id": "cyber-rider"},
        )
        self.assertEqual(status, 201)
        self.assertFalse(created["game_started"])
        self.assertFalse(created["stream_started"])
        self.assertTrue(created["join_code"])
        self.assertTrue(created["participant_token"])

        status, active = self.request_json("/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(active["sessions"][0]["id"], created["id"])

        status, stopped = self.request_json(
            f"/api/sessions/{created['id']}",
            "DELETE",
        )
        self.assertEqual(status, 200)
        self.assertEqual(stopped["status"], "stopped")

    def test_authentication_and_unknown_game_are_enforced(self):
        status, response = self.request_json(
            "/api/account", token=""
        )
        self.assertEqual(status, 401)
        self.assertEqual(response["error"], "authentication_required")
        status, response = self.request_json(
            "/api/sessions",
            "POST",
            {"game_id": "unlicensed-game"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(response["error"], "unknown_game")

    def test_guest_auth_is_local_policy_and_tokens_use_httponly_cookie(self):
        request = Request(self.base + "/", method="GET")
        with urlopen(request, timeout=3) as response:
            cookie = response.headers.get("Set-Cookie", "")
            self.assertEqual(response.status, 200)
        self.assertIn("TitanAuth=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        status, account = self.request_json(
            "/api/account",
            token="",
            extra_headers={"Cookie": cookie.split(";", 1)[0]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(account["user_id"].startswith("guest-"))
        self.server.allow_guest_auth = False
        status, response = self.request_json(
            "/api/auth/guest", "POST", {}, token=""
        )
        self.assertEqual(status, 403)
        self.assertEqual(response["error"], "guest_auth_disabled")

    def test_operator_login_issues_authenticated_token(self):
        with mock.patch.dict(
            titan_core.os.environ,
            {"TITAN_AUTH_USERS": json.dumps({"operator": "long-test-password-123"})},
        ):
            status, response = self.request_json(
                "/api/auth/login",
                "POST",
                {"username": "operator", "password": "long-test-password-123"},
                token="",
            )
        self.assertEqual(status, 200)
        status, identity = self.request_json(
            "/api/auth/me", token=response["token"]
        )
        self.assertEqual(status, 200)
        self.assertEqual(identity["user_id"], "operator")

    def test_account_identity_comes_from_bearer_not_request_parameter(self):
        status, account = self.request_json("/api/account?user_id=attacker")
        self.assertEqual(status, 200)
        self.assertNotEqual(account["user_id"], "attacker")

    def test_signaling_is_isolated_to_authenticated_room_participants(self):
        status, created = self.request_json(
            "/api/sessions", "POST", {"game_id": "cyber-rider"}
        )
        self.assertEqual(status, 201)
        owner_token = created["participant_token"]
        status, other_identity = self.request_json(
            "/api/auth/guest", "POST", {}, token=""
        )
        self.assertEqual(status, 201)
        viewer_auth = other_identity["token"]
        status, joined = self.request_json(
            "/api/stream/join",
            "POST",
            {"join_code": created["join_code"]},
            token=viewer_auth,
        )
        self.assertEqual(status, 200)
        viewer_token = joined["participant_token"]

        status, _ = self.request_json(
            f"/api/sessions/{created['id']}/signals",
            "POST",
            {
                "participant_token": owner_token,
                "type": "offer",
                "payload": {"type": "offer", "sdp": "test-sdp"},
            },
        )
        self.assertEqual(status, 201)
        status, received = self.request_json(
            f"/api/sessions/{created['id']}/signals?after=0",
            token=viewer_auth,
            extra_headers={"X-Participant-Token": viewer_token},
        )
        self.assertEqual(status, 200)
        self.assertEqual(received["signals"][0]["type"], "offer")
        status, response = self.request_json(
            f"/api/sessions/{created['id']}/signals?after=0",
            token=viewer_auth,
            extra_headers={"X-Participant-Token": owner_token},
        )
        self.assertEqual(status, 403)
        self.assertEqual(response["error"], "not_a_participant")

        status, _ = self.request_json(
            f"/api/sessions/{created['id']}/signals",
            "POST",
            {
                "participant_token": viewer_token,
                "type": "answer",
                "payload": {"type": "answer", "sdp": "test-answer"},
            },
            token=viewer_auth,
        )
        self.assertEqual(status, 201)
        status, owner_received = self.request_json(
            f"/api/sessions/{created['id']}/signals?after=1",
            extra_headers={"X-Participant-Token": owner_token},
        )
        self.assertEqual(status, 200)
        self.assertEqual(owner_received["signals"][0]["type"], "answer")
        status, second_room = self.request_json(
            "/api/sessions",
            "POST",
            {"game_id": "cyber-rider"},
            token=viewer_auth,
        )
        self.assertEqual(status, 201)
        status, response = self.request_json(
            f"/api/sessions/{second_room['id']}/signals?after=0",
            token=self.token,
            extra_headers={
                "X-Participant-Token": second_room["participant_token"]
            },
        )
        self.assertEqual(status, 403)
        self.assertEqual(response["error"], "not_a_participant")

    def test_stream_configuration_has_no_implicit_public_servers(self):
        with mock.patch.dict(
            titan_core.os.environ,
            {"TITAN_STUN_URLS": "", "TITAN_TURN_URLS": ""},
        ):
            status, config = self.request_json("/api/stream/config")
        self.assertEqual(status, 200)
        self.assertEqual(config["ice_servers"], [])
        self.assertFalse(config["stun_configured"])
        self.assertFalse(config["turn_configured"])

    def test_stream_configuration_uses_only_operator_supplied_stun_turn(self):
        with mock.patch.dict(
            titan_core.os.environ,
            {
                "TITAN_STUN_URLS": "stun:stun.example:3478",
                "TITAN_TURN_URLS": "turn:turn.example:3478?transport=udp",
                "TITAN_TURN_USERNAME": "test-user",
                "TITAN_TURN_CREDENTIAL": "test-credential",
            },
        ):
            status, config = self.request_json("/api/stream/config")
        self.assertEqual(status, 200)
        self.assertTrue(config["stun_configured"])
        self.assertTrue(config["turn_configured"])
        self.assertEqual(config["ice_servers"][0]["urls"], ["stun:stun.example:3478"])
        self.assertEqual(config["ice_servers"][1]["username"], "test-user")

    def test_incomplete_turn_settings_are_reported_not_silently_ignored(self):
        with mock.patch.dict(
            titan_core.os.environ,
            {
                "TITAN_STUN_URLS": "",
                "TITAN_TURN_URLS": "turn:turn.example:3478",
                "TITAN_TURN_USERNAME": "",
                "TITAN_TURN_CREDENTIAL": "",
            },
        ):
            status, response = self.request_json("/api/stream/config")
        self.assertEqual(status, 503)
        self.assertEqual(response["error"], "incomplete_turn_config")

    def test_node_heartbeat_requires_node_token_and_reports_real_empty_gpu_list(self):
        self.server.node_token = "test-node-token"
        report = {
            "node_id": "test-node",
            "hostname": "test-host",
            "cpu_cores": 4,
            "cpu_load_1m": None,
            "ram_total_mb": 8192,
            "ram_available_mb": 4096,
            "gpus": [],
        }
        status, response = self.request_json(
            "/api/nodes/heartbeat",
            "POST",
            report,
            token="wrong-token",
        )
        self.assertEqual(status, 401)
        self.assertEqual(response["error"], "invalid_node_token")
        status, _ = self.request_json(
            "/api/nodes/heartbeat",
            "POST",
            report,
            token="test-node-token",
        )
        self.assertEqual(status, 200)
        status, nodes = self.request_json("/api/nodes")
        self.assertEqual(status, 200)
        self.assertEqual(nodes["nodes"][0]["gpus"], [])
        self.assertEqual(nodes["nodes"][0]["source"], "authenticated_node_report")

    def test_server_only_serves_public_web_files(self):
        status, _ = self.request_json("/titan_core.py")
        self.assertEqual(status, 404)

    def test_html_loads_titan_app_without_legacy_script(self):
        html = (titan_core.ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script src="titan-app.js"></script>', html)
        self.assertNotIn('<script src="app.js"></script>', html)


if __name__ == "__main__":
    unittest.main()
