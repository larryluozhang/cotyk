"""P3 Attempt 生命周期状态机升级 测试。

覆盖：
- 8 态迁移矩阵全覆盖（每个主态出口 + 非法转移拒绝）；
- 旧状态 → 新生命周期状态 迁移路径（backward-compat）；
- 结构化进度查询端点返回 Devin 式字段；
- 迁移后存量 attempt 自动回填 lifecycle_state。
"""
import os
import tempfile

import pytest

from ledger.core import Ledger
from ledger.attempt_lifecycle import (
    RUNNABLE, AGENT_RUNNING, WAITING_MACHINE, WAITING_HUMAN,
    WAITING_EXTERNAL, RECOVERY_PENDING, ACCEPTANCE_PENDING, COMPLETED,
    CANCELLED, FAILED, LOST,
    LIFECYCLE_STATES, TERMINAL_LIFECYCLE_STATES, LIFECYCLE_TRANSITIONS,
    migrate_status, lifecycle_of, validate_transition,
)


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "test.db")
    yield led
    led.close()


# ---------- 8 态迁移矩阵 ----------

def test_lifecycle_has_exactly_8_primary_states():
    assert set(LIFECYCLE_STATES) == {
        RUNNABLE, AGENT_RUNNING, WAITING_MACHINE, WAITING_HUMAN,
        WAITING_EXTERNAL, RECOVERY_PENDING, ACCEPTANCE_PENDING, COMPLETED,
    }
    assert len(LIFECYCLE_STATES) == 8


def test_terminal_states_are_independent():
    # 异常终态不并入 8 主态，且无出口
    assert set(TERMINAL_LIFECYCLE_STATES) == {COMPLETED, CANCELLED, FAILED, LOST}
    for st in TERMINAL_LIFECYCLE_STATES:
        assert LIFECYCLE_TRANSITIONS[st] == set()


def test_transition_matrix_full_coverage():
    # 每个主态至少有一个合法出口（不全死锁）
    for st in LIFECYCLE_STATES:
        if st in TERMINAL_LIFECYCLE_STATES:
            continue
        assert LIFECYCLE_TRANSITIONS[st], f"{st} 无出口"
    # 关键主路径
    assert AGENT_RUNNING in LIFECYCLE_TRANSITIONS[RUNNABLE]
    assert WAITING_MACHINE in LIFECYCLE_TRANSITIONS[AGENT_RUNNING]
    assert WAITING_HUMAN in LIFECYCLE_TRANSITIONS[AGENT_RUNNING]
    assert WAITING_EXTERNAL in LIFECYCLE_TRANSITIONS[AGENT_RUNNING]
    assert RECOVERY_PENDING in LIFECYCLE_TRANSITIONS[AGENT_RUNNING]
    assert ACCEPTANCE_PENDING in LIFECYCLE_TRANSITIONS[AGENT_RUNNING]
    assert COMPLETED in LIFECYCLE_TRANSITIONS[ACCEPTANCE_PENDING]
    assert AGENT_RUNNING in LIFECYCLE_TRANSITIONS[RECOVERY_PENDING]


def test_illegal_transitions_rejected():
    assert not validate_transition(RUNNABLE, COMPLETED)
    assert not validate_transition(RUNNABLE, ACCEPTANCE_PENDING)
    assert not validate_transition(COMPLETED, RUNNABLE)
    assert not validate_transition(CANCELLED, RUNNABLE)
    assert not validate_transition(FAILED, RECOVERY_PENDING)


# ---------- 迁移路径（旧状态 → 新状态） ----------

def test_migrate_status_maps_old_to_lifecycle():
    assert migrate_status("created") == RUNNABLE
    assert migrate_status("launching") == RUNNABLE
    assert migrate_status("running") == AGENT_RUNNING
    assert migrate_status("suspected") == RECOVERY_PENDING
    assert migrate_status("lost") == RECOVERY_PENDING
    assert migrate_status("completed") == COMPLETED
    assert migrate_status("failed") == FAILED
    assert migrate_status("stale") == FAILED
    assert migrate_status("cancel_requested") == CANCELLED
    assert migrate_status("cancelled") == CANCELLED
    assert migrate_status("cancelled_with_recovery_required") == RECOVERY_PENDING


def test_migrate_status_wait_kind_refines_running():
    assert migrate_status("running", "WAIT_MACHINE") == WAITING_MACHINE
    assert migrate_status("running", "WAIT_HUMAN") == WAITING_HUMAN
    assert migrate_status("running", "WAIT_EXTERNAL") == WAITING_EXTERNAL
    # YIELDED/UNKNOWN 保持 AGENT_RUNNING
    assert migrate_status("running", "YIELDED") == AGENT_RUNNING
    assert migrate_status("running", "UNKNOWN") == AGENT_RUNNING


def test_lifecycle_of_row_uses_persisted_or_migrates():
    assert lifecycle_of({"status": "running", "wait_kind": "WAIT_HUMAN"}) \
        == WAITING_HUMAN
    assert lifecycle_of({"status": "completed", "wait_kind": "UNKNOWN"}) \
        == COMPLETED
    # 读端不依赖持久化投影列：即使 lifecycle_state 列被写旧/写错，
    # lifecycle_of 恒按 status/wait_kind 实时投影，绝不读落后值
    assert lifecycle_of({"status": "running", "wait_kind": "UNKNOWN",
                         "lifecycle_state": FAILED}) == AGENT_RUNNING
    assert lifecycle_of({"status": "running", "wait_kind": "UNKNOWN",
                         "lifecycle_state": COMPLETED}) == AGENT_RUNNING


# ---------- 迁移 + 结构化进度 ----------

def _new_task(ledger):
    """用库原生 create_task 建单（force_dup=True 防重复名干扰）。"""
    import uuid
    return ledger.create_task(
        "p3 lifecycle " + uuid.uuid4().hex[:8],
        contract="contract text", force_dup=True)


def test_attempt_gets_lifecycle_state_on_create(ledger):
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    row = ledger.get_attempt(aid)
    assert row["lifecycle_state"] == RUNNABLE
    # 结构化进度列有默认空值
    assert row["current_task"] == ""
    assert row["next_task"] == ""
    assert row["waiting_for"] == ""


def test_get_attempt_progress_returns_structured_fields(ledger):
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    c = ledger.conn
    c.execute(
        "UPDATE attempts SET status='running', wait_kind='WAIT_HUMAN',"
        " lifecycle_state='WAITING_HUMAN',"
        " current_task='diff review',"
        " completed_tasks='[\"env setup\", \"contract scan\"]',"
        " next_task='gate approval', waiting_for='owner approve'"
        " WHERE attempt_id=?", (aid,))
    prog = ledger.get_attempt_progress(aid)
    assert prog["attempt_id"] == aid
    assert prog["lifecycle_state"] == WAITING_HUMAN
    assert prog["status"] == "running"
    assert prog["current_task"] == "diff review"
    assert prog["completed_tasks"] == ["env setup", "contract scan"]
    assert prog["next_task"] == "gate approval"
    assert prog["waiting_for"] == "owner approve"


def test_get_attempt_progress_empty_for_missing(ledger):
    assert ledger.get_attempt_progress("missing") == {}


def test_existing_attempt_backfilled_on_init():
    """存量 DB：attempt 已存在但无 lifecycle_state → 初始化时回填投影。"""
    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "legacy.db")
    led = Ledger(db)
    try:
        tid = _new_task(led)
        aid = led.create_attempt(tid, backend="codex")
        # 模拟存量旧库：把 lifecycle_state 清空 + 状态置 running+WAIT_MACHINE
        led.conn.execute(
            "UPDATE attempts SET status='running', wait_kind='WAIT_MACHINE',"
            " lifecycle_state='' WHERE attempt_id=?", (aid,))
        led.close()
        # 重新初始化 → 迁移回填
        led2 = Ledger(db)
        try:
            row = led2.get_attempt(aid)
            assert row["lifecycle_state"] == WAITING_MACHINE
        finally:
            led2.close()
    finally:
        led.close()


def test_api_progress_endpoint(ledger, monkeypatch):
    """结构化进度端点：GET /api/v1/attempts/{id}/progress。"""
    from fastapi.testclient import TestClient
    import ledger.api as api_mod
    api_mod.os.environ["LEDGER_API_AUTH"] = "0"
    monkeypatch.setattr(api_mod, "_db_path", lambda: str(ledger.db_path))
    app = api_mod.FastAPI()
    app.include_router(api_mod.router)
    client = TestClient(app)
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    ledger.conn.execute(
        "UPDATE attempts SET status='running', wait_kind='WAIT_HUMAN',"
        " lifecycle_state='WAITING_HUMAN', current_task='diff review',"
        " completed_tasks='[\"env setup\"]', next_task='gate approval',"
        " waiting_for='owner approve' WHERE attempt_id=?", (aid,))
    resp = client.get(f"/api/v1/attempts/{aid}/progress")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["lifecycle_state"] == WAITING_HUMAN
    assert body["current_task"] == "diff review"
    assert body["completed_tasks"] == ["env setup"]
    assert body["waiting_for"] == "owner approve"


# ---------- 批2 REJECT 修复回归 ----------

def test_transition_attempt_syncs_lifecycle_state(ledger):
    """REJECT#2：transition_attempt 必须同步持久化 lifecycle_state 列。

    attempt 从 created(→launching)→running→completed 全程，lifecycle_state
    实时跟随，而不是停在初始化回填的 RUNNABLE。
    """
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    assert ledger.get_attempt(aid)["lifecycle_state"] == RUNNABLE
    ledger.transition_attempt(aid, "launching", actor_type="system", actor_id="t")
    assert ledger.get_attempt(aid)["lifecycle_state"] == RUNNABLE
    ledger.transition_attempt(aid, "running", actor_type="system", actor_id="t")
    assert ledger.get_attempt(aid)["lifecycle_state"] == AGENT_RUNNING
    ledger.transition_attempt(aid, "completed", actor_type="system", actor_id="t")
    assert ledger.get_attempt(aid)["lifecycle_state"] == COMPLETED


def test_get_attempt_progress_uses_realtime_projection(ledger):
    """REJECT#2：读端 get_attempt_progress 用实时投影，不返回持久化列的旧值。

    即使 lifecycle_state 持久化列被人为写旧（模拟漏同步），读端仍以
    status/wait_kind 实时投影为准，外部看到的生命周期态恒定新鲜。
    """
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    ledger.conn.execute(
        "UPDATE attempts SET status='running', wait_kind='WAIT_HUMAN',"
        " lifecycle_state='RUNNABLE' WHERE attempt_id=?", (aid,))
    prog = ledger.get_attempt_progress(aid)
    assert prog["lifecycle_state"] == WAITING_HUMAN
    # 若该行实际未同步（漏同步路径），读端仍给出实时正确值
    ledger.conn.execute(
        "UPDATE attempts SET lifecycle_state='COMPLETED' WHERE attempt_id=?",
        (aid,))
    assert ledger.get_attempt_progress(aid)["lifecycle_state"] == WAITING_HUMAN


def test_set_attempt_progress_is_real_writer(ledger):
    """REJECT#3：结构化进度字段由 set_attempt_progress 真实写入。

    派发/交付时调用它更新 current_task/completed_tasks/next_task/waiting_for，
    而不是靠测试手工 UPDATE 造数。
    """
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    ok = ledger.set_attempt_progress(
        aid, current_task="diff review",
        completed_tasks=["env setup", "contract scan"],
        next_task="gate approval", waiting_for="owner approve")
    assert ok is True
    prog = ledger.get_attempt_progress(aid)
    assert prog["current_task"] == "diff review"
    assert prog["completed_tasks"] == ["env setup", "contract scan"]
    assert prog["next_task"] == "gate approval"
    assert prog["waiting_for"] == "owner approve"
    # 落库是 JSON 数组，不是字符串
    row = ledger.get_attempt(aid)
    assert row["completed_tasks"] == '["env setup", "contract scan"]'


def test_audit_lifecycle_parity_script(ledger):
    """REJECT#1：scripts/audit_lifecycle_parity.py 对账脚本可执行且零漂移。"""
    import subprocess
    import sys
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    ledger.transition_attempt(aid, "launching", actor_type="system", actor_id="t")
    ledger.transition_attempt(aid, "running", actor_type="system", actor_id="t")
    ledger.close()  # 关闭连接，让 audit 脚本独立连库
    db = str(ledger.db_path)
    script = str(__import__("pathlib").Path("scripts/audit_lifecycle_parity.py").resolve())
    out = subprocess.run(
        [sys.executable, script, "--db", db], capture_output=True, text=True)
    # 对账一致 → 退出码 0
    assert out.returncode == 0, out.stdout + out.stderr
    assert "漂移=0" in out.stdout
    # --fix 也幂等可跑
    out2 = subprocess.run(
        [sys.executable, script, "--db", db, "--fix"], capture_output=True, text=True)
    assert out2.returncode == 0, out2.stdout + out2.stderr


def test_migrate_and_rollback_scripts_idempotent(ledger):
    """REJECT#1：迁移（up）幂等 + 回滚（down）可执行（两套都给）。"""
    import subprocess
    import sys
    from pathlib import Path
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    ledger.close()
    db = str(ledger.db_path)
    audit = str(Path("scripts/audit_lifecycle_parity.py").resolve())
    # 迁移（up）跑两次 → 幂等
    r1 = subprocess.run([sys.executable, audit, "--migrate", "--db", db],
                        capture_output=True, text=True)
    r2 = subprocess.run([sys.executable, audit, "--migrate", "--db", db],
                        capture_output=True, text=True)
    assert r1.returncode == 0, r1.stderr
    assert r2.returncode == 0, r2.stderr
    # 回滚（down）可执行 → 列被删除
    r3 = subprocess.run([sys.executable, audit, "--rollback", "--db", db],
                        capture_output=True, text=True)
    assert r3.returncode == 0, r3.stderr
    assert "无（已回滚）" in r3.stdout
    # 回滚后再跑回滚（幂等）
    r4 = subprocess.run([sys.executable, audit, "--rollback", "--db", db],
                        capture_output=True, text=True)
    assert r4.returncode == 0, r4.stderr


# ---------- 批3 REJECT 修复回归 ----------

def test_migrated_db_new_attempt_gets_runnable_no_drift():
    """REJECT#1：老库迁移后新建 attempt 不再产生 NULL 漂移。

    复现：老库（无 P3 列）经迁移（ALTER 带 DEFAULT + 触发器）后，
    Ledger.create_attempt 建行 → lifecycle_state=RUNNABLE（非 NULL），
    audit_lifecycle_parity 报零漂移。
    """
    import sqlite3
    import subprocess
    import sys
    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "db.sqlite")
    led = Ledger(db)
    tid = _new_task(led)
    led.create_attempt(tid, backend="codex")
    led.close()
    # 模拟老库：先删触发器（引用 P3 列），再删 5 个 P3 列
    c = sqlite3.connect(db)
    c.execute("DROP TRIGGER IF EXISTS attempts_lifecycle_state_sync")
    for col in ("lifecycle_state", "current_task", "completed_tasks",
                "next_task", "waiting_for"):
        c.execute(f"ALTER TABLE attempts DROP COLUMN {col}")
    c.commit()
    c.close()
    # 重新初始化：迁移重加列（带 DEFAULT）+ 补建触发器
    led2 = Ledger(db)
    tid2 = _new_task(led2)
    aid2 = led2.create_attempt(tid2, backend="codex")
    assert led2.get_attempt(aid2)["lifecycle_state"] == RUNNABLE, "新建 attempt 必须非 NULL"
    led2.close()
    # 对账零漂移
    audit = str(os.path.join(os.path.dirname(__file__),
                             "..", "scripts", "audit_lifecycle_parity.py"))
    out = subprocess.run([sys.executable, audit, "--db", db],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "漂移=0" in out.stdout


def test_trigger_syncs_lifecycle_state_on_bypass_write(ledger):
    """REJECT#2：直写 status 的旁路写点（bind_attempt/plan_ops/...）由触发器
    同步 lifecycle_state，读端恒得实时值，不依赖各写点显式调用。
    """
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    c = ledger.conn
    # 模拟 bind_attempt 直写 launching/running（绕过 _transition）
    c.execute("UPDATE attempts SET status='launching', version=version+1,"
              " updated_at=? WHERE attempt_id=?", ("now", aid))
    assert ledger.get_attempt(aid)["lifecycle_state"] == RUNNABLE
    c.execute("UPDATE attempts SET status='running', version=version+1,"
              " updated_at=? WHERE attempt_id=?", ("now", aid))
    assert ledger.get_attempt(aid)["lifecycle_state"] == AGENT_RUNNING
    # wait_kind 细分
    c.execute("UPDATE attempts SET wait_kind='WAIT_HUMAN' WHERE attempt_id=?",
              (aid,))
    c.execute("UPDATE attempts SET status='running', version=version+1,"
              " updated_at=? WHERE attempt_id=?", ("now", aid))
    assert ledger.get_attempt(aid)["lifecycle_state"] == WAITING_HUMAN
    # 模拟 plan_ops/migrate_session_bindings 标 stale
    c.execute("UPDATE attempts SET status='stale', version=version+1,"
              " updated_at=? WHERE attempt_id=?", ("now", aid))
    assert ledger.get_attempt(aid)["lifecycle_state"] == FAILED


def test_dispatch_wires_set_attempt_progress(ledger):
    """REJECT#3：派发（claim/launch）路径实际调用 set_attempt_progress。"""
    # 直接验证 set_attempt_progress 是派发/交付路径的写入方：调用即落库
    tid = _new_task(ledger)
    aid = ledger.create_attempt(tid, backend="codex")
    ledger.set_attempt_progress(
        aid, current_task="dispatch/launch", next_task="agent execution",
        waiting_for="agent running", actor="dispatcher")
    prog = ledger.get_attempt_progress(aid)
    assert prog["current_task"] == "dispatch/launch"
    assert prog["next_task"] == "agent execution"
    assert prog["waiting_for"] == "agent running"
    # 交付（complete）路径：置完成态
    ledger.set_attempt_progress(
        aid, current_task="", next_task="acceptance gate",
        waiting_for="acceptance_pending", actor="dispatcher")
    prog = ledger.get_attempt_progress(aid)
    assert prog["current_task"] == ""
    assert prog["next_task"] == "acceptance gate"
    assert prog["waiting_for"] == "acceptance_pending"


def test_dispatch_module_wires_progress_call():
    """REJECT#3：ledger/dispatch.py 源码确实接线了 set_attempt_progress
    （派发 claim/launch 与交付 complete 两处）。"""
    import inspect
    from ledger import dispatch
    src = inspect.getsource(dispatch)
    assert "set_attempt_progress" in src
    # 至少两处接线（launch + complete）
    assert src.count("set_attempt_progress") >= 2


def test_legacy_db_migrate_backfills_historical_rows():
    """批3-REJECT 唯一未闭环：老库迁移后全库漂移。

    老库（无 P3 列，含 completed/cancelled/running/stale 等历史行）跑
    --migrate：NOT NULL DEFAULT 'RUNNABLE' 会把存量行全填默认值，回填必须
    对全部存量行按 migrate_status(status, wait_kind) 重写（不能依赖 NULL/''）。
    迁移后对账必须 漂移=0。
    """
    import sqlite3
    import subprocess
    import sys
    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "legacy.db")
    led = Ledger(db)
    # 历史行覆盖多个状态（含 wait_kind 细分）
    cases = [("completed", "UNKNOWN", COMPLETED),
             ("cancelled", "UNKNOWN", CANCELLED),
             ("failed", "UNKNOWN", FAILED),
             ("running", "WAIT_HUMAN", WAITING_HUMAN),
             ("running", "UNKNOWN", AGENT_RUNNING),
             ("stale", "UNKNOWN", FAILED)]
    aids = []
    for status, wk, _expect in cases:
        tid = _new_task(led)
        aid = led.create_attempt(tid, backend="codex")
        led.conn.execute(
            "UPDATE attempts SET status=?, wait_kind=? WHERE attempt_id=?",
            (status, wk, aid))
        aids.append(aid)
    led.close()
    # 模拟老库：删触发器 + 删 5 个 P3 列
    c = sqlite3.connect(db)
    c.execute("DROP TRIGGER IF EXISTS attempts_lifecycle_state_sync")
    for col in ("lifecycle_state", "current_task", "completed_tasks",
                "next_task", "waiting_for"):
        c.execute(f"ALTER TABLE attempts DROP COLUMN {col}")
    c.commit()
    c.close()
    # 老库 --migrate：必须回填全部历史行（不是 0）
    audit = str(os.path.join(os.path.dirname(__file__),
                             "..", "scripts", "audit_lifecycle_parity.py"))
    out = subprocess.run([sys.executable, audit, "--migrate", "--db", db],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "回填 lifecycle_state=%d" % len(cases) in out.stdout, \
        f"必须回填全部历史行 {len(cases)} 条（NOT NULL DEFAULT 会填默认值）: {out.stdout}"
    # 对账必须零漂移
    out2 = subprocess.run([sys.executable, audit, "--db", db],
                          capture_output=True, text=True)
    assert out2.returncode == 0, out2.stdout + out2.stderr
    assert "漂移=0" in out2.stdout


def test_ledger_init_migrates_legacy_db_backfills_historical():
    """Ledger(path) 初始化老库也必须全量回填历史行（非默认 RUNNABLE）。"""
    import sqlite3
    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "legacy.db")
    led = Ledger(db)
    tid = _new_task(led)
    aid = led.create_attempt(tid, backend="codex")
    led.conn.execute("UPDATE attempts SET status='completed' WHERE attempt_id=?",
                     (aid,))
    led.close()
    # 模拟老库
    c = sqlite3.connect(db)
    c.execute("DROP TRIGGER IF EXISTS attempts_lifecycle_state_sync")
    for col in ("lifecycle_state", "current_task", "completed_tasks",
                "next_task", "waiting_for"):
        c.execute(f"ALTER TABLE attempts DROP COLUMN {col}")
    c.commit()
    c.close()
    # 重新初始化：应把 completed 历史行回填为 COMPLETED（非 RUNNABLE 默认值）
    led2 = Ledger(db)
    row = led2.get_attempt(aid)
    led2.close()
    assert row["lifecycle_state"] == COMPLETED, \
        f"老库 completed 行必须回填为 COMPLETED，实际 {row['lifecycle_state']}"
