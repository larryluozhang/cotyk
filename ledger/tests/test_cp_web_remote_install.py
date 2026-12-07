"""DEPLOY-UX C 段：服务端代跑桥安装（bridge-install-remote）零外网测试。

铁律：绝不真 ssh 出网。subprocess 层（probe/runner）全部用假实现注入；
token 只在内存与响应里，断言审计正文/ job 状态永不含 install_token 明文。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import auth as ledger_auth
from ledger import bridge_admin as ba
from ledger.core import Ledger

SSH_CONFIG_SAMPLE = """\
Host mac
    HostName 100.64.0.1
Host x1 beelink
    HostName 192.168.2.141
Host *
    ServerAliveInterval 30
"""


class _FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class RemoteInstallBase(unittest.TestCase):
    """公共底座：临时库 + dispatcher token + ssh_config 样本注入。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl-remote-install-")
        self.db = Path(self.tmp) / "ledger.db"
        self._old_env = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = str(self.db)
        self.led = Ledger(self.db)
        ledger_auth.migrate_up(self.led.conn)
        result = ledger_auth.ensure_dispatcher_token(Path(self.tmp),
                                                     self.led.conn)
        self.token = result.get("token") or (
            Path(self.tmp) / "dispatcher.token").read_text().strip()
        self._old_ssh_path = ba.SSH_CONFIG_PATH
        ssh_conf = Path(self.tmp) / "ssh_config"
        ssh_conf.write_text(SSH_CONFIG_SAMPLE)
        ba.SSH_CONFIG_PATH = ssh_conf
        ba.reset_remote_install_jobs()
        self._old_public = os.environ.get("LEDGER_PUBLIC_URL")
        os.environ["LEDGER_PUBLIC_URL"] = "http://100.111.255.71:9300"
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        ba.SSH_CONFIG_PATH = self._old_ssh_path
        ba.reset_remote_install_jobs()
        self.client.close()
        self.led.close()
        if self._old_env is None:
            os.environ.pop("LEDGER_DB", None)
        else:
            os.environ["LEDGER_DB"] = self._old_env
        if self._old_public is None:
            os.environ.pop("LEDGER_PUBLIC_URL", None)
        else:
            os.environ["LEDGER_PUBLIC_URL"] = self._old_public
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _auth(self):
        return {"Authorization": "Bearer " + self.token}

    @staticmethod
    def _wait_job(client, headers, job_id, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = client.get(f"/api/v1/admin/bridge-install-remote/{job_id}",
                           headers=headers)
            assert r.status_code == 200, r.text
            data = r.json()
            if data["status"] != "running":
                return data
            time.sleep(0.05)
        raise AssertionError("job 未在超时内完成")


class TestSshConfigWhitelist(unittest.TestCase):
    def test_parse_hosts_skips_wildcards(self):
        tmp = tempfile.mkdtemp()
        conf = Path(tmp) / "config"
        conf.write_text(SSH_CONFIG_SAMPLE)
        hosts = ba.ssh_config_hosts(conf)
        self.assertEqual(hosts, {"mac", "x1", "beelink"})
        shutil.rmtree(tmp, ignore_errors=True)

    def test_missing_config_is_empty_whitelist(self):
        hosts = ba.ssh_config_hosts(Path("/nonexistent/ssh_config"))
        self.assertEqual(hosts, set())


class TestRemoteInstallApi(RemoteInstallBase):
    def test_ssh_reachable_job_done_and_audit(self):
        # ① SSH 可达 → job done + 审计落库；审计正文不含 token 明文
        prober = lambda host: (True, "")
        runner_calls = []

        def fake_runner(host, remote_cmd, timeout):
            runner_calls.append((host, remote_cmd, timeout))
            return 0, "install-bridge: done\n", ""

        orig_probe, orig_runner = ba._default_probe, ba._default_runner
        ba._default_probe = prober
        ba._default_runner = fake_runner
        try:
            r = self.client.post("/api/v1/admin/bridge-install-remote",
                                 json={"bridge_id": "mac:new1",
                                       "ssh_host": "mac", "os": "linux",
                                       "cli": "claude"},
                                 headers=self._auth())
        finally:
            ba._default_probe, ba._default_runner = orig_probe, orig_runner
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertIn("job_id", data)
        self.assertIn("install_token", data)  # 仅响应一次性回显
        token = data["install_token"]

        # runner 收到的是数组化 argv（host 独立参数，非 shell 拼接）
        self.assertEqual(runner_calls[0][0], "mac")
        self.assertIn("--install-token", runner_calls[0][1])
        # script_url 已绝对化（LEDGER_PUBLIC_URL 拼接）
        self.assertIn("http://100.111.255.71:9300/static/install-bridge.sh",
                      runner_calls[0][1])

        final = self._wait_job(self.client, self._auth(), data["job_id"])
        self.assertEqual(final["status"], "done")
        self.assertTrue(final["bridge_online"] is False)  # 注册表不可达 → False
        self.assertNotIn(token, json.dumps(final))

        events = self.led.conn.execute(
            "SELECT event_type,payload_json FROM events"
            " WHERE aggregate_type='bridge_admin'").fetchall()
        self.assertTrue(any(e["event_type"]
                            == "bridge_admin.remote_install.done"
                            for e in events))
        for e in events:
            self.assertNotIn(token, e["payload_json"] or "")

    def test_ssh_unreachable_failed_with_reason(self):
        # ② SSH 不可达 → 502 + 审计 probe_failed（未启动 job）
        orig = ba._default_probe
        ba._default_probe = lambda host: (False, "Permission denied (publickey)")
        try:
            r = self.client.post("/api/v1/admin/bridge-install-remote",
                                 json={"bridge_id": "mac:new1",
                                       "ssh_host": "mac", "os": "linux",
                                       "cli": "claude"},
                                 headers=self._auth())
        finally:
            ba._default_probe = orig
        self.assertEqual(r.status_code, 502, r.text)
        self.assertEqual(r.json()["detail"]["code"], "ssh_unreachable")
        events = self.led.conn.execute(
            "SELECT event_type,payload_json FROM events"
            " WHERE aggregate_type='bridge_admin'").fetchall()
        self.assertTrue(any(e["event_type"]
                            == "bridge_admin.remote_install.probe_failed"
                            for e in events))

    def test_runner_failure_marks_failed_with_tail(self):
        # 远程命令非零退出 → job failed + tail 带原因
        orig_probe, orig_runner = ba._default_probe, ba._default_runner
        ba._default_probe = lambda host: (True, "")
        ba._default_runner = lambda h, c, t: (3, "", "curl: (7) connect refused")
        try:
            r = self.client.post("/api/v1/admin/bridge-install-remote",
                                 json={"bridge_id": "mac:new1",
                                       "ssh_host": "mac", "os": "linux",
                                       "cli": "claude"},
                                 headers=self._auth())
        finally:
            ba._default_probe, ba._default_runner = orig_probe, orig_runner
        self.assertEqual(r.status_code, 200, r.text)
        final = self._wait_job(self.client, self._auth(), r.json()["job_id"])
        self.assertEqual(final["status"], "failed")
        self.assertIn("connect refused", final["tail"])
        self.assertIn("退出码 3", final["error"])

    def test_ssh_host_injection_chars_rejected(self):
        # ③ 注入字符（; ` $()）→ 400
        for bad in ("mac;rm -rf /", "mac`id`", "mac$(id)", "mac|id", "mac id"):
            r = self.client.post("/api/v1/admin/bridge-install-remote",
                                 json={"bridge_id": "mac:new1",
                                       "ssh_host": bad, "os": "linux",
                                       "cli": "claude"},
                                 headers=self._auth())
            self.assertEqual(r.status_code, 400, f"{bad}: {r.text}")

    def test_ssh_host_not_in_whitelist_rejected(self):
        # ④ 不在 ~/.ssh/config 白名单 → 400
        r = self.client.post("/api/v1/admin/bridge-install-remote",
                             json={"bridge_id": "mac:new1",
                                   "ssh_host": "evil.example.com",
                                   "os": "linux", "cli": "claude"},
                             headers=self._auth())
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["detail"]["code"], "ssh_host_not_whitelisted")

    def test_dry_run_probes_without_executing(self):
        # ⑤ dry_run 只探测不执行：runner 绝不被调用，不签发 token
        probe_calls, runner_calls = [], []
        orig_probe, orig_runner = ba._default_probe, ba._default_runner
        ba._default_probe = lambda h: (probe_calls.append(h) or (True, ""))
        ba._default_runner = lambda h, c, t: (runner_calls.append(h) or (0, "", ""))
        try:
            r = self.client.post("/api/v1/admin/bridge-install-remote",
                                 json={"bridge_id": "mac:new1",
                                       "ssh_host": "mac", "os": "linux",
                                       "cli": "claude", "dry_run": True},
                                 headers=self._auth())
        finally:
            ba._default_probe, ba._default_runner = orig_probe, orig_runner
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertTrue(data["reachable"])
        self.assertTrue(data["dry_run"])
        self.assertNotIn("install_token", data)
        self.assertEqual(probe_calls, ["mac"])
        self.assertEqual(runner_calls, [])

    def test_job_status_unknown_id_404(self):
        r = self.client.get("/api/v1/admin/bridge-install-remote/deadbeef",
                            headers=self._auth())
        self.assertEqual(r.status_code, 404)

    def test_endpoint_requires_auth(self):
        r = self.client.post("/api/v1/admin/bridge-install-remote",
                             json={"bridge_id": "mac:new1", "ssh_host": "mac"})
        self.assertEqual(r.status_code, 401)


class TestInstallCommandBuilder(unittest.TestCase):
    def test_windows_uses_ps1_skip_firewall(self):
        summary, remote = ba.build_remote_install_command(
            bridge_id="win:1", os_name="windows", cli="codex",
            endpoint="http://192.168.2.210:9100",
            script_url="/static/install-bridge.sh",
            registry="http://localhost:9400", realm="default",
            install_token="TOK")
        self.assertIn("install-bridge.ps1", remote)
        self.assertIn("-SkipFirewall", remote)
        self.assertIn("powershell", remote.lower())

    def test_linux_mac_uses_sh_script(self):
        summary, remote = ba.build_remote_install_command(
            bridge_id="mac:1", os_name="mac", cli="claude",
            endpoint="http://mac:9100", script_url="/static/install-bridge.sh",
            registry="http://localhost:9400", realm="default",
            install_token="TOK")
        self.assertIn("install-bridge.sh", remote)
        self.assertIn("--install-token TOK", remote)

    def test_token_scrubbed_from_visible_text(self):
        text = "prefix TOK-super-secret suffix"
        self.assertEqual(ba._scrub_token(text, "TOK-super-secret"),
                         "prefix <redacted> suffix")


class TestSubprocessEncoding(unittest.TestCase):
    """GBK 输出不炸：probe/runner 的 subprocess 必须显式 utf-8+replace。"""

    def _capture_run(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(kwargs)
            return _FakeCompleted(0, "ok", "")

        return calls, fake_run

    def test_default_probe_passes_encoding_errors(self):
        calls, fake_run = self._capture_run()
        orig = subprocess.run
        ba.subprocess.run = fake_run
        try:
            ok, reason = ba._default_probe("mac")
        finally:
            ba.subprocess.run = orig
        self.assertTrue(ok)
        self.assertEqual(calls[0].get("encoding"), "utf-8")
        self.assertEqual(calls[0].get("errors"), "replace")
        self.assertTrue(calls[0].get("text"))

    def test_default_runner_passes_encoding_errors(self):
        calls, fake_run = self._capture_run()
        orig = subprocess.run
        ba.subprocess.run = fake_run
        try:
            rc, out, err = ba._default_runner("mac", "echo hi", 5)
        finally:
            ba.subprocess.run = orig
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0].get("encoding"), "utf-8")
        self.assertEqual(calls[0].get("errors"), "replace")
        self.assertTrue(calls[0].get("text"))


class TestInstallScriptUrlAbsolute(RemoteInstallBase):
    """script_url 绝对化：有 env → 绝对 URL；无 env → 显式 missing。"""

    def _post_install(self, runner_calls):
        orig_probe, orig_runner = ba._default_probe, ba._default_runner
        ba._default_probe = lambda host: (True, "")
        ba._default_runner = lambda h, c, t: (runner_calls.append(c)
                                              or (0, "", ""))
        try:
            return self.client.post("/api/v1/admin/bridge-install-remote",
                                    json={"bridge_id": "mac:new1",
                                          "ssh_host": "mac", "os": "linux",
                                          "cli": "claude"},
                                    headers=self._auth())
        finally:
            ba._default_probe, ba._default_runner = orig_probe, orig_runner

    def test_script_url_absolute_with_public_url_env(self):
        old = os.environ.get("LEDGER_PUBLIC_URL")
        os.environ["LEDGER_PUBLIC_URL"] = "http://100.111.255.71:9300/"
        runner_calls = []
        try:
            r = self._post_install(runner_calls)
        finally:
            if old is None:
                os.environ.pop("LEDGER_PUBLIC_URL", None)
            else:
                os.environ["LEDGER_PUBLIC_URL"] = old
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("http://100.111.255.71:9300/static/install-bridge.sh",
                      runner_calls[0])
        # 尾斜杠归一：不得出现双斜杠
        self.assertNotIn("9300//static", runner_calls[0])

    def test_missing_public_url_env_explicit_error(self):
        old = os.environ.get("LEDGER_PUBLIC_URL")
        os.environ.pop("LEDGER_PUBLIC_URL", None)
        runner_calls = []
        try:
            r = self._post_install(runner_calls)
        finally:
            if old is not None:
                os.environ["LEDGER_PUBLIC_URL"] = old
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["detail"]["code"], "missing_public_url")
        self.assertEqual(runner_calls, [], "未配 env 绝不得静默代跑")


class TestInstallScriptStaticRoutes(unittest.TestCase):
    """/static/install-bridge.{sh,ps1} 必须 200（真机实测曾 404）。"""

    def setUp(self):
        from ledger.api import create_app
        from fastapi.testclient import TestClient
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()

    def test_install_bridge_sh_200(self):
        r = self.client.get("/static/install-bridge.sh")
        self.assertEqual(r.status_code, 200)
        self.assertIn("#!/usr/bin/env bash", r.text)
        self.assertIn("同步自 cotyk-bridge@", r.text)

    def test_install_bridge_ps1_200(self):
        r = self.client.get("/static/install-bridge.ps1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("install-bridge.ps1", r.text)
        self.assertIn("同步自 cotyk-bridge@", r.text)

    def test_unknown_static_file_404(self):
        self.assertEqual(self.client.get("/static/evil.sh").status_code, 404)
        self.assertEqual(self.client.get("/static/../api.py").status_code,
                         404)


if __name__ == "__main__":
    unittest.main()
