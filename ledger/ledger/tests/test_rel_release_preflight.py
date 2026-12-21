"""REL-RELEASE-GATES 测试：发布类合同双检查（产物双件套 + 端点接线）。

背景（两次教训）：
- rel-1.1.16：工人改了打包脚本但没产出/没更新产物资产与 latest.json
  指针，合并后发布通道空转；
- wire-canonical-01：canonical 消息 API 已 merged 但没接线到 9102 端点。

验收用例：
1. REL 合同触发双检查（wrap 附加双 gate + preflight 双件套探测）；
2. 非 REL 合同不触发（无附加 gate、无 rel_release_assets 预检项）；
3. 缺 latest.json 的 REL 合同被 preflight 打回，带缺失项清单；
4. 端点接线缺失（diff 有 API 无注册）被 endpoint_wiring_gate_check 拦下；
5. 版本/sha256 不一致判失败（指针陈旧）。

运行：python3 ledger/tests/test_rel_release_preflight.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.contract_preflight import (  # noqa
    REL_RELEASE_GATES, endpoint_wiring_gate_check, is_release_contract,
    release_gates_for, run_preflight)
from ledger.core import PreflightRejected  # noqa
from ledger.dispatch_plan_wrap import wrap_dispatch_plan  # noqa

BRIDGES = {"mac": {}, "mac:codex": {}}
BASE = {"repo": "/r", "prompt": "修复 X", "backend": "codex", "host": "mac"}
PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def make_ssh(exists=(), latest_json=None, artifact_sha="",
             repo_exists=True):
    """假 ssh：test -d / 路径探测 / 分发目录 ls / latest.json cat / shasum。"""
    exists = set(exists)

    def ssh(host, cmd):
        if cmd.startswith("test -d "):
            return (0, "") if repo_exists else (1, "no such dir")
        if "for p in" in cmd:
            out = []
            for m in cmd.split("for p in ", 1)[1].split(";")[0].split():
                p = m.strip("'")
                out.append(("OK " if p in exists else "MISS ") + p)
            return 0, "\n".join(out)
        if "app-server" in cmd:
            return 0, '{"jsonrpc":"2.0","id":0,"result":{}}'
        if "--version" in cmd:
            return 0, "cli 1.2.3"
        if cmd.startswith("cd ") and " && ls -1 " in cmd:
            # 分发目录列表（probe_release_assets 的 ls）
            return 0, "\n".join(sorted(exists)) if exists else ""
        if "cat '" in cmd and "latest.json" in cmd:
            if latest_json is None:
                return 1, ""
            return 0, latest_json if isinstance(latest_json, str) else \
                json.dumps(latest_json)
        if "shasum -a 256" in cmd:
            if artifact_sha:
                return 0, artifact_sha + "\n"
            return 1, ""
        return 0, ""
    return ssh


def good_latest(version="1.2.3", sha="a" * 64, fname="app-1.2.3.zip"):
    return {"version": version, "sha256": sha, "file": fname}


class TestRelDetection(unittest.TestCase):
    """用例 1/2 前置：REL 识别（词边界，不误伤 related/relay）。"""

    def test_rel_word_boundary(self):
        self.assertTrue(is_release_contract({}, "REL-1.2.3 mac 发版"))
        self.assertTrue(is_release_contract({}, "release 1.2.3"))
        self.assertTrue(is_release_contract({"objective": "发布通道修复"}))
        self.assertFalse(is_release_contract({}, "related fix"))
        self.assertFalse(is_release_contract({}, "relay message bridge"))
        self.assertFalse(is_release_contract({"prompt": "修复 X"}))
        ok("REL 识别：REL/release/发版/发布 命中，related/relay 不误伤")

    def test_prompt_release_mention_is_not_a_release_contract(self):
        """REL-RELEASE-SCOPE 回归（2026-12-22 blocked 事故）。

        dc9c5108 prompt 写「随 1.4.1 上线」、fdd09e7e 写「发版上传由主对话
        统一核验，子任务只做代码+构建」——两者都被全文子串误判成发布类，
        被附加 REL-release-assets 门禁，每次 attempt 必然失败 → blocked。
        prompt 里的发布语境不是「本单要发版」的信号。
        """
        self.assertFalse(is_release_contract(
            {"prompt": "本次发版 mac", "repo": "/r"}))
        self.assertFalse(is_release_contract(
            {"prompt": "P0 已于 2026-12-16 落地并随 1.4.1 上线。本任务是 P1"}))
        self.assertFalse(is_release_contract(
            {"prompt": "## 发版纪律\n- 三处版本号齐跳。\n"
                       "- 发版上传（scripts/release-upload.sh）由主对话统一执行，"
                       "子任务完成代码+构建验证并提交即可。"}))
        ok("REL 识别：prompt 正文里的发布语境/发版纪律不构成发布类合同")

    def test_declared_release_assets_is_a_release_contract(self):
        self.assertTrue(is_release_contract(
            {"release_assets": {"dist_dir": "dist"}}, "普通修复"))
        ok("REL 识别：合同显式声明 release_assets → 发布类")

    def test_release_gates_for(self):
        self.assertEqual(release_gates_for({}, "REL-1.2.3"),
                         list(REL_RELEASE_GATES))
        self.assertEqual(release_gates_for({}, "普通修复"), [])
        ok("release_gates_for：REL→双 gate，非 REL→空")


class TestWrapAttachGates(unittest.TestCase):
    """用例 1/2：派单组装处自动附加双 gate。"""

    def test_rel_contract_attaches_both_gates(self):
        plan = wrap_dispatch_plan("REL-1.2.3 mac 发版", dict(BASE))
        gates = plan["stages"][0]["contract_overrides"]["gates"]
        self.assertEqual(gates[:2], ["G0", "G1"])
        self.assertIn("REL-release-assets", gates)
        self.assertIn("REL-endpoint-wiring", gates)
        # release_assets 默认 dist_dir 兜底进 overrides
        ra = plan["stages"][0]["contract_overrides"]["release_assets"]
        self.assertEqual(ra["dist_dir"], "dist")
        ok("REL 合同 wrap：gates 自动附加 REL-release-assets +"
           " REL-endpoint-wiring，dist_dir 兜底 dist")

    def test_rel_contract_keeps_declared_assets(self):
        plan = wrap_dispatch_plan(
            "发版 1.2.3",
            dict(BASE, release_assets={"dist_dir": "deploy/dist"}))
        ov = plan["stages"][0]["contract_overrides"]
        self.assertEqual(ov["release_assets"]["dist_dir"], "deploy/dist")
        ok("REL 合同 wrap：合同已声明 release_assets 不被覆盖")

    def test_non_rel_contract_no_gates(self):
        plan = wrap_dispatch_plan("修复 canonical 消息解析", dict(BASE))
        gates = plan["stages"][0]["contract_overrides"]["gates"]
        self.assertEqual(gates, ["G0", "G1"])
        self.assertNotIn("release_assets",
                         plan["stages"][0]["contract_overrides"])
        ok("非 REL 合同 wrap：不附加发布类 gate，无 release_assets")

    def test_no_duplicate_when_already_declared(self):
        plan = wrap_dispatch_plan(
            "REL-1.2.3", dict(BASE, gates=["G0", "G1", "REL-release-assets"]))
        gates = plan["stages"][0]["contract_overrides"]["gates"]
        self.assertEqual(gates.count("REL-release-assets"), 1)
        self.assertIn("REL-endpoint-wiring", gates)
        ok("REL 合同 wrap：已声明 gate 不重复附加")


class TestPreflightReleaseAssets(unittest.TestCase):
    """用例 1/3/5：preflight 双件套探测。"""

    def test_android_shaped_latest_json_passes(self):
        """REL-RELEASE-SCOPE（2026-12-22）：按平台分段的发布指针也要认。

        实证：kimi-mobile-app 的 dist/latest.json 是
        {"android": {version_name, version_code, url, sha256}}，旧判据只读
        顶层 version/sha256 → 判「缺 version/sha256」→ fdd09e7e 三次红。
        """
        latest = {"android": {
            "version_name": "1.1.37", "version_code": 80,
            "url": "https://example.invalid/kimi-mobile.apk",
            "sha256": "a" * 64, "notes": "x"}}
        ssh = make_ssh(exists={"latest.json", "kimi-mobile.apk"},
                       latest_json=latest, artifact_sha="a" * 64)
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="REL-1.2.3")
        self.assertTrue(r.ok, r.summary())
        f = r.checks["rel_release_assets"]
        self.assertEqual(f["status"], "pass")
        self.assertEqual(f["version"], "1.1.37")
        ok("按平台分段的 latest.json（android 段）→ preflight 过闸")

    def test_manifest_only_latest_json_passes(self):
        """只有 channel/version/manifest 的发布指针（unwalled-api 形状）也认。"""
        latest = {"channel": "latest", "version": "1.4.2",
                  "manifest": "manifest.json",
                  "workspaces": ["server", "cli", "client"]}
        ssh = make_ssh(exists={"latest.json", "manifest.json"},
                       latest_json=latest)
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="REL-1.2.3")
        self.assertTrue(r.ok, r.summary())
        self.assertEqual(r.checks["rel_release_assets"]["status"], "pass")
        ok("manifest 型 latest.json（无 sha256，靠远端产物）→ preflight 过闸")

    def test_rel_contract_full_assets_pass(self):
        ssh = make_ssh(exists={"app-1.2.3.zip", "latest.json"},
                       latest_json=good_latest(), artifact_sha="a" * 64)
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="REL-1.2.3")
        self.assertTrue(r.ok, r.summary())
        f = r.checks["rel_release_assets"]
        self.assertEqual(f["status"], "pass")
        self.assertEqual(f["version"], "1.2.3")
        self.assertIn("REL-release-assets",
                      [g for g in REL_RELEASE_GATES])
        ok("REL 合同 preflight：双件套齐全（版本+sha256 一致）→ 过闸")

    def test_declared_sha_without_local_artifact_rejected(self):
        """声明了 sha256 却查不到本地产物 → 仍判失败（保留 rel-1.1.16 防线）。"""
        ssh = make_ssh(exists={"latest.json"}, latest_json=good_latest())
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="REL-1.2.3")
        self.assertFalse(r.ok, r.summary())
        f = r.checks["rel_release_assets"]
        self.assertTrue(any("本地产物" in m or "产物" in m for m in f["missing"]))
        ok("latest.json 声明 sha256 但本地产物缺失 → 打回（产物双件套防线不变）")

    def test_missing_latest_json_rejected(self):
        """验收核心：缺 latest.json 的 REL 合同被预检打回，带缺失项清单。"""
        ssh = make_ssh(exists={"app-1.2.3.zip"}, latest_json=None)
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="REL-1.2.3")
        self.assertFalse(r.ok)
        f = r.checks["rel_release_assets"]
        self.assertEqual(f["status"], "failed")
        self.assertTrue(any("latest.json" in m for m in f["missing"]))
        issue = next(i for i in r.issues if i["field"] == "release_assets")
        self.assertEqual(issue["severity"], "fatal")
        self.assertEqual(issue["domain"], "CONTRACT")
        self.assertTrue(any("latest.json" in s["bad"]
                            for s in issue["suggestions"]))
        ok("缺 latest.json 的 REL 合同：preflight 打回 + 缺失项清单"
           "（CONTRACT 域 fatal）")

    def test_stale_pointer_sha_mismatch_rejected(self):
        ssh = make_ssh(exists={"app-1.2.3.zip", "latest.json"},
                       latest_json=good_latest(sha="b" * 64),
                       artifact_sha="a" * 64)
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="REL-1.2.3")
        self.assertFalse(r.ok)
        f = r.checks["rel_release_assets"]
        self.assertTrue(any("不一致" in m for m in f["missing"]))
        ok("latest.json sha256 与产物不一致（指针陈旧）→ 打回")

    def test_non_rel_contract_no_rel_checks(self):
        ssh = make_ssh()
        r = run_preflight(dict(BASE), ssh=ssh, bridges=BRIDGES,
                          repo_root="/r", task_id="fix-42")
        self.assertTrue(r.ok, r.summary())
        self.assertNotIn("rel_release_assets", r.checks)
        self.assertNotIn("rel_endpoint_wiring", r.checks)
        ok("非 REL 合同 preflight：无发布类预检项，零影响")

    def test_dist_dir_l0_relativized(self):
        ssh = make_ssh(exists={"app-1.2.3.zip", "latest.json"},
                       latest_json=good_latest(), artifact_sha="a" * 64)
        r = run_preflight(
            dict(BASE, release_assets={"dist_dir": "/r/dist"}),
            ssh=ssh, bridges=BRIDGES, repo_root="/r", task_id="发版 1.2.3")
        self.assertTrue(r.ok, r.summary())
        self.assertEqual(r.contract["release_assets"]["dist_dir"], "dist")
        self.assertTrue(any("release_assets" in n for n in r.l0_notes))
        ok("release_assets.dist_dir 绝对路径 → L0 相对化后过闸")


class TestEndpointWiring(unittest.TestCase):
    """用例 4：端点接线缺失被拦下。"""

    DEC = chr(64) + 'app.route("/api/v1/canonical/messages")'

    DIFF_WITH_API_NO_WIRING = (
        "--- a/ledger/api.py\n"
        "+++ b/ledger/api.py\n"
        "@@ -10,3 +10,8 @@\n"
        "+" + chr(64) + 'app.route("/api/v1/canonical/messages")\n'
        "+def canonical_messages():\n"
        '    return {"ok": True}\n'
        "+\n"
        "+def helper():\n"
        "+    pass\n"
    )
    DIFF_WITH_API_AND_WIRING = (
        "--- a/ledger/api.py\n"
        "+++ b/ledger/api.py\n"
        "@@ -10,3 +10,9 @@\n"
        "+" + chr(64) + 'app.route("/api/v1/canonical/messages")\n'
        "+def canonical_messages():\n"
        '    return {"ok": True}\n'
        "+app.include_router(canonical_router)\n"
        "+listen(9102)\n"
    )
    DIFF_NO_API = (
        "--- a/ledger/core.py\n"
        "+++ b/ledger/core.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+x = 1\n"
    )

    def test_api_without_wiring_blocked(self):
        res = endpoint_wiring_gate_check(self.DIFF_WITH_API_NO_WIRING)
        self.assertFalse(res["ok"])
        self.assertTrue(res["apis"])
        self.assertTrue(any("端点注册" in m or "接线" in m
                            for m in res["missing"]))
        ok("端点接线缺失（新增 API 无注册/接线）→ 拦下，缺失项清单")

    def test_api_with_wiring_passes(self):
        res = endpoint_wiring_gate_check(self.DIFF_WITH_API_AND_WIRING)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["wiring_hits"])
        ok("新增 API + 路由注册/listen(9102) → 接线检查通过")

    def test_no_api_autopass(self):
        res = endpoint_wiring_gate_check(self.DIFF_NO_API)
        self.assertTrue(res["ok"])
        self.assertEqual(res["apis"], [])
        ok("diff 无新增 API 信号 → 自动放行")

    def test_empty_diff_autopass(self):
        self.assertTrue(endpoint_wiring_gate_check("")["ok"])
        ok("空 diff → 自动放行（新增 API 不存在）")


class TestEntryGateE2E(unittest.TestCase):
    """验收：构造缺 latest.json 的 REL 合同，实测入口硬闸打回不入账。"""

    def test_rel_contract_missing_latest_rejected_at_entry(self):
        tmp = Path(tempfile.mkdtemp(prefix="rel-preflight-"))
        os.environ["LEDGER_CONTRACT_PREFLIGHT"] = "1"
        try:
            L = Ledger(tmp / "ledger.db")
            import ledger.contract_preflight as cp
            orig = cp.default_ssh
            cp.default_ssh = make_ssh(exists={"app-1.2.3.zip"},
                                      latest_json=None)
            # 入口硬闸读真 runner.json 桥表；worktree 无该文件 → 预置桥表
            bridges_orig = cp.load_bridge_table
            cp.load_bridge_table = lambda _root: dict(BRIDGES)
            try:
                with self.assertRaises(PreflightRejected) as cm:
                    L.create_task("REL-1.2.3 mac 发版",
                                  json.dumps(dict(BASE), ensure_ascii=False))
            finally:
                cp.default_ssh = orig
                cp.load_bridge_table = bridges_orig
            self.assertIn("latest.json", cm.exception.summary)
            self.assertEqual(L.conn.execute(
                "SELECT COUNT(*) c FROM tasks").fetchone()["c"], 0)
            self.assertEqual(L.conn.execute(
                "SELECT COUNT(*) c FROM dispatch_contracts"
                ).fetchone()["c"], 0)
            L.close()
            ok("入口硬闸 E2E：缺 latest.json 的 REL 合同 → PreflightRejected，"
               "不入账不建任务")
        finally:
            os.environ.pop("LEDGER_CONTRACT_PREFLIGHT", None)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_rel_endpoint_wiring_diff_failed_at_preflight(self):
        """REL 合同 + repo 内 branch_base...HEAD diff 含未接线 API → 打回。"""
        tmp = Path(tempfile.mkdtemp(prefix="rel-wiring-"))
        repo = tmp / "repo"
        repo.mkdir()
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        def git(*args):
            subprocess.run(["git", "-C", str(repo)] + list(args),
                           check=True, capture_output=True, env={**os.environ, **env})
        git("init", "-q", "-b", "main")
        (repo / "api.py").write_text("x = 1\n")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        git("checkout", "-q", "-b", "feat")
        (repo / "api.py").write_text(
            "x = 1\n" + chr(64) + 'app.route("/api/v1/canonical/messages")\n'
            "def canonical_messages():\n    return {}\n")
        git("add", ".")
        git("commit", "-q", "-m", "add api without wiring")
        ssh = make_ssh(exists={"app-1.2.3.zip", "latest.json"},
                       latest_json=good_latest(), artifact_sha="a" * 64)
        r = run_preflight(dict(BASE, repo=str(repo), branch_base="main"),
                          ssh=ssh, bridges=BRIDGES, repo_root=str(repo),
                          task_id="REL-1.2.3")
        self.assertFalse(r.ok, r.summary())
        f = r.checks["rel_endpoint_wiring"]
        self.assertEqual(f["status"], "failed")
        self.assertTrue(any(i["field"] == "endpoint_wiring"
                            for i in r.issues))
        ok("REL 合同端点接线缺失（真 git diff 无注册）→ preflight 打回")
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    suite = unittest.TestSuite()
    for cls in (TestRelDetection, TestWrapAttachGates,
                TestPreflightReleaseAssets, TestEndpointWiring,
                TestEntryGateE2E):
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    print(f"\nREL release preflight：{len(PASS)} 项通过"
          + ("" if result.wasSuccessful() else "（有失败）"))
    sys.exit(0 if result.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
