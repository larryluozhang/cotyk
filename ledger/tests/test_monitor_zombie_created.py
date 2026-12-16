"""ZOMBIE-CREATED：无会话的 created/launching attempt 不会永久占活跃位。

2026-12-11 实证（TASK 39c40fe1 / attempt c719f11b）：monitor 主循环只扫
`status='running' AND session_key != ''`，于是 create 阶段崩掉的 attempt
落在所有清扫路径之外——不走硬截止、不走静默超时，永久占着
uq_task_active_attempt 活跃位；retry 见 latest 非终态即 return，任务永远
blocked，而桥侧早已 busy:false。

锁住：
1. 无会话的 created 超过宽限 -> stale；
2. 未过宽限不动；
3. 有 session_key 的 attempt 一律不由这道逻辑处置（交主循环按 busy 判）。
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import Ledger
from ledger.monitor import Monitor, ZOMBIE_CREATED_GRACE


def _mk(tmp, dispatch_suffix="a1"):
    L = Ledger(Path(tmp) / "ledger.db")
    t = L.create_task("T-1", json.dumps({"repo": "/r", "prompt": "p", "host": "h"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:{dispatch_suffix}")
    return L, t, aid


def _age(L, aid, iso):
    L.conn.execute("UPDATE attempts SET updated_at=? WHERE attempt_id=?", (iso, aid))
    L.conn.commit()


def test_sessionless_created_reaped_after_grace(tmp_path):
    L, t, aid = _mk(tmp_path)
    assert L.get_attempt(aid)["status"] == "created"
    _age(L, aid, "2026-12-08T18:05:54.302363+00:00")   # 3 天前
    Monitor(L, {}).tick(now=time.time())
    assert L.get_attempt(aid)["status"] == "stale", "无会话的僵尸 created 必须被回收"
    L.close()


def test_fresh_created_not_reaped(tmp_path):
    L, t, aid = _mk(tmp_path)
    Monitor(L, {}).tick(now=time.time())
    assert L.get_attempt(aid)["status"] == "created", "宽限内不该回收"
    L.close()


def test_attempt_with_session_untouched(tmp_path):
    L, t, aid = _mk(tmp_path)
    L.transition_attempt(aid, "launching", actor_type="dispatcher")
    L.conn.execute("UPDATE attempts SET session_key='sess-x' WHERE attempt_id=?", (aid,))
    _age(L, aid, "2026-12-08T18:05:54.302363+00:00")
    Monitor(L, {}).tick(now=time.time())
    assert L.get_attempt(aid)["status"] == "launching", "有会话的交给主循环，不该被误杀"
    L.close()


def test_expired_lease_reaped(tmp_path):
    L, t, aid = _mk(tmp_path)
    L.conn.execute("UPDATE attempts SET lease_until=? WHERE attempt_id=?",
                   ("2026-12-08T18:00:00.000000+00:00", aid))
    L.conn.commit()
    Monitor(L, {}).tick(now=time.time())
    assert L.get_attempt(aid)["status"] == "stale", "租约过期即回收，不看宽限"
    L.close()
