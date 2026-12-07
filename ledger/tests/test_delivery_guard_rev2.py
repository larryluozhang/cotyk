"""空交付护栏 rev2 失效点修复单测（2026-11-29）。

覆盖四个失效点修复（合同 background rev2）：
- lost/stale 后迟到交付（半提交态）→ 恢复路径先发补交 nudge，不直接收卷/误杀；
- 调度器重启后 _seen_busy 持久化/桥侧 busy 现查回填 → 护栏仍触发 nudge；
- attempt_silent 判定加第二信号（rollout/转录 mtime 近 10 分钟活跃）→ 不误杀；
- 半提交态（commit 了但新文件 untracked / 改了未 commit）→ nudge 补交而非放行。

运行：cd task-ledger && python3 tests/test_delivery_guard_rev2.py
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa
from ledger.monitor import SEEN_BUSY_META_KEY  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class GuardBridge:
    """可控 bridge：busy/快照/会话活性/提示记录全可编排。"""

    def __init__(self):
        self.busy_map = {}
        self.snap = {"commits_ahead": 0, "dirty": False, "untracked": [],
                     "files": [], "base": "sha0", "branch": "b1", "path": "/wt"}
        self.prompts = []          # (sid, text) 经桥发出的所有 prompt
        self.info_updated_at = ""  # session_info.updated_at（rollout mtime 折算）
        self.fail = False

    def busy(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return self.busy_map.get(sid, False)

    def get_worktree(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return dict(self.snap)

    def session_info(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return {"busy": self.busy_map.get(sid, False),
                "backend": "claude",
                "updated_at": self.info_updated_at,
                "metadata": {"worktree_path": "/wt", "backend": "claude",
                             "resolved_backend": "claude", "host_id": "h"}}

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append((sid, text))
        self.busy_map[sid] = True

    def _create_session(self, request):
        # session 控制平面创建授权（首次派单）；复用 session_key s1
        self.busy_map.setdefault("s1", False)
        return "s1"

    def finish(self, sid):
        self.busy_map[sid] = False

    def touch_lease(self, *a, **k):
        pass

    def find_by_dispatch_id(self, did):
        return None


CONTRACT = json.dumps({"repo": "/r", "prompt": "p", "host": "h",
                       "backend": "claude"})


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="guard-rev2-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = GuardBridge()
    notes = []
    d = Dispatcher(L, {"h": fb}, notify=lambda t: notes.append(t))
    assert d.session_allocator.guard_scheduler()
    return tmp, L, fb, d, notes


def simulate_restart(L, fb, notes):
    """模拟调度器重启：旧实例租约过期（进程已死不再续约），新实例接管。

    真实重启里旧调度器进程消失、租约 120s 自然过期；测试直接把它写成
    过去时，让新 Dispatcher 的 guard_scheduler 能接管（SchedulerFenced
    只挡"另一调度器持有效租约"，过期租约正常让位并 epoch+1）。
    """
    L.conn.execute(
        "UPDATE session_scheduler_leases SET lease_until=?"
        " WHERE scope='session-control-plane'",
        ("2000-01-01T00:00:00+00:00",))
    from ledger.dispatch import Dispatcher
    d2 = Dispatcher(L, {"h": fb}, notify=lambda t: notes.append(t))
    assert d2.session_allocator.guard_scheduler(), "重启后新实例应接管租约"
    return d2


def mk_running(d, L, fb, aid_suffix="a1"):
    import datetime as dt
    t = L.create_task("T", CONTRACT)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:{aid_suffix}")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    deadline = dt.datetime.fromtimestamp(
        time.time() + 120 * 60, dt.timezone.utc).isoformat()
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='running', version=2, deadline_at=?"
                   " WHERE attempt_id=?", (deadline, aid))
    fb.busy_map["s1"] = True
    return t, aid


# ---------- 失效点 1：重启后护栏不失明 ----------

def test_restart_guard_still_nudges_empty_delivery():
    """模拟调度器重启：_seen_busy 内存态丢失，持久态+桥侧 busy 现查回填，
    busy→idle 翻转仍触发补交 nudge 而非直接收卷。"""
    tmp, L, fb, d, notes = fresh()
    # 无提交且 worktree 干净 → 真空交付场景
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n")
    try:
        t, aid = mk_running(d, L, fb)
        d.tick()                      # busy：_seen_busy 记录 + 持久化
        assert aid in d._seen_busy
        row = L.conn.execute(
            "SELECT value FROM dispatcher_meta WHERE key=?",
            (SEEN_BUSY_META_KEY,)).fetchone()
        assert row and aid in json.loads(row["value"]), "seen_busy 应持久化"
        # 模拟重启：新 Dispatcher 实例（内存态清零），持久态仍在
        d2 = simulate_restart(L, fb, notes)
        d2._ssh = d2.monitor._ssh = lambda host, cmd: (0, "0\n")
        assert aid in d2._seen_busy, "重启后应从持久态回填 seen_busy"
        fb.finish("s1")               # 工人空停一轮（无 commit）
        d2.tick()
        att = L.get_attempt(aid)
        assert att["status"] == "running", \
            f"空交付应先 nudge 而非收卷: {att['status']}"
        assert any("分支上没有任何提交" in p for _, p in fb.prompts), \
            "重启后护栏应发出补交 nudge"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt.continue_nudge'"
            " AND aggregate_id=?", (aid,)).fetchone()
        assert ev, "应记 attempt.continue_nudge 事件"
        ok("重启后护栏不失明：持久化 seen_busy + 空交付仍走 nudge 不收卷")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_restart_guard_rehydrates_from_bridge_busy():
    """持久态缺失（旧库升级）：用桥侧当前 busy 现查回填 seen_busy。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n")
    try:
        t, aid = mk_running(d, L, fb)
        # 模拟旧版本遗留：持久态为空（从未写过 dispatcher_meta）
        L.conn.execute("DELETE FROM dispatcher_meta WHERE key=?",
                       (SEEN_BUSY_META_KEY,))
        d2 = simulate_restart(L, fb, notes)
        d2._ssh = d2.monitor._ssh = lambda host, cmd: (0, "0\n")
        assert aid not in d2._seen_busy
        d2._watch()                   # busy 现查回填
        assert aid in d2._seen_busy, "桥侧 busy 现查应回填 seen_busy"
        ok("持久态缺失时桥侧 busy 现查回填 seen_busy")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 失效点 2：attempt_silent 第二信号（rollout 活性） ----------

def test_silent_exempt_when_rollout_active():
    """快照静止但会话 rollout/转录 mtime 近 10 分钟内有更新 → 不判 silent。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n")
    try:
        from datetime import datetime, timezone
        t, aid = mk_running(d, L, fb)
        # 快照静止 + 转录刚更新（大改造任务读多写少场景）
        fb.info_updated_at = datetime.now(timezone.utc).isoformat()
        now = time.time()
        d.monitor.tick(now)   # 先建立真实快照基线（snap_key/snap_at 一致）
        d.monitor._snap_at[aid] = now - 4000   # 快照 4000s 无变化（>30min 上限）
        d.monitor.tick(now)
        att = L.get_attempt(aid)
        assert att["status"] == "running", \
            f"rollout 活跃不得判 silent: {att['status']}"
        assert aid not in d.monitor._flagged
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type="
            "'attempt_silent_activity_exempt' AND payload_json LIKE ?",
            (f"%{aid}%",)).fetchone()
        assert ev, "应记 attempt_silent_activity_exempt 事件"
        assert not fb.prompts, "活跃豁免不应发唤醒 prompt（工人正在干活）"
        ok("attempt_silent 第二信号：rollout 活跃豁免不误杀")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_silent_still_kills_when_rollout_stale():
    """快照静止且 rollout 也长期不更新（>10min）→ 不豁免，维持原判死路径
    （busy 且快照静止且转录也死 = 真卡死，与既有语义一致判 lost）。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n")
    try:
        from datetime import datetime, timezone, timedelta
        t, aid = mk_running(d, L, fb)
        fb.info_updated_at = (datetime.now(timezone.utc)
                              - timedelta(minutes=30)).isoformat()
        now = time.time()
        d.monitor.tick(now)   # 建立真实快照基线
        d.monitor._snap_at[aid] = now - 4000
        d.monitor.tick(now)     # 先走恢复诊断（唤醒）
        att = L.get_attempt(aid)
        assert att["status"] == "lost" and "attempt_silent" in att["exit_reason"], \
            f"rollout 不活跃不豁免，维持判死: {att['status']}"
        assert not any("attempt_silent_activity_exempt" in
                       (e or "") for e in [json.dumps(
                           dict(r), ensure_ascii=False) for r in L.conn.execute(
                               "SELECT event_type FROM events").fetchall()]), \
            "不得记活跃豁免事件"
        ok("rollout 不活跃不豁免：维持原 silent 判死路径（lost）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 失效点 1+3：stale 半提交态先补交 nudge ----------

def mk_stale(d, L, fb):
    t = L.create_task("T", CONTRACT)
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.transition_attempt(aid, "running", actor_type="dispatcher")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    L.transition_attempt(aid, "suspected", actor_type="system",
                         actor_id="monitor", payload={"reason": "attempt_silent"})
    L.transition_attempt(aid, "lost", actor_type="system",
                         actor_id="monitor", payload={"reason": "attempt_silent"})
    L.transition_attempt(aid, "stale", actor_type="human",
                         actor_id="app", payload={"action": "redispatch"})
    L.transition_task(t, "failed", actor_type="dispatcher",
                      payload={"reason": "attempt_silent"})
    L.conn.execute("UPDATE attempts SET host_id='', session_key='s1'"
                   " WHERE attempt_id=?", (aid,))
    fb.busy_map["s1"] = False    # lost/stale 后会话空闲（可接收补交 prompt）
    return t, aid


def test_stale_dirty_worktree_nudged_before_rescue():
    """lost/stale 后工人完成交付但半提交（无 commit + worktree 脏）：
    恢复路径先发补交 nudge（复用 RecoveryController 出口），不直接收卷。"""
    tmp, L, fb, d, notes = fresh()
    # rev-list 0 提交 + git status 非空（脏）→ 半提交态
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n M ledger/x.py\n")
    try:
        t, aid = mk_stale(d, L, fb)
        d.recover()
        assert L.get_attempt(aid)["status"] == "stale", \
            f"补交 nudge 阶段不得直接复活收卷: {L.get_attempt(aid)['status']}"
        assert L.get_task(t)["status"] == "failed"
        assert any("git status" in p and "commit" in p for _, p in fb.prompts), \
            f"应向会话发补交 nudge: {fb.prompts}"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type="
            "'stale_delivery_commit_nudged' AND payload_json LIKE ?",
            (f"%{aid}%",)).fetchone()
        assert ev, "应记 stale_delivery_commit_nudged 事件"
        assert any("补交" in n for n in notes), "应发补交通知"
        ok("stale 半提交态：先补交 nudge 催 commit，不直接收卷/误杀")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_stale_dirty_nudge_budget_capped_then_rescue():
    """补交 nudge 每 attempt 上限 2 次：催了仍不 commit（持续半提交）→
    预算耗尽后退回原复活路径（收卷侧 _commit_delivery 自动提交兜底，不丢交付）。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "0\n M ledger/x.py\n")
    try:
        t, aid = mk_stale(d, L, fb)
        # 直调 _recover_stale_delivery 模拟多个 tick 重扫（recover() 的增量
        # 游标在 stale 行 updated_at 未变时不重复扫描，是既有锁风暴治理语义；
        # 本测关注 nudge 预算封顶后的退回复活，绕开游标直调单条路径）。
        for _ in range(2):
            assert d._recover_stale_delivery(aid) is True
            assert L.get_attempt(aid)["status"] == "stale"
            # 收尾在途动作，模拟下一 tick 重新评估
            inflight = d.recovery_controller.inflight_of(aid)
            if inflight:
                d.recovery_controller.finish_recovery(
                    inflight["recovery_id"], ok=True, evidence={"detail": "t"})
        nudges = L.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE event_type="
            "'attempt.continue_nudge' AND aggregate_id=?", (aid,)).fetchone()["c"]
        assert nudges == 2, f"nudge 应封顶 2 次: {nudges}"
        assert d._recover_stale_delivery(aid) is True   # 第 3 次：预算耗尽 → 退回复活
        assert L.get_attempt(aid)["status"] == "launching", \
            f"补交预算耗尽应退回复活: {L.get_attempt(aid)['status']}"
        assert L.get_task(t)["status"] == "pending"
        ok("补交 nudge 封顶 2 次后退回复活路径（收卷侧自动提交兜底）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_stale_clean_commits_rescue_unchanged():
    """回归：stale 分支有提交且 worktree 干净 → 原复活路径不变（不催交）。"""
    tmp, L, fb, d, notes = fresh()
    d._ssh = d.monitor._ssh = lambda host, cmd: (0, "2\n")   # 2 提交 + 干净
    try:
        t, aid = mk_stale(d, L, fb)
        d.recover()
        assert L.get_attempt(aid)["status"] == "launching"
        assert L.get_task(t)["status"] == "pending"
        assert not any("git status" in p for _, p in fb.prompts), \
            "干净交付不得触发补交 nudge"
        ok("stale 干净提交：原复活路径不变")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 失效点 3：半提交态检测（双信号单元） ----------

def test_delivery_facts_three_states():
    """_delivery_facts：真空 / 半提交（脏）/ 已提交（干净）三态判定。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_stale(d, L, fb)
        att = L.get_attempt(aid)
        d._ssh = lambda host, cmd: (0, "0\n")            # 真空
        assert d._delivery_facts(att) == (False, False)
        d._ssh = lambda host, cmd: (0, "0\n?? new.py\n")  # 半提交（untracked）
        assert d._delivery_facts(att) == (False, True)
        d._ssh = lambda host, cmd: (0, "3\n")             # 已提交+干净
        assert d._delivery_facts(att) == (True, False)
        d._ssh = lambda host, cmd: (0, "3\n M x.py\n")    # 已提交但又有改动
        assert d._delivery_facts(att) == (True, True)
        d._ssh = lambda host, cmd: (1, "boom")            # 查询失败
        assert d._delivery_facts(att) == (False, False)
        ok("_delivery_facts 三态：真空/半提交/已提交/失败保守")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


# ---------- 失效点 4：交付四件套硬约束注入派单 prompt ----------

def test_delivery_four_injected_in_dispatch_prompt():
    """派单 prompt 尾部含交付四件套硬约束（add -A/commit/status 干净/报告），
    且措辞为「未完成将被自动打回」的硬约束。"""
    from ledger.delivery_protocol import (DELIVERY_FOUR_BEGIN,
                                          REPORT_BEGIN)
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        assert fb.prompts, "首次派单应发 prompt"
        prompt = fb.prompts[-1][1]
        assert DELIVERY_FOUR_BEGIN in prompt, "派单 prompt 应含交付四件套片段"
        assert REPORT_BEGIN in prompt, "交付报告协议仍应在（幂等共存）"
        assert "git add -A" in prompt and "git commit" in prompt
        assert "git status --porcelain" in prompt
        assert "自动打回" in prompt, "硬约束措辞：未完成将被自动打回"
        assert "领先基线" in prompt
        ok("失效点4：派单 prompt 注入交付四件套硬约束（add/commit/status/报告）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_delivery_four_idempotent():
    """四件套注入幂等：重复注入不叠加。"""
    from ledger.delivery_protocol import (DELIVERY_FOUR_BEGIN,
                                          inject_delivery_four)
    once = inject_delivery_four("修 bug")
    assert inject_delivery_four(once) == once
    assert once.count(DELIVERY_FOUR_BEGIN) == 1
    assert inject_delivery_four("") == ""
    ok("交付四件套注入幂等")


def main():
    test_restart_guard_still_nudges_empty_delivery()
    test_restart_guard_rehydrates_from_bridge_busy()
    test_silent_exempt_when_rollout_active()
    test_silent_still_kills_when_rollout_stale()
    test_stale_dirty_worktree_nudged_before_rescue()
    test_stale_dirty_nudge_budget_capped_then_rescue()
    test_stale_clean_commits_rescue_unchanged()
    test_delivery_facts_three_states()
    test_delivery_four_injected_in_dispatch_prompt()
    test_delivery_four_idempotent()
    print(f"\n空交付护栏 rev2 单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
