"""E2.6 Merge Gate 测试：审批 token 生成/app 批准回路/SHA 失效/合并核验。

FEISHU-RETIRE：飞书轮询通道已退役，批准动作统一走 app
（POST /api/v1/approve；approval_token 经 inbox 卡下发）。

运行：cd task-ledger && python3 tests/test_merge_gate_e2_6.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import HTTPServer  # noqa: F401 (经 merge_gate 复用同一 handler 体系)
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.merge_gate import HTTPServer, MergeGate, _DecisionHandler, _hash  # noqa

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBridge:
    def __init__(self):
        self.wt = {"path": "/wt", "branch": "bridge/test", "ws_id": "w1",
                   "base": "shaBASE"}

    def get_worktree(self, sid):
        return dict(self.wt)


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="mg-test-"))
    L = Ledger(tmp / "ledger.db")
    # test_decision_record_and_api 在 HTTP 服务线程调 gate.get_decision
    # 只读查询，属确知串行只读场景，显式关跨线程守卫。
    L.conn.allow_cross_thread()
    fb = FakeBridge()
    notes = []

    def ssh(host, cmd):
        if "merge --no-ff" in cmd:
            return 0, "merged"
        if "merge-base --is-ancestor" in cmd:
            return 0, ""
        if "rev-parse HEAD" in cmd:
            return 0, "shaHEAD\nstatushash\n"
        # FIX-23c：合并前基线校验（rev-parse {target} origin/{target}）
        # 与自动 merge origin/{target} 重试——默认环境视为已对齐（origin/main
        # 解析为同一 sha），新校验才可走通，不阻断既有 happy-path。
        if "git rev-parse main origin/main" in cmd:
            return 0, "shaBASE\nshaBASE\n"
        if "git merge --ff-only origin/main" in cmd:
            return 0, "Already up to date."
        return 0, ""

    g = MergeGate(L, notify=lambda t: notes.append(t), ssh=ssh,
                  bridges={"h": fb}, now=lambda: time.time())
    return tmp, L, fb, g, notes


def mk_awaiting(L, fb, head="shaHEAD|statushash"):
    t = L.create_task("T", json.dumps({"repo": "/r", "prompt": "p", "host": "h",
                                       "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="d")
    L.transition_task(t, "running", actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " workspace_id='w1', status='completed', version=3"
                   " WHERE attempt_id=?", (aid,))
    L.transition_task(t, "reviewing", actor_type="d")
    L.transition_task(t, "awaiting_merge", actor_type="d")
    mr = "mr" + "0" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, head, "main", "shaBASE", "sha256:x", "open",
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return t, aid, mr


def app_client(db_path):
    """FastAPI TestClient（app 审批通道；关鉴权同 CP-AUTH-01 单测口径）。"""
    os.environ["LEDGER_DB"] = str(db_path)
    os.environ["LEDGER_API_AUTH"] = "0"
    return TestClient(create_app())


class _env_guard:
    """保存/恢复 LEDGER_DB/LEDGER_API_AUTH，防测试间环境泄漏。"""

    def __enter__(self):
        self._old = {k: os.environ.get(k) for k in
                     ("LEDGER_DB", "LEDGER_API_AUTH")}
        return self

    def __exit__(self, *a):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_notify_card():
    tmp, L, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        row = L.conn.execute("SELECT approval_token_hash, approval_expires_at"
                             " FROM merge_requests").fetchone()
        assert row["approval_token_hash"], "审批 token 必须落库（只存 hash）"
        assert row["approval_expires_at"]
        assert any("待人工合并审批" in n and "app 待审核区" in n
                   for n in notes), notes
        g.tick()   # 已生成凭证不得重复生成
        assert L.conn.execute(
            "SELECT approval_token_hash FROM merge_requests"
        ).fetchone()["approval_token_hash"] == row["approval_token_hash"]
        ok("1 审批凭证：token 只存 hash+不重复生成+指引走 app 待审核区")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_approval_and_merge():
    if TestClient is None:
        print("  - 2 批准→合并全链路（跳过：缺 fastapi/httpx）")
        return
    tmp, L, fb, g, notes = fresh()
    with _env_guard():
        client = app_client(tmp / "ledger.db")
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()                              # 生成审批 token
        card = next(i for i in client.get("/api/v1/inbox").json()["items"]
                    if i["kind"] == "merge_approval")
        token = card["approval_token"]
        r = client.post("/api/v1/approve",
                        json={"mr_prefix": mr[:8], "token": token})
        assert r.status_code == 200, r.text
        g.tick()      # 批准后同 tick 执行合并
        row = L.conn.execute("SELECT status, approved_by FROM merge_requests"
                             ).fetchone()
        assert row["status"] == "merged" and row["approved_by"] == "app"
        assert L.get_task(t)["status"] == "merged"
        assert notes and "已合并入 main" in notes[-1]
        ok("2 app 批准→合并→git 核验→task merged 全链路")
        client.close()
    L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_bad_token_ignored():
    if TestClient is None:
        print("  - 3 批准码错误（跳过：缺 fastapi/httpx）")
        return
    tmp, L, fb, g, notes = fresh()
    with _env_guard():
        client = app_client(tmp / "ledger.db")
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        r = client.post("/api/v1/approve",
                        json={"mr_prefix": mr[:8], "token": "00000000"})
        assert r.status_code == 403, r.text
        assert L.conn.execute("SELECT status FROM merge_requests"
                              ).fetchone()["status"] == "open"
        ok("3 批准码错误→403 拒绝且 MR 保持 open")
        client.close()
    L.close(); shutil.rmtree(tmp, ignore_errors=True)


def _approve_via_api(L, g, mr, client=None, own_client=None):
    """测试辅助：经 app API 批准 open MR（等价旧飞书「批 <mr8> <token8>」）。"""
    g.tick()  # 生成 token
    if client is None:
        with _env_guard():
            client = app_client(L.db_path)
            card = next(i for i in client.get("/api/v1/inbox").json()["items"]
                        if i["kind"] == "merge_approval")
            r = client.post("/api/v1/approve",
                            json={"mr_prefix": mr[:8],
                                  "token": card["approval_token"]})
            assert r.status_code == 200, r.text
            client.close()
        return
    card = next(i for i in client.get("/api/v1/inbox").json()["items"]
                if i["kind"] == "merge_approval")
    r = client.post("/api/v1/approve",
                    json={"mr_prefix": mr[:8],
                          "token": card["approval_token"]})
    assert r.status_code == 200, r.text


def test_sha_change_revokes():
    tmp, L, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        _approve_via_api(L, g, mr)
        assert L.conn.execute("SELECT status FROM merge_requests"
                              ).fetchone()["status"] == "approved"
        # FIX-HEADFINGER（2026-11-21）：completed attempt 只看 commit SHA 段
        # ——指纹把门禁重验的 pytest 未跟踪垃圾当漂移 → 批准-撤销死循环
        # （RC-01 task 0af5021da134 实证）。SHA 变仍撤销，指纹变不再撤销。
        # 窗口内 agent 又提交了新 commit → SHA 变 → 下一轮撤销且不得执行合并
        def ssh2(host, cmd):
            if "rev-parse HEAD" in cmd:
                return 0, "shaHEAD2\nNEWHASH\n"
            if "merge" in cmd:
                raise SystemExit("FATAL: 漂移后仍执行合并")
            return 0, ""
        g.ssh = ssh2
        g.tick()
        row = L.conn.execute("SELECT status FROM merge_requests").fetchone()
        assert row["status"] == "revoked", row["status"]
        assert L.get_task(t)["status"] == "reviewing"
        ok("4 批准后 commit SHA 漂移→批准撤销+任务回 reviewing 重验")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_fingerprint_only_drift_not_revoked():
    tmp, L, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        _approve_via_api(L, g, mr)
        assert L.conn.execute("SELECT status FROM merge_requests"
                              ).fetchone()["status"] == "approved"
        # 窗口内门禁重验的 pytest 在 worktree 留未跟踪垃圾 → 仅指纹变
        # （commit SHA 不变）→ FIX-HEADFINGER：不得撤销批准，照常合并
        def ssh2(host, cmd):
            if "merge --no-ff" in cmd:
                return 0, "merged"
            if "merge-base --is-ancestor" in cmd:
                return 0, ""
            if "rev-parse HEAD" in cmd:
                return 0, "shaHEAD\ntmp_pytest_junk\n"
            # FIX-23c：基线校验视为已对齐（同 happy-path，不引入漂移）
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        g.ssh = ssh2
        g.tick()
        row = L.conn.execute("SELECT status FROM merge_requests").fetchone()
        assert row["status"] == "merged", row["status"]
        assert L.get_task(t)["status"] == "merged"
        ok("4b 仅指纹漂移(SHA 未变+completed)→不撤销批准照常合并")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_merge_conflict():
    tmp, L, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        _approve_via_api(L, g, mr)

        def ssh_conflict(host, cmd):
            if "merge --no-ff" in cmd:
                return 1, "CONFLICT (content): 冲突"
            # 冲突自救路径：冲突 stage 取不到对象（非 add/add 同内容），
            # 保持未合并 → 真冲突转人工，不得被误判自动消解
            if 'rev-parse ":2:' in cmd or 'rev-parse ":3:' in cmd:
                return 1, ""
            if "rev-parse HEAD" in cmd:
                return 0, "shaHEAD\nstatushash\n"
            # FIX-23c：基线校验视为已对齐，让冲突发生在真正的 merge 步骤
            if "git rev-parse main origin/main" in cmd:
                return 0, "shaBASE\nshaBASE\n"
            if "git merge --ff-only origin/main" in cmd:
                return 0, "Already up to date."
            return 0, ""
        g.ssh = ssh_conflict
        g.tick()
        assert L.conn.execute("SELECT status FROM merge_requests").fetchone()["status"] == "merge_conflict"
        task = L.get_task(t)
        assert task["status"] == "blocked" and task["blocked_reason"] == "merge_conflict"
        ok("5 合并冲突→merge_conflict+task blocked(merge_conflict) 等人工")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_decision_record_and_api():
    tmp, L, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        MergeGate(L, notify=lambda x: None, ssh=g.ssh,
                  bridges={"h": fb})   # 二次启动：ALTER TABLE 幂等
        _approve_via_api(L, g, mr)
        row = L.conn.execute(
            "SELECT decision_record FROM merge_requests").fetchone()
        # FEISHU-RETIRE 后 app 批准为唯一入口，decision_record 由 API 侧
        # 在批准时同口径写入（原飞书轮询路径在 merge_gate._poll_approvals）。
        assert row["decision_record"], "app 批准必须落 decision_record"
        rec = json.loads(row["decision_record"])
        assert rec["mr_id"] == mr and rec["head_sha"] == "shaHEAD"
        assert rec["head_sha_raw"] == "shaHEAD|statushash"
        assert rec["target"] == "main" and rec["base"] == "shaBASE"
        assert rec["approved_by"] == "app"
        assert set(rec["gates"]) == {"G0", "G1", "G2"}
        # 查询接口：短码前缀命中 → 200 JSON；未命中 → 404
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        handler = type("H", (_DecisionHandler,),
                       {"gate": g})
        srv = HTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/v1/decisions/{mr[:8]}") as r:
                assert json.load(r) == rec
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/v1/decisions/zzzzzzzz")
                raise AssertionError("未命中应 404")
            except urllib.error.HTTPError as e:
                assert e.code == 404
        finally:
            srv.shutdown(); srv.server_close()
        ok("6 决策记录查询接口：GET /decisions/{mr_prefix} 命中 200/未命中 404")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_notify_card()
    test_approval_and_merge()
    test_bad_token_ignored()
    test_sha_change_revokes()
    test_fingerprint_only_drift_not_revoked()
    test_merge_conflict()
    test_decision_record_and_api()
    print(f"\nE2.6 merge gate 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
