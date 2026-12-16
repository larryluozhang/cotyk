"""FIX-9 回归测试：plain 复用会话（workspace_id 空）的 worktree 解析。

事故 2026-11-17 DESK-5/DESK-6：plain 复用会话 attempt.workspace_id 为空、
session meta worktree_path 为空，merge_gate 解析不到 worktree，head 树被算成
空树（e69de29），产生"全删式"假合并冲突。

验收：plain 复用会话建 MR，head 树非空、diff 与实际 worktree 一致；
现有正常 worktree 会话路径不受影响。

运行：cd task-ledger && python3 ledger/tests/test_merge_gate_plain_reuse.py
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger import config as ledger_config  # noqa
from ledger.gates import GateRunner, resolve_wt_path  # noqa
from ledger.merge_gate import MergeGate  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def run(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, shell=True,
                       capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stdout + p.stderr)


def make_local_ssh():
    def ssh(host, cmd):
        return run(cmd)
    return ssh


class PlainReuseBridge:
    """plain 复用会话的桥：get_worktree 404（非 worktree 会话）。"""

    def __init__(self, cwd, meta_keys=("worktree_path", "cwd")):
        self.cwd = cwd
        self.meta_keys = meta_keys

    def _meta(self):
        md = {"backend": "claude", "owner_agent_id": "dispatcher"}
        if "worktree_path" in self.meta_keys:
            md["worktree_path"] = self.cwd
        if "cwd" in self.meta_keys:
            md["cwd"] = self.cwd
        return md

    def session_info(self, sid):
        return self._meta()

    def get_worktree(self, sid):
        raise Exception("404 not a worktree session")

    def busy(self, sid):
        return False

    def create_plain_session(self, cwd, owner_agent_id="", title=""):
        return "plain1"

    def send_prompt(self, sid, text, permission_mode="manual"):
        pass

    def last_text(self, sid, n=30):
        return ""

    def delete_session(self, sid):
        pass


class SilentBridge:
    """连 session_info 都没有的旧桥（测 workspace_id 兜底链）。"""

    def get_worktree(self, sid):
        raise Exception("404")


def make_repo(tmp: Path, ws_id: str = "") -> Path:
    """真实 git 仓：初始提交 + 未跟踪新文件（模拟 agent 交付不提交）。"""
    if ws_id:
        wt = tmp / "worktrees" / ws_id
    else:
        wt = tmp / "wt"
    wt.mkdir(parents=True)
    run("git init -b main && git config user.email t@t && git config user.name t",
        cwd=wt)
    (wt / "README.md").write_text("base\n")
    run("git add -A && git commit -m init", cwd=wt)
    (wt / "feature.txt").write_text("交付内容\n")
    return wt


class _PlainAllocator:
    """测试假 allocator：guarded 转换退化为裸 transition（reject-feedback-01
    之后 gates 依赖；单测无 scheduler 租约）。"""
    def __init__(self, ledger):
        self.L = ledger
    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)
    def transition_attempt_guarded(self, attempt_id, to, **kw):
        return self.L.transition_attempt(attempt_id, to, **kw)


def mk_reviewing(L, wt: Path, ws_id: str = "", previous_session_id: str = ""):
    contract = {"repo": str(wt), "prompt": "干活", "host": "local",
                "target_branch": "main"}
    t = L.create_task("T", json.dumps(contract), force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    previous_attempt_id = None
    if previous_session_id:
        previous_attempt_id = L.create_attempt(t, dispatch_id=f"{t}:a0")
        L.conn.execute("UPDATE attempts SET session_key=?, host_id='h',"
                       " status='failed' WHERE attempt_id=?",
                       (previous_session_id, previous_attempt_id))
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1",
                           supersedes_attempt_id=previous_attempt_id)
    L.transition_task(t, "dispatched", actor_type="d")
    L.transition_task(t, "running", actor_type="d")
    # plain 复用会话：workspace_id 空、session_key 是 plain 会话
    L.conn.execute("UPDATE attempts SET session_key='plain1', host_id='h',"
                   " workspace_id=?, status='completed', version=3"
                   " WHERE attempt_id=?", (ws_id, aid))
    L.transition_task(t, "reviewing", actor_type="d")
    return t, aid


def fresh(tmp: Path):
    L = Ledger(tmp / "ledger.db")
    notes = []
    return L, notes


def test_plain_reuse_meta_cwd():
    """变体 A：session meta 带 worktree_path/cwd（create_plain_session 已落 cwd）。"""
    tmp = Path(tempfile.mkdtemp(prefix="fix9-a-"))
    try:
        wt = make_repo(tmp)
        L, notes = fresh(tmp)
        bridge = PlainReuseBridge(str(wt))
        g = GateRunner(L, {"h": bridge}, notify=lambda t: notes.append(t),
                       ssh_runner=make_local_ssh())
        g.session_allocator = _PlainAllocator(L)
        t, aid = mk_reviewing(L, wt)
        g.tick()
        mr = L.conn.execute("SELECT * FROM merge_requests").fetchone()
        assert mr is not None, f"未建 MR，notes={notes}"
        # head 树非空（DESK-5/6 事故本体）：MR 绑定的 head 必须是真实提交
        # sha，且该 sha 的 tree 非空树（e69de29 = 空树，曾是"全删式"假冲突
        # 的根因）。MRG-LOOP-20261208-1 起 head 口径统一为纯 commit sha
        # （不再拼工作区指纹），故此处直接从 git 侧核验 tree。
        head = mr["head_sha"]
        assert head and "|" not in head, f"head 应为纯 commit sha: {head!r}"
        rc_t, out_t = g.ssh("local", f"git -C {wt} rev-parse {head}^{{tree}}")
        assert rc_t == 0 and out_t.strip(), f"head tree 取不到: {out_t!r}"
        assert out_t.strip() != "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391", \
            "head 树为空 = DESK-5/6 空树误判复发"
        # diff 与实际 worktree 一致：能看到未跟踪交付文件
        rc, out = g.ssh("local", g._diff_cmd(str(wt), names_only=True))
        assert rc == 0 and "feature.txt" in out
        # merge_gate 侧解析 + 分支兜底
        mg = MergeGate(L, notify=lambda t: notes.append(t),
                       ssh=make_local_ssh(), bridges={"h": bridge})
        att = L.get_attempt(aid)
        assert mg._wt_path(att) == str(wt)
        assert mg._branch_of(aid, "local") == "main"
        ok("1 plain 复用会话（meta cwd）：head 非空 + diff 一致 + 分支解析")
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_plain_reuse_session_info_missing():
    """变体 B：旧桥连 session_info 都没有 → supersedes 链找回现场。"""
    tmp = Path(tempfile.mkdtemp(prefix="fix9-b-"))
    try:
        wt = make_repo(tmp)
        L, notes = fresh(tmp)
        t, aid = mk_reviewing(L, wt, previous_session_id="wt1")
        old_bridge = PlainReuseBridge(str(wt), meta_keys=("cwd",))
        # 新 attempt 无 meta；链上旧会话走 session meta（旧桥仅 cwd）
        got = resolve_wt_path(L, {"h": old_bridge}, L.get_attempt(aid))
        assert got == str(wt), f"supersedes 链解析失败: {got!r}"
        ok("2 supersedes 链兜底：旧会话 meta 找回现场")
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_plain_reuse_workspace_id_fallback():
    """变体 C：无任何 session meta → attempt.workspace_id 拼 WORKTREE_DIR。"""
    tmp = Path(tempfile.mkdtemp(prefix="fix9-c-"))
    old_dir = ledger_config.WORKTREE_DIR
    ledger_config.WORKTREE_DIR = tmp / "worktrees"
    try:
        wt = make_repo(tmp, ws_id="abc123")
        L, notes = fresh(tmp)
        got = resolve_wt_path(L, {"h": SilentBridge()},
                              {"session_key": "plain1", "host_id": "h",
                               "workspace_id": "abc123"})
        assert got == str(wt), f"workspace_id 兜底失败: {got!r}"
        ok("3 workspace_id 拼接 WORKTREE_DIR 兜底（复用路径回填场景）")
    finally:
        ledger_config.WORKTREE_DIR = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def test_normal_worktree_unchanged():
    """现有正常 worktree 会话路径不受影响：get_worktree 仍第一优先。"""
    tmp = Path(tempfile.mkdtemp(prefix="fix9-d-"))
    try:
        wt = make_repo(tmp)
        L, notes = fresh(tmp)

        class NormalBridge:
            def get_worktree(self, sid):
                return {"path": "/wt-normal", "branch": "bridge/x", "ws_id": "w1"}

            def session_info(self, sid):
                return {"cwd": "/decoy-cwd", "worktree_path": "/decoy-meta"}

        got = resolve_wt_path(L, {"h": NormalBridge()},
                              {"session_key": "s1", "host_id": "h",
                               "workspace_id": "w1"})
        assert got == "/wt-normal", f"正常路径被改变: {got!r}"
        ok("4 正常 worktree 会话：get_worktree 仍第一优先")
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_plain_reuse_meta_cwd()
    test_plain_reuse_session_info_missing()
    test_plain_reuse_workspace_id_fallback()
    test_normal_worktree_unchanged()
    print(f"\n{len(PASS)}/{len(PASS)} passed")
