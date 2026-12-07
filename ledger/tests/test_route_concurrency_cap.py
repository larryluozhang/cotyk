"""车道并发闸验收（owner 2026-12-07 指令：mac:codex 并发对话上限 7）。

背景：账本代码里从未有过按 host:backend 的并发配置（2026-11-26 排障
会议结论"代码中没有车道并发配置"），mac:codex 并发实际被 provider
侧账号额度（zcode "user concurrency limit exceeded" 429）卡住且无人
数闸——超发就吃 429 烧 attempt。本闸落地指令：上限存
dispatcher_meta.route_concurrency_limits（JSON，支持 "*" 通配），
按 host:backend 计数其它任务在跑 attempt（launching/running/
suspected），达上限缓派下 tick 重试；未配置路由行为不变（不限）。
纯增量读+前置 return，不碰 attempts/allocator 状态机。

运行：python3 -m unittest tests.test_route_concurrency_cap -q
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa


class FakeBridge:
    """dispatch_e2_2 同款内存桥（最小集）。"""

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
        meta = request["metadata"]
        return self.create_worktree_session(meta["cwd"], meta["dispatch_id"])

    def send_prompt(self, sid, text, permission_mode="manual"):
        self.prompts.append((sid, text))
        self.sessions[sid]["busy"] = True

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        if sid not in self.sessions:
            raise KeyError(sid)
        return {"backend": "codex", "busy": self.sessions[sid]["busy"],
                "updated_at": ""}

    def busy(self, sid):
        return self.sessions.get(sid, {}).get("busy", False)


CONTRACT = json.dumps({"repo": "/tmp/repo", "prompt": "创建文件 a.txt 内容 ok",
                       "backend": "codex", "host": "mac"})
ROUTE = "mac:codex"
META_KEY = "route_concurrency_limits"


def fresh(limits):
    tmp = Path(tempfile.mkdtemp(prefix="route-cap-test-"))
    L = Ledger(tmp / "ledger.db")
    if limits is not None:
        L.conn.execute("INSERT OR REPLACE INTO dispatcher_meta (key, value, updated_at)"
                       " VALUES (?, ?, '2026-12-07T00:00:00+00:00')",
                       (META_KEY, json.dumps(limits)))
        L.conn.commit()
    d = Dispatcher(L, {ROUTE: FakeBridge()}, notify=lambda t: None,
                   ssh=lambda h, c: (0, "[main abc1234] task x"))
    return tmp, L, d


def mk_task(L, contract=CONTRACT):
    t = L.create_task("cap", contract, force_dup=True)
    L.transition_task(t, "pending", actor_type="planner")
    return t


def active_attempts(L, route=ROUTE):
    return L.conn.execute(
        "SELECT COUNT(*) c FROM attempts WHERE host_id=?"
        " AND status IN ('launching','running','suspected')",
        (route,)).fetchone()["c"]


class RouteConcurrencyCapTest(unittest.TestCase):
    def tearDown(self):
        for tmp in getattr(self, "_tmps", []):
            shutil.rmtree(tmp, ignore_errors=True)

    def _fresh(self, limits):
        tmp, L, d = fresh(limits)
        self._tmps = getattr(self, "_tmps", []) + [tmp]
        return L, d

    def test_cap_defers_until_slot_frees(self):
        """上限 1：第二单同车道缓派（不建 attempt），第一单收卷后放行。"""
        L, d = self._fresh({ROUTE: 1})
        t1, t2 = mk_task(L), mk_task(L)
        d.tick()
        self.assertEqual(L.get_task(t1)["status"], "running")
        d.tick()
        self.assertEqual(L.get_task(t2)["status"], "pending",
                         "车位占满时不得新建会话")
        self.assertEqual(L.conn.execute(
            "SELECT COUNT(*) c FROM attempts WHERE task_id=?", (t2,)
        ).fetchone()["c"], 0, "t2 不得有 attempt")
        # 第一单收卷 → 车位释放 → t2 下 tick 放行
        aid1 = L.latest_attempt(t1)["attempt_id"]
        L.transition_attempt(aid1, "stale", actor_type="dispatcher")
        d.tick()
        self.assertEqual(L.get_task(t2)["status"], "running")

    def test_own_active_attempt_not_counted(self):
        """本任务自己的在跑 attempt 不占自己的闸（续派/返工不得闸死）。"""
        L, d = self._fresh({ROUTE: 1})
        t1 = mk_task(L)
        d.tick()
        self.assertEqual(L.get_task(t1)["status"], "running")
        limit, active = d._route_concurrency(ROUTE, t1)
        self.assertEqual((limit, active), (1, 0))
        # 同任务再次进 _dispatch（返工续派路径）不得抛、不得转 blocked
        d._dispatch(t1)
        self.assertEqual(L.get_task(t1)["status"], "running")

    def test_unconfigured_route_unlimited(self):
        """未配置路由=行为不变：两单同车道并发放行。"""
        L, d = self._fresh(None)
        t1, t2 = mk_task(L), mk_task(L)
        d.tick(); d.tick()
        self.assertEqual(L.get_task(t1)["status"], "running")
        self.assertEqual(L.get_task(t2)["status"], "running")
        limit, active = d._route_concurrency(ROUTE, t1)
        self.assertIsNone(limit)

    def test_star_default_applies_to_any_route(self):
        """"*" 通配作为未指名路由的默认上限。"""
        L, d = self._fresh({"*": 1})
        t1, t2 = mk_task(L), mk_task(L)
        d.tick(); d.tick()
        self.assertEqual(L.get_task(t1)["status"], "running")
        self.assertEqual(L.get_task(t2)["status"], "pending")
        limit, active = d._route_concurrency(ROUTE, t2)
        self.assertEqual((limit, active), (1, 1))

    def test_malformed_meta_never_blocks_dispatch(self):
        """meta 值损坏（坏 JSON/负数类型错乱）按不限处理，不炸派单。"""
        tmp = Path(tempfile.mkdtemp(prefix="route-cap-bad-"))
        self._tmps = getattr(self, "_tmps", []) + [tmp]
        L = Ledger(tmp / "ledger.db")
        L.conn.execute("INSERT OR REPLACE INTO dispatcher_meta (key, value, updated_at)"
                       " VALUES (?, ?, '2026-12-07T00:00:00+00:00')",
                       (META_KEY, "{not-json"))
        L.conn.commit()
        d = Dispatcher(L, {ROUTE: FakeBridge()}, notify=lambda t: None,
                       ssh=lambda h, c: (0, "[main abc1234] task x"))
        t1, t2 = mk_task(L), mk_task(L)
        d.tick(); d.tick()
        self.assertEqual(L.get_task(t1)["status"], "running")
        self.assertEqual(L.get_task(t2)["status"], "running")


if __name__ == "__main__":
    unittest.main()
