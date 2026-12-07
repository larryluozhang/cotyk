"""E2.2 Dispatcher 测试：fake bridge 全流程 + 幂等 + 恢复对账。

运行：cd task-ledger && python3 tests/test_dispatch_e2_2.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBridge:
    """内存 bridge：busy 由 send_prompt 置真、finish 置假。"""

    def __init__(self):
        self.sessions = {}
        self.by_did = {}
        self.prompts = []
        self.n = 0

    def create_worktree_session(self, repo, dispatch_id):
        assert dispatch_id not in self.by_did, f"重复 spawn! {dispatch_id}"
        self.n += 1
        sid = f"s{self.n}"
        self.sessions[sid] = {"busy": False, "did": dispatch_id,
                              "ws": {"ws_id": f"ws{self.n}",
                                     "branch": f"bridge/{self.n:04d}",
                                     "path": f"/tmp/ws{self.n}"}}
        self.by_did[dispatch_id] = sid
        return sid

    def get_worktree(self, sid):
        return self.sessions[sid]["ws"]

    def _create_session(self, request):
        # session 控制平面桥面（SESSION_CONTROL_PLANE.md）：旧
        # create_worktree_session fixture 迁移——创建授权只走 allocator
        meta = request["metadata"]
        return self.create_worktree_session(meta["cwd"], meta["dispatch_id"])

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append((sid, text))
        self.sessions[sid]["busy"] = True

    def sessions(self):
        return [{"id": k, "busy": v["busy"], "dispatch_id": v["did"]}
                for k, v in self.sessions.items()]

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        # 会话不存在抛异常（复用判定 usable=False）；updated_at 可控
        if sid not in self.sessions:
            raise KeyError(sid)
        return {"backend": json.loads(CONTRACT).get("backend", "claude"),
                "busy": self.sessions[sid]["busy"],
                "updated_at": getattr(self, "info_updated_at", "")}

    def busy(self, sid):
        return self.sessions.get(sid, {}).get("busy", False)

    def finish(self, sid):
        self.sessions[sid]["busy"] = False


CONTRACT = json.dumps({"repo": "/tmp/repo", "prompt": "创建文件 a.txt 内容 ok",
                       "backend": "claude", "host": "fake"})


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="dispatch-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = FakeBridge()
    notes = []
    d = Dispatcher(L, {"fake": fb}, notify=lambda t: notes.append(t),
                   ssh=lambda h, c: (0, "[main abc1234] task x"))  # 模拟有提交
    return tmp, L, fb, d, notes


def test_full_flow():
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        assert len(fb.sessions) == 1 and len(fb.prompts) == 1
        assert L.get_task(t)["status"] == "running"
        att = L.latest_attempt(t)
        assert att["status"] == "running" and att["session_key"] == "s1"
        assert att["workspace_id"] == "ws1"
        d.tick()  # 运行中再 tick：不得重复 spawn
        assert len(fb.sessions) == 1, "运行中重复派单!"
        fb.finish("s1")
        d.tick()
        # 门禁默认 G0/G1 无命令配置=auto-pass：reviewing → 直接聚合到 awaiting_merge
        assert L.get_task(t)["status"] == "awaiting_merge", L.get_task(t)["status"]
        assert L.latest_attempt(t)["status"] == "completed"
        mr = L.conn.execute("SELECT * FROM merge_requests WHERE task_id=?",
                            (t,)).fetchone()
        assert mr is not None, "门禁全过应建 merge_request"
        assert notes and ("reviewing" in notes[0] or "门禁全过" in notes[-1])
        ok("1 全流程：派单→busy→完成→门禁聚合→awaiting_merge+MR，运行中不重复 spawn")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_reattach():
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        assert len(fb.sessions) == 1
        # 模拟崩溃丢记录：session_key 清空 + 回 launching（ledger 未记回执的窗口）
        aid = L.latest_attempt(t)["attempt_id"]
        L.conn.execute("UPDATE attempts SET session_key='', status='launching'"
                       " WHERE attempt_id=?", (aid,))
        d.recover()
        att = L.get_attempt(aid)
        assert att["session_key"] == "s1", f"未按 dispatch_id 找回会话: {att}"
        assert att["status"] == "running"
        assert len(fb.sessions) == 1, "恢复时重复 spawn!"
        ok("2 恢复对账：按 dispatch_id 找回会话，不重复 spawn")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_orphan_redispatch():
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        aid = L.latest_attempt(t)["attempt_id"]
        # 对账无果：会话被外力删除 + 租约过期( suspected )
        fb.sessions.clear(); fb.by_did.clear()
        L.transition_attempt(aid, "suspected", actor_type="system", actor_id="reconcile")
        d.recover()
        att = L.get_attempt(aid)
        assert att["status"] == "lost" and "orphan" in (att["exit_reason"] or "")
        # 下 tick 以新 attempt 重派（新 dispatch_id 窗口）
        L.transition_task(t, "pending", actor_type="dispatcher")  # failed→pending
        d.tick()
        assert len(fb.sessions) == 1
        att2 = L.latest_attempt(t)
        assert att2["attempt_no"] == 2 and att2["status"] == "running"
        assert att2["supersedes_attempt_id"] == aid, "重派必须挂替代链"
        ok("3 孤儿恢复：对账无果→failed(retryable)→新 attempt 重派且挂 supersedes")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_lost_completion_recovery():
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        aid = L.latest_attempt(t)["attempt_id"]
        # 模拟：调度器重启前活儿已干完（会话 idle），但完成事件丢失；
        # 宽限判定：started_at 在 200s 前（>90s grace）
        fb.finish("s1")
        fb.sessions["s1"]["busy"] = False
        import datetime as _dt
        old = (_dt.datetime.now(_dt.timezone.utc)
               - _dt.timedelta(seconds=200)).isoformat()
        L.conn.execute("UPDATE attempts SET session_key='', status='launching',"
                       " started_at=? WHERE attempt_id=?", (old, aid))
        d.recover()
        att = L.get_attempt(aid)
        assert att["status"] == "completed", att["status"]
        assert L.get_task(t)["status"] == "reviewing"
        ok("5 完成丢失恢复：reattach 时 idle+有活动→completed+reviewing")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_bad_inputs():
    tmp, L, fb, d, notes = fresh()
    try:
        bad = L.create_task("bad", "不是JSON")
        L.transition_task(bad, "pending", actor_type="planner")
        far = L.create_task("far", json.dumps(
            {"repo": "/x", "prompt": "p", "host": "nowhere"}))
        L.transition_task(far, "pending", actor_type="planner")
        d.tick()
        assert L.get_task(bad)["status"] == "blocked"
        assert L.get_task(bad)["blocked_reason"] == "bad_contract"
        assert L.get_task(far)["status"] == "blocked"
        assert len(fb.sessions) == 0
        ok("4 坏合同→failed / 无 bridge→blocked，均不产生副作用")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_dir_drift():
    """空交付 + 原仓库出现产出文件 → 判目录漂移（DIRFT）而非普通空交付。"""
    tmp, L, fb, d, notes = fresh()
    status_lines = ("?? app/src/App.kt\n"
                    " M app/src/main/res/layout/item.xml\n"
                    "?? notes.txt\n")
    calls = []

    def ssh(host, cmd):
        calls.append(cmd)
        if "git add -A" in cmd:
            return 0, ""  # 自动提交：无新提交 → 空交付分支
        if "rev-list" in cmd:
            return 0, "0\n"  # 累计交付检查：worktree 分支无提交 → 允许空交付判定
        return 0, status_lines  # 原仓库 git status：有产出漂移
    d._ssh = ssh
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        fb.finish("s1")
        d.tick()
        # 空交付护栏（2026-11-18 FED-0）：busy→idle 首次不立即收卷，先 nudge
        # 催交（上限 2 次），工人仍无提交才判 empty_delivery/DIRFT。模拟工人
        # 被催后依然空停：每个 busy→idle 周期补一轮 finish+tick。
        for _ in range(3):
            if L.latest_attempt(t)["status"] != "running":
                break
            fb.finish("s1")
            d.tick()
        att = L.latest_attempt(t)
        assert att["status"] == "failed", att["status"]
        kind = L.conn.execute(
            "SELECT meta_json FROM artifacts WHERE attempt_id=? AND"
            " kind='dir_drift'", (att["attempt_id"],)).fetchone()
        assert kind, "应落 dir_drift artifact"
        files = json.loads(kind["meta_json"])["drift_files"]
        assert "App.kt" in files and "item.xml" in files
        assert "notes.txt" not in files, "非产出类文件不算漂移证据"
        fbk = L.conn.execute(
            "SELECT meta_json FROM artifacts WHERE task_id=? AND"
            " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1",
            (t,)).fetchone()
        comment = json.loads(fbk["meta_json"])["comments"][0]
        assert "原仓库 /tmp/repo" in comment and "worktree 目录 /tmp/ws1" in comment
        assert any("目录漂移" in n for n in notes)
        # 重派后 prompt 注入精准移动指令（retry 自动续派）
        d.tick()
        later = [p for s, p in fb.prompts[1:]]
        assert any("移动到 /tmp/ws1" in p for p in later), later
        ok("6 目录漂移：空交付+原仓库产出→DIRFT 判定+精准返工指令")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_full_flow()
    test_recovery_reattach()
    test_recovery_orphan_redispatch()
    test_lost_completion_recovery()
    test_dir_drift()
    test_bad_inputs()
    print(f"\nE2.2 dispatcher 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
