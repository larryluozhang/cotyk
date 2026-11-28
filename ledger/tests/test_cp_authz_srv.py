"""CP-AUTHZ-SRV 测试：服务端设备授权管理（跨桥聚合/写回/默认矩阵/审计）。

- GET /api/v1/admin/devices：跨桥聚合（mock 两座桥），字段投影完整，
  桥不可用降级为 available=false；
- PUT /api/v1/admin/devices/{device_id}：写回对应桥 + 审计事件
  （aggregate_type=device_auth，含 actor/before/after）；桥缺端点
  （HTTP 404/405/501）→ 501 bridge_not_upgraded；
- GET /api/v1/admin/devices/{device_id}/visible-hosts：allowed_hosts
  优先，空则按角色默认矩阵（runner.json device_role_matrix 可覆盖）；
- 写端点无 token 401。
纯 stdlib unittest，pytest 亦可收集。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger.core import Ledger

BRIDGE_A = "146:claude"
BRIDGE_B = "mac:codex"
ALL_ROUTES = sorted([BRIDGE_A, BRIDGE_B])


class FakeBridgeClient:
    """桥 mock：devices/update_device 按桥侧 REALM-P2 契约应答。"""

    def __init__(self, devices, *, upgrade_ok=True):
        self._devices = devices
        self.upgrade_ok = upgrade_ok
        self.updates = []

    def devices(self):
        return {"code": 0, "data": {"items": [dict(d) for d in self._devices]}}

    def update_device(self, device_id, body):
        if not self.upgrade_ok:
            raise urllib.error.HTTPError(
                "http://bridge/api/v1/devices/" + device_id, 404,
                "Not Found", None, None)
        self.updates.append((device_id, dict(body)))
        target = next(d for d in self._devices if d["device_id"] == device_id)
        target.update(body)
        return {"code": 0, "data": dict(target)}


DEVICES_A = [
    {"device_id": "dev-1", "name": "手机A", "role": "viewer",
     "allowed_hosts": [], "paired": True, "last_activity": "2026-11-22T10:00:00+08:00"},
    {"device_id": "dev-2", "name": "平板B", "role": "owner",
     "allowed_hosts": [BRIDGE_A], "paired": True},
]
DEVICES_B = [
    {"device_id": "dev-3", "name": "手机C", "role": "operator",
     "allowed_hosts": [], "paired": True},
]


class CpAuthzSrvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-authz-test-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = {k: os.environ.get(k)
                         for k in ("LEDGER_DB", "LEDGER_RUNNER_CONFIG")}
        os.environ["LEDGER_DB"] = str(self.db)
        token_file = Path(self.tmp) / "bridge.token"
        token_file.write_text("fake-bridge-token\n")
        runner = {"bridges": {
            BRIDGE_A: {"base": "http://bridge-a.invalid", "token_file": str(token_file)},
            BRIDGE_B: {"base": "http://bridge-b.invalid", "token_file": str(token_file)},
        }, "device_role_matrix": {"viewer": [BRIDGE_A]}}
        runner_path = Path(self.tmp) / "runner.json"
        runner_path.write_text(json.dumps(runner))
        os.environ["LEDGER_RUNNER_CONFIG"] = str(runner_path)
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        result = ledger_auth.ensure_dispatcher_token(Path(self.tmp),
                                                     self.led.conn)
        self.token = result.get("token") or (Path(self.tmp)
                                             / "dispatcher.token"
                                             ).read_text().strip()
        self.clients = {
            BRIDGE_A: FakeBridgeClient([dict(d) for d in DEVICES_A]),
            BRIDGE_B: FakeBridgeClient([dict(d) for d in DEVICES_B]),
        }
        from ledger import devices_auth
        self._dev = devices_auth
        self._old_clients = devices_auth._default_clients
        devices_auth._default_clients = lambda cfg: dict(self.clients)
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self._dev._default_clients = self._old_clients
        self.led.close()
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _auth(self):
        return {"Authorization": "Bearer " + self.token}

    # ---------- 聚合设备表 ----------

    def test_list_devices_aggregates_across_bridges(self):
        resp = self.client.get("/api/v1/admin/devices", headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["device_count"], 3)
        by_id = {d["device_id"]: d for d in data["devices"]}
        self.assertEqual(set(by_id), {"dev-1", "dev-2", "dev-3"})
        dev1 = by_id["dev-1"]
        for field in ("device_id", "name", "role", "allowed_hosts",
                      "bridge", "last_activity"):
            self.assertIn(field, dev1)
        self.assertEqual(dev1["bridge"], BRIDGE_A)
        self.assertEqual(by_id["dev-3"]["bridge"], BRIDGE_B)
        self.assertTrue(all(b["available"] for b in data["bridges"]))

    def test_list_devices_bridge_down_degrades(self):
        broken = FakeBridgeClient([], upgrade_ok=True)
        def raise_devices():
            raise ConnectionError("bridge down")
        broken.devices = raise_devices
        self.clients[BRIDGE_B] = broken
        resp = self.client.get("/api/v1/admin/devices", headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["device_count"], 2)
        bridge_b = next(b for b in data["bridges"] if b["route"] == BRIDGE_B)
        self.assertFalse(bridge_b["available"])

    # ---------- 写回 + 审计 ----------

    def _audit_rows(self):
        rows = self.led.conn.execute(
            "SELECT event_type,aggregate_type,aggregate_id,actor_id,"
            "payload_json FROM events WHERE aggregate_type='device_auth'"
            ).fetchall()
        return rows

    def test_put_device_updates_bridge_and_audits(self):
        resp = self.client.put(
            "/api/v1/admin/devices/dev-1",
            headers=self._auth(),
            json={"role": "operator", "allowed_hosts": [BRIDGE_A, BRIDGE_B]})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["after"]["role"], "operator")
        self.assertEqual(data["after"]["allowed_hosts"], ALL_ROUTES)
        self.assertTrue(data["audit_event_id"])
        self.assertEqual(self.clients[BRIDGE_A].updates,
                         [("dev-1", {"role": "operator",
                                     "allowed_hosts": ALL_ROUTES})])
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        payload = json.loads(rows[0]["payload_json"])
        self.assertEqual(payload["device_id"], "dev-1")
        self.assertEqual(payload["before"]["role"], "viewer")
        self.assertEqual(payload["after"]["role"], "operator")
        self.assertEqual(payload["before"]["allowed_hosts"], [])
        self.assertEqual(payload["after"]["allowed_hosts"], ALL_ROUTES)
        self.assertTrue(payload["actor"])

    def test_put_device_role_only_keeps_hosts(self):
        resp = self.client.put("/api/v1/admin/devices/dev-2",
                               headers=self._auth(), json={"role": "operator"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["after"]["role"], "operator")
        self.assertEqual(data["after"]["allowed_hosts"], [BRIDGE_A])

    def test_put_device_bridge_not_upgraded(self):
        self.clients[BRIDGE_A] = FakeBridgeClient(
            [dict(d) for d in DEVICES_A], upgrade_ok=False)
        resp = self.client.put("/api/v1/admin/devices/dev-1",
                               headers=self._auth(), json={"role": "operator"})
        self.assertEqual(resp.status_code, 501)
        self.assertEqual(resp.json()["detail"]["code"], "bridge_not_upgraded")
        self.assertIn("桥未升级", resp.json()["detail"]["message"])
        self.assertEqual(self._audit_rows(), [])

    def test_put_device_http_error_is_not_success(self):
        def unavailable(device_id, body):
            raise urllib.error.HTTPError(
                "http://bridge/api/v1/devices/" + device_id, 503,
                "Service Unavailable", None, None)
        self.clients[BRIDGE_A].update_device = unavailable
        response = self.client.put(
            "/api/v1/admin/devices/dev-1", headers=self._auth(),
            json={"role": "operator"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "bridge_http_error")
        self.assertEqual(self._audit_rows(), [])

    def test_put_device_audit_failure_is_not_reported_as_success(self):
        try:
            with patch.object(self._dev, "write_event",
                              side_effect=RuntimeError("audit unavailable")):
                with self.assertRaises(RuntimeError):
                    self._dev.update_device(
                        "dev-1", role="operator", actor="owner",
                        conn=self.led.conn, clients=self.clients)
        finally:
            self.led.conn.rollback()
        self.assertEqual(self._audit_rows(), [])

    def test_put_device_empty_body_400(self):
        resp = self.client.put("/api/v1/admin/devices/dev-1",
                               headers=self._auth(), json={})
        self.assertEqual(resp.status_code, 400)

    def test_put_device_unknown_404(self):
        resp = self.client.put("/api/v1/admin/devices/no-such",
                               headers=self._auth(), json={"role": "owner"})
        self.assertEqual(resp.status_code, 404)

    def test_endpoints_require_auth(self):
        for method, path in (
                ("GET", "/api/v1/admin/devices"),
                ("PUT", "/api/v1/admin/devices/dev-1"),
                ("GET", "/api/v1/admin/devices/dev-1/visible-hosts")):
            response = getattr(self.client, method.lower())(path)
            self.assertEqual(response.status_code, 401)

    def test_invalid_role_is_rejected_before_bridge_write(self):
        response = self.client.put(
            "/api/v1/admin/devices/dev-1", headers=self._auth(),
            json={"role": "superuser"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.clients[BRIDGE_A].updates, [])
        self.assertEqual(self._audit_rows(), [])

    def test_duplicate_device_id_fails_closed(self):
        self.clients[BRIDGE_B]._devices.append(dict(DEVICES_A[0]))
        response = self.client.put(
            "/api/v1/admin/devices/dev-1", headers=self._auth(),
            json={"role": "operator"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"],
                         "ambiguous_device_id")
        self.assertEqual(self.clients[BRIDGE_A].updates, [])
        self.assertEqual(self.clients[BRIDGE_B].updates, [])
        self.assertEqual(self._audit_rows(), [])

    def test_device_id_is_encoded_as_one_bridge_path_segment(self):
        from ledger.bridge_client import BridgeClient
        client = BridgeClient("http://bridge.invalid", "test-token")
        seen = []
        client._req = lambda method, path, body: seen.append(path) or {
            "code": 0, "data": {}}
        client.update_device("device/with ?#", {"role": "viewer"})
        self.assertEqual(seen, ["/api/v1/devices/device%2Fwith%20%3F%23"])

    # ---------- 可见主机清单 + 默认矩阵 ----------

    def test_visible_hosts_device_list_wins(self):
        resp = self.client.get("/api/v1/admin/devices/dev-2/visible-hosts",
                               headers=self._auth())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["source"], "device")
        self.assertEqual(data["hosts"], [BRIDGE_A])

    def test_visible_hosts_role_default_matrix(self):
        # viewer 默认矩阵被 runner.json device_role_matrix 覆盖为 [BRIDGE_A]
        resp = self.client.get("/api/v1/admin/devices/dev-1/visible-hosts",
                               headers=self._auth())
        data = resp.json()
        self.assertEqual(data["source"], "role_default:viewer")
        self.assertEqual(data["hosts"], [BRIDGE_A])
        # operator 默认 = 全部工作车道 = 全部已配置桥 route
        resp = self.client.get("/api/v1/admin/devices/dev-3/visible-hosts",
                               headers=self._auth())
        data = resp.json()
        self.assertEqual(data["source"], "role_default:operator")
        self.assertEqual(data["hosts"], ALL_ROUTES)

    def test_visible_hosts_owner_default_full(self):
        self.clients[BRIDGE_A]._devices[0]["role"] = "owner"
        resp = self.client.get("/api/v1/admin/devices/dev-1/visible-hosts",
                               headers=self._auth())
        self.assertEqual(resp.json()["hosts"], ALL_ROUTES)

    def test_visible_hosts_unknown_device_404(self):
        resp = self.client.get("/api/v1/admin/devices/no-such/visible-hosts",
                               headers=self._auth())
        self.assertEqual(resp.status_code, 404)

    def test_matrix_override_and_fallback(self):
        matrix = self._dev.load_role_matrix()
        self.assertEqual(matrix["viewer"], [BRIDGE_A])
        self.assertEqual(matrix["operator"], "work_lanes")
        self.assertEqual(matrix["owner"], "*")
        self.assertEqual(self._dev._resolve_hosts("work_lanes", ALL_ROUTES),
                         ALL_ROUTES)
        self.assertEqual(self._dev._resolve_hosts("*", ALL_ROUTES), ALL_ROUTES)
        self.assertEqual(
            self._dev._resolve_hosts([BRIDGE_A, "removed:claude"], ALL_ROUTES),
            [BRIDGE_A])

    def test_viewer_default_and_unknown_role_fail_closed(self):
        self.assertEqual(self._dev._resolve_hosts("read_only_lanes", ALL_ROUTES), [])
        self.assertEqual(self._dev._resolve_hosts(None, ALL_ROUTES), [])
        self.clients[BRIDGE_A]._devices[0]["role"] = None
        response = self.client.get(
            "/api/v1/admin/devices/dev-1/visible-hosts", headers=self._auth())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["hosts"], [])
        self.assertEqual(response.json()["source"], "role_default:unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
