"""E2.4 Validation：G0/G1/G2 门禁编排 + 聚合（绑定 SHA，全过才 awaiting_merge）。

设计落点（SPEC/四轮评审）：
- 评判不直接改 task：只交 validations，聚合器（本模块）算门禁；
- error≠failed：runner 自身故障记 error（重跑验收），被测对象不通过记 failed（返工）；
- 结果绑 subject_sha：agent 再提交即自动失配，须重新验收；
- idempotency_key = aid:gate:sha:run_n（区分 HTTP 重试与真实重跑）；
- G2 异源：用与生产者不同的 backend 开评判会话，diff+合同入 prompt，首行解析裁决；
- 全部必需门禁 passed 且 sha 当前 → task awaiting_merge + 建 merge_requests + 通知。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shlex
import subprocess
import time
import uuid
from datetime import datetime, timezone

from . import dag
from .contract_preflight import classify_gate_failure, effective_write_paths
from .session_allocator import SessionAllocator
from .target_branch import resolve_target_branch


# MRG-LOOP-20261208-1：交付 head 口径来源标记（审计/卡面共用）
HEAD_SOURCE_WORKTREE = "worktree"
HEAD_SOURCE_BRANCH = "branch"
HEAD_SOURCE_DECLARED = "declared"


def resolve_delivery_head(ssh, host: str, repo: str, wt_path: str = "",
                          branch: str = "", declared: str = "") -> dict:
    """统一交付 head 口径：一次判定「交付声明 / worktree tip / 分支 tip」。

    背景（DEP-GATE-01 bf501895，2026-12-08 双实证）：门禁建 MR 时 head 只
    取 attempt worktree tip，工人随后把 rebase 成果推到分支/candidate 而
    worktree 未同步 → MR 拿旧 head 反复撞新 main，merge_conflict 循环。
    口径不统一还会让「批准对象」与「实际合入内容」分叉。

    判定顺序（与合同一致：worktree tip 为准）：
      1. worktree tip 可读 → 以它为准；若与声明/分支不一致，记 mismatch
      2. worktree 已回收（attempt 结束后常被 prune）→ 用分支 tip
      3. 两者都读不到 → 退回交付声明（不误判漂移）

    返回 {"sha", "source", "worktree", "branch", "declared", "mismatch"}；
    mismatch 为真表示三个来源曾不一致（调用方据此落审计事件）。
    """
    from .sha_norm import norm_sha

    def _rev(ref_cmd: str) -> str:
        if not ssh or not ref_cmd:
            return ""
        try:
            rc, out = ssh(host, ref_cmd)
        except Exception:
            return ""
        if rc != 0 or not out.strip():
            return ""
        return norm_sha(out.strip().splitlines()[-1])

    wt_sha = _rev(f"git -C {shlex.quote(wt_path)} rev-parse HEAD" if wt_path else "")
    br_sha = _rev(f"git -C {shlex.quote(repo)} rev-parse"
                  f" {shlex.quote(branch)}" if branch else "")
    decl_sha = norm_sha(declared) if declared else ""

    present = [s for s in (decl_sha, wt_sha, br_sha) if s]
    mismatch = len(set(present)) > 1
    if wt_sha:
        sha, source = wt_sha, HEAD_SOURCE_WORKTREE
    elif br_sha:
        sha, source = br_sha, HEAD_SOURCE_BRANCH
    else:
        sha, source = decl_sha, HEAD_SOURCE_DECLARED
    return {"sha": sha, "source": source, "worktree": wt_sha,
            "branch": br_sha, "declared": decl_sha, "mismatch": mismatch}


def _session_meta(bridge, sid: str) -> dict:
    """session meta（session_info 兜底读法；旧桥无该响应时返回空 dict）。"""
    if not bridge or not sid:
        return {}
    try:
        info = bridge.session_info(sid) or {}
    except Exception:
        return {}
    md = info.get("metadata")
    if not isinstance(md, dict):
        md = info
    return md


def resolve_wt_path(ledger, bridges, att) -> str:
    """worktree 路径解析兜底链（FIX-9）。

    plain 复用会话（attempt.workspace_id 空 + session meta 无 worktree_path）
    曾致 merge_gate 解析不到 worktree、head 树算成空树（2026-11-17 DESK-5/6）。
    链：bridge.get_worktree → session meta worktree_path → workspace_id
    （WORKTREE_DIR 拼接）→ session meta cwd → supersedes 链。
    att 为 dict（get_attempt）或 sqlite Row 均可。
    """
    def fld(k: str) -> str:
        try:
            v = att[k]
        except Exception:
            v = att.get(k) if isinstance(att, dict) else None
        return v or ""

    sid, host = fld("session_key"), fld("host_id")
    bridge = bridges.get(host) or bridges.get(host.split(":")[0])
    meta = _session_meta(bridge, sid)
    if bridge and sid:
        try:
            p = bridge.get_worktree(sid).get("path") or ""
        except Exception:
            p = ""
        if p:
            return p
    p = meta.get("worktree_path") or ""
    if p:
        return p
    ws = fld("workspace_id")
    if ws:
        from .config import WORKTREE_DIR
        # HOTFIX 2026-11-24（R7）：跨主机 workspace 路径按宿主选根目录。
        # 原实现只查本机 WORKTREE_DIR，mac 工人（9101/9102）的 workspace
        # 在 mac 侧存在、本机不存在 → 解析空 → no_worktree_path 卡收卷
        # （testsuite-repair/delegation-policy 双实证）。
        _HOST_WT_ROOTS = {
            "mac": "/Users/cherrot/.claude-bridge/worktrees",
            "146": "/mnt/存储/claude-bridge-worktrees",
            "deck": "/home/deck/.claude-bridge/worktrees",
        }
        route_host = (fld("host_id") or "").split(":", 1)[0]
        local = route_host in ("146", "") or route_host not in _HOST_WT_ROOTS
        if local:
            cand = WORKTREE_DIR / ws
            if cand.exists():
                return str(cand)
        else:
            root = _HOST_WT_ROOTS.get(route_host)
            if root:
                # 远端宿主：存在性由后续 G0 的 ssh 执行验证，此处不本机探测
                return f"{root}/{ws}"
    p = meta.get("cwd") or ""
    if p:
        return p
    sup = fld("supersedes_attempt_id")
    if sup:
        old = ledger.conn.execute(
            "SELECT * FROM attempts WHERE attempt_id=?", (sup,)).fetchone()
        if old is not None:
            return resolve_wt_path(ledger, bridges, old)
    return ""


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def path_allowed(path: str, allowed: str) -> bool:
    """G1 路径判定：allowed 支持目录前缀与 glob，两者语义分开。

    规划期的 allowed_paths 有两种写法，语义不同：

    - **目录 / 前缀**（绝大多数）：`ledger/`、`tests/`、`ledger/dispatch.py`。
      按路径前缀匹配，`tests/` 覆盖 `tests/test_x.py`，`ledger/dispatch.py`
      精确覆盖自身（以及理论上同前缀的兄弟文件——历史行为，保持兼容）。
    - **glob**：含 `*` `?` `[` 的条目，如 `ledger/g15_*.py`、
      `requirements*.txt`。按 fnmatch 整段匹配，**不再**退化成前缀。

    G1-GLOB（2026-12-11 实证：TASK 2729fbcb）：原实现是裸
    `p.startswith(a)`，完全不认识 glob——合同写了 `ledger/recovery*.py`，
    工人产出 `ledger/recovery_controller.py` 被判越界，重派多少次都一样，
    任务永久 blocked。这不是工人违规，是门禁把 `*` 当成了文件名字符。

    `./` 前缀表示仓库根，匹配一切裸路径（保持原语义）。
    """
    if not allowed:
        return False
    a = allowed[2:] if allowed.startswith("./") else allowed
    if a in ("", "."):
        return True                     # "./" = 仓库根，放行一切
    if any(ch in a for ch in "*?["):
        # fnmatch 的 `*` / `?` 会吃掉 `/`，`ledger/*.py` 会连
        # `ledger/tests/x.py` 一起放行——把 glob 收在本目录内。
        # 合同里要跨层就在 pattern 里明写（`ledger/**` 编译成 .* 也不做，
        # 保持最小语义：`*` 不跨目录，`**` 未支持）。
        if fnmatch.fnmatchcase(path, a):
            # 目标准确落在 pattern 的目录深度内
            depth = a.count("/")
            return path.count("/") == depth
        return False
    return path.startswith(a)


def resolve_execution_location(ledger, bridges, att) -> dict:
    """Resolve the checkout and SSH host from session evidence, not backend name.

    Bridge session metadata may explicitly identify a delegated executor.  Its
    worktree_path/cwd is preferred when that identity differs from the bridge's
    route host; otherwise the normal bridge worktree chain remains authoritative.
    """
    def fld(key):
        try:
            return att[key] or ""
        except (KeyError, IndexError, TypeError):
            return att.get(key) or "" if isinstance(att, dict) else ""

    route = fld("host_id")
    sid = fld("session_key")
    bridge = bridges.get(route) or bridges.get(route.split(":")[0])
    meta = _session_meta(bridge, sid)
    explicit_host = (meta.get("execution_host") or meta.get("executor_host")
                     or meta.get("workspace_host") or meta.get("session_host")
                     or meta.get("actual_host") or meta.get("executorHost") or "")
    host = str(explicit_host).split(":", 1)[0] if explicit_host else ""
    path = (meta.get("worktree_path") or meta.get("cwd") or "") if host else ""
    if not path and host:
        binding_id = fld("session_binding_id")
        if not binding_id and sid:
            row = ledger.conn.execute(
                "SELECT id FROM task_sessions WHERE session_id=?"
                " ORDER BY generation DESC LIMIT 1", (sid,)).fetchone()
            binding_id = row["id"] if row else ""
        if binding_id:
            row = ledger.conn.execute(
                "SELECT workspace_path FROM task_sessions WHERE id=?",
                (binding_id,)).fetchone()
            path = row["workspace_path"] if row else ""
    if not path:
        path = resolve_wt_path(ledger, bridges, att)
    if not host:
        host = route.split(":", 1)[0]
    return {"host": host, "path": path,
            "source": "session_execution_metadata" if explicit_host
                      else "session_worktree"}


def gate_check_set(ddl: str) -> set[str]:
    """从建表 DDL 提取 validations.gate 的 CHECK 允许值集合；无 CHECK 返回空集。"""
    import re
    m = re.search(r"CHECK\s*\(\s*gate\s+IN\s*\(([^)]*)\)", ddl or "", re.I)
    if not m:
        return set()
    return set(re.findall(r"'([^']+)'", m.group(1)))


def known_gates() -> set[str]:
    """schema.sql 当前允许的全部 gate 名（代码可执行门禁 = schema 允许集）。"""
    from .core import SCHEMA
    return gate_check_set(SCHEMA)


def migrate_up(conn) -> None:
    """REL-RELEASE-GATES 幂等升级：validations.gate 的 CHECK 在 5d5b249 上线
    REL-release-assets / REL-endpoint-wiring 两个新门禁时未同步，老库 CHECK 仍
    只有 G0/G1/G2(/G-test)，写 REL 门禁结果即抛 IntegrityError 拖垮整 tick。
    CHECK 无法 ALTER，必须重建表。检测运行库 DDL 缺 REL-release-assets 即重建；
    从运行库当前实际 DDL 生成新表（保留 realm.py 加的 realm_id/realm_epoch），
    仅替换 gate CHECK 列表（正则兼容 G0/G1/G2 与 G0/G1/G2/G-test 两种旧形态），
    显式列名搬数据（列数不一致时 SELECT * 会错），重建后表上触发器与独立索引
    被 DROP，重放收集到的独立索引 + 重装 realm 戳触发器。幂等可重复执行。
    """
    import re
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table'"
        " AND name='validations'").fetchone()
    if not row:
        return
    cur = row[0] or ""
    if "'G-accept'" in cur:
        return  # CHECK 已含 G-accept（及全部 7 个门禁），无需迁移
    new_ddl, n = re.subn(
        r"CHECK \(gate IN \([^)]*\)\)",
        "CHECK (gate IN ('G0','G1','G2','G-test','G-accept',"
        "'REL-release-assets','REL-endpoint-wiring'))",
        cur)
    if n == 0:
        raise RuntimeError(
            "gates.migrate_up: 运行库 validations DDL 缺 G-accept "
            "但未命中预期 gate CHECK，拒绝重建以避免误伤表结构")
    # 重建表 ALTER ... RENAME 前确保 attempts 生命周期列齐备：
    # 半迁移库若有引用 lifecycle_state 的触发器却缺该列，legacy_alter_table=0
    # 下 RENAME 会校验触发器直接失败，形成迁移自举死锁。
    _has_attempts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table'"
        " AND name='attempts'").fetchone()
    if _has_attempts:
        from .core import ensure_attempt_lifecycle_columns
        ensure_attempt_lifecycle_columns(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(validations)")]
    collist = ",".join('"%s"' % c for c in cols)
    # 重建前收集独立索引（非 AUTOINDEX），重建后重放以保留（如 idx_validations_attempt）
    idx_sqls = [r[0] for r in conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index'"
        " AND tbl_name='validations'"
        " AND name NOT LIKE 'sqlite_autoindex%' AND sql IS NOT NULL")]
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE validations RENAME TO validations_old_gates")
        conn.execute(new_ddl)
        conn.execute(
            "INSERT OR IGNORE INTO validations (%s)"
            " SELECT %s FROM validations_old_gates" % (collist, collist))
        conn.execute("DROP TABLE validations_old_gates")
        for idx_sql in idx_sqls:
            conn.execute(idx_sql)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    # 重建后表上触发器被 DROP，重装 realm 戳触发器（幂等；realm.py 自持，
    # 对无 realm_id 列的表自动跳过，不依赖调用方 conn 的 row_factory）
    from .realm import _install_stamping_triggers as _stamp
    _stamp(conn)

class GateRunner:
    """对 reviewing 的任务跑合同门禁并聚合。"""

    def __init__(self, ledger, bridges, notify=None, ssh_runner=None, session_allocator=None):
        self.L = ledger
        self.bridges = bridges          # {host: BridgeClient}
        self.session_allocator = session_allocator or SessionAllocator(ledger, bridges)
        self.notify = notify or (lambda t: print(t))
        # ssh 执行器可注入（测试用假实现）；默认真 ssh
        self.ssh = ssh_runner or self._ssh_exec
        # TARGET-BRANCH-HEAL-20261222：目标分支探测缓存（(host,repo,declared)
        # → (branch, source)），一门禁进程内只探一次，避免每门禁一次 ssh。
        self._target_probe_cache: dict = {}

    # ---------- ssh 命令执行（G0/G1 的 runner） ----------
    @staticmethod
    def _ssh_exec(host_alias: str, cmd: str) -> tuple[int, str]:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", host_alias, cmd],
                           capture_output=True, text=True, timeout=600)
        return p.returncode, (p.stdout + p.stderr)[-4000:]

    # ---------- 主入口 ----------
    def tick(self) -> None:
        for r in self.L.conn.execute(
                "SELECT task_id FROM tasks WHERE status='reviewing'"):
            self._process(r["task_id"])

    def _worker_tail_evidence(self, att: dict) -> dict | None:
        """桥会话尾消息补 worker_source（delivery_reports 缺档时）。"""
        sid = att.get("session_key") or ""
        host = (att.get("host_id") or "").split(":")[0]
        bridge = self.bridges.get(att.get("host_id") or "") or self.bridges.get(host)
        if not (bridge and sid):
            return None
        try:
            tail = (bridge.last_text(sid, n=50) or "").strip()
        except Exception:
            return None
        if not tail:
            return None
        return {"status": "AVAILABLE", "source": "bridge_session_tail",
                "session_key": sid, "tail_excerpt": tail[-2000:],
                "note": "delivery_reports 缺档，以桥会话尾消息为工人证据",
                "collected_at": _iso()}

    def reviewing_hold_reasons(self, task_id: str) -> list[str]:
        """reviewing 任务未能推进到 awaiting_merge 的具体卡点（G15-LLM-A）。

        _process 的每个静默 return 在这里有对应显式诊断；inbox 卡面据此
        显示"缺什么"而不是任务永远卡在 reviewing 无解释。
        """
        task = self.L.get_task(task_id)
        if not task:
            return []
        if task["status"] != "reviewing":
            return []
        try:
            contract = json.loads(task["contract"])
        except json.JSONDecodeError:
            return ["contract_not_json: 合同 JSON 无法解析，门禁无法运行"]
        att = self.L.latest_attempt(task_id)
        reasons: list[str] = []
        if not att:
            reasons.append("no_attempt: 没有任何 attempt 记录")
            return reasons
        if att["status"] != "completed":
            reasons.append(
                f"attempt_not_completed: 最新 attempt {att['attempt_id'][:8]}"
                f" 状态 {att['status']}（收卷未完成）")
            return reasons
        aid = att["attempt_id"]
        # 复用 _process 的解析链，只诊断不跑门禁；worktree 用 resolve_wt_path
        # 全兜底链（resolve_execution_location 对空 session_key 直接短路，
        # 诊断路径必须更宽——FIX-9 兜底链正是为这类残留 attempt 准备的）。
        # host_id 未回填（stale attempt 旧数据）时从合同 host 回退取 bridge。
        if not (att.get("host_id") or ""):
            try:
                host_fallback = ((json.loads(task["contract"]) or {})
                                 .get("host") or "").split(":")[0]
            except Exception:
                host_fallback = ""
            if host_fallback and host_fallback in self.bridges:
                att = dict(att, host_id=host_fallback)
        location = resolve_execution_location(self.L, self.bridges, att)
        wt_path = resolve_wt_path(self.L, self.bridges, att) or location["path"]
        if not wt_path:
            reasons.append("no_worktree_path: 解析不到 worktree 路径"
                           "（G0 快照的前置；get_worktree/session meta/"
                           "workspace_id/cwd 兜底链全空）")
            return reasons
        contract = dict(contract, validation_host=location["host"])
        head = self._head_sha(att, wt_path, contract)
        if not head:
            reasons.append("no_head_sha: worktree HEAD 取不到（G0 前置）")
            return reasons
        gates = contract.get("gates", ["G0", "G1"])
        for gate in gates:
            row = self.L.conn.execute(
                "SELECT status FROM validations WHERE attempt_id=? AND gate=?"
                " AND subject_sha=? AND stale=0"
                " ORDER BY created_at DESC LIMIT 1",
                (aid, gate, head)).fetchone()
            if row is None:
                reasons.append(f"gate_missing: {gate} 尚无当前 sha 的结果")
            elif row["status"] == "failed":
                reasons.append(f"gate_failed: {gate} 未过（门禁 runner 已判失败）")
            elif row["status"] == "error":
                reasons.append(f"gate_error: {gate} 结果 error，等下轮重跑")
        if reasons:
            return reasons
        return ["gate_runner_pending: 门禁全过，等待/已建 merge_request"
                "（若在 awaiting_merge 前停留，查 merge_requests 表）"]

    def _stale_head_redelivery(self, task_id: str, att) -> str:
        """交付 head 与上条 merge_conflict MR 相同 → 返回该 head（否则空串）。

        MRG-LOOP-20261208-3：短 attempt 携旧 head 复活 MR。只在「历史上确有
        merge_conflict」时判定——正常返工里 head 不变本来就该由门禁重跑处理，
        不在此处误拦。
        """
        key = (task_id, att.get("attempt_id") if hasattr(att, "get")
               else att["attempt_id"])
        if getattr(self, "_stale_head_memo", None) is None:
            self._stale_head_memo = {}
        if key in self._stale_head_memo:
            return self._stale_head_memo[key]
        result = ""
        try:
            row = self.L.conn.execute(
                "SELECT head_sha FROM merge_requests WHERE task_id=?"
                " AND status IN ('merge_conflict','s0_failed','revoked')"
                " ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
        except Exception:
            row = None
        if row and row["head_sha"]:
            from .sha_norm import norm_sha
            conflict_head = norm_sha(row["head_sha"])
            wt = resolve_wt_path(self.L, self.bridges, att)
            location = resolve_execution_location(self.L, self.bridges, att)
            unified = resolve_delivery_head(
                self.ssh, location["host"],
                (json.loads(self.L.get_task(task_id)["contract"]) or {}).get("repo", ""),
                wt_path=wt, branch=self._branch_of(att, location["host"]),
                declared=conflict_head)
            if unified["sha"] and unified["sha"] == conflict_head:
                result = conflict_head
        self._stale_head_memo[key] = result
        return result

    def _process(self, task_id: str) -> None:
        task = self.L.get_task(task_id)
        try:
            contract = json.loads(task["contract"])
        except json.JSONDecodeError:
            return
        gates = contract.get("gates", ["G0", "G1"])
        # 未知门禁（schema CHECK 白名单外、无任何 runner 实现）：不执行、
        # 不崩——REL-CHECK-CRASH（2026-12-07）事故里 tick 每轮 IntegrityError
        # 崩给 systemd 看。合同笔误类缺陷转 blocked（可解除：修合同后回
        # pending），比「记 G-test 放行」安全（静默跳过合同声明的门禁），
        # 比「error 死等」可见（hold 文案直接指到错名）。
        unknown = [g for g in gates if g not in known_gates()]
        if unknown:
            self.session_allocator.transition_task_guarded(
                task_id, "blocked", actor_type="dispatcher",
                payload={"blocked_reason":
                         f"unknown_gate: {', '.join(unknown)}"
                         "（合同 gate 名无 runner 实现，修合同后回 pending）"})
            self.notify(f"⛔ 任务 {task_id[:8]} 合同含未知门禁"
                        f" {unknown}，无 runner 实现：转 blocked"
                        f"（修合同后可解除）")
            return
        att = self.L.latest_attempt(task_id)
        if not att or att["status"] != "completed":
            return
        aid = att["attempt_id"]
        # MRG-LOOP-20261208-3：短 attempt 携旧 head 复活 MR 要拦住。
        # DEP-GATE-01 实证（attempt a8ef1bf5，65 秒 running）：recovery 自动
        # redispatch 出来的短 attempt 看到活已干完，直接交付**与上一 attempt
        # 相同的 head** → 门禁据此建新 MR，同一个旧 head 在 main 上反复撞，
        # 死循环续命。判据：本 task 之前出现过 merge_conflict 的 MR，且新
        # 交付 head 与那条 MR 的 head 相同 → 不是新进展，转 blocked 升级人工
        # （要求 worker 明确声明「无新进展」或给出 rebase 后的新 head）。
        stale_head = self._stale_head_redelivery(task_id, att)
        if stale_head:
            self.session_allocator.transition_task_guarded(
                task_id, "blocked", actor_type="dispatcher",
                payload={"blocked_reason": "stale_head_redelivery",
                         "previous_head": stale_head})
            from .observability import write_event as _write_event
            _write_event(
                self.L.conn, event_type="delivery_stale_head_blocked",
                aggregate_type="task", aggregate_id=task_id,
                actor_type="dispatcher",
                payload={"attempt_id": aid, "head_sha": stale_head,
                         "note": "交付 head 与上条 merge_conflict MR 相同，"
                                 "判无新进展，升级人工"})
            self.notify(
                f"⛔ 任务 {task_id[:8]} 交付 head {stale_head[:12]} 与上条"
                f" merge_conflict MR 相同（无新进展）：已转 blocked 等人工确认"
                f"（需 rebase 出新 head 或明确声明无新进展）")
            return
        # plain 返工会话 workspace_id 为空但 session_key 有效（cwd 即 worktree），
        # 旧守卫 att["workspace_id"] and ... 短路成空串致门禁拒跑（2026-11-17 根因）
        wt_path = self._wt_path(aid) if (att["workspace_id"] or att["session_key"]) else ""
        location = resolve_execution_location(self.L, self.bridges, att)
        contract = dict(contract, validation_host=location["host"],
                        _task_id=task_id)
        wt_path = location["path"]
        head = self._head_sha(att, wt_path, contract)
        # 逐门禁：缺当前 sha 的结果则跑；error 结果 5 分钟后重跑
        # HOTFIX 2026-11-25：原逻辑"有结果即跳过"把 error 当终态——ssh 超时/
        # 环境抖动造成的 error 永远等不到"下轮重跑"（hold 文案承诺与实现不符，
        # testsuite-final4 G0 卡整夜实证）。重试限频防挂死场景狂刷。
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        for gate in gates:
            row = self.L.conn.execute(
                "SELECT status, created_at FROM validations"
                " WHERE attempt_id=? AND gate=? AND subject_sha=? AND stale=0"
                " ORDER BY created_at DESC LIMIT 1",
                (aid, gate, head)).fetchone()
            if row is not None and row["status"] != "error":
                continue
            if row is not None:
                try:
                    last = _dt.fromisoformat(row["created_at"])
                    if _dt.now(_tz.utc) - last.astimezone(_tz.utc) < _td(minutes=5):
                        continue
                except (ValueError, TypeError):
                    pass
            self._run_gate(aid, att, gate, head, wt_path, contract)
        # 聚合：全部必需门禁 passed（最新 run、非 stale、sha 当前）
        summary = {}
        for gate in gates:
            row = self.L.conn.execute(
                "SELECT status FROM validations WHERE attempt_id=? AND gate=?"
                " AND subject_sha=? AND stale=0"
                " ORDER BY created_at DESC LIMIT 1",
                (aid, gate, head)).fetchone()
            summary[gate] = row["status"] if row else "missing"
        violations = self._contract_violations(aid, gates, head)
        if violations:
            # Direct transition to blocked: no generic changes_requested round.
            self._record_contract_violation(task_id, aid, violations)
            self.notify(f"⛔ 任务 {task_id[:8]} 合同越界："
                        f"{violations[0]['output_tail']}；已停止自动重派")
            return
        if all(s == "passed" for s in summary.values()):
            # T5 stale 检测（保守规则）（保守规则）：门禁全过但上游已返工（sha 前进）→
            # 阻止进入合并审批，保持 reviewing；无快照/查不到上游 sha 不判 stale
            stale = dag.stale_check(self.L, task_id, bridges=self.bridges,
                                    ssh=self.ssh)
            if stale:
                for s in stale:
                    dag.record_event(self.L, task_id, "dependency_invalidated",
                                     {"upstream_task_id": s["task_id"],
                                      "snapshot_sha": s["snapshot_sha"],
                                      "current_sha": s["current_sha"]})
                names = ", ".join(f"{s['task_id'][:8]} {s['snapshot_sha'][:8]}"
                                  f"→{s['current_sha'][:8]}" for s in stale)
                self.notify(f"🔴 任务 {task_id[:8]} 依赖的上游已返工（sha 前进）："
                            f"{names}\n已阻止进入合并审批——需基于新基线 "
                            f"rebase 后重跑门禁（v1 不自动 rebase）")
                return
            self.session_allocator.transition_task_guarded(task_id, "awaiting_merge",
                                   actor_type="dispatcher")
            mr = uuid.uuid4().hex
            now = _iso()
            # MRG-LOOP-20261208-1：建 MR 前统一 head 口径（声明 / worktree tip /
            # 分支 tip 三源对齐）。原先只取 worktree tip，工人把 rebase 成果推
            # 到分支而 worktree 未同步时，MR 记旧 head 反复撞新 main。
            branch = self._branch_of(att, location["host"])
            unified = resolve_delivery_head(
                self.ssh, location["host"], contract["repo"],
                wt_path=wt_path, branch=branch, declared=head)
            if unified["mismatch"]:
                from .observability import write_event as _write_event
                _write_event(
                    self.L.conn, event_type="delivery_head_mismatch",
                    aggregate_type="merge_request", aggregate_id=mr,
                    actor_type="dispatcher",
                    payload={k: unified[k] for k in
                             ("worktree", "branch", "declared", "sha", "source")})
                self.notify(
                    f"⚠️ 任务 {task_id[:8]} 交付 head 三源不一致，已按 "
                    f"{unified['source']} 口径取 {unified['sha'][:12]}"
                    f"（worktree={unified['worktree'][:8]} "
                    f"branch={unified['branch'][:8]} "
                    f"declared={unified['declared'][:8]}）")
            head = unified["sha"] or head
            self.L.conn.execute(
                "INSERT INTO merge_requests (merge_request_id, task_id,"
                " attempt_id, head_sha, target_branch, target_base_sha,"
                " contract_hash, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (mr, task_id, aid, head,
                 self._contract_target(contract, location["host"],
                                       contract.get("repo") or ""),
                 self._target_base(att, contract) or "",
                 task["contract_hash"], "open", now, now))
            self.notify(f"✅ 任务 {task_id[:8]} 门禁全过（{summary}）\n"
                        f"head={head[:12]} merge_request={mr[:8]}\n"
                        f"等待人工批准合并到 "
                        f"{self._contract_target(contract, location['host'], contract['repo'])}")
        else:
            # failed → 返工；error → 留 reviewing 等重跑；missing → 下一轮
            # FIX-19b ENVIRONMENT 域（工具链/runner 环境性失败）→
            # 接入 AUTO-2 既有预算（retry 豁免凭据 artifact）与三 scope 熔断
            self._record_environment_failures(task_id, aid, gates, head, contract)
            if any(s == "failed" for s in summary.values()):
                infra = self._infra_failures(aid, gates, head)
                from .evidence_chain import collect_evidence, collect_gate_source
                evidence = collect_evidence(
                    self.L, task_id, repo_path=wt_path or os.path.abspath("."),
                    sensitive_paths=contract.get("sensitive_paths", []))
                # HOTFIX 2026-11-24：worker_source 跨主机/缺报告时以桥会话尾
                # 消息补源（真实证据换通道），否则三源校验拒绝打回→tick 每轮
                # 炸→阻塞同批其他任务收卷（双 reviewing 任务实证）
                if (evidence.get("worker_source") or {}).get("status") != "AVAILABLE":
                    try:
                        tail = self._worker_tail_evidence(att)
                        if tail:
                            evidence["worker_source"] = tail
                    except Exception:
                        pass
                # git_source：门禁 runner 已 ssh 核验 head，本地无 worktree 时
                # 以核验值为准（来源仍可追溯）
                if head and not os.path.isdir(wt_path or ""):
                    evidence["git_source"] = {
                        "status": "AVAILABLE", "head_sha": head,
                        "sensitive_paths": evidence["git_source"].get(
                            "sensitive_paths", []),
                        "note": "head 由门禁 runner 经 ssh 核验",
                        "collected_at": evidence["collected_at"]}
                # gate_source：覆盖本次聚合的全部 gate（含 G-test）
                evidence["gate_source"] = collect_gate_source(
                    self.L, task_id, gates=tuple(gates))
                self.L.request_changes(
                    task_id, f"门禁未过 {summary}", evidence,
                    actor_type="dispatcher")
                if infra:
                    self._record_infra_artifacts(task_id, aid, infra)
                    self.notify(f"🧾 任务 {task_id[:8]} 判定 contract_infra_error"
                                f"（合同笔误，非工人失败）：已附 L1 修正建议，"
                                f"retry 预算豁免")
                else:
                    self.notify(f"🔴 任务 {task_id[:8]} 门禁未过 {summary}，"
                                f"转 changes_requested 返工")

    def _contract_violations(self, aid: str, gates, head: str) -> list[dict]:
        rows = self.L.conn.execute(
            "SELECT gate, evidence_json FROM validations WHERE attempt_id=?"
            " AND subject_sha=? AND stale=0 AND status='failed'",
            (aid, head)).fetchall()
        out = []
        for row in rows:
            ev = json.loads(row["evidence_json"] or "{}")
            if ev.get("failure_class") == "contract_violation":
                out.append({"gate": row["gate"],
                            "output_tail": ev.get("output_tail", "")[-2000:],
                            "invalid_paths": ev.get("invalid_paths", []),
                            "allowed_paths": ev.get("allowed_paths", [])})
        return out

    def _record_contract_violation(self, task_id: str, aid: str,
                                   violations: list[dict]) -> None:
        """Scope violations require correction/steering, never blind redispatch."""
        now = _iso()
        for violation in violations:
            comment = (f"[{violation['gate']} failed contract_violation] "
                       + violation["output_tail"])
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                " kind, uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, task_id, aid, "rework_feedback", "",
                 json.dumps({"failure_class": "contract_violation",
                             "comments": [comment]}, ensure_ascii=False), now))
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                " kind, uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, task_id, aid, "contract_violation", "",
                 json.dumps(violation, ensure_ascii=False), now))
        self.session_allocator.transition_task_guarded(
            task_id, "blocked", actor_type="dispatcher",
            payload={"blocked_reason": "contract_violation",
                     "failure_class": "contract_violation", "violations": violations})

    def _infra_failures(self, aid: str, gates, head: str) -> list[dict]:
        rows = self.L.conn.execute(
            "SELECT gate, evidence_json FROM validations WHERE attempt_id=?"
            " AND subject_sha=? AND stale=0 AND status='failed'"
            " AND gate IN ('G0','G1')", (aid, head)).fetchall()
        out = []
        for r in rows:
            ev = json.loads(r["evidence_json"] or "{}")
            if ev.get("failure_class") == "contract_infra_error":
                out.append({"gate": r["gate"], "suggestions":
                            ev.get("suggestions", []),
                            "output_tail": ev.get("output_tail", "")[-500:],
                            "domain": ev.get("failure_domain", "CONTRACT")})
        return out

    def _record_infra_artifacts(self, task_id: str, aid: str,
                                infra: list[dict]) -> None:
        """contract_infra_error 标记（retry 豁免凭据）+ L1 修正建议 artifact。
        FIX-19b：指纹信任的建议第 4 次起自动采纳（留痕 contract_auto_adopted）。"""
        now = _iso()
        for f in infra:
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                " kind, uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, task_id, aid, "contract_infra_error", "",
                 json.dumps({"gate": f["gate"],
                             "failure_domain": f.get("domain", "CONTRACT"),
                             "output_tail": f["output_tail"]},
                            ensure_ascii=False), now))
            if f["suggestions"]:
                aid_sugg = uuid.uuid4().hex
                self.L.conn.execute(
                    "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                    " kind, uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
                    (aid_sugg, task_id, aid,
                     "contract_fix_suggestion", "",
                     json.dumps({"field": "allowed_paths"
                                 if f["gate"] == "G1" else "g0_command",
                                 "reason": f"{f['gate']} infra 失败"
                                           f"（{f['output_tail'][:120]}）",
                                 "suggestions": f["suggestions"]},
                                ensure_ascii=False), now))
                # 指纹信任分级：已信任的指纹自动采纳（第 4 次起，免人工）
                self._try_auto_adopt(task_id, aid_sugg)

    def _record_environment_failures(self, task_id: str, aid: str, gates,
                                     head: str, contract: dict) -> None:
        """ENVIRONMENT 域失败入 artifact（retry 预算豁免凭据），并计入
        task/backend/provider 三 scope 熔断（复用 AUTO-2 既有熔断器）。"""
        rows = self.L.conn.execute(
            "SELECT gate, evidence_json FROM validations WHERE attempt_id=?"
            " AND subject_sha=? AND stale=0 AND status IN ('failed','error')"
            " AND gate IN ('G0','G1','G-test')", (aid, head)).fetchall()
        env = []
        seen = self.L.conn.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE attempt_id=? AND"
            " kind='environment_infra_error'", (aid,)).fetchone()["c"]
        for r in rows:
            ev = json.loads(r["evidence_json"] or "{}")
            if ev.get("failure_domain") == "ENVIRONMENT":
                env.append({"gate": r["gate"],
                            "output_tail": ev.get("output_tail", "")[-500:]})
        if not env or seen:
            return
        now = _iso()
        for f in env:
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                " kind, uri, meta_json, created_at) VALUES (?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, task_id, aid, "environment_infra_error", "",
                 json.dumps({"gate": f["gate"],
                             "failure_domain": "ENVIRONMENT",
                             "output_tail": f["output_tail"]},
                            ensure_ascii=False), now))
        self.notify(f"🧰 任务 {task_id[:8]} 判定 ENVIRONMENT 域基础设施失败"
                    f"（工具链/runner 环境）：retry 预算豁免，计入熔断")
        breakers = getattr(self, "breakers", None)
        if breakers is not None:
            backend = contract.get("backend", "claude")
            for st, sk in (("task", task_id), ("backend", backend),
                           ("provider", backend)):
                breakers.record_failure(st, sk)

    def _try_auto_adopt(self, task_id: str, artifact_id: str) -> None:
        from ledger.contract_preflight import auto_adopt_from_artifact
        try:
            r = auto_adopt_from_artifact(self.L.conn, artifact_id,
                                         preflight_ssh=self.ssh)
        except Exception as e:
            self.notify(f"⚠️ 任务 {task_id[:8]} 建议自动采纳探测失败（不阻塞"
                        f"人工采纳路径）：{e}")
            return
        if r.get("ok"):
            self.notify(f"🤖 任务 {task_id[:8]} 指纹信任建议自动采纳"
                        f"（revision={r.get('revision')}，已留痕"
                        f" contract_auto_adopted，digest 汇总通知）")

    # ---------- 单门禁执行 ----------
    def _run_gate(self, aid, att, gate, head, wt_path, contract) -> None:
        run_n = self.L.conn.execute(
            "SELECT COUNT(*) c FROM validations WHERE attempt_id=? AND gate=?",
            (aid, gate)).fetchone()["c"] + 1
        key = f"{aid}:{gate}:{head}:{run_n}"
        # LOCK-CRASH-WAVE3（2026-11-30 第三波 crash-loop 根治）：
        # 上面的 COUNT(*) SELECT 已在主连接建立 WAL 读快照；接下来的
        # _g0/_g1/_gtest 经 ssh 在 mac 上跑 gradle/pytest 数分钟（216s
        # 长 tick 实证），期间本进程其它连接（g15 线程写 g15_jobs、
        # checkpoint 推进）把 WAL 顶过快照点——ssh 后 record_validation
        # 写入立即 BUSY_SNAPSHOT（busy_timeout 不适用），v0.9.1 的
        # 单语句重试未传 conn 无法回滚快照，重试永不成功 → exit42。
        # 修复：ssh 慢操作前复位读快照（先算后写彻底化——快照只在
        # 真正要写的瞬间才允许存在）。
        self.L.reset_stale_tx(f"gate:{gate}:pre_ssh")
        rc = 0          # 异常路径无 rc：不做 infra 分类，按 error 记账
        try:
            if gate == "G0":
                rc, out = self._g0(att, wt_path, contract)
                if rc != 0 and not out.strip():
                    out = f"G0 命令失败且无输出（rc={rc}）：{contract.get('g0_command', '')[:200]}"
            elif gate == "G1":
                rc, out = self._g1(att, wt_path, contract)
            elif gate == "G2":
                rc, out = self._g2(att, wt_path, contract)
            elif gate == "G-test":
                rc, out = self._gtest(att, wt_path, contract)
            elif gate == "REL-release-assets":
                rc, out = self._g_release_assets(att, wt_path, contract)
            elif gate == "REL-endpoint-wiring":
                rc, out = self._g_endpoint_wiring(att, wt_path, contract)
            elif gate == "G-accept":
                rc, out = self._g_accept(att, wt_path, contract)
            else:
                raise ValueError(f"未知门禁 {gate}")
            status = "passed" if rc == 0 else ("error" if rc == 2 else "failed")
        except Exception as e:
            status, out = "error", f"runner_error: {e}"
            rc = 2                   # FIX-19b：异常路径按 ENVIRONMENT 域记账
        # FIX-19 归责分离：G0/G1 infra 类失败（文件缺失/前缀拼错）改判
        # contract_infra_error——是合同笔误不是工人失败：仍记 failed（走
        # changes_requested 返工闭环）但附 failure_class，retry 侧预算豁免
        failure_class, suggestions = "", []
        failure_domain = ""          # FIX-19b 五域归责标注
        invalid_paths = []
        if gate == "G1" and rc != 0 and "禁止改动:" in out:
            # _g1 命中合同 forbidden_paths → CONTRACT 域 forbidden_path_violation，
            # 命中路径写入 evidence["invalid_paths"]（复用既有字段）。
            failure_class = "forbidden_path_violation"
            failure_domain = "CONTRACT"
            import re
            match = re.search(r"禁止改动: \[(.*?)\]", out, re.S)
            if match:
                invalid_paths = re.findall(r"'([^']+)'", match.group(1))
        if gate == "G1" and rc != 0 and "改动越界:" in out:
            failure_class = "contract_violation"
            failure_domain = "CONTRACT"
            _, suggestions = classify_gate_failure(
                gate, out, contract.get("allowed_paths") or [])
            invalid_paths = [item["bad"] for item in suggestions]
            if not invalid_paths:
                import re
                match = re.search(r"改动越界: \[(.*?)\]", out, re.S)
                if match:
                    invalid_paths = re.findall(r"'([^']+)'", match.group(1))
            suggestions = []
        if rc != 0 and gate in ("G0", "G1") and not failure_class:
            is_infra, suggestions = classify_gate_failure(
                gate, out, contract.get("allowed_paths") or [])
            if is_infra:
                status = "failed"
                failure_class = "contract_infra_error"
                failure_domain = "CONTRACT"
        if rc != 0 and gate in ("REL-release-assets", "REL-endpoint-wiring") \
                and not failure_class:
            # REL 发布类门禁失败＝交付缺发布要件（CONTRACT 域，非工人实现 bug
            # 也非环境抖动）：证据链标缺，走 changes_requested 返工闭环。
            # 必须先于下方 ENVIRONMENT 兜底判定——后者 not failure_class
            # 抢占会让本分支永死（2026-12-07 REL-CHECK-CRASH 回归实证）。
            failure_class = "release_requirement_missing"
            failure_domain = "CONTRACT"
        if rc != 0 and gate == "G-accept" and status == "failed" \
                and not failure_class:
            # G-accept 验收测试失败（断言红/控制面测试被篡改）＝工人实现未达
            # 验收标准，不是环境抖动：归 WORKER 域 acceptance_failed，走
            # changes_requested 返工闭环。必须先于下方 ENVIRONMENT 兜底判定
            # ——后者 not failure_class 抢占会把一切 failed 误归环境（2026-12-19
            # 评审定论：验收测试由控制面持有，失败必须落在 worker 头上）。
            failure_class = "acceptance_failed"
            failure_domain = "WORKER"
        if rc != 0 and not failure_class and status in ("error", "failed"):
            # runner/环境类失败（runner_error、命令跑不起来等）→ ENVIRONMENT 域。
            # G-accept 的 failed 已在上方设 acceptance_failed，not failure_class
            # 使本兜底对其天然失效；此处只兜底 G-accept 的 infra/error 与其它门禁。
            failure_class = "environment_infra_error"
            failure_domain = "ENVIRONMENT"
        evidence = {"output_tail": out[-2000:]}
        if invalid_paths:
            evidence["invalid_paths"] = invalid_paths
            evidence["allowed_paths"] = contract.get("allowed_paths") or []
        g2_meta = getattr(self, "_last_g2_model_meta", None)
        if gate == "G2" and g2_meta:
            evidence["model"] = g2_meta  # provider/resolved_model/request_id/policy_version 留痕
        if failure_class:
            evidence["failure_class"] = failure_class
            evidence["failure_domain"] = failure_domain
            evidence["suggestions"] = suggestions
        # 同指纹熔断（2026-12-06）：failed/error 写规范化失败指纹，retry 侧据此
        # 识别同因反复并停止自动重派。
        if status in ("failed", "error"):
            evidence["failure_fingerprint"] = self._failure_fingerprint(
                gate, status, failure_class, out, invalid_paths)
        self.L.record_validation(
            attempt_id=aid, gate=gate, status=status, subject_sha=head,
            evaluator_type="script" if gate != "G2" else "agent",
            evaluator_id=contract.get("judge_backend") if gate == "G2" else "gate-runner",
            idempotency_key=key, evidence=evidence)

    def _gtest(self, att, wt_path, contract) -> tuple[int, str]:
        """FIX-18 缺口4：可选测试门禁——合同声明 test_command 时执行。

        防 recovery.py 方法错位类"编译过但运行炸"事故（2026-11-18 实证毒化 4 小时）：
        静态检查过不等于跑得起来，只有真执行一次才暴露运行时炸点。合同写法：
        "gates": [..., "G-test"] + "test_command": "python3 -m unittest discover -q"。
        """
        cmd = contract.get("test_command")
        if not cmd:
            return 0, "no test_command configured: auto-pass"
        cmd = self._sanitize_g0(cmd)
        if not wt_path:
            return 1, ("infra_error: worktree path unavailable; "
                       "refuse to run test_command in main clone")
        rc, out = self.ssh(contract.get("validation_host", contract["host"]), f"cd {wt_path} && {cmd}")
        if (rc != 0 and "No such file or directory" in out
                and "ModuleNotFoundError" not in out):
            # 命令本身跑不起来（环境性）→ error 不占返工额度；断言失败仍算 failed
            return 2, "infra_error(test_command_unrunnable): " + out[-500:]
        return rc, out

    def _g_accept(self, att, wt_path, contract) -> tuple[int, str]:
        """可信 Acceptance 门禁：控制面持有的验收测试，注入 worktree 执行后清理。

        d15b01b9/a44a591 评审结论：G0/G1 只证明"测试断言还在"，工人仍可改自己
        worktree 里的测试让断言消失。G-accept 把验收测试文件放在账本控制面仓库
        trusted_acceptance/（worker 不可写），用合同固定的 sha256 校验防篡改，
        注入到 worktree 受控位置执行后再清理。
        """
        from ledger.trusted_acceptance import (normalize_tests, verify_pinned,
                                               prepare_commands, inject_ssh,
                                               cleanup_ssh, ledger_root)
        tests = normalize_tests(contract)
        if not tests:
            return 0, "no acceptance_tests configured: auto-pass"
        if not wt_path:
            return 2, ("infra_error: worktree path unavailable; "
                       "refuse to run G-accept in main clone")
        host = contract.get("validation_host", contract["host"])
        lroot = ledger_root()
        try:
            bad = verify_pinned(lroot, tests)
            if bad:
                lines = [f"- {b['name']} {b['file']}: {b['reason']}"
                         for b in bad]
                return 1, ("TRUSTED_TEST_TAMPERED: 控制面验收测试被篡改/缺失\n"
                           + "\n".join(lines))
            try:
                inject_ssh(self.ssh, host, lroot, wt_path, tests)
            except Exception as e:
                return 2, f"infra_error(trusted_inject_failed): {e}"
            failures = []
            for t in prepare_commands(tests):
                cmd = self._sanitize_g0(t["command"])
                rc, out = self.ssh(host, f"cd {wt_path} && {cmd}")
                if rc != 0:
                    failures.append((t["name"], out or "(no output)"))
            if failures:
                parts = [f"G-accept 失败: {name}\n{tail[-2000:]}"
                         for name, tail in failures]
                return 1, "\n".join(parts)
            names = ", ".join(t["name"] for t in tests)
            return 0, f"G-accept 通过: {names}"
        finally:
            cleanup_ssh(self.ssh, host, wt_path)

    @staticmethod
    def _sanitize_g0(cmd: str) -> str:
        """剥掉 g0 命令里硬编码的 cd <主克隆路径> 前缀。

        事故 2026-11-15：门禁 runner 已 cd 进 worktree，合同 g0 里再写
        `cd /Users/.../repo &&` 会覆盖回主克隆，新文件全部 "Can't list"，
        环境性失败被当成交付失败烧掉重试次数。防御纵深：入口 lint（dispatch_cli）
        + 这里运行期剥离，双保险。"""
        parts = cmd.split("&&", 1)
        if len(parts) == 2 and parts[0].strip().startswith("cd "):
            return parts[1].strip()
        return cmd

    def _g_release_assets(self, att, wt_path, contract) -> tuple[int, str]:
        """REL-release-assets：产物资产 + latest.json 指针双件套存在性检查。

        rel-1.1.16 教训：工人改了打包脚本但没产出/没更新产物资产与
        latest.json 指针，合并后发布通道空转。分发目录缺 latest.json、
        版本/sha256 与产物不一致都判失败，输出缺失项清单。
        """
        from ledger.contract_preflight import (probe_release_assets,
                                               verify_release_assets)
        dist = ((contract.get("release_assets") or {}).get("dist_dir")
                or "dist").strip("/") or "."
        host = contract.get("validation_host", contract["host"])
        if not wt_path:
            return 2, ("infra_error: worktree path unavailable; "
                       "refuse to check release assets in main clone")
        facts = probe_release_assets(self.ssh, host, wt_path, dist)
        missing = verify_release_assets(facts)
        if missing:
            return 1, ("REL 产物双件套缺失（%d 项）：\n- %s\n"
                       "dist_dir=%s listing=%s"
                       % (len(missing), "\n- ".join(missing), dist,
                          facts.get("dir_listing")[:10]))
        return 0, ("release assets ok: %s/latest.json version=%s sha256=%s…"
                   % (dist, facts["version"], facts["sha256"][:16]))

    def _g_endpoint_wiring(self, att, wt_path, contract) -> tuple[int, str]:
        """REL-endpoint-wiring：交付 diff 新增 API/功能必须有端点注册/接线。

        wire-canonical-01 教训：canonical 消息 API 合了但没接线到 9102
        端点，客户端吃不到。diff 中新增 API 信号而路由表/注册函数 diff
        为空 → 失败，judge 证据链标缺。
        """
        from ledger.contract_preflight import endpoint_wiring_gate_check
        if not wt_path:
            return 2, ("infra_error: worktree path unavailable; "
                       "refuse to check endpoint wiring in main clone")
        rc, diff = self.ssh(
            contract.get("validation_host", contract["host"]),
            self._diff_cmd(wt_path,
                           target_branch=self._contract_target(
                               contract,
                               contract.get("validation_host", contract["host"]),
                               contract.get("repo") or ""))
            + " | head -c 200000")
        if rc != 0:
            return rc, diff
        res = endpoint_wiring_gate_check(diff)
        if not res["ok"]:
            return 1, ("端点接线缺失：\n- " + "\n- ".join(res["missing"])
                       + "\n新增 API 信号（前 10）：\n- "
                       + "\n- ".join(res["apis"][:10]))
        if res["apis"]:
            return 0, ("endpoint wiring ok: %d 处新增 API，接线命中 %d 处"
                       % (len(res["apis"]), len(res["wiring_hits"])))
        return 0, "no new API in diff: auto-pass"

    # G0 基线失败集合缓存：同一仓库的已知红用例（{repo: {test_id, ...}}）。
    # 2026-12-06 实证：146/cotyk-bridge 有 16 个长期既有失败（test_wire_activity
    # ×5、contract×2、p3_grants×2、realm_p2×2、api27、title_pin、offpeak×3），
    # G0 跑全量必红，导致每个工人都被判交付失败、白烧 attempt。门禁应按
    # 「本次是否引入新失败」判定，而非「有没有失败」。
    _baseline_failures: dict = {}

    @staticmethod
    def _parse_failed_tests(output: str) -> set:
        """从 pytest 输出解析失败用例 id（FAILED tests/x.py::Class::test）。"""
        import re as _re
        return set(_re.findall(r"^FAILED\s+([^\s]+)", output or "", _re.M))


    @staticmethod
    def _normalize_output_tail(output_tail: str) -> str:
        """去掉时间戳/临时路径/随机端口/数字，得到稳定的失败签名基元。"""
        import re as _re
        s = output_tail or ""
        s = _re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", "TS", s)
        s = _re.sub(r"\d{1,2}:\d{2}:\d{2}", "CLOCK", s)
        s = _re.sub(r"\b[0-9a-fA-F]{8,}\b", "HEX", s)
        s = _re.sub(r"\d+", "N", s)
        s = _re.sub(r"\s+", " ", s)
        return s.strip()

    @classmethod
    def _g0_failure_signature(cls, output_tail: str) -> str:
        """G0 规范化失败签名：含「新增失败 N 条」时取 `- ` 用例列表排序，
        否则对 output_tail 去掉时间戳/数字后取哈希基元（都做 sha256 前 16 位）。"""
        if "新增失败" in (output_tail or ""):
            head = output_tail.split("原始输出尾部", 1)[0] \
                if "原始输出尾部" in output_tail else output_tail
            lines = sorted(l[2:].strip() for l in head.splitlines()
                           if l.startswith("- "))
            if lines:
                return "\n".join(lines)
        return cls._normalize_output_tail(output_tail)

    def _failure_fingerprint(self, gate: str, status: str, failure_class: str,
                             output_tail: str, invalid_paths: list) -> str:
        """规范化失败指纹（同因反复熔断的键）。G0/G1 用合同指定的稳定签名，
        其它 gate 退化为门禁+类+去噪 output_tail；无用例/无 invalid_paths 时
        也保证稳定（取归一化 output_tail）。"""
        import hashlib as _hl
        cls = failure_class or ("failed" if status == "failed" else "error")
        if gate == "G0":
            sig = self._g0_failure_signature(output_tail)
            return f"G0:{cls}:{_hl.sha256(sig.encode()).hexdigest()[:16]}"
        if gate == "G1":
            if invalid_paths:
                sig = "\n".join(sorted(set(invalid_paths)))
            else:
                sig = self._normalize_output_tail(output_tail)
            return f"G1:{cls}:{_hl.sha256(sig.encode()).hexdigest()[:16]}"
        sig = self._normalize_output_tail(output_tail)
        return f"{gate}:{cls}:{_hl.sha256(sig.encode()).hexdigest()[:16]}"

    def _g0(self, att, wt_path, contract) -> tuple[int, str]:
        cmd = contract.get("g0_command")
        if not cmd:
            return 0, "no g0_command configured: auto-pass"
        cmd = self._sanitize_g0(cmd)
        if not wt_path:
            # worktree 路径解析不出时拒绝运行而不是回退主克隆：
            # 在主克隆跑 g0 对新文件类交付必然假失败（环境性失败误判）
            return 1, ("infra_error: worktree path unavailable; "
                       "refuse to run g0 in main clone")
        host = contract.get("validation_host", contract["host"])
        rc, out = self.ssh(host, f"cd {wt_path} && {cmd}")
        if rc != 0 and ("Can't list" in out or "can't open file" in out
                        or "No such file or directory" in out):
            # 环境性失败标记：调用方按 error 处理（不占返工额度，门禁可重跑）
            return 2, "infra_error(files_not_found_in_worktree): " + out[-500:]
        if rc == 0:
            return 0, out
        # 失败：与基线对比，只对新增失败判红
        failed = self._parse_failed_tests(out)
        if not failed:
            return rc, out  # 解析不出用例（非 pytest 命令/崩溃），按原样报
        repo = contract.get("repo") or ""
        key = (host, repo)
        base = self._baseline_failures.get(key)
        if base is None:
            base = self._collect_baseline(host, repo, cmd, failed)
            self._baseline_failures[key] = base
        new_fails = failed - base
        if not new_fails:
            return 0, ("baseline-matched: 失败用例全在既有基线（%d 条），"
                       "本次交付未引入新失败；既有失败：%s"
                       % (len(failed), ", ".join(sorted(failed)[:6])))
        return rc, ("新增失败 %d 条（基线 %d 条已忽略）：\n- %s\n\n原始输出尾部：\n%s"
                    % (len(new_fails), len(base),
                       "\n- ".join(sorted(new_fails)), out[-800:]))

    def _collect_baseline(self, host, repo, cmd_template, failed) -> set:
        """采集仓库基线失败集合：在 main 克隆上跑同一 g0 命令（只读、超时保护）。

        采不到（无 repo/命令失败/超时）→ 用本次失败集合当基线并标记，避免
        把整个基线当成新失败（宁可宽松也不误杀已完工工人）。
        """
        if not repo:
            return set(failed)
        base_cmd = cmd_template.replace(" -q", " -q --tb=no") if " -q" in cmd_template else cmd_template
        try:
            rc, out = self.ssh(host, f"cd {repo} && timeout 600 {base_cmd}")
        except Exception:
            return set(failed)
        found = self._parse_failed_tests(out)
        if found:
            return found
        return set(failed)

    @staticmethod
    def _diff_cmd(wt_path: str, names_only: bool = False,
                  target_branch: str = "main") -> str:
        """含 untracked 的完整变更视图，基线由合同目标分支决定。

        必须 -c core.quotepath=false：git 默认把非 ASCII 路径转义成
        "docs/Windows\\350\\275..."（C 引用式），G1 前缀匹配必误判越界
        （2026-11-15 OPS-1 事故：中文文件名 SOP 被误杀）。

        TARGET-BRANCH-HEAL-20261222：基线取不到时**显式失败（rc=2）**，
        不再回落 `git rev-parse HEAD`。原兜底会得到空 diff —— G1 判
        「改动路径 ⊆ allowed」自动放行，等于 fail-open：仓库默认分支不是
        main（unwalled-api=che、skill-library=master）时，任何越界改动
        都能悄悄过 G1。命令形态（基线走 `$()`）保持不变，调用方与既有
        测试无需改动。
        """
        if target_branch:
            base_ref = "origin/" + target_branch
            local_ref = target_branch
            label = base_ref
        else:
            # 调用方明确表示「不知道目标分支」：用仓库自己的 origin/HEAD。
            # 这里**不回落 main**——那正是 2c9f9572/c519d3be 被误杀的起点。
            base_ref = "origin/HEAD"
            local_ref = ""
            label = "origin/HEAD"
        # 基线解析：origin/<b> → 本地 <b> → 仓库默认分支 origin/HEAD。
        # 前两者按合同分支名取（快路径）；都取不到说明**合同分支名在这仓
        # 根本不存在**（unwalled-api=che、skill-library=master 而合同写
        # main，2026-12-22 两条 MR 实证）——此时用 origin/HEAD（远端默认
        # 分支，正是 resolve_target_branch 纠偏会选的那个）才是对的基线。
        # 绝不拿 HEAD 兜底：那会把「分支写错」伪装成「无变更」，G1 静默
        # 放行（fail-open）。
        refs = ([base_ref, local_ref] if local_ref else [base_ref]) + ["origin/HEAD"]
        candidates = " || ".join(
            f"git -c core.quotepath=false merge-base HEAD {r} 2>/dev/null"
            for r in refs)
        prelude = (f"b=$({candidates})"
                   f"; if [ -z \"$b\" ]; then"
                   f" echo \"diff_base_unresolvable: {label}\" >&2; exit 2;"
                   f" fi;")
        if names_only:
            return (f"cd {wt_path} && {prelude}"
                    f" git -c core.quotepath=false diff"
                    f" --name-only \"$b\" 2>/dev/null;"
                    " git -c core.quotepath=false ls-files -o --exclude-standard")
        inner = ('for f in $(git -c core.quotepath=false ls-files -o'
                 ' --exclude-standard); do'
                 ' echo; echo "=== $f ==="; sed -n "1,120p" "$f"; done')
        return (f"cd {wt_path} && {prelude}"
                f" git -c core.quotepath=false diff \"$b\" 2>/dev/null;"
                f" {inner}")

    def _contract_target(self, contract: dict, host: str = "",
                         repo: str = "") -> str:
        """门禁要用哪个目标分支（合同声明 / 远端默认探测 / 空）。

        TARGET-BRANCH-HEAL-20261222：门禁层原先到处写
        `target_branch or branch_base or "main"`，仓库没有 main 时 diff 基
        与 base 快照全部落空（rev-parse 失败 → base 空 → 门禁拿不到正确
        基线）。

        2026-12-22 第二次实证：只把纠偏留在 merge_gate 不够——G1 通过后新
        建的 MR 仍按合同旧值写 `target_branch=main`（MR d55cce45 实证），
        G1 自己也要靠 `origin/HEAD` 兜底才拿得到基线。所以这里**建 MR 时
        探测一次**并把纠正写回合同（task_id 从 contract 里带，或由调用方
        预先 `self._target_contract` 传入），让 MR/门禁/后续管道看到同一个
        分支。

        探测结果按 (host, repo, declared) 缓存，避免同一 tick 内每个门禁都
        做一次 ssh 往返；探测不可用（目录不在 / ssh 不通）时沿用合同声明
        值并缓存负结果——有界，不会每 tick 重试。
        """
        declared = contract.get("target_branch") or contract.get("branch_base")
        declared = (declared or "").strip()
        if not declared:
            return ""
        if not (host and repo and self.ssh):
            return declared
        key = (host, repo, declared)
        cached = self._target_probe_cache.get(key)
        if cached is None:
            branch, source = resolve_target_branch(
                self.ssh, host, repo, {"branch_base": declared})
            cached = (branch or declared, source)
            self._target_probe_cache[key] = cached
        branch, source = cached
        if source == "healed" and branch and branch != declared:
            self._heal_contract_branch(contract, branch)
        return branch

    def _heal_contract_branch(self, contract: dict, branch: str) -> None:
        """把纠偏后的目标分支写回任务合同（幂等、留痕）。

        门禁只读合同；不改合同的话，下一 tick 建的 MR 又是旧分支。
        `task_id` 优先取合同字段，其次取调用方在 contract 上挂的
        `_task_id` 影子键（GateRunner 内部不持有 task 上下文）。
        """
        task_id = (contract.get("_task_id") or contract.get("task_id") or "")
        if not task_id:
            return
        key = ("healed", task_id)
        if key in self._target_probe_cache:
            return
        self._target_probe_cache[key] = True
        row = self.L.conn.execute(
            "SELECT contract FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return
        try:
            live = json.loads(row["contract"] or "{}")
        except json.JSONDecodeError:
            return
        if (live.get("branch_base") or "").strip() == branch:
            return
        live["branch_base"] = branch
        text = json.dumps(live, ensure_ascii=False, sort_keys=True)
        self.L.conn.execute(
            "UPDATE tasks SET contract=?, contract_hash=?, version=version+1,"
            " updated_at=? WHERE task_id=?",
            (text, "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
             _iso(), task_id))
        from .observability import write_event as _write_event
        _write_event(
            self.L.conn, event_type="gate_target_branch_healed",
            aggregate_type="task", aggregate_id=task_id,
            actor_type="dispatcher",
            payload={"contract_branch_base": live.get("branch_base"),
                     "declared": (contract.get("branch_base") or
                                  contract.get("target_branch") or ""),
                     "healed_to": branch})
        self.notify(f"🔧 任务 {task_id[:8]} 合同目标分支纠偏为 {branch}"
                    f"（仓库无合同声明分支，按远端默认分支）")

    def _g1(self, att, wt_path, contract) -> tuple[int, str]:
        """默认规则：变更路径 ⊆ effective_write_paths（含 untracked；合同给的话）。

        2026-12-18（d15b01b9/a44a591 教训）：allowed 集合改用 `effective_write_paths`
        ——合同给了 `write_paths` 就用它（目录/前缀/glob 语义与 allowed_paths 完全一致），
        否则回退 `allowed_paths`，保持全部既有合同行为不变。**只读取合同字段，不自动扩权。**

        另：合同声明 `forbidden_paths` 时，变更路径命中任一 → 额外报「禁止改动: [...]」
        （`_run_gate` 据此归 forbidden_path_violation / CONTRACT 域）。"""
        allowed = effective_write_paths(contract)
        forbidden = [p for p in (contract.get("forbidden_paths") or []) if p]
        # 完全没有写路径约束（allowed 与 forbidden 都空）→ 无约束可查，直接放行。
        # 注意：不能只判 allowed 为空就 auto-pass——仅配置 forbidden_paths 时也必须
        # 走 forbidden 检查，否则显式禁止路径可被越权修改（fail-open，二审实测复现）。
        if not allowed and not forbidden:
            return 0, "no allowed_paths configured: auto-pass"
        rc, out = self.ssh(contract.get("validation_host", contract["host"]),
                           self._diff_cmd(wt_path, names_only=True,
                                          target_branch=self._contract_target(
                                              contract,
                                              contract.get("validation_host",
                                                           contract["host"]),
                                              contract.get("repo") or "")))
        if rc != 0:
            return rc, out
        changed = out.split()
        # 禁止改动优先判（_run_gate 归 forbidden_path_violation）：
        # 命中 forbidden 即拒，无论该路径是否也在 effective write_paths 内。
        forbidden_hits = [p for p in changed
                          if any(path_allowed(p, a) for a in forbidden)]
        if forbidden_hits:
            return 1, f"禁止改动: {forbidden_hits}"
        # allowed 为空（仅配置了 forbidden）且未命中 forbidden → 放行
        if not allowed:
            return 0, f"paths ok: {changed}"
        # G-accept 白名单豁免：注入目录 `.trusted_acceptance/` 是门禁 runner
        # 经 ssh 注入并最终清理的受控位置，不是工人改动——G1 不能把它判成
        # 「改动越界」。只跳过该前缀路径，不改 path_allowed 的通用语义。
        bad = [p for p in changed
               if not (p == ".trusted_acceptance" or p.startswith(".trusted_acceptance/"))
               and not any(path_allowed(p, a) for a in allowed)]
        if bad:
            return 1, f"改动越界: {bad}"
        return 0, f"paths ok: {changed}"

    def _g2_prompt(self, att, wt_path, contract) -> str:
        rc, diff = self.ssh(
            contract.get("validation_host", contract["host"]),
            self._diff_cmd(wt_path, target_branch=self._contract_target(
                contract,
                contract.get("validation_host", contract["host"]),
                contract.get("repo") or ""))
            + " | head -c 30000")
        if rc != 0:
            raise RuntimeError(f"diff 采集失败（rc={rc}）：{diff[-500:]}")
        if not diff.strip():
            raise RuntimeError("empty diff（无变更内容，拒绝空评判）")
        rel_note = ""
        if any(str(g).startswith("REL-") for g in contract.get("gates", [])):
            rel_note = (
                "\n本合同为发布类（REL）合同，证据链必须覆盖：①产物资产与"
                " latest.json 指针（版本号、sha256 与产物一致）；②新增 API"
                " 的端点注册/接线代码（路由表/注册函数 diff 非空）。缺任一"
                "项必须判 FAIL 并在理由中写明缺失项（judge 证据链标缺）。\n")
        return (
            "你是异源验收评判员。请评审以下变更是否满足合同要求。\n"
            f"合同：{contract.get('prompt', '')}\n"
            f"约束：{json.dumps({k: contract.get(k) for k in ('allowed_paths', 'forbidden_paths', 'required_checks')}, ensure_ascii=False)}\n"
            f"{rel_note}"
            f"diff（截断）：\n{diff}\n\n"
            "第一行只输出：VERDICT: PASS 或 VERDICT: FAIL。随后给理由。")

    def _parse_verdict_text(self, text: str) -> tuple:
        """从评判全文提取 (verdict, 全文)；无 VERDICT 行 → 保守 FAIL。"""
        verdict = None
        for line in text.splitlines():
            if line.strip().startswith("VERDICT:"):
                v = line.split(":", 1)[1].strip().upper()
                verdict = "PASS" if v.startswith("PASS") else "FAIL"
        if verdict is None:
            verdict = "FAIL"  # 有结论但格式不对：保守判 FAIL（人工可看证据）
        return verdict, text

    def _g2(self, att, wt_path, contract) -> tuple[int, str]:
        """异源评判：judge_backend 会话（默认）或直连 LLM（judge_mode=llm，
        走 ModelProvider delivery_review 路由），读 diff+合同，首行 VERDICT: PASS/FAIL。"""
        prompt = self._g2_prompt(att, wt_path, contract)
        self._last_g2_model_meta = None
        if contract.get("judge_mode") == "llm":
            # RC-07a：读验收器显式配置（tier/gate/三级覆盖；无配置=builtin
            # 走 delivery_review 现有路由，行为与之前完全一致）。
            from ledger.verifier_config import complete_for_verifier
            resp = complete_for_verifier(
                "g2_judge", prompt, risk_tier=contract.get("risk_tier"))
            self._last_g2_model_meta = resp.meta()
            verdict, reply = self._parse_verdict_text(resp.text)
            return (0 if verdict == "PASS" else 1), \
                f"G2 verdict: {verdict}\n{reply[-1500:]}"
        judge_backend = contract.get("judge_backend", "codex")
        host = contract.get("judge_host", "mac")
        bridge = self.bridges.get(f"{host}:{judge_backend}")
        if bridge is None:
            raise RuntimeError(f"无评判 bridge: {host}:{judge_backend}")
        owner, review_attempt = self.session_allocator.review_owner(
            att["task_id"], f"{host}:{judge_backend}", wt_path or contract.get("repo") or "")
        allocation = self.session_allocator.ensure_session(owner, review_attempt)
        if not allocation.ready:
            raise RuntimeError(f"评判会话等待对账: {allocation.reason_code}")
        self.session_allocator.bind_attempt(allocation, review_attempt, json.loads(owner["contract"]))
        sid = allocation.session_id
        reply = ""
        completed = False
        try:
            self.session_allocator.submit_turn(allocation, review_attempt["attempt_id"], prompt)
            result = self._await_verdict(bridge, sid)
            if result is None:
                raise RuntimeError("评判会话无响应（error，可重跑）")
            verdict, reply = result
            completed = True
        finally:
            if completed:
                self.session_allocator.finish_attempt_turn(review_attempt["attempt_id"])
            self.session_allocator.finish_review(review_attempt["attempt_id"], completed=completed)
        if verdict is None:
            raise RuntimeError("评判会话无响应（error，可重跑）")
        return (0 if verdict == "PASS" else 1), f"G2 verdict: {verdict}\n{reply[-1500:]}"

    def _await_verdict(self, bridge, sid, timeout_s: int = 300) -> tuple | None:
        """返回 (verdict, 评判全文)；无响应返回 None。"""
        seen_busy = False
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if bridge.busy(sid):
                seen_busy = True
            elif seen_busy:
                text = bridge.last_text(sid) or ""
                verdict = None
                for line in text.splitlines():
                    if line.strip().startswith("VERDICT:"):
                        v = line.split(":", 1)[1].strip().upper()
                        verdict = "PASS" if v.startswith("PASS") else "FAIL"
                if verdict is None:
                    verdict = "FAIL"  # 有结论但格式不对：保守判 FAIL（人工可看证据）
                return verdict, text
            time.sleep(5)
        return None

    # ---------- 辅助 ----------
    def _branch_of(self, att, host: str = "") -> str:
        """attempt 的交付分支名（桥 get_worktree 优先，worktree 现场兜底）。

        MRG-LOOP-20261208-1：head 口径统一要拿分支 tip 做第三方校验，
        worktree 已回收时它是唯一可信来源。
        """
        bridge = (self.bridges or {}).get(att.get("host_id") or "")
        if bridge:
            try:
                return (bridge.get_worktree(
                    att.get("session_key") or "").get("branch") or "")
            except Exception:
                pass
        wt = resolve_wt_path(self.L, self.bridges, att)
        if wt and self.ssh:
            try:
                rc, out = self.ssh(host or att.get("host_id") or "",
                                   f"git -C {shlex.quote(wt)} rev-parse"
                                   f" --abbrev-ref HEAD")
                if rc == 0 and out.strip():
                    return out.strip().splitlines()[-1]
            except Exception:
                pass
        return ""

    def _wt_path(self, aid: str) -> str:
        row = self.L.conn.execute(
            "SELECT * FROM attempts a WHERE a.attempt_id=?",
            (aid,)).fetchone()
        if row is None:
            return ""
        return resolve_wt_path(self.L, self.bridges, row)

    def _head_sha(self, att, wt_path, contract) -> str:
        """验收对象 = 提交 SHA + 工作区内容指纹（agent 常不提交，纯 HEAD 看不出变化）。

        git hash-object --stdin 跨平台可用（不需要 sha256sum/shasum）。
        """
        try:
            if wt_path:
                rc, out = self.ssh(
                    contract["host"],
                    f"git -C {wt_path} rev-parse HEAD;"
                    f" git -C {wt_path} status --porcelain | git hash-object --stdin")
                if rc == 0 and out.strip():
                    return "|".join(out.strip().splitlines())
        except Exception:
            pass
        return att["attempt_id"]  # 拿不到指纹的退化：绑定 attempt id（绝不会误匹配）

    def _target_base(self, att, contract) -> str:
        repo = contract.get("validation_repo") or contract["repo"]
        target = self._contract_target(
            contract, contract.get("validation_host", contract["host"]), repo)
        if not target:
            return ""
        rc, out = self.ssh(contract.get("validation_host", contract["host"]),
                           f"git -C {shlex.quote(repo)} rev-parse"
                           f" {shlex.quote(target)}")
        return out.strip().splitlines()[-1] if rc == 0 else ""

    def _latest_result(self, aid, gate, sha) -> bool:
        return self.L.conn.execute(
            "SELECT 1 FROM validations WHERE attempt_id=? AND gate=?"
            " AND subject_sha=? AND stale=0 LIMIT 1",
            (aid, gate, sha)).fetchone() is not None
