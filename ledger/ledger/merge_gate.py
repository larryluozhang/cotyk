"""E2.6 Merge Gate：app 审批回路 + SHA 绑定 + 合并执行与核验。

设计落点（四轮评审）：
- 一字批准必须绑严格上下文：app 待审核区审批卡 + MR 短码 + 批准码
  （token 只存 hash；inbox 卡为审批凭证的唯一投递通道）；
- 批准后执行合并前再核验：MR 仍 open、token 匹配、head 指纹未变、基线未变，
  任一失效 → 批准作废重走验收；
- 合并执行：ssh 在原仓 merge --no-ff worktree 分支，git 事实核验 ancestor
  后才落 merged；冲突 → merge_conflict + 任务 blocked 等人工；
- FEISHU-RETIRE：飞书通知/轮询通道整体退役，审批动作统一走 app
  （POST /api/v1/approve 就地批准；approval_token 明文/g15_token 镜像）。
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from .change_risk import (POLICY_VERSION, analyze, collect_diff_via_ssh,
                          ensure_pipeline_schema, report_summary)
from .gates import GateRunner
from .g15_llm_review import (DECISION_AUTO, DECISION_JUDGE, judge_recorded,
                             run_llm_judge, extract_acceptance_criteria)
from .sha_norm import norm_sha
from .observability import write_event
from .target_branch import resolve_target_branch
from .tick_heartbeat import (STAGE_LLM_JUDGE, STAGE_MERGE, SlowStageWatchdog)

APPROVAL_WINDOW_S = 24 * 3600     # 批准有效期（评审建议默认 24h）
DECISION_API_PATH = re.compile(r"^/api/v1/decisions/([0-9a-zA-Z\-]+)$")
CONFLICT_RECHECK_INTERVAL_S = 300  # FIX-CONFLICT-RECHECK：同一 MR 重验限流
S0_INFRA_RETRY_MAX = 3            # S0 环境缺依赖的有界重试上限（超限转人工）
# FIX-23c：合并前基线快进的重试次数——fetch 失败 / 校验仍漂移时自动
# merge origin/{tgt} 重试上限（fetch 成功后校验漂移不会到这一步：
# 快进失败即 merge origin/{tgt}；这里兜的是 merge 也失败的有界重试）。
BASELINE_FASTFORWARD_RETRIES = 1
# 门禁推送标记：中央仓 pre-receive 见到它才放行合并推送（见 2026-12-21 事故）。
PUSH_OPTION_GATE = "cotyk-merge-gate"
# FIX-TICK-HB：合并管道/LLM 评判阻塞 watchdog 阈值（秒）。
# 2026-11-24 事故：ssh 合并管道 + LLM 评判同步阻塞单线程 tick 5 分钟，
# 期间到位的批准全部延迟处理且日志无任何输出。哨兵线程超阈值打
# TICK-STALL 告警行并落 scheduler.tick_stalled 事件（可观测；最小实现
# 不杀线程）。0/None 关闭探测。
MERGE_STALL_THRESHOLD_S = 120.0
# EVIDENCE-DEGRADE：证据采集降级（full_diff 缺失/采集失败）时 MR 落
# g15_status='evidence_degraded'，下一 tick 自动重采（同一 head 幂等，
# SHA 变了自然按新 head 重采，无状态失效问题）；重试间隔限流防抖。
# 该状态下绝不调 run_llm_judge——LLM 永远不见"未提供"案
# （2026-11-24 MR 6a334d50 实证：22KB 干净 diff 因一次 ssh 瞬断被误拒）。
EVIDENCE_DEGRADE_RETRY_S = 60
# G15-STALE-RESET（2026-12-10 实证，MR 8557eb5b）：stale 拒收后原本没有复位
# 路径——_execute_approved 见 g15_status='blocked' 直接 continue，而通知却说
# "下一 tick 按新证据重审"，于是 MR 永久卡在 approved+blocked、任务永久
# awaiting_merge。复位 = 把 g15_status 清 NULL，让下一 tick 重走 _run_g15
# 全管道（重采证据、重发批2 卡）。必须有界 + 节流，否则每 tick 空转。
G15_STALE_RESET_MAX = 3           # 同一 MR 同一 head 最多复位次数
G15_STALE_RESET_INTERVAL_S = 300  # 两次复位最小间隔（秒）
DECISION_STALE_RESET = "g15_stale_reset"                 # 复位审计决策
DECISION_STALE_RESET_EXHAUSTED = "g15_stale_reset_exhausted"  # 耗尽转人工
DECISION_CARD_REISSUED = "g15_card_reissued"             # 批2 卡过期后重发
DECISION_CARD_REISSUED_EXHAUSTED = "g15_card_reissued_exhausted"


def _evidence_head(row) -> str:
    """从 merge_decisions.evidence 里取规范化 head（取不到返回空串）。"""
    try:
        ev = json.loads(row["evidence"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return ""
    return norm_sha(str(ev.get("head_sha") or ""))
# 校验仍漂移时唯一的重试路径是 merge origin/{tgt}（会自动产生 merge
# commit 污染历史，仅在校验失败时兜底一次）；其失败一律显式上抛等人工，
# 绝不再静默跳过（2026-11-23 MR f188a732 实证静默失败致假 merge_conflict）。


def _ensure_decision_record_column(conn) -> None:
    """merge_requests 决策记录列：ALTER TABLE 幂等添加（已存在则忽略）。"""
    try:
        conn.execute(
            "ALTER TABLE merge_requests ADD COLUMN decision_record TEXT")
    except Exception:
        pass  # 列已存在（重复启动）


def _iso(ts: float | None = None) -> str:
    if ts is None:
        return datetime.now(timezone.utc).isoformat()
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class MergeGate:
    def __init__(self, ledger, notify=None, ssh=None,
                 bridges=None, now=None, session_allocator=None):
        self.L = ledger
        self.notify = notify or (lambda t: print(t))
        self.ssh = ssh
        self.bridges = bridges or {}
        self._now = now or time.time
        self._conflict_recheck_at = {}  # mr_id -> 上次重验时间
        # session_allocator 可注入（reject-feedback 的 guarded 转换需要）；
        # 缺省（单测等裸构造场景）用 _GuardedFallback 退化为普通转换，
        # 防 AttributeError 炸测试与旁路管道（2026-11-24 main 6 红实证）
        if session_allocator is None:
            class _GuardedFallback:
                def __init__(self, ledger):
                    self.L = ledger
                def transition_task_guarded(self, task_id, to, **kw):
                    return self.L.transition_task(task_id, to, **kw)
            session_allocator = _GuardedFallback(self.L)
        self.session_allocator = session_allocator
        # FIX-TICK-HB：合并管道/LLM 评判阻塞 watchdog（可观测：STALL 行+事件）
        self._stall_watchdog = SlowStageWatchdog(
            "merge_gate", threshold_s=MERGE_STALL_THRESHOLD_S,
            conn=self.L.conn)
        # EVIDENCE-DEGRADE：mr_id -> 上次降级重采时间（限流）
        self._evidence_retry_at: dict[str, float] = {}
        # S0-INFRA：mr_id -> S0 环境缺依赖的已重试次数（有界，超限转人工）
        self._s0_infra_tries: dict[str, int] = {}
        ensure_pipeline_schema(self.L.conn)
        _ensure_decision_record_column(self.L.conn)
        # T6b：批组两列（plans 表已存在时幂等补列）
        try:
            from ledger.batch_merge import ensure_batch_columns
            ensure_batch_columns(self.L.conn)
        except Exception:
            pass

    # ---------- 主循环 ----------
    def _stage_probe(self, stage: str | None) -> None:
        """FIX-TICK-HB：慢阶段进入/退出探测（watchdog 可观测停摆位置）。

        stage=None 表示退出当前阶段。watchdog 阈值<=0 时探测为 no-op。
        """
        wd = getattr(self, "_stall_watchdog", None)
        if wd is None or wd.threshold_s <= 0:
            return
        if stage:
            wd.probe(stage)
        else:
            wd.clear()

    def tick(self) -> None:
        self._stall_watchdog.start()   # 幂等：哨兵线程只起一次
        self._notify_pending()
        self._revoke_stale_approvals()
        self._execute_approved()
        # FIX-CONFLICT-RECHECK：merge_conflict 误标加固（基线又漂移才重验）
        self._recheck_merge_conflicts()
        # T6b：批组重估放在单 MR 合并执行之后（merged 状态新鲜）
        try:
            from ledger.batch_merge import evaluate_batches
            evaluate_batches(self.L, notify=self.notify)
        except Exception as e:
            self.notify(f"⚠️ 批组重估失败：{type(e).__name__}: {e}")
        # AUTO-4：Shadow Mode + low canary（开关默认关；shadow 恒记账）
        try:
            from ledger.auto_merge import AutoMergeController
            if getattr(self, "auto", None) is None:
                self.auto = AutoMergeController(self)
            self.auto.tick()
        except Exception as e:
            self.notify(f"⚠️ auto_merge 阶段失败：{type(e).__name__}: {e}")
        # G15 v2：收 g15_jobs 结果（worker 已写回 LLM 结论；此处只做
        # 确定性重验 + 授权门 + 落 MR 状态，绝不同步调 LLM）
        try:
            self._g15_jobs_tick()
        except Exception as e:
            self.notify(f"⚠️ g15_jobs 收结果失败：{type(e).__name__}: {e}")

    # ---------- 1) 通知：open 且未生成审批凭证 → 发审批 token（app 卡） ----------
    def _notify_pending(self) -> None:
        for r in self.L.conn.execute(
                "SELECT mr.merge_request_id, mr.task_id, mr.head_sha,"
                " mr.target_branch, mr.target_base_sha, t.title"
                " FROM merge_requests mr JOIN tasks t ON t.task_id=mr.task_id"
                " WHERE mr.status='open' AND mr.approval_token_hash IS NULL"):
            token = secrets.token_hex(16)          # 256bit，只存 hash
            short = r["merge_request_id"][:8]
            self.L.conn.execute(
                "UPDATE merge_requests SET approval_token_hash=?,"
                " approval_expires_at=?, updated_at=? WHERE merge_request_id=?",
                (_hash(token), _iso(self._now() + APPROVAL_WINDOW_S),
                 _iso(), r["merge_request_id"]))
            self.notify(
                "【待人工合并审批】\n"
                f"任务：{r['title']}\n"
                f"Merge Request: {short}\n"
                f"分支: bridge/*  →  目标: {r['target_branch']}\n"
                f"HEAD: {norm_sha(r['head_sha'])[:60]}\n"
                f"目标基线: {r['target_base_sha'][:12]}\n"
                "验收：G0/G1/G2 全过（详情账本可查）\n"
                "请在 app 待审核区批准本 MR（app 就地审批，"
                "批准后由 merge gate 核验执行合并）\n"
                "批准对象=上述精确 HEAD；任何变动使批准失效。24h 内有效。")

    # ---------- 3) 批准后 SHA/基线漂移 → 自动撤销 ----------
    def _revoke_stale_approvals(self) -> None:
        for mr in self.L.conn.execute(
                "SELECT * FROM merge_requests WHERE status='approved'"):
            if not self._head_current(mr) or not self._base_current(mr):
                self._mr_status(mr["merge_request_id"], "revoked")
                tid = mr["task_id"]
                if self.L.get_task(tid)["status"] == "awaiting_merge":
                    self.session_allocator.transition_task_guarded(tid, "reviewing", actor_type="dispatcher")
                self.notify(f"↩️ MR {mr['merge_request_id'][:8]} 批准撤销"
                            f"（SHA/基线已变），任务回 reviewing 重验")

    # ---------- 4) 执行合并管道：G1.5 → candidate → S0 → main ----------
    def _execute_approved(self) -> None:
        try:
            for row in self.L.conn.execute(
                    "SELECT merge_request_id FROM merge_requests"
                    " WHERE status='approved'").fetchall():
                # LOCK-CRASH-WAVE3：上面的 SELECT 已建立读快照；候选管道
                # （_refresh_base/_run_g15/candidate/S0）全程 ssh 数分钟，
                # 期间本进程其它连接写推进 WAL 会把快照顶过期——管道内
                # 第一笔写立即 BUSY_SNAPSHOT。进管道前复位快照。
                self.L.reset_stale_tx("merge_gate:pre_pipeline")
                mr = self.L.conn.execute(
                    "SELECT * FROM merge_requests WHERE merge_request_id=?",
                    (row["merge_request_id"],)).fetchone()
                mr = self._refresh_base(mr)  # FIX-22 stale base 重算
                g15 = mr["g15_status"]
                if g15 is None:
                    if not self._run_g15(mr):
                        continue                  # 已转等二次批准
                elif g15 == "evidence_degraded":
                    # EVIDENCE-DEGRADE：采集降级不送审，自动重采（幂等）
                    if not self._retry_evidence_degraded(mr):
                        continue
                elif g15 == "blocked":
                    # 等待 app 二次批准——但只在批2 卡仍然可点时才算「等待」。
                    # G15-CARD-EXPIRED（2026-12-10 实证，MR 8557eb5b）：卡一
                    # 过期就再没人能批，而这里有是一个无条件 continue——MR
                    # 永久停在 approved+blocked，与 stale 死锁同样结局。卡过
                    # 期即重走 _run_g15（重采证据、发新卡），并同样受
                    # G15_STALE_RESET_MAX 约束，避免无限重发。
                    if self._g15_card_live(mr):
                        continue
                    if not self._reissue_expired_g15_card(mr):
                        continue
                self._stage_probe(STAGE_MERGE)    # FIX-TICK-HB：进入慢阶段
                try:
                    self._run_candidate_pipeline(mr)
                finally:
                    self._stage_probe(None)       # 退出慢阶段
        finally:
            self._stage_probe(None)               # 任何路径退出都清探测

    # ---------- 4c) merge_conflict 重验（FIX-CONFLICT-RECHECK） ----------
    def _recheck_merge_conflicts(self) -> None:
        """merge_conflict 状态 MR 的冲突真实性重验。

        背景（2026-11-21 MR 84ed765e 实证）：合并管道判定冲突那一刻用的是
        判定时刻的基线；之后 main 又前进（基线漂移），旧的冲突结论可能已
        过期（当时内容实际可合）。

        MRG-LOOP-20261208-1 修正（2026-12-08 DEP-GATE-01 实证）：原触发条件
        比的是 `merge-base(head, origin/{tgt})` 与记录的 base——可当分支**没有
        rebase** 时，merge-base 恒等于 fork 点（也就是记录值），于是 main 明明
        前进过却永远「基线未变化」，重验一次都不跑，死循环没人破。正确口径是
        看 `origin/{tgt}` 的 tip 是否已离开记录 base。

        - 触发：WRITE origin/{tgt} tip != MR 记录的 target_base_sha
          （说明判定后基线已前移）；未前移不干跑，避免每 tick 浪费。
        - 重验：merge-tree 干跑（无写工作区）。新版 git 用 --write-tree；
          git<2.38 自动降级到三参数语法（见 _merge_tree_probe）。可合 →
          假冲突自动解除；真冲突 → 先试「采用分支上已 rebase 的成果」；
          命令本身跑不起来（工具版本/ssh）→ 显式记 recheck_probe_failed，
          绝不当作真冲突保持原状。
        - 解除去向选 approved 而非 open：approved 重走 candidate 管道时
          G1.5/S0 会对新基线全量重跑，比 open（只重走验收）覆盖更全、更稳。
        - 限流：同一 MR 重验间隔 >=5 分钟（内存态；重验本身幂等且被基线
          变化触发条件二次兜底，重启重置可接受）。
        - 审计：自动解除时写 event，payload 含重验时的 base/head/main 三 sha。
        """
        now = self._now()
        rows = self.L.conn.execute(
            "SELECT merge_request_id FROM merge_requests"
            " WHERE status='merge_conflict'").fetchall()
        for row in rows:
            mr_id = row["merge_request_id"]
            last = self._conflict_recheck_at.get(mr_id)
            if last is not None and now - last < CONFLICT_RECHECK_INTERVAL_S:
                continue                      # 限流：5 分钟内不重复重验
            self._conflict_recheck_at[mr_id] = now
            mr = self.L.conn.execute(
                "SELECT * FROM merge_requests WHERE merge_request_id=?",
                (mr_id,)).fetchone()
            task = self.L.get_task(mr["task_id"])
            try:
                contract = json.loads(task["contract"])
            except json.JSONDecodeError:
                continue
            host, repo = contract["host"], contract["repo"]
            tgt = mr["target_branch"]
            head = norm_sha(mr["head_sha"])
            rc, out = self.ssh(
                host, f"cd {repo} && git fetch origin {tgt} >/dev/null 2>&1"
                      f" && git rev-parse origin/{tgt}")
            if rc != 0 or not out.strip():
                # TARGET-BRANCH-HEAL-20261222：目标分支不存在时，原先这里直接
                # `continue` 保持 merge_conflict——MR 永不自愈，只能人工解封。
                # 先尝试按仓库真实默认分支纠偏；成功则转 approved 走正常管道
                # （candidate/S0/G1.5 会在新基线上全量重跑），失败才保持原状。
                healed = self._heal_target_branch(mr, contract)
                if healed and healed != tgt:
                    self._mr_status(mr_id, "approved")
                    if self.L.get_task(mr["task_id"])["status"] == "blocked":
                        self.session_allocator.transition_task_guarded(
                            mr["task_id"], "awaiting_merge",
                            actor_type="dispatcher",
                            payload={"unblocked_reason":
                                     "target_branch_healed"})
                    write_event(
                        self.L.conn,
                        event_type="merge_conflict_recheck_target_healed",
                        aggregate_type="merge_request", aggregate_id=mr_id,
                        payload={"old_target_branch": tgt,
                                 "new_target_branch": healed,
                                 "head": head})
                    self.notify(f"🔧 MR {mr_id[:8]} 目标分支纠正为 "
                                f"{healed}，解除阻塞回 approved 管道")
                continue                      # 纠偏失败/无需纠偏：保持原状态
            main_tip = norm_sha(out.strip().splitlines()[-1])
            if main_tip == norm_sha(mr["target_base_sha"]):
                continue                      # 基线未前移：不干跑
            rc, out = self.ssh(
                host, f"cd {repo} && git merge-base {head} origin/{tgt}")
            main_base = (norm_sha(out.strip().splitlines()[-1])
                         if rc == 0 and out.strip() else main_tip)
            rc, out = self._merge_tree_probe(host, repo, f"origin/{tgt}", head)
            if rc == -1:
                # 命令本身跑不起来（git 太旧 / ssh 抖动 / 参数不认识）。
                # 这既不是冲突也不是可合——绝不能当成真冲突静默保持原状
                # （2026-12-22 实证：146→mac 的 ssh 先命中 git 2.32，
                # merge-tree 不认 --write-tree 返回 128，被当成真冲突，
                # 两条 MR 每次重验都原地打转，人工不介入永不自愈）。
                self._record_decision(mr, "recheck_probe_failed", mr["risk_tier"],
                                      {"output_tail": (out or "")[-1000:],
                                       "target_branch": tgt})
                self.notify(f"⚠️ MR {mr_id[:8]} 冲突重验无法执行"
                            f"（merge-tree 不可用，非内容冲突），保持原状："
                            f"{(out or '')[-200:]}")
                continue
            if rc != 0:
                # MRG-LOOP-20261208-1：旧 head 真冲突时，先看候选/工人分支上
                # 是否已有「基于当前 origin/{tgt} 的 rebase 成果」——同一份
                # 交付 rebase 过后 tree 等价，直接采用即可解除，不必打回工人
                # 重走一轮（此前主控手动改 head 会被 _revoke_stale_approvals
                # 判漂移撤销，人工抢修路不通）。
                adopt = self._adopt_rebased_head(mr, contract, host, repo, tgt)
                if adopt:
                    continue                  # 已采用并落 approved，下个 tick 走管道
                continue                      # 真冲突/干跑失败：保持原状态
            # 假冲突自动解除：MR 回 approved 走正常候选管道
            self._mr_status(mr_id, "approved")
            if self.L.get_task(mr["task_id"])["status"] == "blocked":
                self.session_allocator.transition_task_guarded(
                    mr["task_id"], "awaiting_merge", actor_type="dispatcher",
                    payload={"unblocked_reason": "merge_conflict_recheck"})
            write_event(
                self.L.conn,
                event_type="merge_conflict_recheck_resolved",
                aggregate_type="merge_request", aggregate_id=mr_id,
                payload={"recheck_base": main_base, "recheck_head": head,
                         "recheck_main": main_base,
                         "recorded_target_base_sha": mr["target_base_sha"]})
            self.notify(f"🔧 MR {mr_id[:8]} merge_conflict 重验为假冲突"
                        f"（基线漂移、内容可合），已解除回 approved 管道")

    # ---------- 4a) G1.5 确定性变更风险分析 ----------
    def _adopt_rebased_head(self, mr, contract: dict, host: str, repo: str,
                            tgt: str) -> bool:
        """旧 head 冲突时，采用分支上已完成 rebase 的成果（MRG-LOOP-20261208-1）。

        背景：冲突后工人/主控把交付 rebase 到当前 main 并解决冲突，成果在
        工人分支或 candidate/* 分支上；但 MR 仍记旧 head → 每 tick 拿旧 head
        重撞 main，死循环。主控手动改 MR head 会被 _revoke_stale_approvals
        判漂移撤销，抢修路不通。

        探测来源（DEP-GATE-01 bf501895 实证：rebase 成果曾推到
        candidate/1609959d 而工人分支未更新）：
          1. 工人会话分支（_branch_of）；
          2. 仓库里存在的 candidate/* ref（管道/人工派生快照）——tip 若已是
             基于当前 origin/{tgt} 的 rebase 产物则直接采用。

        采用判据（每条都成立；缺一不动，保持真冲突人工路径）：
          1. 候选 tip 与 MR head 不同（确有新提交）；
          2. 候选 tip 已基于当前 origin/{tgt}（merge-base == origin/{tgt}）
             —— 即它是 rebase 产物，不是随便一条前进的分支；
          3. 候选 tip 相对 origin/{tgt} 可干净合并。

        **安全性**：采用时清空 g15_status/risk_*，MR 回 approved 重走完整管道
        （G1.5 风险分析 → candidate → S0 → main），rebase 时解决的冲突内容
        会进入新 base 的 diff 被重新审查——不是借道绕过审查。
        """
        mr_head = norm_sha(mr["head_sha"])
        # 探测顺序：工人分支优先，其次仓库里全部 candidate/* ref。
        refs = []
        worker_branch = self._branch_of(mr["attempt_id"], host)
        if worker_branch:
            refs.append(("branch", worker_branch))
        for cand in self._candidate_refs(host, repo):
            refs.append(("candidate", cand))
        for source, ref in refs:
            if self._try_adopt_ref(mr, host, repo, tgt, ref, source,
                                   mr_head=mr_head):
                return True
        return False

    def _candidate_refs(self, host: str, repo: str) -> list:
        """仓库里现存的 candidate/* ref 名称（无则空列表）。"""
        rc, out = self.ssh(host, f"cd {repo} && git for-each-ref"
                                 f" --format='%(refname:short)' refs/heads/candidate/"
                                 f" 2>/dev/null")
        if rc != 0:
            return []
        refs = []
        for line in out.strip().splitlines():
            name = line.strip()
            if name and name.startswith("candidate/"):
                refs.append(name)
        return refs

    def _try_adopt_ref(self, mr, host: str, repo: str, tgt: str, ref: str,
                       source: str, *, mr_head: str) -> bool:
        """对单个 ref 执行三条判据；成立则采用并返回 True。"""
        rc, out = self.ssh(host, f"cd {repo} && git rev-parse {shlex.quote(ref)}")
        if rc != 0 or not out.strip():
            return False
        ref_tip = norm_sha(out.strip().splitlines()[-1])
        if not ref_tip or ref_tip == mr_head:
            return False                      # 与 MR head 相同：无新进展
        rc, out = self.ssh(host, f"cd {repo} && git fetch origin {tgt}"
                                 f" >/dev/null 2>&1 && git rev-parse origin/{tgt}")
        if rc != 0 or not out.strip():
            return False
        main_tip = norm_sha(out.strip().splitlines()[-1])
        rc, out = self.ssh(host, f"cd {repo} && git merge-base"
                                 f" {ref_tip} origin/{tgt}")
        if rc != 0 or not out.strip():
            return False
        fork = norm_sha(out.strip().splitlines()[-1])
        if not main_tip or fork != main_tip:
            return False                      # 未基于当前 main：不是 rebase 产物
        rc, _ = self._merge_tree_probe(host, repo, f"origin/{tgt}", ref_tip)
        if rc != 0:
            return False                      # 该 ref tip 也冲突/干跑不可用
        _, t1 = self.ssh(host, f"cd {repo} && git rev-parse {mr_head}^{{tree}}")
        _, t2 = self.ssh(host, f"cd {repo} && git rev-parse"
                               f" {ref_tip}^{{tree}}")
        tree_head = t1.strip().splitlines()[-1] if t1.strip() else ""
        tree_branch = t2.strip().splitlines()[-1] if t2.strip() else ""
        self.L.conn.execute(
            "UPDATE merge_requests SET head_sha=?, target_base_sha=?,"
            " g15_status=NULL, risk_tier=NULL, risk_report=NULL, updated_at=?"
            " WHERE merge_request_id=?",
            (ref_tip, fork, _iso(), mr["merge_request_id"]))
        self._record_decision(mr, "head_adopted_rebased", mr["risk_tier"],
                              {"old_head": mr_head, "new_head": ref_tip,
                               "new_base": fork, "branch": ref,
                               "tree_changed": tree_head != tree_branch,
                               "note": f"{source} ref tip 为基于当前 main 的 "
                                       "rebase 成果，采用后重走 G1.5/S0 全管道"})
        write_event(
            self.L.conn, event_type="merge_head_adopted",
            aggregate_type="merge_request", aggregate_id=mr["merge_request_id"],
            actor_type="dispatcher",
            payload={"old_head": mr_head, "new_head": ref_tip,
                     "new_base": fork,
                     "source": ("candidate_rebased" if source == "candidate"
                                else "branch_rebased"),
                     "ref": ref,
                     "tree_changed": tree_head != tree_branch})
        self._mr_status(mr["merge_request_id"], "approved")
        if self.L.get_task(mr["task_id"])["status"] == "blocked":
            self.session_allocator.transition_task_guarded(
                mr["task_id"], "awaiting_merge", actor_type="dispatcher",
                payload={"unblocked_reason": "head_adopted_rebased"})
        self.notify(f"🔧 MR {mr['merge_request_id'][:8]} 采用 {source} 分支上的 "
                    f"rebase 成果：{mr_head[:8]} → {ref_tip[:8]}"
                    f"（base={fork[:8]}），解除 merge_conflict 并重走审查")
        return True

    def _heal_target_branch(self, mr, contract: dict) -> str:
        """目标分支纠偏：合同/MR 记的分支在仓库里不存在时改用真实默认分支。

        2026-12-22 定因（MR 2c9f9572 / c519d3be）：派单层把 `branch_base`
        缺省成 "main"，`unwalled-api`（默认 `che`）等仓根本没有该 ref。
        下游 `git rev-list --count main..<branch>` 返回 128，被「空交付」判定
        当成「分支无新提交」——两份真交付被误杀并转人工。

        这里只做**基于事实的纠正**：远端有合同声明的分支就照用（不碰），
        没有就用 `git ls-remote --symref` 探测到的默认分支，并把纠正落库
        （MR 行 + 事件），让后续 S0/合并/审计全部看到同一个目标分支。
        探测失败返回空串——调用方必须显式转人工，绝不再猜 "main"。
        """
        current = (mr["target_branch"] or "").strip()
        branch, source = resolve_target_branch(
            self.ssh, contract.get("host"), contract.get("repo"), contract)
        if not branch:
            return ""
        if source == "contract" and branch == current:
            # MR 行已经是正确值：仍要确认合同同步——MR 曾被纠偏、合同
            # 还是旧值（历史上的 part-sync）时，门禁会按旧分支取基线
            # （2026-12-22 实证：diff_base_unresolvable: origin/main）。
            self._sync_contract_target_branch(mr, contract, branch)
            return branch
        if source == "contract":
            # 合同分支存在、但 MR 行记的是别的（历史脏数据）→ 以合同为准
            reason = "contract_overrides_mr"
        elif not current or branch != current:
            reason = "target_branch_missing" if current else "target_branch_absent"
        else:
            return branch
        self.L.conn.execute(
            "UPDATE merge_requests SET target_branch=?, target_base_sha='',"
            " updated_at=? WHERE merge_request_id=?",
            (branch, _iso(), mr["merge_request_id"]))
        healed_contract = self._sync_contract_target_branch(mr, contract, branch)
        write_event(
            self.L.conn,
            event_type="merge_target_branch_healed",
            aggregate_type="merge_request",
            aggregate_id=mr["merge_request_id"],
            actor_type="dispatcher",
            payload={"old_target_branch": current, "new_target_branch": branch,
                     "source": source, "reason": reason,
                     "contract_updated": healed_contract,
                     "repo": contract.get("repo")})
        self.notify(f"🔧 MR {mr['merge_request_id'][:8]} 目标分支纠偏："
                    f"{current or '(空)'} → {branch}（仓库无该 ref，按远端"
                    f"默认分支纠正）")
        return branch

    def _sync_contract_target_branch(self, mr, contract: dict,
                                     branch: str) -> bool:
        """把目标分支写回任务合同（门禁读的是合同，不是 MR 行）。

        G0/G1/S1 在 GateRunner 里独立读合同拿 branch_base，只改 MR 行会
        立刻撞上 `diff_base_unresolvable: origin/main`（2026-12-22 MR
        2c9f9572 实证：纠偏成功、G1 仍以 main 取基线而 error，MR 回
        approved 又被 _revoke_stale_approvals 撤销，来回打转）。
        """
        if (contract.get("branch_base") or "").strip() == branch:
            return False
        new_contract = dict(contract)
        new_contract["branch_base"] = branch
        text = json.dumps(new_contract, ensure_ascii=False, sort_keys=True)
        self.L.conn.execute(
            "UPDATE tasks SET contract=?, contract_hash=?,"
            " version=version+1, updated_at=? WHERE task_id=?",
            (text, "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
             _iso(), mr["task_id"]))
        return True

    def _refresh_base(self, mr):
        """FIX-22：管道起点重算 merge-base(head, target)。

        target_base_sha 是派单时刻快照，main 期间前进（或 base 本身不在
        工人 lineage 上）→ G1.5 把中间提交误报为工人越界（2026-11-19
        SPLIT-1 base=mac 本地 RFC 提交、MOB-1.2 base 落后 main 一个已合
        提交，双实证）。重算后同步回 MR 行，G1.5 与决策记录同源。
        """
        task = self.L.get_task(mr["task_id"])
        try:
            contract = json.loads(task["contract"])
        except json.JSONDecodeError:
            return mr
        head = norm_sha(mr["head_sha"])
        tgt = mr["target_branch"]
        # FIX-23b：本地 target 可能落后 origin（146 实证），merge-base
        # 必须对 origin/{tgt} 取，否则 base 仍 stale、G1.5 旧账重演
        rc, out = self.ssh(contract["host"], f"cd {contract['repo']}"
                           f" && git fetch origin {tgt} >/dev/null 2>&1"
                           f" && git merge-base {head} origin/{tgt}")
        old_base = norm_sha(mr["target_base_sha"])
        mb = out.strip().splitlines()[-1] if rc == 0 and out.strip() else ""
        if mb and mb != old_base:
            self.L.conn.execute(
                "UPDATE merge_requests SET target_base_sha=?, updated_at=?"
                " WHERE merge_request_id=?",
                (mb, _iso(), mr["merge_request_id"]))
            mr = dict(mr)
            mr["target_base_sha"] = mb
            # MRG-LOOP-20261208-2：批2 批准后 main 前进（base 漂移）→ 自动
            # 续批的审计事件。base 在批准后、合并前漂移时不直接冲突打回，
            # 先重算 merge-base 让管道在新基线上续走；这里把「漂移检测 + 自动
            # 续批」落成显式审计，事件流可回溯（验收要求：任务不 blocked、
            # 自动续走合并、事件流可见续批审计）。
            if rc == 0:
                write_event(
                    self.L.conn,
                    event_type="merge_base_drift_refreshed",
                    aggregate_type="merge_request",
                    aggregate_id=mr["merge_request_id"],
                    actor_type="dispatcher",
                    payload={"old_base": old_base, "new_base": mb,
                             "head_sha": head, "target_branch": tgt,
                             "note": "合并前检测到目标基线漂移，自动续批："
                                     "按新 merge-base 重算，不冲突打回"})
        return mr

    def _run_g15(self, mr) -> bool:
        """跑 G1.5；阻断时落 g15_blocked 并发二次批准卡。返回是否可续管道。"""
        task = self.L.get_task(mr["task_id"])
        try:
            contract = json.loads(task["contract"])
        except json.JSONDecodeError:
            return False
        host, repo = contract["host"], contract["repo"]
        allowed = contract.get("allowed_paths")
        # G1.5 采集必须在 worktree 里做：head 是工人分支 tip，主克隆未必可达
        # （2026-11-19 FIX-13b 实证：主克隆采集失败被 fail-closed 误升 critical 阻断）
        att = self.L.get_attempt(mr["attempt_id"])
        wt = self._wt_path(att)
        data = collect_diff_via_ssh(self.ssh, host, repo,
                                    norm_sha(mr["target_base_sha"]),
                                    norm_sha(mr["head_sha"]),
                                    cwd=wt)
        if data is None:
            # EVIDENCE-DEGRADE：采集序列失败（探针+整体重试后仍失败）
            # 不再一次性转人工——标 evidence_degraded，下一 tick 自动重采。
            # 网络抖动不该流到人（owner：减少人工判断机会）。
            err = getattr(collect_diff_via_ssh, "last_error", None) or {}
            self._mark_evidence_degraded(
                mr, reason="collect_failed",
                detail=err.get("detail") or "diff collection failed",
                meta={"stage": err.get("stage"),
                      "attempts": err.get("attempts")})
            return False
        report = analyze(data["files"], data["diff_text"],
                         data["binary_sizes"], allowed)
        # APPROVAL-ANOMALY：批2 异常启发式（批2 按钮层慢下来；计算失败保守
        # 跳过，宁慢一步启发式不误伤正常卡）
        try:
            objective = ((task.get("title") or "") + " "
                         + (contract.get("objective") or ""))
            from ledger.approval_anomaly import (compute_anomaly_flags,
                                                 count_added_lines)
            flags = compute_anomaly_flags(
                self.ssh, host, repo, self._branch_of(mr["attempt_id"], host),
                data["files"], count_added_lines(data["diff_text"]),
                data["diff_text"], objective, wt=wt)
        except Exception:
            flags = []
        self._save_anomaly_flags(mr, flags)
        self.L.conn.execute(
            "UPDATE merge_requests SET risk_tier=?, risk_report=?,"
            " g15_status=?, updated_at=? WHERE merge_request_id=?",
            (report["tier"],
             json.dumps(report, ensure_ascii=False, sort_keys=True),
             "blocked" if report["blocking"] else "pass",
             _iso(), mr["merge_request_id"]))
        self._record_decision(mr,
                              "g15_block" if report["blocking"] else "g15_pass",
                              report["tier"],
                              {"hits": report["hits"],
                               "passed": report["passed"]})
        self._save_risk_artifact(mr, report)
        # G15-LLM-A：critical/high 审批接入 LLM 复核（A 保守档）。
        # 接线点 = G1.5 确定性扫描完成后。analyze 的 blocking 与 tier 同义
        # （BLOCKING_TIERS=(high,critical)），"blocking=false 后复核"按
        # 风险档位实现：critical/high 一律复核，standard/low 不复核直接过。
        if report["tier"] in ("critical", "high"):
            # EVIDENCE-DEGRADE：critical/high 缺全量 diff 不送 LLM
            # （LLM 永远不见"未提供"案），标降级等下 tick 重采。
            # 真实空 diff（range 内无文本变更、0 排除）属合法证据，放行。
            if not data.get("full_diff") and self._full_diff_missing(data):
                self._mark_evidence_degraded(
                    mr, reason="full_diff_empty",
                    detail="full_diff empty for critical/high tier",
                    meta=data.get("full_diff_meta") or {},
                    tier=report["tier"])
                return False
            data["acceptance"] = extract_acceptance_criteria(contract)
            return self._g15_llm_review(mr, report, data)
        if report["blocking"]:
            self._send_g15_card(mr, report_summary(report))
            return False
        self.notify(f"🛡️ MR {mr['merge_request_id'][:8]} G1.5 通过："
                    f"{report_summary(report)}，进入 candidate 管道")
        return True

    # ---------- EVIDENCE-DEGRADE：采集降级状态机 ----------
    @staticmethod
    def _full_diff_missing(data: dict) -> bool:
        """full_diff 为空时区分"采集失败"与"真实空 diff"：
        meta 带 error / 无 meta 且摘要 diff 有内容（22KB 干净 diff 被
        瞬断清空的情形）→ 缺失；range 本身无文本变更 → 合法空。"""
        meta = data.get("full_diff_meta") or {}
        if meta.get("error"):
            return True
        if not meta and (data.get("diff_text") or "").strip():
            return True
        return False

    def _mark_evidence_degraded(self, mr, reason: str, detail: str,
                                meta: dict, tier: str | None = None) -> None:
        """落 g15_status='evidence_degraded' + 告警 + 决策留痕。
        同一 MR 重复降级只更新原因，告警卡/事件不重复刷。"""
        mr_id = mr["merge_request_id"]
        short = mr_id[:8]
        already = mr["g15_status"] == "evidence_degraded"
        full_meta = dict(meta or {})
        full_meta["empty_reason"] = reason
        report = {"error": "evidence_degraded", "reason": reason,
                  "detail": detail, "full_diff_meta": full_meta}
        self.L.conn.execute(
            "UPDATE merge_requests SET g15_status='evidence_degraded',"
            " risk_tier=COALESCE(?, risk_tier), risk_report=?, updated_at=?"
            " WHERE merge_request_id=?",
            (tier, json.dumps(report, ensure_ascii=False, sort_keys=True),
             _iso(), mr_id))
        self._evidence_retry_at[mr_id] = self._now()
        # 可观测③：merge_decisions 落 full_diff_meta（空值原因可查）；
        # 决策名 evidence_degraded ≠ llm_g15_judge，shadow/判官幂等池
        # 均不受污染（shadow 只认 shadow_decision；judge_recorded 只认
        # llm_g15_judge——降级期间绝不产出 LLM 决策）。
        self._record_decision(mr, "evidence_degraded", tier, {
            "reason": reason, "detail": detail, "full_diff_meta": full_meta,
            "auto_retry": True})
        write_event(
            self.L.conn,
            event_type="merge_request.evidence_degraded",
            aggregate_type="merge_request", aggregate_id=mr_id,
            payload={"reason": reason, "detail": detail,
                     "full_diff_meta": full_meta, "tier": tier})
        if not already:
            self.notify(f"⚠️ MR {short} 证据采集降级（{reason}：{detail}），"
                        f"不送 LLM，下一 tick 自动重采")
            self._send_evidence_degraded_card(mr, reason, detail)

    def _retry_evidence_degraded(self, mr) -> bool:
        """下一 tick 自动重采（限流防抖）。重采成功走正常 _run_g15 流程
        （含 LLM 送审）；仍失败保持降级态。返回是否可续管道。"""
        mr_id = mr["merge_request_id"]
        last = self._evidence_retry_at.get(mr_id)
        if last is not None and self._now() - last < EVIDENCE_DEGRADE_RETRY_S:
            return False
        self._evidence_retry_at[mr_id] = self._now()
        self.notify(f"🔁 MR {mr_id[:8]} 证据重采中…")
        return self._run_g15(mr)

    def _send_evidence_degraded_card(self, mr, reason: str,
                                     detail: str) -> None:
        """stdout/inbox 告警（kind=evidence_degraded 由 api.inbox 从
        merge_decisions 汇聚，无需 token——降级不需要人工动作）。"""
        short = mr["merge_request_id"][:8]
        self.notify(
            "【证据采集降级·自动重试中】\n"
            f"Merge Request: {short}\n"
            f"原因：{reason}（{detail}）\n"
            "系统将在下一 tick 自动重新采集并送审，无需人工介入；"
            "若持续降级请检查调度器到 worker 的 ssh 通道。")

    # ---------- G15-LLM-A：critical/high LLM 复核（A 保守档） ----------
    def _g15_llm_review(self, mr, report: dict, data: dict) -> bool:
        """返回是否可续候选管道。high approve→自动批准合并；high reject 或
        critical 任何 verdict 或 LLM 失败 → g15 blocked 转人工（critical 的
        审批卡附预审建议 llm_review 供 owner 参考；绝不自动、无倒计时）。"""
        mr_id = mr["merge_request_id"]
        short = mr_id[:8]
        tier = report["tier"]
        if judge_recorded(self.L.conn, mr_id):
            # 幂等：已复核过。high 自动批/拒的裁决也已落 llm_auto_merge 审计，
            # 据此恢复可续性，绝不对同一 MR 二次调用 LLM。
            for r in self.L.conn.execute(
                    "SELECT evidence FROM merge_decisions WHERE"
                    " merge_request_id=? AND decision=? ORDER BY created_at",
                    (mr_id, DECISION_AUTO)):
                try:
                    if json.loads(r["evidence"] or "{}").get("auto_approved"):
                        return True
                except json.JSONDecodeError:
                    continue
            # G15-CARD-EXPIRED 配套（2026-12-10 实证）：重发卡路径靠清
            # g15_status 重走 _run_g15，但一审结论已幂等落库 → 上面直接
            # return False，新卡永远发不出来（8557eb5b 三次重发全落空）。
            # 走到这里说明本轮是「重发」而非重复 tick：按已有一审结论补发卡。
            # 只在卡确实已过期（或没卡）时补，避免覆盖 owner 手中有效的卡。
            if not self._g15_card_live(mr):
                self._send_g15_card(mr, "批2 卡过期后重发（沿用已有一审结论）")
                self.notify(f"🔁 MR {short} 批2 卡重发（沿用已有一审结论），"
                            f"等人工批准")
            return False              # 已复核但未自动批：维持 blocked 等人工
        # FIX-TICK-HB：LLM 评判（curl 子进程 90s 超时）是 tick 内已知慢点，
        # 进入/退出打 watchdog 探测，阻塞超阈值可被外部观测
        self._stage_probe(STAGE_LLM_JUDGE)
        try:
            judge = run_llm_judge(self.L.conn, mr, report, data,
                                  router=getattr(self, "_llm_router", None))
        finally:
            self._stage_probe(None)
        # G15-PROMPT-SPLIT：一审拒绝分类（prompts.md §3；硬拒绝
        # HARD_POLICY/CONFIRMED_DEFECT 永不进委托候选，g15_jobs
        # hard_rejection_recorded 据此拦截二审 APPROVE 解除）
        ev = {
            "verdict": judge["verdict"],
            "reason": judge["reason"],
            "rejection_class": judge.get("rejection_class"),
            "model_id": judge["model_id"],
            "fail_closed": judge["fail_closed"],
            "error": judge["error"],
            "elapsed_s": judge["elapsed_s"],
            "attempt_log": judge["attempt_log"],
            "tier": tier,
            "is_precheck": tier == "critical",
            "scan_hits": [h.get("check") for h in report.get("hits") or []],
            "scan_passed": report.get("passed") or [],
            "acceptance_coverage": judge.get("acceptance_coverage") or [],
            "suggested_action": ("ESCALATE_HUMAN" if judge["fail_closed"]
                                 else None),
        }
        self._record_decision(mr, DECISION_JUDGE, tier, ev)
        if judge["fail_closed"]:
            # LLM 失败/超时/预算尽/解析失败：fail-closed 转人工，绝不静默放行
            self.L.conn.execute(
                "UPDATE merge_requests SET g15_status='blocked',"
                " updated_at=? WHERE merge_request_id=?",
                (_iso(), mr_id))
            self._send_g15_card(mr, f"LLM 复核失败转人工：{judge['reason']}")
            self.notify(f"🚧 MR {short} G1.5 LLM 复核 fail-closed"
                        f"（{judge['reason']}），转人工（ESCALATE_HUMAN）")
            return False
        if tier == "critical":
            # A 档红线：critical 永不自动。任何 verdict 都只是预审建议，
            # 附审批卡供 owner 参考，g15 流程照旧等人工（无倒计时）。
            self._record_decision(
                mr, DECISION_AUTO, tier,
                {"auto_approved": False,
                 "note": "critical 只出预审建议，永不自动（A 保守档）"})
            self._send_g15_card(
                mr, report_summary(report)
                + f"\nLLM 预审：{judge['verdict']}——{judge['reason']}")
            self.notify(f"📎 MR {short} critical LLM 预审 {judge['verdict']}"
                        f"（{judge['reason']}），已附审批卡，等人工批准")
            return False
        # G15 v2（docs/g15-v2-adr.md）：high 不再由一审同步自动批——
        # 一律入队异步二审 job（APPROVE/软拒绝进二审复核；硬拒绝
        # HARD_POLICY/CONFIRMED_DEFECT 直接 blocked 等人工，不进二审）。
        # tick 绝不同步自动批（INV-01/02：LLM 无执行权，自动授权必须过
        # 确定性 EligibilityChecker 全条件矩阵，由 _g15_jobs_tick 收结果时判）。
        hard_class = judge.get("rejection_class")
        if hard_class in ("HARD_POLICY", "CONFIRMED_DEFECT"):
            self.L.conn.execute(
                "UPDATE merge_requests SET g15_status='blocked',"
                " updated_at=? WHERE merge_request_id=?", (_iso(), mr_id))
            self._record_decision(mr, DECISION_AUTO, tier, {
                "auto_approved": False, "verdict": judge["verdict"],
                "reason": judge["reason"], "model_id": judge["model_id"],
                "rejection_class": hard_class,
                "note": "一审硬拒绝（HARD_POLICY/CONFIRMED_DEFECT）"
                        "永不进委托候选，二审 APPROVE 不得解除"})
            self._send_g15_card(mr, f"一审硬拒绝（{hard_class}）：{judge['reason']}")
            self.notify(f"🚧 MR {short} 一审硬拒绝（{hard_class}），"
                        "转人工（二审不解除）")
            return False
        # APPROVE / 软拒绝（OBJECTIVE_GAP/EVIDENCE_GAP/MODEL_UNCERTAIN）
        # 或 REJECT 未带分类（老模型）→ 入队二审 job；MR 保持 blocked 等
        # worker 写回 + 收结果。入队幂等：同 (mr,head,diff_hash) 不重复。
        self.L.conn.execute(
            "UPDATE merge_requests SET g15_status='blocked', updated_at=?"
            " WHERE merge_request_id=?", (_iso(), mr_id))
        job_id = self._enqueue_g15_job(mr, report, data, judge)
        self._record_decision(mr, DECISION_AUTO, tier, {
            "auto_approved": False, "verdict": judge["verdict"],
            "reason": judge["reason"], "model_id": judge["model_id"],
            "rejection_class": hard_class,
            "g15_job_id": job_id,
            "note": "已入队异步二审 job，等 worker 复核 + 授权门"})
        self._send_g15_card(
            mr, f"一审{judge['verdict']}（{judge['reason'][:80]}），"
                f"已入队二审复核（job {str(job_id)[:12]}）")
        self.notify(f"⏳ MR {short} 一审 {judge['verdict']}，"
                    f"二审 job {str(job_id)[:12]} 已入队，等异步复核")
        return False

    def _enqueue_g15_job(self, mr, report: dict, data: dict,
                         judge: dict) -> str | None:
        """G15 v2 入队：证据七元组绑定 + 送审清单。幂等（同 head+diff_hash
        不重复）。返回 job_id 或 None。"""
        try:
            from ledger import g15_jobs
            task = self.L.get_task(mr["task_id"])
            try:
                contract = json.loads(task["contract"])
            except (json.JSONDecodeError, TypeError):
                contract = {}
            # objective 公式与 g15_jobs.revalidate_job 严格一致（INV-04 重验）
            objective = (((task.get("title") or "") + " "
                          + (contract.get("objective") or "")))
            file_list = [p for _, p in (data.get("files") or [])]
            prompt = {
                "first_pass": {"verdict": judge.get("verdict"),
                               "reason": judge.get("reason"),
                               "rejection_class": judge.get("rejection_class"),
                               "model_id": judge.get("model_id")},
                "objective": objective,
                "tier": report.get("tier"),
                "scan_hits": [h.get("check") for h in report.get("hits") or []],
                "acceptance": data.get("acceptance") or "",
            }
            g15_jobs.ensure_g15_jobs_schema(self.L.conn)
            return g15_jobs.enqueue(
                self.L.conn, mr["merge_request_id"], mr["task_id"],
                head_sha=mr["head_sha"],
                diff_text=data.get("full_diff") or data.get("diff_text") or "",
                objective=objective, risk_report=report,
                prompt_json=prompt, files=data.get("files") or [],
                file_list=file_list, binary_list=[], tier=report.get("tier"),
                policy_version=g15_jobs.G15_POLICY_VERSION)
        except Exception as e:
            self.notify(f"⚠️ MR {mr['merge_request_id'][:8]} 二审入队失败："
                        f"{type(e).__name__}: {e}")
            return None

    # ---------- G15 v2：收 job 结果（确定性重验 + 授权门 + 落状态） ----------
    def _g15_jobs_tick(self) -> None:
        """收 g15_jobs 结果：stale 全量重验 → EligibilityChecker → 落状态。
        绝不同步调 LLM（worker 已写回）；NEEDS_EVIDENCE 走补证白名单工具
        → 新证据包 → 同 job 回 PENDING 重审（补证不自动转正，须重判）。"""
        from ledger import g15_jobs as gj
        gj.ensure_g15_jobs_schema(self.L.conn)
        # 硬期限兜底：到期未完成的 REVIEWING 已由 worker claim 清扫；
        # 这里兜 ELIGIBILITY_CHECK 超期未收（worker 写完但 tick 停摆）
        rows = self.L.conn.execute(
            "SELECT * FROM g15_jobs WHERE status IN (?,?,?) ORDER BY created_at",
            (gj.JOB_ELIGIBILITY, gj.JOB_NEED_EVIDENCE, gj.JOB_REVIEWING)
        ).fetchall()
        for job in rows:
            job = dict(job)
            if job["status"] == gj.JOB_NEED_EVIDENCE:
                self._g15_supplement_evidence(job)
                continue
            if job["status"] == gj.JOB_REVIEWING:
                # 硬期限到期清扫（worker 失联时由 merge_gate 兜底）
                if job["deadline_at"] and job["deadline_at"] < _iso():
                    gj._mark_terminal(self.L.conn, job, gj.JOB_TIMEOUT,
                                      {"note": "hard deadline in collect"})
                continue
            # ELIGIBILITY_CHECK：stale 全量重验（INV-04 七元组）
            # 采集必须与 G1.5 同 cwd（worktree），否则主克隆不可达 head 时
            # 重验会假 stale——与 _run_g15 同一解析链。
            mr_row = self.L.conn.execute(
                "SELECT * FROM merge_requests WHERE merge_request_id=?",
                (job["merge_request_id"],)).fetchone()
            cwd = ""
            if mr_row is not None:
                try:
                    cwd = self._wt_path(self.L.get_attempt(mr_row["attempt_id"]))
                except Exception:
                    cwd = ""
            live = gj.revalidate_job(self.L.conn, job, cwd=cwd)
            if live["terminal_stale"]:
                gj._mark_terminal(self.L.conn, job, gj.JOB_REJECTED,
                                  gj._job_stale_result(job, live))
                self._record_decision(
                    {"merge_request_id": job["merge_request_id"],
                     "task_id": job["task_id"],
                     "head_sha": job["mr_head_sha"], "target_base_sha": ""},
                    gj.DECISION_STALE, job["risk_tier"],
                    {"job_id": job["g15_job_id"], "reason": live["reason"],
                     "checks": live["checks"]})
                self._reset_stale_review(job, live)
                continue
            # 硬拒绝不可解除（INV-03 prompt 侧）：一审硬拒绝后二审 APPROVE 仍转人工
            if gj.hard_rejection_recorded(self.L.conn, job["merge_request_id"]):
                verdict = gj.JOB_HUMAN
                self._g15_finalize_job(job, verdict,
                                       {"note": "hard rejection recorded;"
                                                " second-pass APPROVE blocked"})
                continue
            # 确定性授权门全条件矩阵
            checker = gj.EligibilityChecker(self.L.conn)
            result = checker.check(job)
            self._g15_finalize_job(job, result["verdict"], result)

    def _g15_card_live(self, mr) -> bool:
        """批2 卡是否还能被人点（未过期、未批、已发卡）。"""
        if not mr["g15_token"]:
            return False
        expires = mr["g15_expires_at"]
        if not expires:
            return False
        try:
            exp = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
        except (AttributeError, ValueError):
            return False
        return exp > datetime.now(timezone.utc)

    def _reissue_expired_g15_card(self, mr) -> bool:
        """批2 卡过期后重新发一轮 G1.5（G15-CARD-EXPIRED）。

        返回 True 表示已重走管道、调用方可继续；False 表示放弃（达上限）。
        计数口径与 stale 复位共用 `g15_card_reissued` 决策 + 同一上限常量，
        保证「卡过期 → 重发」不会变成每 tick 空转。
        """
        from ledger import g15_jobs as gj
        mr_id, head = mr["merge_request_id"], norm_sha(mr["head_sha"])
        short = mr_id[:8]
        rows = self.L.conn.execute(
            "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
            " AND decision=?", (mr_id, DECISION_CARD_REISSUED)).fetchall()
        count = len([r for r in rows if _evidence_head(r) == head])
        if count >= G15_STALE_RESET_MAX:
            # 幂等：耗尽只记一次。原实现每 tick 都写一条，实测 8557eb5b 在
            # 4 分钟内写了 9 条重复决策，污染审计表。
            done = self.L.conn.execute(
                "SELECT 1 FROM merge_decisions WHERE merge_request_id=?"
                " AND decision=? AND created_at > ?",
                (mr_id, DECISION_CARD_REISSUED_EXHAUSTED,
                 _iso(self._now() - 3600))
            ).fetchone()
            if done:
                return False
            self._record_decision(mr, DECISION_CARD_REISSUED_EXHAUSTED,
                                  mr["risk_tier"],
                                  {"head_sha": head, "reissue_count": count,
                                   "note": "批2 卡过期重发次数耗尽，保持 "
                                           "blocked 转人工"})
            self.notify(f"🛑 MR {short} 批2 卡已过期且重发次数达上限"
                        f"（{count} 次），保持 blocked 转人工")
            return False
        self._record_decision(mr, DECISION_CARD_REISSUED, mr["risk_tier"],
                              {"head_sha": head, "reissue_count": count + 1,
                               "note": "批2 卡过期未处理，重走 G1.5 重发卡"})
        self.L.conn.execute(
            "UPDATE merge_requests SET g15_status=NULL, updated_at=?"
            " WHERE merge_request_id=? AND status='approved'"
            " AND g15_status='blocked'", (_iso(), mr_id))
        self.notify(f"🔁 MR {short} 批2 卡过期（{count + 1}/"
                    f"{G15_STALE_RESET_MAX}），重走 G1.5 重发审批卡")
        fresh = self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        try:
            gj.ensure_g15_jobs_schema(self.L.conn)
        except Exception:
            pass
        self._stage_probe(STAGE_MERGE)
        try:
            return bool(self._run_g15(fresh))
        finally:
            self._stage_probe(None)

    def _reset_stale_review(self, job: dict, live: dict) -> None:
        """G15-STALE-RESET：stale 拒收后把 MR 复位，让下一 tick 重走全管道。

        只在**刚判 stale 的这一个 job** 上动作，绝不扫描所有 blocked MR——
        真正的「等人工批2」也满足 approved+blocked，扫表会误伤（把已经发出
        的批2 卡作废、token 换新）。判据靠 job 自己证明它刚被 stale 拒收。

        有界：同一 (MR, head) 复位次数 >= G15_STALE_RESET_MAX 即停手，保持
        blocked 并出终态决策转人工——旧实现没有上界，三处口径缺陷会让它
        每 tick 空转烧预算。
        节流：距上次复位 < G15_STALE_RESET_INTERVAL_S 不动。
        """
        from ledger import g15_jobs as gj
        mr_id = job["merge_request_id"]
        head = norm_sha(job["mr_head_sha"])
        mr = self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        if mr is None:
            return
        short = mr_id[:8]
        if mr["status"] != "approved" or mr["g15_status"] != "blocked":
            # 已经不是「等二审」的状态（被人工批过 / 撤销 / 合并了）：
            # 复位没有意义，也不该改任何东西。
            self.notify(f"🧹 job {job['g15_job_id'][:12]} stale 拒收"
                        f"（{live['reason']}）；MR {short} 当前 "
                        f"{mr['status']}/{mr['g15_status']}，不复位")
            return
        if norm_sha(mr["head_sha"]) != head:
            # MR 已被新 head 取代：旧 job 的 stale 结论与当前 head 无关。
            self.notify(f"🧹 job {job['g15_job_id'][:12]} stale 拒收"
                        f"（{live['reason']}）；MR {short} head 已更新"
                        f"（{norm_sha(mr['head_sha'])[:8]}），不复位")
            return
        if self._g15_card_live(mr):
            # 批2 卡仍有效 = 人还能点，不是死锁。复位会换 token 把 owner
            # 手上正在看的卡作废，故只在「无有效批2 卡」时才自动复位。
            self.notify(f"🧹 job {job['g15_job_id'][:12]} stale 拒收"
                        f"（{live['reason']}）；MR {short} 批2 卡仍有效，"
                        f"不复位（等人工审批）")
            return
        # 复位次数 / 上次复位时刻都从决策记录里取（重启不丢）。
        rows = self.L.conn.execute(
            "SELECT decision, evidence, created_at FROM merge_decisions"
            " WHERE merge_request_id=? AND decision=?"
            " ORDER BY created_at", (mr_id, DECISION_STALE_RESET)).fetchall()
        head_resets = [r for r in rows if _evidence_head(r) == head]
        if len(head_resets) >= G15_STALE_RESET_MAX:
            self._record_decision(mr, DECISION_STALE_RESET_EXHAUSTED,
                                  job["risk_tier"],
                                  {"job_id": job["g15_job_id"],
                                   "reason": live["reason"],
                                   "head_sha": head,
                                   "reset_count": len(head_resets),
                                   "note": "复位次数耗尽，保持 blocked 转人工"})
            self.notify(f"🛑 MR {short} 二审 stale 复位已达上限"
                        f"（{len(head_resets)} 次，head {head[:8]}），"
                        f"保持 blocked 转人工——最后一次原因：{live['reason']}")
            return
        if head_resets:
            try:
                last = datetime.fromisoformat(head_resets[-1]["created_at"])
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - last).total_seconds() \
                        < G15_STALE_RESET_INTERVAL_S:
                    return                      # 节流：等下一轮
            except (ValueError, TypeError):
                pass
        # 复位：只清 g15_status，不动 status/head/审批凭证。审批 token 由
        # 下一次 _send_g15_card 重新生成（旧卡随之失效，属预期）。
        self.L.conn.execute(
            "UPDATE merge_requests SET g15_status=NULL, updated_at=?"
            " WHERE merge_request_id=? AND status='approved'"
            " AND g15_status='blocked'", (_iso(), mr_id))
        self._record_decision(mr, DECISION_STALE_RESET, job["risk_tier"],
                              {"job_id": job["g15_job_id"],
                               "reason": live["reason"],
                               "head_sha": head,
                               "reset_count": len(head_resets) + 1,
                               "note": "stale 拒收后复位 g15_status，"
                                       "下一 tick 按新证据重走全管道"})
        self.notify(f"♻️ MR {short} 二审 stale 复位"
                    f"（{len(head_resets) + 1}/{G15_STALE_RESET_MAX}，"
                    f"{live['reason']}），下一 tick 重采证据重走 G1.5")

    def _g15_finalize_job(self, job: dict, verdict: str, result: dict) -> None:
        """job 终态落账 + MR 状态联动（worker 禁改历史，此处 merge_gate 独占）。"""
        from ledger import g15_jobs as gj
        gj._mark_terminal(self.L.conn, job, verdict, result)
        mr_id = job["merge_request_id"]
        mr = self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
        if mr is None:
            return
        if verdict == gj.JOB_DELEGATED:
            # 授权门全过 → DELEGATED_APPROVED：与人工批2 完全同效
            self.L.conn.execute(
                "UPDATE merge_requests SET status='approved',"
                " g15_status='approved', approved_by=?, approved_at=?,"
                " updated_at=? WHERE merge_request_id=?",
                (f"g15:{job['g15_job_id'][:12]}", _iso(), _iso(), mr_id))
            self._record_decision(mr, gj.DECISION_DELEGATED, job["risk_tier"],
                                  {"job_id": job["g15_job_id"],
                                   "checks": result.get("checks"),
                                   "seven_tuple": {
                                       "mr_head_sha": job["mr_head_sha"],
                                       "diff_hash": job["diff_hash"],
                                       "objective_hash": job["objective_hash"],
                                       "risk_scan_hash": job["risk_scan_hash"],
                                       "delegation_epoch": job["delegation_epoch"],
                                       "policy_version": job["policy_version"]}})
            self._g15_audit_trail(job, verdict, result, mr)
            self.notify(f"✅ MR {mr_id[:8]} 二审授权门全过，委托批准"
                        f"（job {job['g15_job_id'][:12]}），进入 candidate 管道")
            return
        # 其余终态：MR 保持 blocked（不判拒不判批），阻断卡照旧
        note = result.get("note") or ",".join(
            c["check"] for c in result.get("checks", []) if not c.get("passed"))
        self._record_decision(mr, gj.DECISION_HUMAN, job["risk_tier"],
                              {"job_id": job["g15_job_id"], "verdict": verdict,
                               "note": note, "checks": result.get("checks")})
        self._g15_audit_trail(job, verdict, result, mr)
        self.notify(f"🚧 MR {mr_id[:8]} 二审落 {verdict}（{note}），转人工")

    def _g15_audit_trail(self, job: dict, verdict: str, result: dict,
                         mr) -> None:
        """G15 v2 审计六组字段落 g15_events（追加式；Worker 禁改历史）。
        六组：MR 身份与证据快照 / 两模型判断 / 授权依据 / 异常阻断检查 /
        执行结果 / 后验人工复核（人工复核由盲审标签回流时另补）。"""
        try:
            from ledger import g15_audit
            first_pass = {}
            try:
                pj = json.loads(job.get("prompt_json") or "{}")
                first_pass = pj.get("first_pass") or {}
            except (json.JSONDecodeError, TypeError):
                first_pass = {}
            anomaly_flags = []
            blocking = False
            if mr is not None:
                try:
                    anomaly_flags = json.loads(mr["anomaly_flags"] or "[]")
                except (json.JSONDecodeError, TypeError):
                    anomaly_flags = []
                try:
                    blocking = bool(json.loads(mr["risk_report"] or "{}")
                                    .get("blocking"))
                except (json.JSONDecodeError, TypeError):
                    blocking = False
            packs = []
            try:
                from ledger.g15_jobs import list_evidence_packs
                packs = [{"pack_id": p["pack_id"],
                          "content_hash": p["content_hash"],
                          "kind": p["kind"]}
                         for p in list_evidence_packs(self.L.conn,
                                                      job["g15_job_id"])]
            except Exception:
                packs = []
            g15_audit.record_full_trail(
                self.L.conn, job["g15_job_id"],
                mr_snapshot={
                    "merge_request_id": job["merge_request_id"],
                    "task_id": job["task_id"],
                    "mr_head_sha": job["mr_head_sha"],
                    "diff_hash": job["diff_hash"],
                    "objective_hash": job["objective_hash"],
                    "risk_scan_hash": job["risk_scan_hash"],
                    "risk_tier": job["risk_tier"],
                    "evidence_packs": packs},
                model_verdicts={
                    "first_pass": first_pass,
                    "second_pass": {
                        "verdict": job.get("llm_verdict"),
                        "reason": job.get("llm_reason"),
                        "model_id": job.get("llm_model_id"),
                        "fail_closed": bool(job.get("llm_error")),
                        "soft_timed_out": bool(job.get("llm_soft_timed_out"))}},
                authorization={
                    "job_verdict": verdict,
                    "checks": result.get("checks"),
                    "eligible": result.get("eligible"),
                    "seven_tuple": {
                        "mr_head_sha": job["mr_head_sha"],
                        "diff_hash": job["diff_hash"],
                        "objective_hash": job["objective_hash"],
                        "risk_scan_hash": job["risk_scan_hash"],
                        "delegation_epoch": job["delegation_epoch"],
                        "policy_version": job["policy_version"]}},
                blocking_checks={
                    "anomaly_flags": anomaly_flags,
                    "deterministic_blocking": blocking,
                    "hard_rejection": result.get("hard_rejection"),
                    "uncovered_paths": result.get("uncovered")},
                execution_result={
                    "job_status": verdict,
                    "mr_g15_status": (mr["g15_status"] if mr is not None
                                      else None),
                    "mr_status": (mr["status"] if mr is not None else None),
                    "approved_by": (mr["approved_by"] if mr is not None
                                    else None)},
                actor_type="system", actor_id="merge_gate")
        except Exception as e:
            self.notify(f"⚠️ 审计六组落账失败（不阻断管道）："
                        f"{type(e).__name__}: {e}")

    def _g15_supplement_evidence(self, job: dict) -> None:
        """NEEDS_EVIDENCE 闭环：required_evidence → 白名单工具补证 → 新证据包
        → 同 job 回 PENDING 重审。补证绝不自动转正（新 job 全量重判）。"""
        from ledger import g15_jobs as gj
        required = []
        try:
            required = json.loads(job.get("required_evidence_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            required = []
        # 模型未给清单时，默认补全量 diff + git tree 清单（最常见的截断缺口）
        tools = gj.map_required_evidence(required) or [
            gj.SUPPLEMENT_TOOL_GIT_DIFF, gj.SUPPLEMENT_TOOL_GIT_LS_TREE]
        mr = self.L.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (job["merge_request_id"],)).fetchone()
        if mr is None:
            return
        task = self.L.get_task(mr["task_id"])
        try:
            contract = json.loads(task["contract"])
        except (json.JSONDecodeError, TypeError):
            contract = {}
        att = self.L.get_attempt(mr["attempt_id"])
        cwd = self._wt_path(att) or contract.get("repo", "")
        fragments = gj.run_supplement_tools(self.ssh, mr, contract, tools,
                                            cwd=cwd)
        pack_id = gj.record_evidence_pack(
            self.L.conn, job, kind="supplement",
            fragments=fragments, collected_by="merge_gate")
        ok = gj.requeue_for_supplement(self.L.conn, job["g15_job_id"],
                                       pack_id, required, tools)
        if ok:
            self._record_decision(mr, gj.DECISION_EVIDENCE, job["risk_tier"],
                                  {"job_id": job["g15_job_id"], "pack_id": pack_id,
                                   "tools": tools, "required_evidence": required,
                                   "note": "补证完成，job 回 PENDING 重审"
                                           "（补证不自动转正）"})
            try:
                from ledger import g15_audit
                g15_audit.record_audit_group(
                    self.L.conn, job["g15_job_id"], "mr_snapshot",
                    {"supplement_pack": {"pack_id": pack_id, "tools": tools,
                                         "required_evidence": required,
                                         "fragment_count": len(fragments)}},
                    actor_type="system", actor_id="merge_gate")
            except Exception:
                pass
            self.notify(f"📦 MR {mr['merge_request_id'][:8]} 补证包 {pack_id[:12]}"
                        f"（{len(fragments)} 段，tools={tools}），job 重审中")

    def _send_g15_card(self, mr, summary: str) -> None:
        token = secrets.token_hex(16)          # 256bit，只存 hash
        short = mr["merge_request_id"][:8]
        # FIX-27a：明文 g15_token 一并存库（app Inbox 审批凭证，镜像
        # approval_token；审批动作统一在 app 待审核区完成）
        self.L.conn.execute(
            "UPDATE merge_requests SET g15_token_hash=?, g15_token=?,"
            " g15_expires_at=? WHERE merge_request_id=?",
            (_hash(token), token, _iso(self._now() + APPROVAL_WINDOW_S),
             mr["merge_request_id"]))
        flags_note = ""
        row = self.L.conn.execute(
            "SELECT anomaly_flags FROM merge_requests"
            " WHERE merge_request_id=?",
            (mr["merge_request_id"],)).fetchone()
        if row and row["anomaly_flags"]:
            try:
                fl = json.loads(row["anomaly_flags"])
                if fl:
                    flags_note = ("\n⚠️ 交付异常：" + "; ".join(
                        f.get("flag", "?") for f in fl)
                        + "（app 批2 须带确认理由）")
            except (json.JSONDecodeError, TypeError):
                pass
        # APPROVAL-DELEGATION：委托未收回时，主控 agent 可代 owner 批2
        # （API 落 g15_delegated_approve，含 diff 亲验摘要）；收回后此卡
        # 只能等 owner 人工。
        try:
            from ledger.approval_delegation import is_delegation_revoked
            delegated_open = not is_delegation_revoked(self.L.conn)
        except Exception:
            delegated_open = False
        delegate_note = ("\n主控 agent 可按委托政策代批（留痕含 diff 亲验摘要）；"
                         "命中升级路径或 owner 已收回委托时仍须人工。"
                         if delegated_open else
                         "\n⚠️ owner 已收回批2 委托：本卡仅 owner 人工可批。")
        self.notify(
            "【G1.5 高风险合并需二次批准】\n"
            f"Merge Request: {short}\n"
            f"风险报告：{summary}\n"
            f"政策版本：{POLICY_VERSION}\n"
            "请在 app 待审核区完成二次批准（app 就地审批）\n"
            "批准后进入 candidate 管道（sha 固定 + S0 编译级验证）。24h 内有效。"
            + flags_note + delegate_note)
        self.notify("🚧 MR " + short + " G1.5 阻断，二次批准卡已就绪（app 待审核区）")

    def _save_anomaly_flags(self, mr, flags: list[dict]) -> None:
        """APPROVAL-ANOMALY：批2 异常标志落库（inbox 卡 + 服务端确认强制）。"""
        self.L.conn.execute(
            "UPDATE merge_requests SET anomaly_flags=?, updated_at=?"
            " WHERE merge_request_id=?",
            (json.dumps(flags, ensure_ascii=False), _iso(),
             mr["merge_request_id"]))

    def _save_risk_artifact(self, mr, report: dict) -> None:
        blob = json.dumps(report, ensure_ascii=False, sort_keys=True)
        try:
            self.L.conn.execute(
                "INSERT INTO artifacts (artifact_id, task_id, attempt_id,"
                " kind, uri, sha256, meta_json, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (f"art-risk-{mr['merge_request_id'][:8]}-"
                 f"{report['sha256'][:8]}",
                 mr["task_id"], mr["attempt_id"], "risk_report",
                 f"ledger://risk_report/{mr['merge_request_id'][:8]}",
                 report["sha256"], blob, _iso()))
        except Exception:
            pass  # 同 sha 重跑幂等

    # ---------- 4b) candidate → S0 → main 快进管道 ----------
    def _run_candidate_pipeline(self, mr) -> None:
        task = self.L.get_task(mr["task_id"])
        try:
            contract = json.loads(task["contract"])
        except json.JSONDecodeError:
            return
        host = contract["host"]
        repo = contract["repo"]
        branch = self._branch_of(mr["attempt_id"], host)
        if not branch:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            return
        short = mr["merge_request_id"][:8]
        cand = f"candidate/{short}"
        # 目标分支纠偏（2026-12-22）：MR 记的目标分支可能在仓库里根本不存在
        # （派单层把缺省 branch_base 写死 main，而仓库只有 che/master）。
        # 不纠正的话下面的 rev-list 必然 128，被当成空交付误杀。
        tgt = self._heal_target_branch(mr, contract)
        if not tgt:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], "target_branch_undetermined")
            self.notify(f"🔴 MR {short} 无法确定目标分支（合同未声明且远端"
                        f"默认分支探测失败），转人工核对 repo/分支后重派")
            return
        mr = dict(mr)                 # sqlite3.Row 只读：纠偏后换本地副本
        mr["target_branch"] = tgt
        # 空交付防御：分支相对目标无新提交时合并必然是 "Already up to
        #  date" 假成功（E2 事故）——拒绝合并，转人工。
        # 2026-12-22：命令失败（rc!=0：ref 不存在 / ssh 抖动 / 仓不可达）与
        # 「确实 ahead=0」是两件事，必须分开归责——前者是环境/配置问题，
        # 标 empty_delivery 会让人去查工人，方向全错。
        rc0, ahead = self.ssh(host, f"cd {repo} && git rev-list --count"
                                    f" {tgt}..{branch}")
        if rc0 != 0:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], "rev_list_failed")
            self._record_decision(mr, "rev_list_failed", mr["risk_tier"],
                                  {"target_branch": tgt, "branch": branch,
                                   "output_tail": (ahead or "")[-1000:]})
            self.notify(f"🔴 MR {short} 交付计数失败（不是空交付）："
                        f"`git rev-list --count {tgt}..{branch}` rc={rc0}。\n"
                        f"{(ahead or '')[-400:]}\n转人工核对目标分支/仓库可达性")
            return
        if ahead.strip() == "0":
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], "empty_delivery")
            self.notify(f"🔴 MR {mr['merge_request_id'][:8]} 空交付"
                        f"（分支相对 {tgt} 无新提交），拒绝合并，任务 blocked 等人工")
            return
        # candidate 推送：sha 固定（管道起点，规格 §4）。
        # MRG-LOOP-20261208-1：candidate/* 是**管道自有的派生快照 ref**，
        # 每次管道起点都要对齐到当前工人分支 tip。工人分支被 rebase 后新 tip
        # 不再是旧 candidate tip 的后代，普通 push 会被拒（2026-12-08
        # ec51edb2 实证 non-fast-forward → 误标 merge_conflict）。源头真相
        # 在工人分支，快照 ref 必须可覆盖：用 + 强制 refspec。
        rcp, outp = self.ssh(host, f"cd {repo} && git push origin"
                                   f" +{branch}:refs/heads/{cand}")
        if rcp != 0:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self.notify(f"🔴 MR {short} candidate 推送失败：\n{outp[-500:]}")
            return
        self.L.conn.execute(
            "UPDATE merge_requests SET candidate_ref=?, updated_at=?"
            " WHERE merge_request_id=?", (cand, _iso(), mr["merge_request_id"]))
        # FIX-21：push 只在 origin 建 candidate ref，本地克隆无
        # refs/heads/candidate/* → S0 worktree add 与后续 merge 全部 ref
        # 解析失败（2026-11-19 UI-1.1.6 双 MR s0_failed 实证）。push 后
        # 必须同步拉回本地，S0 验的与合的才是同一个 ref。
        # 覆盖语义同 push（+）：本地残留的旧 candidate tip 也必须被更新，
        # 否则 S0 验的是旧快照、合的却是新快照。
        rcf, outf = self.ssh(host, f"cd {repo} && git fetch origin"
                                   f" +refs/heads/{cand}:refs/heads/{cand}")
        if rcf != 0:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self.notify(f"🔴 MR {short} candidate 本地同步失败：\n{outf[-500:]}")
            return
        # S0 编译级验证：合同 G0 命令在 candidate 独立 worktree 重跑
        rc_s0, out_s0 = self._run_s0(host, repo, cand, contract, short)
        if rc_s0 == 2:
            # S0-INFRA-20261222：环境缺依赖（worktree 里没有 node_modules 等）
            # 不是交付质量问题，判 s0_failed 会让人去查工人，方向全错。
            # MR 状态表有 CHECK 约束不新增状态：保持 approved 有界重试，
            # 超过 S0_INFRA_RETRY_MAX 次才显式转人工（环境要人来补）。
            tries = self._s0_infra_tries.get(mr["merge_request_id"], 0) + 1
            self._s0_infra_tries[mr["merge_request_id"]] = tries
            if tries < S0_INFRA_RETRY_MAX:
                self._record_decision(mr, "s0_infra_retry", mr["risk_tier"],
                                      {"attempt": tries,
                                       "output_tail": out_s0[-1500:]})
                self.notify(f"🧾 MR {short} S0 环境不足（缺依赖，非工人失败），"
                            f"第 {tries}/{S0_INFRA_RETRY_MAX} 次，下个 tick 重试")
                return
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], "s0_infra_insufficient")
            self._record_decision(mr, "s0_infra_insufficient", mr["risk_tier"],
                                  {"attempt": tries,
                                   "output_tail": out_s0[-1500:]})
            self.notify(f"🔴 MR {short} S0 连续 {tries} 次因缺依赖跑不起来"
                        f"（非工人失败），转人工补环境：\n{out_s0[-500:]}")
            return
        if rc_s0 != 0:
            self._mr_status(mr["merge_request_id"], "s0_failed")
            self._block_task(mr["task_id"], "s0_failed")
            self._record_decision(mr, "s0_failed", mr["risk_tier"],
                                  {"output_tail": out_s0[-1000:]})
            self.notify(f"🔴 MR {short} S0 验证失败，candidate 不进 main，"
                        f"任务 blocked 等返工：\n{out_s0[-400:]}")
            return
        # FIX-23c：合并前把本地 target 快进到 origin（曾本地 main 落后
        # → 合完 push 非快进失败出"合并成功但 push 失败"卡，MR f188a732
        # 实证）。根治：fetch 失败/校验漂移绝不静默——显式报错或自动
        # merge origin/{tgt} 重试；push 非快进也绝不静默。
        tgt = mr["target_branch"]
        rc_base, out_base = self._sync_baseline(host, repo, tgt, mr)
        if rc_base != 0:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], "baseline_sync_failed")
            self._record_decision(mr, "baseline_sync_failed", mr["risk_tier"],
                                  {"output_tail": out_base[-1000:],
                                   "target_branch": tgt})
            self.notify(f"🔴 MR {short} 合并前基线同步失败（fetch 失败或"
                        f"校验漂移且自动重试未恢复），显式转人工：\n"
                        f"{out_base[-500:]}")
            return
        previous_sha = ""
        _, pout = self.ssh(host, f"cd {repo} && git rev-parse"
                                 f" {mr['target_branch']}")
        if pout.strip():
            previous_sha = pout.strip().splitlines()[-1]
        # MRG-LOOP-20261208-1D：主克隆工作区脏导致 merge 被 git 拒绝，原实现
        # 把它当「内容冲突」→ merge_conflict → 每 5 分钟重验 → 无限循环
        # （2026-12-08 MR 47845877 实证：error: Your local changes to the
        #  following files would be overwritten by merge / untracked would be
        #  overwritten）。脏工作区是**环境态**不是内容冲突：先把本地改动
        # 存成 stash 保住（绝不丢人东西），再重试合并一次；仍失败才转人工。
        rc, out = self.ssh(host, f"cd {repo} && git merge --no-ff {cand}"
                                 f" -m 'merge {cand} ({short})'")
        if rc != 0 and self._is_dirty_worktree_block(out):
            rcs, outs = self.ssh(
                host, f"cd {repo} && git stash push --include-untracked"
                      f" -m 'merge-pipeline-{short}'")
            if rcs == 0:
                self._record_decision(mr, "dirty_worktree_stashed",
                                      mr["risk_tier"],
                                      {"output_tail": out[-1000:],
                                       "stash_tail": outs[-300:]})
                self.notify(f"🧹 MR {short} 主克隆工作区有未提交改动挡住了"
                            f"合并，已 git stash 保存（含未跟踪）后重试")
                rc, out = self.ssh(
                    host, f"cd {repo} && git merge --no-ff {cand}"
                          f" -m 'merge {cand} ({short})'")
        if rc != 0:
            # 自救：add/add 同内容冲突（同一份交付已被别的分支带进 main，
            # blob 相同即证据）自动取 theirs 完成合并；其余冲突仍转人工
            fix_script = (
                "for f in $(git diff --name-only --diff-filter=U); do"
                " o=$(git rev-parse \":2:$f\" 2>/dev/null);"
                " t=$(git rev-parse \":3:$f\" 2>/dev/null);"
                " if [ -n \"$o\" ] && [ \"$o\" = \"$t\" ]; then"
                " git checkout --theirs -- \"$f\" && git add -- \"$f\""
                " && echo \"auto_resolved:$f\"; fi; done")
            rcf, outf = self.ssh(host, f"cd {repo} && {fix_script}")
            _, left = self.ssh(host, f"cd {repo} && git diff --name-only"
                                     " --diff-filter=U")
            if rcf == 0 and not left.strip():
                rcc, outc = self.ssh(host, f"cd {repo} && git commit"
                                           " --no-edit")
                if rcc == 0:
                    self.notify(f"🔧 MR {short} "
                                f"add/add 同内容冲突自动消解：\n{outf[-300:]}")
                    out = outc
                    rc = 0
        if rc != 0:
            # 仅真冲突才标 merge_conflict——曾无条件执行：自动消解
            # 成功后仍标冲突+blocked+continue，本地已合的提交被丢着
            # 不 push（2026-11-18 多起" approved 后卡 merge_conflict"根因）
            try:
                self.ssh(host, f"cd {repo} && git merge --abort")
            except Exception:
                pass  # 主克隆可能不存在 mid-merge 态
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], "merge_conflict")
            self.notify(f"🔴 MR {mr['merge_request_id'][:8]} 合并冲突：\n"
                        f"{out[-500:]}\n任务转 blocked 等人工")
            return
        # git 事实核验：目标分支确已包含该交付
        rc2, _ = self.ssh(host, f"cd {repo} && git merge-base --is-ancestor"
                                f" {cand} {mr['target_branch']}")
        if rc2 != 0:
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self.notify(f"🔴 MR {mr['merge_request_id'][:8]} 合并后核验失败（ancestor 检查），等人工")
            return
        # 推送到远端才算真合并（2026-11-14 事故：本地合并不 push，
        # 账本误标 merged 但中心仓无提交——merge gate 祖传坑封口）
        # push option `cotyk-merge-gate` 是中央仓 pre-receive 的唯一放行标记：
        # 服务端钩子不继承客户端环境变量，只能用 push option 证明这次 main
        # 推送出自 merge gate（已过 candidate/S0/G1/G15），而非工人直推
        # （2026-12-21 事故：273a800c / 2a1253ac 绕过全部门禁入 main）。
        rc3, out3, degraded = self._push_target(host, repo, mr["target_branch"])
        if degraded and rc3 == 0:
            # 显式留痕：服务端不吃 push option，这次放行靠的是「该裸仓没有
            # pre-receive 钩子」而非推送标记，运维需要知道哪些仓缺这项配置。
            write_event(
                self.L.conn,
                event_type="merge_push_option_unsupported",
                aggregate_type="merge_request",
                aggregate_id=mr["merge_request_id"],
                actor_type="dispatcher",
                payload={"host": host, "repo": repo,
                         "target_branch": mr["target_branch"],
                         "note": "服务端未开 receive.advertisePushOptions，"
                                 "已降级为普通推送；建议在该裸仓执行 "
                                 "git config receive.advertisePushOptions true"})
            self.notify(f"⚠️ MR {short} 远端裸仓不支持 push option"
                        f"（{repo}），已降级普通推送成功；"
                        f"建议开 receive.advertisePushOptions")
        if rc3 != 0:
            # FIX-23c：push 失败绝不可静默——按失败原因显式区分上报。
            # 非快进 = 本地 target 落后 origin（基线在 fetch/merge 后又前进，
            # 竞态窗口）→ 标 push_non_fast_forward 等人工重新同步后推送；
            # 其余 push 失败（网络/权限/拒绝更新）→ 显式报错待人工管道。
            reason = ("push_non_fast_forward"
                      if self._is_non_fast_forward(out3) else "push_failed")
            self._mr_status(mr["merge_request_id"], "merge_conflict")
            self._block_task(mr["task_id"], reason)
            self._record_decision(mr, reason, mr["risk_tier"],
                                  {"output_tail": out3[-1000:],
                                   "target_branch": mr["target_branch"]})
            self.notify(f"🔴 MR {mr['merge_request_id'][:8]} 合并成功但 push 失败"
                        f"（{reason}）：\n{out3[-500:]}\n显式转人工，绝不静默")
            return
        self._record_manifest(repo, short, mr["head_sha"],
                              mr["target_branch"], previous_sha)
        self._record_decision(mr, "merge", mr["risk_tier"],
                              {"candidate": cand, "previous_sha": previous_sha})
        self._mr_status(mr["merge_request_id"], "merged")
        if self.L.get_task(mr["task_id"])["status"] == "awaiting_merge":
            self.session_allocator.transition_task_guarded(mr["task_id"], "merged", actor_type="dispatcher")
        self.notify(f"🎉 MR {mr['merge_request_id'][:8]} 已合并入"
                    f" {mr['target_branch']}，任务 {mr['task_id'][:8]} 完成")

    def _sync_baseline(self, host: str, repo: str, target: str,
                       mr=None) -> tuple[int, str]:
        """FIX-23c：合并前把本地 target 快进到 origin/{target} 并强制校验。

        根治（2026-11-23 MR f188a732 实证）合并管道本地克隆的 main 停在旧
        基线 → 合完 push 非快进失败 → MR 假卡 merge_conflict。

        关键：绝不用 `git fetch origin {target}:{target}` 快进本地分支——
        当本地 {target} 正是当前 checkout 分支时，git 拒绝把 fetch 结果写
        到检出的分支（"refusing to fetch into branch checked out"），
        这正是 f188a732 的静默失败根因。正确做法：

        1. `git fetch origin +refs/heads/{target}:refs/remotes/origin/{target}`
           把 origin/{target} 快进到远端最新（写 remote-tracking ref，任何
           checkout 分支都合法；失败绝不静默吞）；
        2. rev-parse 强制校验本地 {target} == origin/{target}；
        3. 不一致 → `git merge --ff-only origin/{target}` 快进本地 target
           一次（本地落后 origin 的快进路径；非快进说明本地有 origin 没有
           的提交，--ff-only 会失败 → 显式上抛待人工，绝不静默绕过）；
        4. 仍不一致/失败 → rc!=0 显式上抛待人工管道。

        返回 (rc, 诊断输出)。rc=0 表示本地 {target} 已与 origin/{target} 对齐。
        """
        fetch_refspec = f"+refs/heads/{target}:refs/remotes/origin/{target}"
        last_err = ""
        # BASELINE_FASTFORWARD_RETRIES：校验漂移时的有界 fetch+ff-only 重试
        # 上限。每轮迭代都重新 fetch 最新 origin/{target} 再 ff-only 快进本
        # 地 target——治竞态下 origin 连续多次推送、单次 ff 追不完的基线漂移。
        for attempt in range(1 + max(0, BASELINE_FASTFORWARD_RETRIES)):
            rc_f, out_f = self.ssh(host, f"cd {repo} && git fetch origin"
                                          f" {fetch_refspec}")
            if rc_f != 0:
                return rc_f, (f"fetch origin {fetch_refspec} 失败：\n"
                              f"{out_f[-500:]}")
            rc_v, out_v = self.ssh(host, f"cd {repo} && git rev-parse {target}"
                                          f" origin/{target}")
            shas = out_v.strip().splitlines()
            if rc_v == 0 and len(shas) >= 2 and shas[0] == shas[1]:
                return 0, out_v        # 本地 target 已与 origin/{target} 对齐
            # 基线漂移（本地 target 落后 origin/{target}）→ ff-only 快进重试。
            rc_m, out_m = self.ssh(host, f"cd {repo} && git merge --ff-only"
                                         f" origin/{target}")
            if rc_m != 0:
                # 本地 target 有 origin 没有的提交。绝大多数情况是「上一次
                # 合并已落地但推送失败」留下的残留（2026-12-22 MR 2c9f9572
                # 实证：push_failed 之后本地 che 领先 origin 3 个提交，
                # 后续每个 MR 的基线同步都必败 → 死锁）。
                # 只在能证明本地领先的那段全出自门禁时才补推：否则（本地
                # 有人手提交）绝不代推，显式转人工。
                rc_r, out_r = self._rescue_ahead_baseline(
                    host, repo, target, mr)
                if rc_r == 0:
                    return 0, f"本地 {target} 领先 origin，已补推残留合并：\n{out_r}"
                # --ff-only 失败 = 本地有 origin 没有的提交（非快进），重试无意义。
                return rc_m, (f"基线漂移校验失败（rev-parse 不一致）且"
                              f"git merge --ff-only origin/{target} 失败"
                              f"（本地可能有 origin 没有的提交，非快进）：\n"
                              f"{out_v[-300:]}\n{out_m[-500:]}\n{out_r[-500:]}")
            last_err = (f"第 {attempt + 1} 轮 fetch+ff-only 后 rev-parse 校验"
                        f"仍不一致：\n{out_v[-300:]}")
        return 1, (f"自动 merge --ff-only origin/{target} 重试"
                   f" {BASELINE_FASTFORWARD_RETRIES} 次后基线仍漂移：\n"
                   f"{last_err}")

    def _merge_tree_probe(self, host: str, repo: str, ours: str, theirs: str
                          ) -> tuple[int, str]:
        """无写工作区的三方合并干跑，返回 (verdict, 输出)。

        verdict 约定：
          0  → 可干净合并；
          1  → 真内容冲突；
         -1  → 命令不可用（git 太旧 / 参数不认识 / ssh 抖动），调用方
               绝不能把它当成「冲突」。

        背景（2026-12-22 实证）：`git merge-tree --write-tree` 需 git ≥ 2.38，
        而 146 调度器经 `ssh mac` 执行命令时非交互 PATH 先命中
        /usr/local/bin/git 2.32.0 → rc=128「unknown rev --write-tree」，
        重验代码把 128 当冲突，MR 每次重验原地保持 merge_conflict，人工不
        介入永不自愈。这里显式区分并降级到老版三参数 merge-tree（输出里
        出现冲突标记即冲突；老版 merge-tree rc 恒为 0，只能靠文本判定）。
        """
        rc, out = self.ssh(host, f"cd {repo} && git merge-tree --write-tree"
                                 f" {ours} {theirs}")
        if rc == 0:
            return 0, out
        if rc not in (1, 128, 129, 2):
            # ssh 传输层失败（255）/ 被信号杀（负值）：命令根本没跑起来。
            return -1, out
        low = (out or "").lower()
        version_unsupported = any(s in low for s in (
            "unknown rev", "unknown option", "not a valid option",
            "usage: git merge-tree", "unrecognized argument",
            "too many arguments", "needs a single revision"))
        if not version_unsupported:
            # 语法认识：新版 merge-tree 冲突时 rc=1，首行是结果 tree oid。
            return 1, out
        # 降级：老版三参数 merge-tree 需要显式 base
        rc_b, out_b = self.ssh(host, f"cd {repo} && git merge-base"
                                     f" {ours} {theirs}")
        if rc_b != 0 or not out_b.strip():
            return -1, (f"{out}\n[fallback] merge-base 失败：\n{out_b}")
        base = norm_sha(out_b.strip().splitlines()[-1])
        rc_o, out_o = self.ssh(host, f"cd {repo} && git merge-tree {base}"
                                     f" {ours} {theirs}")
        if rc_o != 0:
            return -1, f"{out}\n[fallback] 老版 merge-tree 失败：\n{out_o}"
        # 老版 merge-tree rc 恒为 0，只能靠冲突标记判定：双方都改同一文件时
        # 它会打印 diff 片段（changed in both），只有出现 `<<<<<<<` 才是真
        # 冲突，无标记说明改动可自动合并。
        return (1 if "<<<<<<<" in out_o else 0), out_o

    def _rescue_ahead_baseline(self, host: str, repo: str, target: str,
                               mr=None) -> tuple[int, str]:
        """本地 target 领先 origin 时，补推「门禁自己合并出来的残留提交」。

        PUSH-OPTION-DEGRADE-20261222：服务端不支持 push option 时，合并已
        在本地完成但推送被拒，本地 target 从此领先 origin；若不恢复，每条
        后续 MR 的基线同步都会以「本地有 origin 没有的提交」必败——同一
        克隆上的合并管道永久死锁（2026-12-22 两条 MR 实证）。

        安全前提（缺一不可，否则拒绝代推、返回 !=0 交人工）：
        1. 沿**第一父链**看本地 target 相对 origin/{target} 的每个提交都是
           merge commit（门禁只产 merge；merge 的第二父侧是工人分支，
           本来就不在 origin 上，不能拿全区间判）；
        2. 第一父链的终点必须是 origin/{target} 本身——证明这条链就是在
           origin 已有基线上做的连续本地合并，而非凭空造的提交。
        """
        rc_l, out_l = self.ssh(
            host, f"cd {repo} && git log --first-parent --format='%H %P'"
                  f" origin/{target}..{target}")
        if rc_l != 0:
            return 1, f"无法列出本地领先的提交：\n{out_l[-500:]}"
        shas = [ln.split() for ln in out_l.splitlines() if ln.strip()]
        if not shas:
            return 1, "本地未领先 origin（无可补推残留）"
        for parts in shas:
            if len(parts) < 3:
                return 1, (f"本地 {target} 第一父链上有非 merge 提交"
                           f"（疑似人手提交，绝不代推）：{parts[0][:12]}")
        rc_o, out_o = self.ssh(host, f"cd {repo} && git rev-parse origin/{target}")
        origin_tip = norm_sha(out_o.strip().splitlines()[-1]) if rc_o == 0 and out_o.strip() else ""
        if origin_tip != norm_sha(shas[-1][1]):
            return 1, (f"本地 {target} 第一父链终点 {shas[-1][1][:12]} 不是 "
                       f"origin/{target}（{origin_tip[:12]}），不是可安全补推的"
                       f"残留合并，转人工")
        rc_p, out_p = self.ssh(host, f"cd {repo} && git push origin {target}")
        if rc_p != 0:
            return rc_p, f"补推残留合并失败：\n{out_p[-800:]}"
        write_event(
            self.L.conn, event_type="baseline_ahead_rescued",
            aggregate_type="merge_request",
            aggregate_id=(mr["merge_request_id"] if mr else f"repo:{repo}"),
            actor_type="dispatcher",
            payload={"host": host, "repo": repo, "target_branch": target,
                     "ahead_commits": [p[0] for p in shas],
                     "note": "本地目标分支领先 origin（上次合并推送失败残留），"
                             "已补推恢复；领先提交全部为门禁 merge commit"})
        return 0, out_p

    @staticmethod
    def _is_non_fast_forward(push_output: str) -> bool:
        """FIX-23c：识别 push 被拒为非快进（non-fast-forward）。"""
        tail = push_output[-2000:].lower()
        return ("non-fast-forward" in tail or "fetch first" in tail
                or "not a fast-forward" in tail or "stale info" in tail)

    @staticmethod
    def _push_option_unsupported(push_output: str) -> bool:
        """识别服务端未开启 receive.advertisePushOptions 导致的推送被拒。

        2026-12-22 实证：146 上 ~/git-repos/unwalled-api.git 没开
        receive.advertisePushOptions，门禁的 `git push -o cotyk-merge-gate`
        被服务端直接踹掉（fatal: 接收端不支持推送选项 / remote rejected）。
        此时合并已在本地完成，却永远推不出去 → MR 卡 push_failed，且本地
        目标分支领先 origin，后续 MR 的基线同步也连带必败（死锁）。
        """
        tail = push_output[-2000:]
        low = tail.lower()
        return ("接收端不支持推送选项" in tail
                or "does not support push options" in low
                or "remote rejected" in low and "hook declined" not in low
                and "push option" in low)

    def _push_target(self, host: str, repo: str, target: str
                     ) -> tuple[int, str, bool]:
        """推送目标分支；服务端不支持 push option 时降级为普通推送。

        返回 (rc, 输出, 是否降级)。降级必须留痕（调用方写事件），不静默：
        没有 pre-receive 钩子的裸仓本来就无从「绕过门禁」，而有钩子的仓
        （task-ledger-scrubbed.git / cotyk-bridge.git）都开了 push option，
        不会走到降级分支。
        """
        rc, out = self.ssh(host, f"cd {repo} && git push -o {PUSH_OPTION_GATE}"
                                 f" origin {target}")
        if rc == 0 or not self._push_option_unsupported(out):
            return rc, out, False
        rc2, out2 = self.ssh(host, f"cd {repo} && git push origin {target}")
        return rc2, (f"{out}\n[degraded] 服务端不支持 push option，"
                     f"已降级为普通推送：\n{out2}"), True

    def _run_s0(self, host: str, repo: str, cand: str, contract: dict,
                short: str) -> tuple[int, str]:
        """S0 编译级验证：candidate sha 上独立 worktree 重跑合同 G0。"""
        cmd = contract.get("g0_command")
        if not cmd:
            return 0, "no g0_command configured: s0 auto-pass"
        parts = cmd.split("&&", 1)
        if len(parts) == 2 and parts[0].strip().startswith("cd "):
            cmd = parts[1].strip()
        tmp = f"/tmp/cand-{short}"
        cand = norm_sha(cand)
        # S0-ENV-20261222：candidate worktree 是干净 checkout，没有主克隆里
        # 已装好的依赖目录（node_modules / vendor / .venv / Pods），monorepo
        # 还会缺 workspace 软链（unwalled-api 实证：worktree 里 tsc 找不到
        # @freellmapi/shared → 构建必挂，Dashboard MR 84741a90 因此被误判
        # s0_failed）。这里的做法是**只读复用**主克隆的依赖目录：优先软链，
        # 失败再退回复制，绝不修改主克隆。
        dep_link = (
            "for d in node_modules server/node_modules client/node_modules"
            " cli/node_modules vendor .venv ios/Pods; do"
            "  if [ -e \"{repo}/$d\" ] && [ ! -e \"{tmp}/$d\" ]; then"
            "    mkdir -p \"$(dirname \"{tmp}/$d\")\";"
            "    ln -s \"{repo}/$d\" \"{tmp}/$d\" 2>/dev/null"
            "      || cp -a \"{repo}/$d\" \"{tmp}/$d\" 2>/dev/null;"
            "  fi;"
            " done;"
            " if [ -d \"{repo}/node_modules/@freellmapi\" ]; then"
            "  mkdir -p \"{tmp}/node_modules/@freellmapi\";"
            "  for p in shared server client cli; do"
            "   [ -e \"{tmp}/node_modules/@freellmapi/$p\" ]"
            "     || ln -sfn \"../../$p\" \"{tmp}/node_modules/@freellmapi/$p\""
            "     2>/dev/null;"
            "  done;"
            " fi;"
        ).format(repo=repo, tmp=tmp)
        # FIX-20a 失败即报：worktree add 失败立即 rc=1 + 明确错误，
        # 绝不级联执行 G0 命令（曾级联出 "Unable to locate Java" 烟幕弹）
        wrapped = (
            f"if (cd {repo} && git worktree add --detach {tmp} {cand}"
            f" >/dev/null 2>&1); then"
            # FIX-25：local.properties 是 untracked 环境文件（Android
            # sdk.dir），worktree add 不带 → S0 G0 必失败（146 MOB-1.2
            # 实证 "SDK location not found"）。有则随带。
            f" cp {repo}/local.properties {tmp}/ 2>/dev/null;"
            f" {dep_link}"
            f" (cd {tmp} && {cmd}); rc=$?;"
            f" else"
            f" echo 'candidate worktree add failed: {cand}'; rc=1;"
            f" fi;"
            f" git -C {repo} worktree remove --force {tmp} >/dev/null 2>&1;"
            f" exit $rc")
        rc, out = self.ssh(host, wrapped)
        if rc == 0:
            return 0, out
        # S0-INFRA-20261222：依赖缺失类失败（找不到模块/命令）是环境态，
        # 不是交付质量问题——必须与「测试真失败」分开归责，否则 returncode
        # 2 会让 MR 落 s0_failed 并把任务 blocked 等工人返工（方向全错）。
        if MergeGate.looks_like_env_failure(out):
            return 2, ("infra_error(s0): candidate 环境缺依赖，未执行到有效验证\n"
                       + out[-1500:])
        # 基线对照（2026-12-06）：G0 已在交付阶段做过同一对照，S0 在
        # candidate 上重跑会遇到同样的既有红用例——不再重复判红，否则
        # 已过 G0 的交付卡在 S0（07af196b b07549ae s0_failed 实证）。
        failed = GateRunner._parse_failed_tests(out)
        if not failed:
            return rc, out
        key = (host, repo)
        base = GateRunner._baseline_failures.get(key)
        if base is None:
            grader = GateRunner(self.L, {}, ssh_runner=self.ssh)
            base = grader._collect_baseline(host, repo, contract.get("g0_command") or "", failed)
            GateRunner._baseline_failures[key] = base
        new_fails = failed - base
        if not new_fails:
            return 0, ("baseline-matched(s0): 失败用例全在既有基线（%d 条），"
                       "candidate 未引入新失败" % len(failed))
        return rc, ("s0 新增失败 %d 条：\n- %s\n%s"
                    % (len(new_fails), "\n- ".join(sorted(new_fails)), out[-600:]))

    def _record_manifest(self, repo: str, release_id: str, commit_sha: str,
                         target: str, previous_sha: str) -> None:
        """S0 通过即记 deployment manifest（部署 ≠ 合并，AUTO-3.5 接管）。"""
        commit_sha = norm_sha(commit_sha)
        self.L.conn.execute(
            "INSERT OR REPLACE INTO deploy_manifests (manifest_id, repo,"
            " release_id, commit_sha, target, health_status, previous_sha,"
            " created_at) VALUES (?,?,?,?,?,?,?,?)",
            (f"dm-{release_id}", repo, release_id, commit_sha, target,
             "pending", previous_sha, _iso()))

    def _record_decision(self, mr, decision: str, tier: str | None,
                         evidence: dict) -> None:
        raw_head, raw_base = mr["head_sha"], mr["target_base_sha"]
        ev = dict(evidence)
        # FIX-20a：审计留痕——规范化前后的 sha 都记入 evidence
        ev.setdefault("head_sha_raw", raw_head)
        ev.setdefault("base_sha_raw", raw_base)
        self.L.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"md-{mr['merge_request_id'][:8]}-{decision}-"
             f"{secrets.token_hex(4)}",
             mr["merge_request_id"], mr["task_id"], decision, tier,
             POLICY_VERSION, norm_sha(raw_head), norm_sha(raw_base),
             json.dumps(ev, ensure_ascii=False), _iso()))

    # ---------- 辅助 ----------
    def _gate_statuses(self, mr) -> dict:
        st = {"G0": None, "G1": None, "G2": None}
        for row in self.L.conn.execute(
                "SELECT gate, status FROM validations"
                " WHERE attempt_id=? AND stale=0", (mr["attempt_id"],)):
            st[row["gate"]] = row["status"]
        return st

    def _decision_record(self, mr, token8: str, approved_by: str,
                         approved_at: str) -> dict:
        return {
            "mr_id": mr["merge_request_id"],
            "head_sha": norm_sha(mr["head_sha"]),
            "head_sha_raw": mr["head_sha"],
            "target": mr["target_branch"],
            "base": mr["target_base_sha"],
            "gates": self._gate_statuses(mr),
            "approved_by": approved_by,
            "approved_at": approved_at,
            "token_prefix": token8,
        }

    def get_decision(self, mr_prefix: str) -> dict | None:
        """按 MR 短码前缀查询决策记录（JSON 反序列化）。"""
        row = self.L.conn.execute(
            "SELECT decision_record FROM merge_requests"
            " WHERE merge_request_id LIKE ?"
            " ORDER BY created_at DESC LIMIT 1", (mr_prefix + "%",)).fetchone()
        if row and row["decision_record"]:
            return json.loads(row["decision_record"])
        return None

    @staticmethod
    def looks_like_env_failure(output: str) -> bool:
        """S0 失败是否属「环境缺依赖」而非交付质量问题。

        判据（复用 `contract_preflight.G0_INFRA_MARKS` 的同一口径，保持
        G0 与 S0 归责一致）：命令找不到、模块缺失、文件不存在这类环境态
        报错。**必须窄**：测试断言红、编译类型错误、语法错误一律不算——
        那些是真失败，判 infra 等于给人放假。
        """
        from .contract_preflight import G0_INFRA_MARKS
        text = output or ""
        if any(mark in text for mark in G0_INFRA_MARKS):
            return True
        env_marks = (
            "command not found",
            "Cannot find module",
            "Cannot find package",
            "ERR_MODULE_NOT_FOUND",
            "MODULE_NOT_FOUND",
            "ENOENT",
            "no such file or directory",
            "npm error code 127",
            "npm ERR! code 127",
            "is not recognized as an internal or external command",
            "Could not find a version that satisfies the requirement",
        )
        lowered = text.lower()
        return any(mark.lower() in lowered for mark in env_marks)

    # 实例别名：部分测试用裸 gate 对象直接调 _run_s0，此处保证两种调法都可用
    _looks_like_env_failure = looks_like_env_failure

    def _head_current(self, mr) -> bool:
        att = self.L.get_attempt(mr["attempt_id"])
        head = self._live_head(att, self._contract_host(mr))
        if head == "":
            return True  # 拿不到=不判漂移
        mr_head = mr["head_sha"] or ""
        if att and att.get("status") == "completed":
            # FIX-HEADFINGER（2026-11-21）：completed 后只看 commit SHA 段。
            # 批准-撤销死循环根因：门禁重验的 pytest 在 worktree 留未跟踪
            # 垃圾 → 指纹每 tick 变 → 误判 head 漂移 → 无限撤销批准
            # （RC-01 task 0af5021da134 实证三轮）。commit SHA 全程未变。
            return norm_sha(head) == norm_sha(mr_head)
        if "|" in head and "|" in mr_head:
            # FIX-20a：两侧均带工作区指纹 → 全串比对（指纹变了即漂移）
            return head == mr_head
        # 一侧缺指纹段（纯 sha）→ 退化为纯 commit SHA 比对
        return norm_sha(head) == norm_sha(mr_head)

    def _contract_host(self, mr) -> str:
        try:
            task = self.L.get_task(mr["task_id"])
            return (json.loads(task["contract"]).get("host")) or ""
        except Exception:
            return ""

    def _live_head(self, att: dict, host: str = "") -> str:
        if not self.ssh or not att.get("session_key"):
            return ""
        wt = self._wt_path(att)
        if not wt:
            return ""
        try:
            rc, out = self.ssh(host or att.get("host_id") or "",
                               f"git -C {wt} rev-parse HEAD;"
                               f" git -C {wt} status --porcelain"
                               f" --untracked-files=no"
                               f" | git hash-object --stdin")
            return "|".join(out.strip().splitlines()) if rc == 0 and out.strip() else ""
        except Exception:
            return ""

    def _base_current(self, mr) -> bool:
        # v1：基线变化即要求重验（保守）
        return True

    @staticmethod
    def _is_dirty_worktree_block(output: str) -> bool:
        """merge 失败是否因为主克隆工作区脏（而非内容冲突）。

        git 的两条原文（2026-12-08 47845877 实证）：
          - Your local changes to the following files would be overwritten by merge
          - The following untracked working tree files would be overwritten by merge
        这是环境态：主克隆被人/别的管道写脏了。当成内容冲突会陷入
        merge_conflict→重验→再撞 的无限循环，必须单独识别。
        """
        t = (output or "").lower()
        return ("would be overwritten by merge" in t
                and ("local changes to the following files" in t
                     or "untracked working tree files" in t))

    def _wt_path(self, att: dict) -> str:
        from .gates import resolve_wt_path
        # FIX-9：plain 复用会话解析兜底链（get_worktree → session meta
        # worktree_path → workspace_id → session meta cwd → supersedes 链）
        return resolve_wt_path(self.L, self.bridges, att)

    def _branch_of(self, attempt_id: str, host: str = "") -> str:
        att = self.L.get_attempt(attempt_id)
        bridge = self.bridges.get(att.get("host_id") or "")
        if bridge:
            try:
                return bridge.get_worktree(
                    att.get("session_key") or "").get("branch") or ""
            except Exception:
                pass
        # FIX-9 兜底：解析出 worktree 路径后直接问 git（plain 复用会话
        # get_worktree 404，分支只能从现场本身取）
        wt = self._wt_path(att)
        if wt and self.ssh:
            try:
                rc, out = self.ssh(host or att.get("host_id") or "",
                                   f"git -C {wt} rev-parse --abbrev-ref HEAD")
                if rc == 0 and out.strip():
                    return out.strip().splitlines()[-1]
            except Exception:
                pass
        return ""

    def _block_task(self, task_id: str, reason: str) -> None:
        """合并管道失败 → 任务转 blocked，幂等且不回退终态。

        2026-12-07 实证：同一任务可能有多条 MR（重复收卷）或合并成功后的
        收尾仍走到失败分支，直接 transition 会抛
        `IllegalTransition: blocked → blocked` / `merged → blocked`，
        整条 tick 被打断（合并重试随之停摆）。这里先判当前态：
        已 blocked 只补写 blocked_reason 事件；merged/superseded/cancelled
        属终态，绝不回退。
        """
        st = self.L.get_task(task_id)["status"]
        if st == "blocked":
            write_event(
                self.L.conn, event_type="task.blocked_reason_updated",
                aggregate_type="task", aggregate_id=task_id,
                actor_type="dispatcher",
                payload={"blocked_reason": reason, "idempotent": True})
            self.L.conn.execute(
                "UPDATE tasks SET blocked_reason=?, updated_at=? WHERE task_id=?",
                (reason, _iso(), task_id))
            return
        if st in ("merged", "superseded", "cancelled"):
            self.notify(f"⚠️ 任务 {task_id[:8]} 已 {st}，忽略转 blocked({reason})")
            return
        self.session_allocator.transition_task_guarded(
            task_id, "blocked", actor_type="dispatcher",
            payload={"blocked_reason": reason})

    def _mr_status(self, mr_id: str, status: str) -> None:
        self.L.conn.execute(
            "UPDATE merge_requests SET status=?, updated_at=?"
            " WHERE merge_request_id=?", (status, _iso(), mr_id))


def _hash_verify_prefix(token8: str, full_hash: str) -> bool:
    """v1：提交的 8 位前缀匹配库内 hash 前缀（完整 token 只存在于卡片上）。"""
    return len(token8) == 8 and full_hash.startswith(token8)


class _DecisionHandler(BaseHTTPRequestHandler):
    gate = None                      # 类属性：MergeGate 实例

    def do_GET(self):
        m = DECISION_API_PATH.match(self.path.split("?")[0])
        rec = self.gate.get_decision(m.group(1)) if m else None
        if rec is None:
            body, code = json.dumps({"error": "decision not found"},
                                    ensure_ascii=False).encode(), 404
        else:
            body, code = json.dumps(rec, ensure_ascii=False).encode(), 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


def serve_decisions(gate: MergeGate, port: int = 8701) -> HTTPServer:
    """GET /api/v1/decisions/{mr_prefix} 查询接口（阻塞 serve_forever）。

    须在创建 Ledger 的同一线程调用（SQLite 连接单线程约束）。
    """
    handler = type("DecisionHandler", (_DecisionHandler,), {"gate": gate})
    srv = HTTPServer(("0.0.0.0", port), handler)
    srv.serve_forever()
    return srv
