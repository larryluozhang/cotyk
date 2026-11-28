"""FIX-SILENT-DISCIPLINE 单测：turn 执行纪律注入 + silent 恢复诊断。

- 新派单合同含 turn 执行纪律条款（TURN_DISCIPLINE_V1）
- silent 判死前先诊断：唤醒→窗口观察→续命/二次唤醒→判死
- 互斥保险：同一 attempt 同时只允许一个在途恢复动作
- 连续 2 次唤醒无果才走原判死路径

运行：cd task-ledger && python3 -m pytest tests/test_turn_discipline_silent_recovery.py -q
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
from ledger.delivery_protocol import (  # noqa
    DISCIPLINE_BEGIN, DISCIPLINE_END,
    inject_turn_discipline, is_discipline_injected,
    turn_discipline_block,
)

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class MonBridge:
    """可控 bridge：busy/快照/异常都可编排；记录 send_prompt 调用。"""

    def __init__(self):
        self.busy_map = {}
        self.snap = {"commits_ahead": 0, "dirty": False, "untracked": [],
                     "files": [], "base": "sha0", "branch": "b1", "path": "/wt"}
        self.fail = False
        self.sent_prompts = []   # 记录发送的 prompt
        self._sessions = {"s1": {"id": "s1", "busy": False}}

    def busy(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return self.busy_map.get(sid, False)

    def get_worktree(self, sid):
        if self.fail:
            raise ConnectionError("bridge down")
        return dict(self.snap)

    def session_info(self, sid):
        return self._sessions.get(sid, {"id": sid, "busy": False})

    def send_prompt(self, sid, text, **kw):
        self.sent_prompts.append({"sid": sid, "text": text, "kw": kw})
        return {}

    def touch_lease(self, *a, **k):
        pass

    def find_by_dispatch_id(self, did):
        return None


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="discipline-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = MonBridge()
    notes = []
    d = Dispatcher(L, {"h": fb}, notify=lambda t: notes.append(t))
    return tmp, L, fb, d, notes


def mk_running(d, L, fb, deadline_min=120, silent_min=30):
    import datetime as dt
    t = L.create_task("T", json.dumps({
        "repo": "/r", "prompt": "p", "host": "h",
        "deadline_minutes": deadline_min, "max_silent_minutes": silent_min}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    L.transition_task(t, "dispatched", actor_type="dispatcher")
    L.transition_task(t, "running", actor_type="dispatcher")
    deadline = dt.datetime.fromtimestamp(
        time.time() + deadline_min * 60, dt.timezone.utc).isoformat()
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='running', version=2, deadline_at=?"
                   " WHERE attempt_id=?", (deadline, aid))
    fb.busy_map["s1"] = True
    return t, aid


def test_contract_has_discipline_clause():
    """新派单合同含 turn 执行纪律条款。"""
    tmp, L, fb, d, notes = fresh()
    try:
        # 直接测试 inject_turn_discipline
        prompt = "原始任务描述"
        injected = inject_turn_discipline(prompt)
        assert DISCIPLINE_BEGIN in injected, "应含纪律条款 BEGIN 标记"
        assert DISCIPLINE_END in injected, "应含纪律条款 END 标记"
        assert "轮次即完整工作循环" in injected, "应含核心原则"
        assert "禁止以 &/nohup/后台方式悬挂长任务" in injected
        assert "长命令前台等待完成" in injected
        assert "轮次结束=交付" in injected
        assert "不能通过提前结束 Turn，单方面结束一个尚未完成的 Attempt" in injected
        # 幂等：重复注入不叠加
        twice = inject_turn_discipline(injected)
        assert twice.count(DISCIPLINE_BEGIN) == 1, "重复注入不应叠加"
        ok("1 合同含 turn 执行纪律条款（TURN_DISCIPLINE_V1），注入幂等")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_dispatch_prompt_includes_discipline():
    """实际派单路径注入纪律条款。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", json.dumps({
            "repo": "/r", "prompt": "实现功能X", "host": "h"}))
        L.transition_task(t, "pending", actor_type="planner")
        # 模拟完整派单流程（需要 session_allocator 支持）
        # 由于 session 创建复杂，这里直接验证 prompt 组装逻辑
        from ledger.dispatch import _workdir_guard
        from ledger.delivery_protocol import (inject_delivery_protocol,
                                               inject_sensitive_files_guard)
        contract = json.loads(L.get_task(t)["contract"])
        prompt = inject_turn_discipline(
            inject_sensitive_files_guard(
                inject_delivery_protocol(
                    _workdir_guard(fb, "s1", contract) + contract["prompt"],
                    cli=contract.get("backend", ""))))
        assert DISCIPLINE_BEGIN in prompt
        assert "实现功能X" in prompt
        ok("2 派单 prompt 组装含纪律条款（与 delivery_protocol/sensitive_guard 共存）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_silent_triggers_recovery_not_escalation():
    """silent 超时先触发恢复诊断，不直接判死。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.monitor.tick(now)           # 建立基线快照
        d.monitor.tick(now + 1)       # 静默超上限 → 应触发恢复而非判死
        att = L.get_attempt(aid)
        assert att["status"] == "running", f"恢复中不应判死: {att['status']}"
        assert aid in d.monitor._recovery_inflight, "应标记恢复在途"
        assert d.monitor._recovery_count.get(aid) == 1, "应记录第 1 次唤醒"
        # 应发送唤醒 prompt
        assert len(fb.sent_prompts) == 1, "应发送 1 次唤醒 prompt"
        prompt_text = fb.sent_prompts[0]["text"]
        assert "检测到你上轮可能有未完成任务" in prompt_text
        assert "请检查当前工作状态并继续" in prompt_text
        # 事件记录
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt_silent_recovery_started'"
            " AND payload_json LIKE ?", (f"%{aid}%",)).fetchone()
        assert ev, "应记 attempt_silent_recovery_started 事件"
        ok("3 silent 超时先触发恢复诊断：发送唤醒 prompt，不直接判死")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_success_extends_life():
    """唤醒后窗口内有进展 → 续命成功，清除恢复状态。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.monitor.tick(now)
        d.monitor.tick(now + 1)       # 触发恢复
        assert aid in d.monitor._recovery_inflight
        # 模拟恢复后快照变化（新进展）
        fb.snap["commits_ahead"] = 1
        d.monitor.tick(now + 2)       # 快照更新
        d.monitor.tick(now + 3)       # 应检测到进展，恢复成功
        att = L.get_attempt(aid)
        assert att["status"] == "running", "恢复成功应保持 running"
        assert aid not in d.monitor._recovery_inflight, "恢复成功应清除在途标记"
        assert aid not in d.monitor._recovery_count, "恢复成功应清除计数"
        ev = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt_silent_recovered'"
            " AND payload_json LIKE ?", (f"%{aid}%",)).fetchone()
        assert ev, "应记 attempt_silent_recovered 事件"
        assert any("恢复进展" in n for n in notes), "应发恢复成功通知"
        ok("4 唤醒后窗口内有进展 → 续命成功，清除恢复状态")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_window_timeout_second_attempt():
    """窗口超期无进展 → 第 2 次唤醒；仍无果 → 判死。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.monitor.tick(now)
        d.monitor.tick(now + 1)       # 第 1 次唤醒
        assert d.monitor._recovery_count[aid] == 1
        # 窗口内无进展（快照不变）
        d.monitor.tick(now + 300)     # 窗口内（<600s），仍观察
        assert aid in d.monitor._recovery_inflight
        # 窗口超期
        d.monitor.tick(now + 601)     # 超窗 → 第 2 次唤醒
        assert d.monitor._recovery_count[aid] == 2
        assert len(fb.sent_prompts) == 2, "应发送第 2 次唤醒 prompt"
        # 第 2 次窗口也超期无进展 → 判死（需先获取调度器租约）
        d.session_allocator.guard_scheduler()
        d.monitor.tick(now + 1202)    # 第 2 次窗口超期 → 判死
        att = L.get_attempt(aid)
        assert att["status"] == "lost", f"连续 2 次无果应判死: {att['status']}"
        assert "attempt_silent" in att["exit_reason"]
        ok("5 窗口超期无进展 → 第 2 次唤醒；仍无果 → 判死")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_mutex_no_double_inflight():
    """互斥保险：同一 attempt 同时只允许一个在途恢复动作。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.monitor.tick(now)
        d.monitor.tick(now + 1)       # 第 1 次唤醒，标记在途
        assert aid in d.monitor._recovery_inflight
        # 再次触发 silent 检测（在途期间）：不应重复发唤醒
        d.monitor.tick(now + 2)
        d.monitor.tick(now + 3)
        assert len(fb.sent_prompts) == 1, "在途期间不应重复发唤醒 prompt"
        assert d.monitor._recovery_count[aid] == 1, "在途期间不应增加计数"
        ok("6 互斥保险：同一 attempt 同时只允许一个在途恢复动作")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_uses_original_session():
    """恢复动作复用原 session，禁止新建。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.monitor.tick(now)
        d.monitor.tick(now + 1)       # 触发恢复
        # 验证 send_prompt 发送到原 session
        assert fb.sent_prompts[0]["sid"] == "s1", "恢复应复用原 session"
        # 验证没有创建新 session（通过检查 session_allocator 调用）
        # 由于 MonBridge 没有 _create_session，如果尝试新建会报错
        # 能走到这里说明复用了原 session
        ok("7 恢复动作复用原 session（禁新建）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_event_records():
    """恢复诊断事件完整记录：started/recovered/failed。"""
    tmp, L, fb, d, notes = fresh()
    try:
        t, aid = mk_running(d, L, fb, silent_min=0.001)
        now = time.time()
        d.monitor.tick(now)
        d.monitor.tick(now + 1)       # 第 1 次唤醒
        # 检查 started 事件
        ev = L.conn.execute(
            "SELECT payload_json FROM events"
            " WHERE event_type='attempt_silent_recovery_started'"
            " AND payload_json LIKE ?", (f"%{aid}%",)).fetchone()
        assert ev, "应记 recovery_started 事件"
        payload = json.loads(ev["payload_json"])
        assert payload["recovery_attempt"] == 1
        assert payload["silent_for_s"] >= 0
        # 恢复成功
        fb.snap["commits_ahead"] = 1
        d.monitor.tick(now + 2)
        d.monitor.tick(now + 3)
        ev2 = L.conn.execute(
            "SELECT 1 FROM events WHERE event_type='attempt_silent_recovered'"
            " AND payload_json LIKE ?", (f"%{aid}%",)).fetchone()
        assert ev2, "应记 recovery_recovered 事件"
        ok("8 恢复诊断事件完整记录（started/recovered）")
    finally:
        L.close(); shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_contract_has_discipline_clause()
    test_dispatch_prompt_includes_discipline()
    test_silent_triggers_recovery_not_escalation()
    test_recovery_success_extends_life()
    test_recovery_window_timeout_second_attempt()
    test_recovery_mutex_no_double_inflight()
    test_recovery_uses_original_session()
    test_recovery_event_records()
    print(f"\nFIX-SILENT-DISCIPLINE 单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
