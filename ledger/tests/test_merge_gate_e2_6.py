"""E2.6 Merge Gate 测试：审批卡片/批准回路/SHA 失效/合并核验。

运行：cd task-ledger && python3 tests/test_merge_gate_e2_6.py
"""
import json
import http.server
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

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBot:
    def __init__(self):
        self.sent = []
        self.inbox = []          # 模拟群消息 {"body": {"content": json}, "sender": {...}}

    def send(self, text):
        self.sent.append(text)
        return f"msg-{len(self.sent)}"

    def recent_messages(self, n=30):
        return self.inbox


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
    bot, fb = FakeBot(), FakeBridge()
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

    g = MergeGate(L, bot, notify=lambda t: notes.append(t), ssh=ssh,
                  bridges={"h": fb}, now=lambda: time.time())
    return tmp, L, bot, fb, g, notes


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


def extract_token8(card: str) -> str:
    """从卡片文本提取完整批准 token（测试用，模拟人看卡片输入）。"""
    for line in card.splitlines():
        if line.startswith("请回复本群：批 "):
            return line.split()[-1]
    raise AssertionError("卡片缺批准码")


def test_notify_card():
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        assert len(bot.sent) == 1
        card = bot.sent[0]
        assert "待人工合并审批" in card and "HEAD" in card and "基线" in card
        row = L.conn.execute("SELECT approval_token_hash, feishu_message_id"
                             " FROM merge_requests").fetchone()
        assert row["approval_token_hash"] and row["feishu_message_id"] == "msg-1"
        g.tick()   # 已通知不得重发
        assert len(bot.sent) == 1
        ok("1 审批卡片：内容齐全+token 只存 hash+不重复通知")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_approval_and_merge():
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()                              # 发卡片
        token8 = extract_token8(bot.sent[0])
        bot.inbox.append({"body": {"content": json.dumps({"text": f"批 {mr[:8]} {token8}"})},
                          "sender": {"id": "ou_user"}})
        g.tick()      # 轮询到批准并同 tick 执行合并
        row = L.conn.execute("SELECT status, approved_by FROM merge_requests"
                             ).fetchone()
        assert row["status"] == "merged" and row["approved_by"] == "ou_user"
        assert L.get_task(t)["status"] == "merged"
        assert notes and "已合并入 main" in notes[-1]
        ok("2 批准→合并→git 核验→task merged 全链路")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_bad_token_ignored():
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        bot.inbox.append({"body": {"content": json.dumps({"text": f"批 {mr[:8]} 00000000"})},
                          "sender": {"id": "ou_x"}})
        g.tick()
        assert L.conn.execute("SELECT status FROM merge_requests").fetchone()["status"] == "open"
        assert notes and "批准码不匹配" in notes[-1]
        ok("3 批准码错误→忽略+审计")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_sha_change_revokes():
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        token8 = extract_token8(bot.sent[0])
        bot.inbox.append({"body": {"content": json.dumps({"text": f"批 {mr[:8]} {token8}"})},
                          "sender": {"id": "ou_u"}})
        g._poll_approvals()   # 只批准不合并（制造批准与合并间的真实窗口）
        assert L.conn.execute("SELECT status FROM merge_requests").fetchone()["status"] == "approved"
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
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        token8 = extract_token8(bot.sent[0])
        bot.inbox.append({"body": {"content": json.dumps({"text": f"批 {mr[:8]} {token8}"})},
                          "sender": {"id": "ou_u"}})
        g._poll_approvals()   # 只批准不合并（制造批准与合并间的真实窗口）
        assert L.conn.execute("SELECT status FROM merge_requests").fetchone()["status"] == "approved"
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
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        g.tick()
        token8 = extract_token8(bot.sent[0])
        bot.inbox.append({"body": {"content": json.dumps({"text": f"批 {mr[:8]} {token8}"})},
                          "sender": {"id": "ou_u"}})
        g._poll_approvals()   # 只批准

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
    tmp, L, bot, fb, g, notes = fresh()
    try:
        t, aid, mr = mk_awaiting(L, fb)
        MergeGate(L, bot, notify=lambda x: None, ssh=g.ssh,
                  bridges={"h": fb})   # 二次启动：ALTER TABLE 幂等
        g.tick()
        token8 = extract_token8(bot.sent[0])
        bot.inbox.append({"body": {"content": json.dumps({"text": f"批 {mr[:8]} {token8}"})},
                          "sender": {"id": "ou_dec"}})
        g._poll_approvals()   # 只批准：决策记录在批准时落库
        row = L.conn.execute(
            "SELECT decision_record FROM merge_requests").fetchone()
        rec = json.loads(row["decision_record"])
        # FIX-20a：decision_record.head_sha 经 norm_sha 取管道格式第一段
        # （纯 commit SHA）；原始 "shaHEAD|statushash" 保留在 head_sha_raw
        assert rec["mr_id"] == mr and rec["head_sha"] == "shaHEAD"
        assert rec["head_sha_raw"] == "shaHEAD|statushash"
        assert rec["target"] == "main" and rec["base"] == "shaBASE"
        assert rec["approved_by"] == "ou_dec" and rec["token_prefix"] == token8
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
        ok("6 决策记录落库+幂等列+GET /decisions/{mr_prefix} 查询")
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
