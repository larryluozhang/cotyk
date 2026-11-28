"""FIX-TICK-HB：调度器心跳与慢操作 watchdog（2026-11-24 停摆事故修复）。

事故复盘：单线程 tick 被同步 ssh 合并 / LLM 评判阻塞 5 分钟，期间到位
的批准全部延迟处理，日志无任何输出——外部 patrol 无法发现停摆。

本测试覆盖验收点：
1. 慢 LLM mock（sleep 5s）期间 watchdog 探测阶段为 llm_judge，退出后复位；
2. watchdog 哨兵在阈值缩到 0.2s 时打 TICK-STALL 告警行且落 stalled 事件；
3. 心跳行格式：TICK-HB 前缀 + ISO 时间戳 + 计数 + 耗时（patrol 可 grep）。

运行：cd task-ledger && PYTHONPATH=. python3 ledger/tests/test_tick_heartbeat.py
"""
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.merge_gate import MergeGate  # noqa
from ledger.tick_heartbeat import (STAGE_LLM_JUDGE, STAGE_MERGE,  # noqa
                                   SlowStageWatchdog, emit_heartbeat)

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


class FakeBot:
    def __init__(self):
        self.sent = []
        self.inbox = []

    def send(self, text):
        self.sent.append(text)
        return f"msg-{len(self.sent)}"

    def recent_messages(self, n=30):
        return self.inbox


def fresh_gate():
    tmp = Path(tempfile.mkdtemp(prefix="hb-test-"))
    L = Ledger(tmp / "ledger.db")
    t = L.create_task("T", json.dumps({
        "repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " workspace_id='w1', status='completed', version=3"
                   " WHERE attempt_id=?", (aid,))
    mr = "mr" + "a" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaHEAD", "main", "shaBASE", "sha256:x",
         "approved", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    g = MergeGate(L, FakeBot(), notify=lambda x: None, ssh=lambda h, c: (0, ""),
                  bridges={}, now=lambda: time.time())
    # 本测试在子线程驱动 _execute_approved 验证 watchdog 阻塞观测，
    # 属"确知串行复用同一连接"的合法场景，显式关闭跨线程守卫。
    L.conn.allow_cross_thread()
    return tmp, L, g, mr


# ---------- 1) 慢 LLM mock：watchdog 探测不被阻塞语义破坏 ----------

class _SlowResult:
    def __init__(self):
        self.ok = True
        self.text = "VERDICT: REJECT\nREASON: slow mock reject"
        self.model_id = "fake-slow"
        self.reason = None
        self.attempt_log = []


class SlowLLMRouter:
    """慢 LLM mock：route 阻塞 5s（模拟 curl 子进程评判超时窗口）。"""

    def __init__(self, sleep_s=5.0):
        self.sleep_s = sleep_s
        self.calls = 0

    def route(self, prompt, system=None, risk_tier=None, **kw):
        self.calls += 1
        time.sleep(self.sleep_s)
        return _SlowResult()


def test_slow_llm_probe_and_unblocked_semantics():
    tmp, L, g, mr = fresh_gate()
    try:
        g._stall_watchdog.threshold_s = 0.2   # 缩短阈值让哨兵可触发
        g._stall_watchdog.start(check_interval_s=0.05)
        router = SlowLLMRouter(sleep_s=5.0)
        g._llm_router = router

        # 构造 G1.5 必达 LLM 复核的路径：monkeypatch 采集与静态扫描，
        # 使 analyze 产出 critical 档（critical 永不自动，任何 verdict 都
        # 只出预审建议转人工——本测试只关心阻塞与探测语义，不接受自动合并）
        from ledger.merge_gate import collect_diff_via_ssh, analyze
        g._refresh_base = lambda mr: mr
        g.__class__._refresh_base = lambda self, mr: mr
        g._run_candidate_pipeline = lambda mr: (_ for _ in ()).throw(
            AssertionError("critical 档不得进入 candidate 管道"))
        import ledger.merge_gate as mg
        mg.collect_diff_via_ssh = lambda *a, **kw: {
            "files": [("x.py", "M")], "diff_text": "diff --git a/x.py b/x.py",
            "binary_sizes": {},
            # EVIDENCE-DEGRADE 防线：critical/high 无全量 diff 不送 LLM
            # （落 evidence_degraded 下 tick 重采）；mock 须带合法全量证据
            "full_diff": "diff --git a/x.py b/x.py",
            "full_diff_meta": {"truncated": False}}
        mg.analyze = lambda files, diff_text, binary_sizes, allowed: {
            "tier": "critical", "blocking": True, "hits": [
                {"check": "mock", "severity": "high", "path": "x.py"}],
            "passed": [], "sha256": "deadbeef"}

        started = time.monotonic()
        done = {}

        def run_tick():
            g._execute_approved()   # 直接驱动合并执行（含 G1.5 → LLM 评判）
            done["ok"] = True

        th = threading.Thread(target=run_tick)
        th.start()
        time.sleep(0.5)      # LLM mock 正睡在 5s 里
        stage, blocked = g._stall_watchdog.current()
        assert stage == STAGE_LLM_JUDGE, (stage, blocked)
        assert blocked > 0.3, blocked
        th.join(timeout=10)
        elapsed = time.monotonic() - started

        assert router.calls == 1, router.calls
        assert done.get("ok"), "tick 线程被慢 LLM 阻塞后未能完成"
        assert elapsed >= 5.0, elapsed     # 同步语义：评判确被 sleep 5s 拖住
        stage_after, _ = g._stall_watchdog.current()
        assert stage_after is None, stage_after   # 退出后探测复位
        # MR 维持 fail-safe：critical 永不自动，未合并未误标 merged
        row = L.conn.execute(
            "SELECT status FROM merge_requests WHERE merge_request_id=?",
            (mr,)).fetchone()
        assert row["status"] == "approved", row["status"]
        ok(f"慢 LLM(5s) 期间探测阶段={STAGE_LLM_JUDGE}，退出复位，"
           f"MR 不误合（elapsed={elapsed:.1f}s）")
    finally:
        g._stall_watchdog.stop()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 2) watchdog 哨兵：STALL 告警 + 事件落账 ----------

def test_watchdog_sentinel_emits_stall_line_and_event():
    tmp, L, g, mr = fresh_gate()
    emitted = []
    import ledger.tick_heartbeat as th
    g._stall_watchdog.threshold_s = 0.2
    # 拦 emit_stall（模块级函数被哨兵线程调用），断言后再静默打印
    g._stall_watchdog._record_stall_event_orig = None
    orig_emit = th.emit_stall
    th.emit_stall = lambda *a, **kw: emitted.append((a, kw))
    g._stall_watchdog._emit_fn = None
    g._stall_watchdog.start(check_interval_s=0.05)
    try:
        g._stage_probe(STAGE_MERGE)
        time.sleep(0.6)      # 0.6s > 0.2s 阈值：哨兵应已触发告警
        g._stage_probe(None)
        assert emitted, "哨兵未触发 TICK-STALL 告警"
        args = emitted[0][0]
        assert args[1] == STAGE_MERGE and args[3] == 0.2, args
        ev = L.conn.execute(
            "SELECT event_type, payload_json FROM events"
            " WHERE event_type='scheduler.tick_stalled'").fetchone()
        assert ev is not None, "watchdog 未落 stalled 事件"
        payload = json.loads(ev["payload_json"])
        assert payload["stage"] == STAGE_MERGE, payload
        ok("哨兵超阈值打 TICK-STALL 行并落 scheduler.tick_stalled 事件")
    finally:
        th.emit_stall = orig_emit
        g._stall_watchdog.stop()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 3) 心跳行格式：patrol 可 grep ----------

def test_heartbeat_line_format():
    lines = []
    import ledger.tick_heartbeat as th
    orig = th._log
    th._log = lines.append
    try:
        emit_heartbeat("scheduler",
                       {"started": 1, "skipped": 0, "tick": "ok"}, 0.123)
    finally:
        th._log = orig
    assert len(lines) >= 1, lines
    line = lines[0]
    assert line.startswith("TICK-HB ts=20"), line
    assert "component=scheduler" in line, line
    assert "started=1" in line and "skipped=0" in line, line
    assert "elapsed_s=0.12" in line, line
    ok(f"心跳行格式 patrol 可 grep：{line}")


# ---------- 4) watchdog 关闭语义（阈值<=0 时探测 no-op） ----------

def test_probe_disabled_when_threshold_zero():
    tmp, L, g, mr = fresh_gate()
    try:
        g._stall_watchdog.threshold_s = 0
        g._stage_probe(STAGE_MERGE)
        stage, _ = g._stall_watchdog.current()
        assert stage is None, stage
        ok("阈值<=0 时探测 no-op（本地/测试默认不启动哨兵）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_slow_llm_probe_and_unblocked_semantics()
    test_watchdog_sentinel_emits_stall_line_and_event()
    test_heartbeat_line_format()
    test_probe_disabled_when_threshold_zero()
    print(f"\n{len(PASS)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
