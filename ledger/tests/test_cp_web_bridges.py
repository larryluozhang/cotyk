"""CP-WEB-02: bridge configuration, restart safety and federation.

All restart commands and bridge HTTP calls are fakes.  No real bridge/systemd
or launchd service is contacted by this suite.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger import bridge_admin
from ledger.bridge_client import BridgeClient
from ledger.core import Ledger


class FakeBridge:
    def __init__(self, online=True):
        self.online = online
        self.token = "test-token-1234"

    def ping(self):
        return self.online

    def sessions(self):
        return [{"id": "s1", "busy": True, "updated_at": "2026-11-21T10:00:00+00:00"},
                {"id": "s2", "busy": False}]

    def _req(self, method, path):
        assert (method, path) == ("GET", "/api/v1/devices")
        return {"data": {"items": [
            {"bridge_id": "mac-1", "role": "owner", "pairing_status": "paired",
             "last_activity_at": "2026-11-21T10:00:00Z", "token": "must-not-leak"},
            {"device_id": "phone-1", "role": "viewer", "paired": False,
             "push_token": "must-not-leak"},
        ]}}


class CpWebBridgeTest(unittest.TestCase):
    def setUp(self):
        # Hard guard: no test can invoke a real service command, even if a mock
        # is accidentally removed or a default argument binds the real runner.
        self._command_guard = patch.object(
            bridge_admin.subprocess, "run",
            side_effect=AssertionError("real bridge command forbidden in tests"))
        self._command_guard.start()
        self.tmp = Path(tempfile.mkdtemp(prefix="tl-cpweb02-test-"))
        self.db = self.tmp / "ledger.db"
        self._old = {key: os.environ.get(key)
                     for key in ("LEDGER_DB", "LEDGER_RUNNER_CONFIG")}
        os.environ["LEDGER_DB"] = str(self.db)
        self.config = self.tmp / "runner.json"
        os.environ["LEDGER_RUNNER_CONFIG"] = str(self.config)
        self.config.write_text(json.dumps({"bridges": {
            "146": {"base": "http://146:9100", "token_file": "bridge.token",
                    "data_dir": "/srv/bridge"},
            "146:codex": {"base": "http://146:9101", "token_file": "bridge.token"},
            "mac": {"base": "http://mac:9100", "token_file": "bridge.token"},
            "mac:codex": {"base": "http://mac:9101", "token_file": "bridge.token",
                          "launchd_label": "com.example.codex-bridge"},
        }}))
        (self.tmp / "bridge.token").write_text("test-token-1234")
        self.ledger = Ledger(self.db)
        ledger_auth.migrate_up(self.ledger.conn)
        result = ledger_auth.ensure_dispatcher_token(self.tmp, self.ledger.conn)
        self.token = result.get("token") or (self.tmp / "dispatcher.token").read_text().strip()
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self._command_guard.stop()
        self.ledger.close()
        for key, old in self._old.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(self.tmp)

    def auth(self):
        return {"Authorization": "Bearer " + self.token}

    def active_attempt(self, route="146:claude", dispatched=False):
        task_id = "T-cp-web-02"
        self.ledger.create_task(task_id=task_id, title="restart safety",
                                contract=json.dumps({"repo": "/tmp/repo", "prompt": "test"}),
                                actor="test")
        attempt_id = self.ledger.create_attempt(task_id=task_id, backend="claude",
                                                dispatch_id="cp-web-02:a1")
        status = "created" if dispatched else "running"
        self.ledger.conn.execute("UPDATE attempts SET host_id=?,status=? WHERE attempt_id=?",
                                 (route, status, attempt_id))
        self.ledger.transition_task(task_id, "pending", actor_type="test")
        if dispatched:
            self.ledger.transition_task(task_id, "dispatched", actor_type="test")
        self.ledger.conn.commit()
        return attempt_id

    def events(self):
        return self.ledger.conn.execute(
            "SELECT * FROM events WHERE aggregate_type='bridge_admin'"
            " ORDER BY rowid").fetchall()

    def test_bridge_list_normalizes_routes_and_masks_token(self):
        with patch.object(bridge_admin, "make_client", return_value=FakeBridge()):
            response = self.client.get("/api/v1/admin/bridges", headers=self.auth())
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual([b["route"] for b in data["items"]],
                         ["146:claude", "146:codex", "mac:claude", "mac:codex"])
        first = data["items"][0]
        self.assertEqual(first["token_masked"], "••••1234")
        self.assertEqual(first["busy_sessions"], 1)
        self.assertEqual(first["status"], "busy")
        self.assertEqual(first["data_dir"], "/srv/bridge")
        self.assertNotIn("test-token-1234", response.text)
        self.assertFalse(data["items"][2]["restart_supported"])

    def test_restart_requires_auth_and_route_confirmation(self):
        path = "/api/v1/admin/bridges/146:claude/restart"
        self.assertEqual(self.client.post(path, json={}).status_code, 401)
        response = self.client.post(path, headers=self.auth(), json={
            "confirm_route": "146:codex", "confirm": True})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "route_confirmation_required")
        self.assertEqual(len(self.events()), 0)

    def test_running_attempt_blocks_then_requires_explicit_confirmation(self):
        attempt_id = self.active_attempt()
        calls = []
        response = self.client.post("/admin/bridges/146:claude/restart", headers=self.auth(),
                                    json={"confirm_route": "146:claude"})
        self.assertEqual(response.status_code, 409)
        detail = response.json()["detail"]
        self.assertEqual(detail["attempts"][0]["attempt_id"], attempt_id)
        self.assertEqual(calls, [])
        self.assertEqual(len(self.events()), 1)
        blocked = json.loads(self.events()[0]["payload_json"])
        self.assertEqual(blocked["pre_attempt_count"], 1)
        self.assertEqual(blocked["result"], "blocked_active_attempts")

        def runner(command):
            calls.append(command)
            return bridge_admin.subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(bridge_admin, "_run_restart", side_effect=runner), \
                patch.object(bridge_admin, "_health_recheck") as recheck, \
                patch.object(bridge_admin.threading, "Thread") as thread:
            thread.return_value.start.side_effect = lambda: recheck(
                str(self.db), "146:claude", "dispatcher:app-main", 1)
            response = self.client.post("/admin/bridges/146:claude/restart", headers=self.auth(),
                                        json={"confirm_route": "146:claude", "confirm": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(calls, [["systemctl", "--user", "restart", "claude-bridge"]])
        recheck.assert_called_once()
        self.assertEqual(recheck.call_args.args[:2], (str(self.db), "146:claude"))
        event = self.events()[-1]
        payload = json.loads(event["payload_json"])
        self.assertEqual(event["aggregate_id"], "146:claude")
        self.assertEqual(payload["result"], "restarted")
        self.assertEqual(payload["pre_attempt_ids"], [attempt_id])
        # ADR-REALM-v1 M5：legacy_bridge 全权映射退役——审计 actor 归因为
        # grant 真实 principal（dispatcher:app-main），不再坍缩。
        self.assertEqual(payload["actor"], "dispatcher:app-main")
        self.assertEqual(response.json()["audit_event_id"], event["event_id"])

    def test_dispatched_task_is_also_guarded(self):
        self.active_attempt(dispatched=True)
        response = self.client.post("/admin/bridges/146:claude/restart", headers=self.auth(),
                                    json={"confirm_route": "146:claude"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["attempts"][0]["status"], "created")

    def test_codex_service_mapping_and_manual_mac_guidance(self):
        calls = []

        def runner(command):
            calls.append(command)
            return bridge_admin.subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(bridge_admin, "_run_restart", side_effect=runner), \
                patch.object(bridge_admin.threading, "Thread"):
            response = self.client.post("/admin/bridges/146:codex/restart", headers=self.auth(),
                                        json={"confirm_route": "146:codex"})
        self.assertTrue(response.json()["restarted"])
        self.assertEqual(calls, [["systemctl", "--user", "restart", "codex-bridge"]])
        response = self.client.post("/admin/bridges/mac:claude/restart", headers=self.auth(),
                                    json={"confirm_route": "mac:claude", "confirm": True})
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["manual_required"])
        self.assertIn("手动启动", data["message"])
        self.assertIn("ssh", data["command_example"])
        self.assertEqual(len(calls), 1)

    def test_explicit_mac_launchd_mapping_is_argument_safe(self):
        plan = bridge_admin.restart_plan("mac:codex", {
            "launchd_label": "com.example.codex-bridge"})
        self.assertEqual(plan["command"][-2:],
                         ["bridge-admin", "com.example.codex-bridge"])
        self.assertIn('launchctl kickstart -k "gui/$(id -u)/$1"', plan["command"])
        self.assertNotIn("bad;rm", " ".join(plan["command"]))
        unsafe = bridge_admin.restart_plan("mac:claude", {"launchd_label": "bad;rm -rf /"})
        self.assertFalse(unsafe["supported"])

    def test_failed_command_is_audited_and_not_reported_success(self):
        failed = bridge_admin.subprocess.CompletedProcess([], 5, "", "unit not found")
        with patch.object(bridge_admin, "_run_restart", return_value=failed):
            response = self.client.post("/admin/bridges/146:claude/restart", headers=self.auth(),
                                        json={"confirm_route": "146:claude"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(self.events()[-1]["payload_json"])["result"], "failed")

    def test_config_update_is_atomic_and_audited(self):
        response = self.client.put("/api/v1/admin/bridges/146:claude/config", headers=self.auth(),
                                   json={"default_model": "demo-model"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["restart_required"])
        cfg = json.loads(self.config.read_text())["bridges"]
        self.assertEqual(cfg["146"]["default_model"], "demo-model")
        self.assertEqual(cfg["146"]["token_file"], "bridge.token")
        self.assertNotIn("default_model", cfg["146:codex"])
        event = json.loads(self.events()[-1]["payload_json"])
        self.assertEqual(event["default_model"], "demo-model")
        response = self.client.put("/api/v1/admin/bridges/146:claude/config", headers=self.auth(),
                                   json={"default_model": "demo-model"})
        self.assertFalse(response.json()["changed"])

    def test_federation_projection_excludes_credentials(self):
        clients = {key: FakeBridge() for key in ("146", "146:codex", "mac", "mac:codex")}
        with patch("ledger.api.route_targets_bridges", return_value=clients):
            response = self.client.get("/api/v1/admin/federation", headers=self.auth())
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["device_count"], 8)
        self.assertEqual(data["paired_device_count"], 4)
        self.assertEqual(data["realm"]["realm_epoch"], 1)
        self.assertNotIn("must-not-leak", response.text)
        self.assertNotIn("token", data["devices"][0])

    def test_admin_page_has_new_views_and_safety_prompt(self):
        text = self.client.get("/admin").text
        self.assertIn('id="view-bridges"', text)
        self.assertIn('id="view-federation"', text)
        self.assertIn("confirm_route", text)
        self.assertIn("10000", text)

    def test_default_model_reaches_new_session_and_runner_reload(self):
        client = BridgeClient("http://bridge", "token", default_model="test-model")
        seen = {}
        client._req = lambda method, path, body: seen.update(body=body) or {"code": 0, "data": {"id": "s1"}}
        client._create_session({"reason_code": "FIRST_SESSION", "idempotency_key": "i",
                                "request_hash": "h", "metadata": {}})
        self.assertEqual(seen["body"]["model"], "test-model")
        self.assertEqual(seen["body"]["metadata"]["model"], "test-model")
        from ledger.runner import load_bridges
        bridges = {"146": BridgeClient("http://146:9100", "test-token-1234")}
        with patch("ledger.runner.ROOT", self.tmp):
            result = load_bridges({"bridges": {"146": {
                "base": "http://146:9100", "token_file": "bridge.token",
                "default_model": "new-model"}}}, bridges)
        self.assertIs(result["146"], bridges["146"])
        self.assertEqual(result["146"].default_model, "new-model")

    def test_bridge_events_endpoint_does_not_collide_with_route_path(self):
        response = self.client.get("/api/v1/admin/bridge-events", headers=self.auth())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"], [])
        self.assertEqual(self.client.get("/api/v1/admin/bridge-events").status_code, 401)

    def test_sessions_failure_does_not_override_ping_health(self):
        class PingOnly(FakeBridge):
            def sessions(self):
                raise RuntimeError("session API unavailable")
        snapshot = bridge_admin.bridge_snapshot("146", {
            "base": "http://146:9100", "token_file": "bridge.token"}, client=PingOnly())
        self.assertTrue(snapshot["online"])
        self.assertEqual(snapshot["session_error"], "RuntimeError")
        self.assertIsNotNone(snapshot["last_heartbeat"])

    def test_run_restart_never_uses_a_shell(self):
        completed = bridge_admin.subprocess.CompletedProcess([], 0, "", "")
        with patch.object(bridge_admin.subprocess, "run", return_value=completed) as run:
            bridge_admin._run_restart(["systemctl", "--user", "restart", "claude-bridge"])
        self.assertFalse(run.call_args.kwargs["shell"])

    def test_offline_bridge_marks_capability_stale(self):
        # 桥健康检查失败 → runner_model_capabilities status=stale
        # （桥下线不显示可用，评审 P1-2）；恢复上报自动回 active。
        from ledger import model_pool as mp
        mp.record_runner_capabilities(
            self.ledger.conn, "mac:claude",
            [{"model_id": "sonnet", "available": True, "source": "declared"}])
        self.ledger.conn.commit()
        # 模拟桥离线：snapshot 返回 offline（ping 失败）
        with patch.object(bridge_admin, "make_client",
                          return_value=FakeBridge(online=False)):
            snapshot = bridge_admin.bridge_snapshot(
                "mac", {"base": "http://mac:9100", "token_file": "bridge.token"})
        self.assertFalse(snapshot["online"])
        row = self.ledger.conn.execute(
            "SELECT status FROM runner_model_capabilities"
            " WHERE runner_id='mac:claude' AND model_id='sonnet'").fetchone()
        self.assertEqual(row["status"], "stale")
        # 恢复上报 → 自动回 active
        mp.record_runner_capabilities(
            self.ledger.conn, "mac:claude",
            [{"model_id": "sonnet", "available": True, "source": "declared"}])
        self.ledger.conn.commit()
        row = self.ledger.conn.execute(
            "SELECT status FROM runner_model_capabilities"
            " WHERE runner_id='mac:claude' AND model_id='sonnet'").fetchone()
        self.assertEqual(row["status"], "active")

    def test_health_recheck_writes_online_event(self):
        with patch.object(bridge_admin, "bridge_snapshot", return_value={"online": True}):
            bridge_admin._health_recheck(str(self.db), "146:claude", "owner", 0, delay=0)
        event = self.events()[-1]
        self.assertEqual(event["event_type"], "bridge_admin.health_recheck")
        self.assertEqual(json.loads(event["payload_json"])["result"], "online")


if __name__ == "__main__":
    unittest.main()
