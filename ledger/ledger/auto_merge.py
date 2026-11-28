"""AUTO-4 全自动化第 4 阶段：Shadow Mode → canary 自动合并基建。

规格（docs/autonomy-v1.0-spec.md §4/§9 AUTO-4 + STD-CANARY 放量单）：
- Shadow Mode：merge gate 对 canary_tiers 内 tier 的 open MR 计算
  "若自动批会怎样"的影子决策（merge_decisions.decision='shadow_decision'，
  evidence 带 would_auto_merge 与各门结果），只记账不发卡不合并；
- canary：开关 auto_merge.canary_enabled（默认关，runtime config）；
  开启后 tier ∈ canary_tiers 且 G0/G1/G1.5/S0 全过且 blocked=0 的 MR
  自动合并（每 repo 同时最多 1 个在途、每日上限 5 个，计数持久化按
  北京时间日切）；合并后 post-merge 检查（合同 g0 在主干重跑）失败 →
  自动 revert + notify + 关闸（自动关闸记审计，对 canary 内所有 tier
  一视同仁——STD-CANARY 后含 standard）；
- 放量门禁：shadow 满 20 单（would_auto_merge=true）且零"影子决策事后
  被证明错"（s0_failed/merge_conflict/canary_revert）才允许开 canary；
- STD-CANARY：canary_tiers（runtime config，默认 "low"，逗号分隔）把
  自动合并 tier 从 {low} 扩到 {low, standard}；standard 仅当 G1.5 报告
  blocking=false 且无 hits 才自动，blocking=true 或有 hits 仍走人工；
  扩/收 tiers 记审计（canary_tiers_changed），critical/high 永不进
  canary_tiers（永远人工，set_canary_tiers 显式拒绝）；
- 红线：critical/high 永远人工，g15 二次审批不旁路，开关默认关。

diff 采集复用 change_risk.collect_diff_via_ssh（在 worker worktree 采集，
FIX-13b：主克隆未必可达 head）。
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone

from .change_risk import POLICY_VERSION, analyze, collect_diff_via_ssh

SHADOW_TARGET = 20                 # 放量门禁：影子观察样本量
CANARY_DAILY_LIMIT = 5             # 每 repo 每日自动合并上限
CANARY_CONCURRENT_LIMIT = 1        # 每 repo 同时在途自动合并上限
BJT = timezone(timedelta(hours=8))  # 日切/展示统一东八区

# STD-CANARY：canary 允许自动合并的 tier 上限（critical/high 永远人工，
# 不进入 canary_tiers 合法值域；顺序即规范化展示顺序）
CANARY_ALLOWED_TIERS = ("low", "standard")

# 影子决策事后被证明错的特征：验收管道/合并失败或 canary 被回滚
WRONG_SIGNAL_DECISIONS = ("s0_failed", "merge_conflict", "canary_revert")
WRONG_SIGNAL_MR_STATUS = ("s0_failed", "merge_conflict")

def _iso(dt=None) -> str:
    """UTC ISO（存储格式，与账本其余一致；展示层转北京时间）。"""
    return (dt or datetime.now(timezone.utc)).isoformat()


def _iso_bjt(dt) -> str:
    return dt.astimezone(BJT).isoformat()


def _bj_day() -> str:
    """北京时间日切（计数键）。"""
    return datetime.now(BJT).date().isoformat()


def ensure_auto_merge_schema(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auto_merge_config (
          key        TEXT PRIMARY KEY,
          value      TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          updated_by TEXT NOT NULL
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auto_merge_audit (
          audit_id   TEXT PRIMARY KEY,
          action     TEXT NOT NULL,
          actor      TEXT NOT NULL,
          detail     TEXT NOT NULL DEFAULT '{}',
          created_at TEXT NOT NULL
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS canary_daily_counters (
          repo         TEXT NOT NULL,
          day          TEXT NOT NULL,
          merged_count INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (repo, day)
        )""")
    conn.execute("INSERT OR IGNORE INTO auto_merge_config"
                 " (key, value, updated_at, updated_by)"
                 " VALUES ('canary_enabled', '0', ?, 'schema_default')",
                 (_iso(),))
    conn.execute("INSERT OR IGNORE INTO auto_merge_config"
                 " (key, value, updated_at, updated_by)"
                 " VALUES ('canary_tiers', 'low', ?, 'schema_default')",
                 (_iso(),))


def get_config(conn, key: str, default: str = "") -> str:
    ensure_auto_merge_schema(conn)
    row = conn.execute("SELECT value FROM auto_merge_config WHERE key=?",
                       (key,)).fetchone()
    return row["value"] if row else default


def record_audit(conn, action: str, actor: str, detail: dict) -> None:
    ensure_auto_merge_schema(conn)
    conn.execute(
        "INSERT INTO auto_merge_audit (audit_id, action, actor, detail,"
        " created_at) VALUES (?,?,?,?,?)",
        (f"ama-{secrets.token_hex(6)}", action, actor,
         json.dumps(detail, ensure_ascii=False, sort_keys=True), _iso()))


def set_config(conn, key: str, value: str, actor: str) -> None:
    ensure_auto_merge_schema(conn)
    conn.execute(
        "INSERT INTO auto_merge_config (key, value, updated_at, updated_by)"
        " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        " updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (key, value, _iso(), actor))


# ---------- STD-CANARY：canary_tiers 配置（tier 放量范围） ----------
def get_canary_tiers(conn) -> list[str]:
    """当前 canary 覆盖的 tier 列表（规范化序，非法值静默剔除）。

    容错取向 fail-closed：解析结果为空（配置缺失/全非法）回落 ["low"]，
    绝不因配置写坏把 standard 乃至更宽 tier 悄悄放进自动通道。
    """
    ensure_auto_merge_schema(conn)
    raw = get_config(conn, "canary_tiers", "low")
    tiers = [t for t in (s.strip().lower() for s in raw.split(","))
             if t in CANARY_ALLOWED_TIERS]
    seen: list[str] = []
    for t in CANARY_ALLOWED_TIERS:
        if t in tiers and t not in seen:
            seen.append(t)
    return seen or ["low"]


def set_canary_tiers(conn, tiers: str, actor: str,
                     notify=None) -> tuple[bool, str]:
    """改 canary 覆盖的 tier 集合（如 "low" → "low,standard"，回滚反之）。

    合法值域仅 CANARY_ALLOWED_TIERS（low/standard）——critical/high 永远
    人工，显式拒绝写入；一切变更（含拒绝）记审计。返回值同 set_canary。
    """
    ensure_auto_merge_schema(conn)
    requested = [t for t in (s.strip().lower() for s in (tiers or "").split(","))
                 if t]
    invalid = [t for t in requested if t not in CANARY_ALLOWED_TIERS]
    if invalid or not requested:
        detail = {"requested": tiers or "", "invalid": invalid,
                  "allowed": list(CANARY_ALLOWED_TIERS)}
        record_audit(conn, "canary_tiers_rejected", actor, detail)
        msg = ("🚫 canary_tiers 拒绝写入：仅允许 "
               + "/".join(CANARY_ALLOWED_TIERS)
               + f"（收到 '{tiers or ''}'；critical/high 永远人工）")
        if notify:
            notify(msg)
        return False, msg
    normalized = [t for t in CANARY_ALLOWED_TIERS if t in requested]
    old = get_config(conn, "canary_tiers", "low")
    new = ",".join(normalized)
    set_config(conn, "canary_tiers", new, actor)
    record_audit(conn, "canary_tiers_changed", actor,
                 {"old": old, "new": new})
    msg = f"✅ canary_tiers：{old} → {new}"
    if notify:
        notify(msg)
    return True, msg


def shadow_gate_status(conn) -> dict:
    """放量门禁判定：影子样本量 + 事后证明错计数。"""
    ensure_auto_merge_schema(conn)
    true_mrs: set[str] = set()
    for r in conn.execute("SELECT merge_request_id, evidence FROM"
                          " merge_decisions WHERE decision='shadow_decision'"):
        try:
            if json.loads(r["evidence"] or "{}").get("would_auto_merge"):
                true_mrs.add(r["merge_request_id"])
        except json.JSONDecodeError:
            continue
    wrong: set[str] = set()
    for mr_id in true_mrs:
        mr = conn.execute("SELECT status FROM merge_requests WHERE"
                          " merge_request_id=?", (mr_id,)).fetchone()
        if mr and mr["status"] in WRONG_SIGNAL_MR_STATUS:
            wrong.add(mr_id)
            continue
        for r in conn.execute("SELECT decision FROM merge_decisions WHERE"
                              " merge_request_id=?", (mr_id,)):
            if r["decision"] in WRONG_SIGNAL_DECISIONS:
                wrong.add(mr_id)
                break
    return {
        "shadow_target": SHADOW_TARGET,
        "shadow_true_count": len(true_mrs),
        "wrong_count": len(wrong),
        "eligible": len(true_mrs) >= SHADOW_TARGET and not wrong,
    }


def set_canary(conn, enabled: bool, actor: str,
               notify=None, force: bool = False) -> tuple[bool, str]:
    """开/关 canary 开关。开启受放量门禁约束；一切变更记审计。

    force 由 API 的 owner/admin.ops 鉴权通道传入，用于绕过开启门禁；审计动作
    明确区别于正常开启，canary 的 low-tier 合并红线不受此参数影响。
    """
    ensure_auto_merge_schema(conn)
    st = shadow_gate_status(conn) if enabled else None
    if enabled and not force:
        if not st["eligible"]:
            detail = {"reason": "shadow_gate_not_met", **st}
            record_audit(conn, "canary_enable_rejected", actor, detail)
            msg = (f"🚫 canary 开启被拒：shadow 未达标"
                   f"（{st['shadow_true_count']}/{st['shadow_target']}"
                   f"，证明错 {st['wrong_count']}）")
            if notify:
                notify(msg)
            return False, msg
    set_config(conn, "canary_enabled", "1" if enabled else "0", actor)
    forced = bool(enabled and force)
    action = ("canary_force_enabled" if forced else
              "canary_enabled" if enabled else "canary_disabled")
    detail = {"forced": True, "shadow_gate_status": st} if forced else {}
    record_audit(conn, action, actor, detail)
    msg = ("⚠️ low canary 已由 owner 强制开启（force）" if forced else
           "✅ low canary 已开启（放量门禁已过）" if enabled
           else "⏸️ low canary 已关闭")
    if notify:
        notify(msg)
    return True, msg


def inbox_auto_merge_cards(conn) -> list[dict]:
    """Owner inbox 卡：shadow 进度（未开 canary 时）+ 近 24h 审计摘要。"""
    cards: list[dict] = []
    try:
        st = shadow_gate_status(conn)
    except Exception:
        return cards
    if st["shadow_true_count"] and get_config(conn, "canary_enabled") != "1":
        cards.append({
            "kind": "shadow_progress", "severity": "low",
            "shadow_true_count": st["shadow_true_count"],
            "shadow_target": st["shadow_target"],
            "wrong_count": st["wrong_count"],
            "eligible": st["eligible"],
            "message": (f"Shadow 观察 {st['shadow_true_count']}/"
                        f"{st['shadow_target']}，证明错 {st['wrong_count']}"
                        f"（放量门禁{'已达标' if st['eligible'] else '未达标'}）"),
        })
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    try:
        # FIX-AUDIT-CARD：门禁拒绝（canary_enable_rejected）属正常拦截流水，不单独发——
        # 每次点开启就刷一张卡进 inbox 是噪音；审计仍在 auto_merge_audit 表可查
        for r in conn.execute(
                "SELECT action, actor, detail, created_at FROM"
                " auto_merge_audit WHERE created_at >= ?"
                " AND action != 'canary_enable_rejected'"
                " ORDER BY created_at DESC LIMIT 10", (day_ago,)):
            cards.append({
                "kind": "auto_merge_audit", "severity": "medium",
                "action": r["action"], "actor": r["actor"],
                "detail": r["detail"],
                "created_at_bjt": _iso_bjt(datetime.fromisoformat(
                    r["created_at"]).astimezone(BJT)),
            })
    except Exception:
        pass
    return cards


class AutoMergeController:
    """挂在 MergeGate 尾部的第 4 阶段控制器（只处理 tier=low）。"""

    def __init__(self, gate):
        self.gate = gate
        self.L = gate.L
        self._report_cache: dict[tuple[str, str], dict] = {}

    # ---------- 主入口 ----------
    def tick(self) -> None:
        conn = self.L.conn
        ensure_auto_merge_schema(conn)
        self._shadow_tick()
        if get_config(conn, "canary_enabled") == "1":
            self._canary_tick()
            self._postprocess()

    # ---------- 采集/评估（对 open MR 只读） ----------
    def _contract_of(self, mr) -> dict:
        task = self.L.get_task(mr["task_id"])
        try:
            return json.loads(task["contract"])
        except (json.JSONDecodeError, TypeError):
            return {}

    def _report_of(self, mr, contract: dict) -> dict:
        """G1.5 只读评估（不改 MR 状态）；采集失败按保守 critical。
        返回完整 risk_report（含 blocking/hits，STD-CANARY 的 standard
        放行判定要用），按 (mr, head_sha) 缓存。"""
        key = (mr["merge_request_id"], mr["head_sha"])
        if key in self._report_cache:
            return self._report_cache[key]
        att = self.L.get_attempt(mr["attempt_id"])
        data = collect_diff_via_ssh(
            self.gate.ssh, contract.get("host", ""), contract.get("repo", ""),
            mr["target_base_sha"], mr["head_sha"],
            cwd=self.gate._wt_path(att) if att else "")
        if data is None:
            report = {"tier": "critical", "blocking": True, "hits": [],
                      "passed": [], "error": "diff collection failed"}
        else:
            report = analyze(data["files"], data["diff_text"],
                             data["binary_sizes"],
                             contract.get("allowed_paths"))
        self._report_cache[key] = report
        return report

    def _tier_of(self, mr, contract: dict) -> str:
        return self._report_of(mr, contract)["tier"]

    def _gate_check(self, mr) -> dict:
        """G0/G1 通过情况 + blocked 计数（非 stale 的 failed/error）。"""
        st = {"G0": False, "G1": False, "blocked": 0}
        for r in self.L.conn.execute(
                "SELECT gate, status FROM validations"
                " WHERE attempt_id=? AND stale=0", (mr["attempt_id"],)):
            if r["status"] in ("failed", "error"):
                st["blocked"] += 1
            elif r["status"] == "passed":
                if r["gate"] in ("G0", "G1"):
                    st[r["gate"]] = True
        task = self.L.get_task(mr["task_id"])
        if task["status"] == "blocked":
            st["blocked"] += 1
        return st

    # ---------- Shadow Mode ----------
    def _shadow_tick(self) -> None:
        conn = self.L.conn
        tiers = get_canary_tiers(conn)
        for mr in conn.execute(
                "SELECT * FROM merge_requests WHERE status='open'").fetchall():
            contract = self._contract_of(mr)
            if not contract:
                continue
            tier = self._tier_of(mr, contract)
            if tier not in tiers:
                continue   # 影子决策只覆盖 canary_tiers（默认 low；扩 tiers
                           # 后 standard 也记账，回填样本饥饿供评估 full auto）
            report = self._report_of(mr, contract)
            checks = self._gate_check(mr)
            would = checks["G0"] and checks["G1"] and checks["blocked"] == 0
            reasons = []
            if not checks["G0"]:
                reasons.append("G0 未过")
            if not checks["G1"]:
                reasons.append("G1 未过")
            if checks["blocked"]:
                reasons.append(f"blocked={checks['blocked']}")
            if tier == "standard" and (report.get("blocking")
                                       or report.get("hits")):
                # 与 canary 判定同口径：standard 有 hits/blocking 不自动，
                # 影子样本必须诚实（供以后评估 full auto 用）
                would = False
                reasons.append("G1.5 未净（blocking/hits）")
            if self._shadow_recorded(mr, mr["head_sha"]):
                continue
            self._record_decision(mr, "shadow_decision", tier, {
                "tier": tier,
                "would_auto_merge": would,
                "reasons": reasons,
                "gates": checks,
                "head_sha": mr["head_sha"],
                "repo": contract.get("repo", ""),
            })
            self.gate.notify(
                f"👁️ MR {mr['merge_request_id'][:8]} 影子决策："
                f"would_auto_merge={'是' if would else '否'}"
                f"{'（' + '；'.join(reasons) + '）' if reasons else ''}")

    def _shadow_recorded(self, mr, head_sha: str) -> bool:
        for r in self.L.conn.execute(
                "SELECT evidence FROM merge_decisions WHERE"
                " merge_request_id=? AND decision='shadow_decision'",
                (mr["merge_request_id"],)):
            try:
                if json.loads(r["evidence"] or "{}").get(
                        "head_sha") == head_sha:
                    return True
            except json.JSONDecodeError:
                continue
        return False

    # ---------- canary（tier ∈ canary_tiers；默认仅 low，STD-CANARY 可扩 standard） ----------
    def _canary_tick(self) -> None:
        conn = self.L.conn
        tiers = get_canary_tiers(conn)
        for mr in conn.execute(
                "SELECT * FROM merge_requests WHERE status='open'").fetchall():
            contract = self._contract_of(mr)
            repo = contract.get("repo", "")
            if not repo:
                continue
            report = self._report_of(mr, contract)
            tier = report["tier"]
            short = mr["merge_request_id"][:8]
            if tier not in tiers:
                # critical/high（或配置外的任何 tier）永远人工；显式通知留痕
                self.gate.notify(f"⏭️ MR {short} tier={tier} 不在 canary_tiers"
                                 f"（{','.join(tiers)}），不进 canary（永远人工）")
                continue
            if tier == "standard" and (report.get("blocking")
                                       or report.get("hits")):
                # STD-CANARY：standard 仅 G1.5 blocking=false 且无 hits 才自动；
                # 否则仍走人工（g15 二次审批链路不被 canary 旁路）
                why = ("blocking=true" if report.get("blocking")
                       else f"hits={len(report['hits'])}")
                self.gate.notify(f"⏭️ MR {short} tier=standard 但 G1.5 {why}，"
                                 "canary 不自动，转人工")
                continue
            checks = self._gate_check(mr)
            if not (checks["G0"] and checks["G1"] and checks["blocked"] == 0):
                continue
            day = _bj_day()
            if self._daily_count(conn, repo, day) >= CANARY_DAILY_LIMIT:
                self.gate.notify(f"🛑 MR {short} 达到"
                                 f" {repo} 今日 canary 上限 {CANARY_DAILY_LIMIT}，"
                                 "转人工")
                continue
            if self._in_flight(conn, repo) >= CANARY_CONCURRENT_LIMIT:
                continue          # 已有在途，下 tick 再看
            conn.execute(
                "UPDATE merge_requests SET status='approved',"
                " approved_by='canary:auto', approved_at=?, updated_at=?"
                " WHERE merge_request_id=?",
                (_iso(), _iso(), mr["merge_request_id"]))
            self._record_decision(mr, "canary_auto_merge", tier, {
                "repo": repo, "head_sha": mr["head_sha"], "day": day,
            })
            mr = conn.execute("SELECT * FROM merge_requests WHERE"
                              " merge_request_id=?",
                              (mr["merge_request_id"],)).fetchone()
            self.gate.notify(f"🐦 MR {short} {tier} canary 自动批准"
                             f"（G0/G1/G1.5 过，blocked=0），进入合并管道")
        self.gate._execute_approved()

    def _daily_count(self, conn, repo: str, day: str) -> int:
        row = conn.execute("SELECT merged_count FROM canary_daily_counters"
                           " WHERE repo=? AND day=?", (repo, day)).fetchone()
        return row["merged_count"] if row else 0

    def _in_flight(self, conn, repo: str) -> int:
        """同 repo 在途自动合并数（approved 中带 canary 决策 + merged 未做
        post-merge 检查的）。"""
        n = 0
        for r in conn.execute(
                "SELECT mr.merge_request_id, mr.status FROM merge_decisions d"
                " JOIN merge_requests mr ON mr.merge_request_id="
                "d.merge_request_id WHERE d.decision='canary_auto_merge'"):
            if r["status"] == "approved":
                n += 1
            elif r["status"] == "merged" and not self._has_decision(
                    r["merge_request_id"], "post_merge_check"):
                n += 1
        return n

    def _has_decision(self, mr_id: str, decision: str) -> bool:
        return self.L.conn.execute(
            "SELECT 1 FROM merge_decisions WHERE merge_request_id=? AND"
            " decision=? LIMIT 1", (mr_id, decision)).fetchone() is not None

    # ---------- post-merge 检查 + 计数 ----------
    def _postprocess(self) -> None:
        conn = self.L.conn
        done = {r["merge_request_id"] for r in conn.execute(
            "SELECT merge_request_id FROM merge_decisions WHERE"
            " decision='post_merge_check'")}
        rows = conn.execute(
            "SELECT mr.* FROM merge_decisions d JOIN merge_requests mr ON"
            " mr.merge_request_id=d.merge_request_id WHERE"
            " d.decision='canary_auto_merge' AND mr.status='merged'").fetchall()
        for mr in rows:
            if mr["merge_request_id"] in done:
                continue
            short = mr["merge_request_id"][:8]
            contract = self._contract_of(mr)
            repo = contract.get("repo", "")
            host = contract.get("host", "")
            # 日计数持久化（北京时间日切）
            day = _bj_day()
            conn.execute(
                "INSERT INTO canary_daily_counters (repo, day, merged_count)"
                " VALUES (?,?,1) ON CONFLICT(repo, day) DO UPDATE SET"
                " merged_count=merged_count+1", (repo, day))
            # post-merge：合同 g0 在主干（target branch）上重跑一次
            rc, out = self.gate._run_s0(host, repo, mr["target_branch"],
                                        contract, short)
            if rc == 0:
                self._record_decision(mr, "post_merge_check",
                                      mr["risk_tier"] or "low",
                                      {"result": "pass", "repo": repo})
                self.gate.notify(f"🕊️ MR {short} post-merge 检查通过"
                                 f"（{repo} 当日 canary 计数 "
                                 f"{self._daily_count(conn, repo, day)}/"
                                 f"{CANARY_DAILY_LIMIT}）")
                continue
            self._record_decision(mr, "post_merge_check",
                                  mr["risk_tier"] or "low",
                                  {"result": "fail", "repo": repo,
                                   "output_tail": out[-1000:]})
            self._revert_and_close(mr, repo, host, out)

    def _revert_and_close(self, mr, repo: str, host: str, out: str) -> None:
        """post-merge 失败：revert 合并 + push + 关闸（审计）。"""
        short = mr["merge_request_id"][:8]
        target = mr["target_branch"]
        _, msha = self.gate.ssh(host, f"cd {repo} && git rev-parse {target}")
        merge_sha = msha.strip().splitlines()[-1] if msha.strip() else ""
        rc_rev, out_rev = self.gate.ssh(
            host, f"cd {repo} && git revert --no-edit -m 1 {merge_sha}")
        pushed = False
        if rc_rev == 0:
            rc_push, _ = self.gate.ssh(host, f"cd {repo} && git push origin"
                                            f" {target}")
            pushed = rc_push == 0
        self._record_decision(mr, "canary_revert", mr["risk_tier"] or "low",
                              {"merge_sha": merge_sha, "reverted": rc_rev == 0,
                               "pushed": pushed,
                               "revert_output_tail": out_rev[-500:]})
        if not (rc_rev == 0 and pushed):
            self.gate.notify(f"🚨 MR {short} post-merge 失败且自动 revert 未完"
                             f"成（reverted rc={rc_rev}，pushed={pushed}），"
                             "需人工处理主干")
        set_canary(self.L.conn, False, "auto:post_merge_failed",
                   notify=self.gate.notify)
        self.gate.notify(f"🔴 MR {short} post-merge 检查失败：主干已自动 revert"
                         f"（pushed={pushed}），canary 已自动关闸。\n{out[-400:]}")

    def _record_decision(self, mr, decision: str, tier: str | None,
                         evidence: dict) -> None:
        self.L.conn.execute(
            "INSERT INTO merge_decisions (decision_id, merge_request_id,"
            " task_id, decision, tier, policy_version, head_sha, base_sha,"
            " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f"md-{mr['merge_request_id'][:8]}-{decision}-"
             f"{secrets.token_hex(4)}",
             mr["merge_request_id"], mr["task_id"], decision, tier,
             POLICY_VERSION, mr["head_sha"], mr["target_base_sha"],
             json.dumps(evidence, ensure_ascii=False), _iso()))
