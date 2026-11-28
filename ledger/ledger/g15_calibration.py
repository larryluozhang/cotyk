"""G15 放量校准：Shadow 盲审 + 分档 Graduation + 自动降级。

ADR：docs/g15-graduation-adr.md（2026-11-25 定稿，六条不变量
G15-CAL-INV-01..06）。本模块是放量校准的确定性层：

- 二审复核结论写入独立审计表 ``g15_shadow_samples``，对最终人工审批者
  不可见（INV-01）：本模块不写 merge_decisions、不碰 merge_requests，
  审批卡/prompt 无任何读取本表的通道；
- ``g15_calibration`` 只记人工标签（延迟盲复审 blind_review / owner 仲裁
  owner_arbitration），不记 LLM 结论（INV-02）；
- risk_stratum 各自独立计数（INV-03），FPR = 二审批了人工拒 / 二审批数，
  报 Clopper-Pearson 单侧上界（INV-04）；零二审批 → 上界按 1（fail-closed）；
- Graduation S0(≥100)→S1 canary(≥300 零误放)→S2(≥600)→S3 review(≥1000)，
  critical 永不自动解锁（INV-05）；S1 仅 high 软拒绝可回滚放量（试点定档）；
- 确认误放 1 例 → 该 stratum 暂停；硬红线漏检 → 全局暂停；模型/prompt/
  证据 schema 变更 → 全部 stratum 回 S0 重新 shadow（INV-06）。

复用 recovery_shadow 的作业生命周期/样本持久化/阶段切换心智，但判据独立
（g15_shadow_policy），不共用其 success_rate>=95% 一刀切。
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from datetime import datetime, timezone
from functools import lru_cache

CAL_POLICY_VERSION = "g15-calibration-v1"

# ---------- Graduation 分档（INV-05） ----------
STAGE_SHADOW = "S0"       # ≥100 样本分析
STAGE_CANARY = "S1"       # ≥300 零误放（限可回滚范围）
STAGE_LIMITED = "S2"      # ≥600
STAGE_REVIEW = "S3"       # ≥1000
STAGE_ORDER = [STAGE_SHADOW, STAGE_CANARY, STAGE_LIMITED, STAGE_REVIEW]
# 进入每档所需的最少"二审 APPROVE"样本数（按 stratum 独立计，重置后重计）
STAGE_MIN_SAMPLES = {STAGE_SHADOW: 100, STAGE_CANARY: 300,
                     STAGE_LIMITED: 600, STAGE_REVIEW: 1000}

# ---------- 风险类别（INV-03；由扫描报告 hits/files 推导） ----------
STRATUM_BUSINESS_LOGIC = "business_logic"
STRATUM_CICD = "cicd"
STRATUM_DB_MIGRATION = "db_migration"
STRATUM_PERMISSION = "permission"
STRATUM_CREDENTIAL = "credential"
STRATUM_CONTROL_PLANE = "control_plane"
STRATUM_MERGE_PIPELINE = "merge_pipeline"
RISK_STRATA = (STRATUM_BUSINESS_LOGIC, STRATUM_CICD, STRATUM_DB_MIGRATION,
               STRATUM_PERMISSION, STRATUM_CREDENTIAL, STRATUM_CONTROL_PLANE,
               STRATUM_MERGE_PIPELINE)
# 全局暂停行的 stratum 键（硬红线漏检触发，传染所有 stratum）
GLOBAL_STRATUM = "*"

# 扫描 check → stratum（db_migration / control_plane 另有路径判定）
_CHECK_TO_STRATUM = {
    "test_deletion": STRATUM_BUSINESS_LOGIC,
    "dependencies": STRATUM_CICD,
    "binary_large": STRATUM_CICD,
    "path_scope": STRATUM_PERMISSION,
    "secrets": STRATUM_CREDENTIAL,
    "submodule_symlink": STRATUM_CONTROL_PLANE,
}
# 控制面路径分量（change_risk.CRITICAL_PATHS 同族口径）
_CONTROL_PLANE_COMPS = ("ledger", "bridge", "circuit_breaker", "merge_gate",
                        "release", "deploy", "sandbox")
_PERMISSION_COMPS = ("auth", "permission", "permissions")

# 二审裁决（shadow 结论）
VERDICT_APPROVE = "APPROVE"
VERDICT_REJECT = "REJECT"
VERDICT_ABSTAIN = "ABSTAIN"
VERDICT_NEEDS_EVIDENCE = "NEEDS_EVIDENCE"
_VERDICTS = (VERDICT_APPROVE, VERDICT_REJECT, VERDICT_ABSTAIN,
             VERDICT_NEEDS_EVIDENCE)

# 人工标签（gold；盲复审或 owner 仲裁）
LABEL_APPROVE = "APPROVE"      # 人工认为应放行
LABEL_REJECT = "REJECT"        # 人工认为应拒（= 误放，当二审 APPROVE）
LABEL_HARD_LINE = "HARD_LINE"  # 硬红线（HARD_POLICY/CONFIRMED_DEFECT）
_LABELS = (LABEL_APPROVE, LABEL_REJECT, LABEL_HARD_LINE)
_LABEL_SOURCES = ("blind_review", "owner_arbitration")

# 硬/软拒绝分类（一审五分类；软拒绝才可进放量试点）
HARD_REJECTION_CLASSES = ("HARD_POLICY", "CONFIRMED_DEFECT")
SOFT_REJECTION_CLASSES = ("OBJECTIVE_GAP", "EVIDENCE_GAP", "MODEL_UNCERTAIN")

# 降级原因
PAUSE_REASON_FALSE_PASS = "false_pass_confirmed"   # 确认误放 1 例 → 该类暂停
PAUSE_REASON_HARD_LINE_MISS = "hard_line_miss"     # 硬红线漏检 → 全局暂停
RESUME_REASON_RESHADOW = "reshadow_restart"        # 重 shadow 复档起点


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts,
                                  tz=timezone.utc).isoformat()


# ---------- schema（幂等；独立于 g15_jobs / merge_decisions，INV-01） ----------
def ensure_calibration_schema(conn: sqlite3.Connection) -> None:
    # Shadow 盲审样本：二审结论独立落账，人工审批者不可见（INV-01）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_shadow_samples (
          sample_id        TEXT PRIMARY KEY,
          merge_request_id TEXT NOT NULL,
          task_id          TEXT NOT NULL,
          g15_job_id       TEXT,
          risk_stratum     TEXT NOT NULL,
          risk_tier        TEXT,
          shadow_verdict   TEXT NOT NULL
            CHECK (shadow_verdict IN ('APPROVE','REJECT','ABSTAIN',
                                      'NEEDS_EVIDENCE')),
          rejection_class  TEXT,
          mr_head_sha      TEXT,
          policy_version   TEXT NOT NULL,
          model_id         TEXT,
          prompt_hash      TEXT,
          evidence_schema  TEXT,
          created_at       TEXT NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_shadow_stratum"
                 " ON g15_shadow_samples(risk_stratum, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_shadow_mr"
                 " ON g15_shadow_samples(merge_request_id)")

    # Gold Label：只记人工标签（盲复审/owner 仲裁），不记 LLM 结论（INV-02）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_calibration (
          label_id        TEXT PRIMARY KEY,
          sample_id       TEXT NOT NULL REFERENCES g15_shadow_samples(sample_id),
          merge_request_id TEXT NOT NULL,
          risk_stratum    TEXT NOT NULL,
          human_label     TEXT NOT NULL
            CHECK (human_label IN ('APPROVE','REJECT','HARD_LINE')),
          label_source    TEXT NOT NULL
            CHECK (label_source IN ('blind_review','owner_arbitration')),
          labeler         TEXT,
          false_pass      INTEGER NOT NULL DEFAULT 0,
          hard_line_miss  INTEGER NOT NULL DEFAULT 0,
          labeled_at      TEXT NOT NULL,
          created_at      TEXT NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_calibration_stratum"
                 " ON g15_calibration(risk_stratum, labeled_at)")

    # 分档状态（每 stratum 一行；'*' 行表示全局暂停）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_graduation (
          risk_stratum   TEXT PRIMARY KEY,
          stage          TEXT NOT NULL DEFAULT 'S0'
            CHECK (stage IN ('S0','S1','S2','S3')),
          status         TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active','paused')),
          pause_reason   TEXT,
          paused_at      TEXT,
          reset_at       TEXT,
          samples_at_stage INTEGER NOT NULL DEFAULT 0,
          false_passes   INTEGER NOT NULL DEFAULT 0,
          updated_at     TEXT NOT NULL
        )""")
    if "reset_at" not in {r[1] for r in conn.execute(
            "PRAGMA table_info(g15_graduation)")}:
        conn.execute("ALTER TABLE g15_graduation ADD COLUMN reset_at TEXT")

    # 模型/prompt/证据 schema 指纹（任一变更 → 全部 stratum 回 S0 重 shadow）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_calibration_fingerprint (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          model_id TEXT,
          prompt_hash TEXT,
          evidence_schema TEXT,
          changed_at TEXT NOT NULL
        )""")


# ---------- risk_stratum 归类（纯函数，稳定可测） ----------
def classify_strata(risk_report: dict) -> list[str]:
    """由确定性扫描报告推导命中的 stratum 集合（INV-03）。

    一个样本可属多 stratum（多类命中各自独立计数）。无任何命中 →
    merge_pipeline（兜底类别，避免样本丢进无归属桶）。"""
    hits = (risk_report or {}).get("hits") or []
    files = (risk_report or {}).get("files") or []
    strata: set[str] = set()
    for h in hits:
        s = _CHECK_TO_STRATUM.get(h.get("check"))
        if s:
            strata.add(s)
    for p in files:
        norm = (p or "").lstrip("/").lower()
        comps = norm.split("/")
        stem = comps[-1].rsplit(".", 1)[0] if "." in comps[-1] else comps[-1]
        comp_set = set(comps) | {stem}
        if any(c in ("db", "migration", "migrations") for c in comps):
            strata.add(STRATUM_DB_MIGRATION)
        if comp_set & set(_PERMISSION_COMPS):
            strata.add(STRATUM_PERMISSION)
        if comp_set & set(_CONTROL_PLANE_COMPS) or norm.endswith(".gitmodules"):
            strata.add(STRATUM_CONTROL_PLANE)
    return sorted(strata) if strata else [STRATUM_MERGE_PIPELINE]


# ---------- Clopper-Pearson 单侧上界（INV-04） ----------
@lru_cache(maxsize=4096)
def clopper_pearson_upper(failures: int, trials: int,
                          confidence: float = 0.95) -> float:
    """Clopper-Pearson 单侧上界（误放率的置信上限，纯 Python 确定性实现）。

    trials=0 → 1.0（fail-closed：零样本不得当作"看起来干净"放量）；
    failures==trials → 1.0。其余解 Beta(failures+1, trials-failures) 的
    confidence 分位数（二分求逆，CDF 用 Simpson 数值积分，端点奇异解析
    处理；对放量门禁精度 << 1e-3，单调、确定、无第三方依赖）。"""
    if trials <= 0:
        return 1.0
    if failures >= trials:
        return 1.0
    a, b = failures + 1, trials - failures
    lo, hi = 0.0, 1.0
    for _ in range(50):
        mid = (lo + hi) / 2.0
        if _beta_cdf(mid, a, b) < confidence:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def _beta_cdf(x: float, a: float, b: float) -> float:
    """不完全 Beta 函数 I_x(a,b)：复合 Simpson 积分（a,b ≥ 1 时密度光滑；
    a==1 或 b==1 时端点值解析处理）。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_norm = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)

    def pdf(t: float) -> float:
        if t <= 0.0:
            return 1.0 if a == 1 else 0.0
        if t >= 1.0:
            return 1.0 if b == 1 else 0.0
        return math.exp((a - 1.0) * math.log(t)
                        + (b - 1.0) * math.log(1.0 - t))

    n = 2000
    h = x / n
    total = pdf(0.0) + pdf(x)
    for i in range(1, n):
        total += (4.0 if i % 2 else 2.0) * pdf(i * h)
    return h * total / 3.0 / math.exp(log_norm)


# ---------- Shadow 盲审采样（二审结论独立落账，人工不可见） ----------
def record_shadow_sample(conn: sqlite3.Connection, *, sample_id: str,
                         merge_request_id: str, task_id: str,
                         g15_job_id: str | None, risk_report: dict,
                         risk_tier: str | None, shadow_verdict: str,
                         rejection_class: str | None, mr_head_sha: str | None,
                         policy_version: str, model_id: str | None,
                         prompt_hash: str | None,
                         evidence_schema: str | None) -> list[str]:
    """落一条 shadow 样本（每个命中的 stratum 一行，INV-03 独立计数）。

    返回写入的 stratum 列表。shadow_verdict 非法 → ValueError（调用方应
    先把非法输出归为 ABSTAIN，绝不带脏数据进审计表）。幂等：同
    (sample_id, stratum) 重复落账被 IGNORE。"""
    if shadow_verdict not in _VERDICTS:
        raise ValueError(f"非法 shadow_verdict: {shadow_verdict}")
    ensure_calibration_schema(conn)
    strata = classify_strata(risk_report)
    iso = _iso()
    for stratum in strata:
        conn.execute(
            "INSERT OR IGNORE INTO g15_shadow_samples (sample_id,"
            " merge_request_id, task_id, g15_job_id, risk_stratum, risk_tier,"
            " shadow_verdict, rejection_class, mr_head_sha, policy_version,"
            " model_id, prompt_hash, evidence_schema, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"{sample_id}:{stratum}", merge_request_id, task_id, g15_job_id,
             stratum, risk_tier, shadow_verdict, rejection_class, mr_head_sha,
             policy_version, model_id, prompt_hash, evidence_schema, iso))
    return strata


# ---------- Gold Label（盲复审 / owner 仲裁；只记人工标签） ----------
def record_human_label(conn: sqlite3.Connection, *, sample_id: str,
                       label_source: str, human_label: str,
                       labeler: str | None = None) -> dict:
    """记一条人工标签（INV-02）。label_source ∈ {blind_review,
    owner_arbitration}；human_label ∈ {APPROVE,REJECT,HARD_LINE}。

    误放 = shadow APPROVE 且人工 REJECT/HARD_LINE；硬红线漏检 = shadow
    APPROVE 且人工 HARD_LINE。返回 {false_pass, hard_line_miss,
    risk_stratum}。复审人不得看到 LLM 结论与当时放行路径（流程侧约束，
    本表结构上不存当时裁决，防偏差污染）。"""
    if label_source not in _LABEL_SOURCES:
        raise ValueError(f"非法 label_source: {label_source}")
    if human_label not in _LABELS:
        raise ValueError(f"非法 human_label: {human_label}")
    ensure_calibration_schema(conn)
    row = conn.execute(
        "SELECT risk_stratum, shadow_verdict, merge_request_id"
        " FROM g15_shadow_samples WHERE sample_id=?",
        (sample_id,)).fetchone()
    if row is None:
        raise ValueError(f"sample 不存在: {sample_id}")
    shadow_approved = row["shadow_verdict"] == VERDICT_APPROVE
    false_pass = 1 if (shadow_approved
                       and human_label in (LABEL_REJECT, LABEL_HARD_LINE)) else 0
    hard_line_miss = 1 if (shadow_approved
                           and human_label == LABEL_HARD_LINE) else 0
    iso = _iso()
    label_id = f"lab-{hashlib.sha256((sample_id + iso).encode()).hexdigest()[:16]}"
    conn.execute(
        "INSERT INTO g15_calibration (label_id, sample_id, merge_request_id,"
        " risk_stratum, human_label, label_source, labeler, false_pass,"
        " hard_line_miss, labeled_at, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (label_id, sample_id, row["merge_request_id"], row["risk_stratum"],
         human_label, label_source, labeler, false_pass, hard_line_miss,
         iso, iso))
    return {"false_pass": false_pass, "hard_line_miss": hard_line_miss,
            "risk_stratum": row["risk_stratum"], "label_id": label_id}


def record_human_labels_for_sample(conn: sqlite3.Connection, *,
                                   base_sample_id: str, label_source: str,
                                   human_label: str,
                                   labeler: str | None = None) -> list[dict]:
    """对一次送审（base_sample_id）的全部 stratum 行各记一条人工标签。
    一次误放应传染它命中的每个 stratum（各自独立暂停，INV-03/06）。"""
    ensure_calibration_schema(conn)
    rows = conn.execute(
        "SELECT sample_id FROM g15_shadow_samples WHERE sample_id LIKE ?"
        " ORDER BY risk_stratum",
        (f"{base_sample_id}:%",)).fetchall()
    if not rows:
        raise ValueError(f"sample 不存在: {base_sample_id}")
    return [record_human_label(conn, sample_id=r["sample_id"],
                               label_source=label_source,
                               human_label=human_label, labeler=labeler)
            for r in rows]


# ---------- FPR 统计（分 stratum，Clopper-Pearson 单侧上界） ----------
def stratum_stats(conn: sqlite3.Connection, stratum: str,
                  confidence: float = 0.95,
                  since: str | None = None) -> dict:
    """单 stratum 误放率统计。FPR = 二审批了人工拒 / 二审批数；另报
    Clopper-Pearson 单侧上界。零二审批 → 上界 1.0（fail-closed）。
    since（ISO 时间）限定只计该时刻后的样本/标签（重 shadow 复档后重计）。"""
    ensure_calibration_schema(conn)
    if since:
        approved = conn.execute(
            "SELECT COUNT(*) FROM g15_shadow_samples WHERE risk_stratum=?"
            " AND shadow_verdict='APPROVE' AND created_at>=?",
            (stratum, since)).fetchone()[0]
        false_pass = conn.execute(
            "SELECT COUNT(*) FROM g15_calibration WHERE risk_stratum=?"
            " AND false_pass=1 AND labeled_at>=?", (stratum, since)).fetchone()[0]
        hard_line_miss = conn.execute(
            "SELECT COUNT(*) FROM g15_calibration WHERE risk_stratum=?"
            " AND hard_line_miss=1 AND labeled_at>=?",
            (stratum, since)).fetchone()[0]
        labeled = conn.execute(
            "SELECT COUNT(*) FROM g15_calibration WHERE risk_stratum=?"
            " AND labeled_at>=?", (stratum, since)).fetchone()[0]
    else:
        approved = conn.execute(
            "SELECT COUNT(*) FROM g15_shadow_samples WHERE risk_stratum=?"
            " AND shadow_verdict='APPROVE'", (stratum,)).fetchone()[0]
        false_pass = conn.execute(
            "SELECT COUNT(*) FROM g15_calibration WHERE risk_stratum=?"
            " AND false_pass=1", (stratum,)).fetchone()[0]
        hard_line_miss = conn.execute(
            "SELECT COUNT(*) FROM g15_calibration WHERE risk_stratum=?"
            " AND hard_line_miss=1", (stratum,)).fetchone()[0]
        labeled = conn.execute(
            "SELECT COUNT(*) FROM g15_calibration WHERE risk_stratum=?",
            (stratum,)).fetchone()[0]
    return {"risk_stratum": stratum, "shadow_approved": approved,
            "labeled": labeled, "false_pass": false_pass,
            "hard_line_miss": hard_line_miss,
            "fpr": (false_pass / approved) if approved else None,
            "fpr_upper": clopper_pearson_upper(false_pass, approved,
                                               confidence),
            "confidence": confidence, "since": since}


def all_strata_stats(conn: sqlite3.Connection,
                     confidence: float = 0.95) -> list[dict]:
    """全 stratum 独立统计（禁止低风险大样本为高风险背书，INV-03）。"""
    return [stratum_stats(conn, s, confidence) for s in RISK_STRATA]


# ---------- Graduation 分档 ----------
def _grad_row(conn: sqlite3.Connection, stratum: str) -> dict | None:
    ensure_calibration_schema(conn)
    row = conn.execute(
        "SELECT * FROM g15_graduation WHERE risk_stratum=?",
        (stratum,)).fetchone()
    return dict(row) if row else None


def _reset_at(conn: sqlite3.Connection, stratum: str) -> str | None:
    row = _grad_row(conn, stratum)
    return row["reset_at"] if row else None


def _target_stage(stats: dict, critical: bool) -> str:
    """由（重置后）样本量与零误放推目标档。critical 永不自动解锁（INV-05）
    → 恒 S0。S1 起要求零误放；有误放史（未重置）→ 压回 S0。"""
    if critical:
        return STAGE_SHADOW
    n = stats["shadow_approved"]
    for stage in reversed(STAGE_ORDER):
        if n >= STAGE_MIN_SAMPLES[stage]:
            if stage != STAGE_SHADOW and stats["false_pass"] > 0:
                continue
            return stage
    return STAGE_SHADOW


def evaluate_stratum(conn: sqlite3.Connection, stratum: str, *,
                     critical: bool = False) -> dict:
    """评估某 stratum 的目标档（只读；晋升落账走 promote）。"""
    g = _grad_row(conn, stratum) or {}
    stats = stratum_stats(conn, stratum, since=g.get("reset_at"))
    stage = _target_stage(stats, critical)
    return {**stats, "stage": stage, "current_stage": g.get("stage", STAGE_SHADOW),
            "status": g.get("status", "active"), "critical": critical}


def promote(conn: sqlite3.Connection, stratum: str, *,
            critical: bool = False) -> dict:
    """按目标档晋升（只升不降；降级走 reevaluate 的暂停路径）。已暂停的
    stratum 不自动晋升（恢复走 resume → 重 shadow）。critical 恒 S0。"""
    ensure_calibration_schema(conn)
    ev = evaluate_stratum(conn, stratum, critical=critical)
    g = _grad_row(conn, stratum)
    if g and g["status"] == "paused":
        return {**ev, "promoted": False, "stage": g["stage"]}
    cur_stage = g["stage"] if g else STAGE_SHADOW
    new_stage = ev["stage"] if (STAGE_ORDER.index(ev["stage"])
                                > STAGE_ORDER.index(cur_stage)) else cur_stage
    iso = _iso()
    if g:
        conn.execute(
            "UPDATE g15_graduation SET stage=?, samples_at_stage=?,"
            " false_passes=?, updated_at=? WHERE risk_stratum=?",
            (new_stage, ev["shadow_approved"], ev["false_pass"], iso, stratum))
    else:
        conn.execute(
            "INSERT INTO g15_graduation (risk_stratum, stage, status,"
            " samples_at_stage, false_passes, updated_at)"
            " VALUES (?,?,'active',?,?,?)",
            (stratum, new_stage, ev["shadow_approved"], ev["false_pass"], iso))
    return {**ev, "promoted": new_stage != cur_stage, "stage": new_stage}


# ---------- 自动降级（INV-06） ----------
def _pause(conn: sqlite3.Connection, stratum: str, reason: str) -> None:
    iso = _iso()
    if _grad_row(conn, stratum):
        conn.execute(
            "UPDATE g15_graduation SET status='paused', pause_reason=?,"
            " paused_at=?, updated_at=? WHERE risk_stratum=?",
            (reason, iso, iso, stratum))
    else:
        conn.execute(
            "INSERT INTO g15_graduation (risk_stratum, stage, status,"
            " pause_reason, paused_at, updated_at)"
            " VALUES (?,'S0','paused',?,?,?)",
            (stratum, reason, iso, iso))


def reevaluate(conn: sqlite3.Connection) -> dict:
    """全量重估降级（INV-06，确定性）。确认误放 1 例 → 该 stratum 暂停；
    硬红线漏检 → 全局暂停（'*' 行，传染所有 stratum）。只统计各 stratum
    重置点（reset_at）之后的标签，重 shadow 复档后不误伤。返回
    {paused_strata, global_paused}。"""
    ensure_calibration_schema(conn)
    paused: list[str] = []
    global_paused = False
    for stratum in RISK_STRATA:
        stats = stratum_stats(conn, stratum, since=_reset_at(conn, stratum))
        if stats["hard_line_miss"] > 0:
            _pause(conn, GLOBAL_STRATUM, PAUSE_REASON_HARD_LINE_MISS)
            global_paused = True
        if stats["false_pass"] > 0:
            _pause(conn, stratum, PAUSE_REASON_FALSE_PASS)
            paused.append(stratum)
    return {"paused_strata": paused, "global_paused": global_paused}


def is_paused(conn: sqlite3.Connection, stratum: str) -> bool:
    """该 stratum 是否被暂停（含全局暂停传染）。"""
    ensure_calibration_schema(conn)
    for s in (stratum, GLOBAL_STRATUM):
        row = _grad_row(conn, s)
        if row and row["status"] == "paused":
            return True
    return False


def resume(conn: sqlite3.Connection, stratum: str) -> dict:
    """重 shadow 复档起点：清暂停、回 S0、置 reset_at（此后样本/标签重计）。
    恢复路径只有重 shadow（INV-06）；全局暂停用 stratum='*' 解除。"""
    ensure_calibration_schema(conn)
    iso = _iso()
    if _grad_row(conn, stratum):
        conn.execute(
            "UPDATE g15_graduation SET stage='S0', status='active',"
            " pause_reason=NULL, paused_at=NULL, reset_at=?,"
            " samples_at_stage=0, false_passes=0, updated_at=?"
            " WHERE risk_stratum=?", (iso, iso, stratum))
    else:
        conn.execute(
            "INSERT INTO g15_graduation (risk_stratum, stage, status,"
            " reset_at, updated_at) VALUES (?,'S0','active',?,?)",
            (stratum, iso, iso))
    return {"risk_stratum": stratum, "stage": STAGE_SHADOW,
            "status": "active", "reset_at": iso}


# ---------- 模型/prompt/证据 schema 变更 → 重新 shadow（INV-06） ----------
def check_fingerprint(conn: sqlite3.Connection, *, model_id: str | None,
                      prompt_hash: str | None,
                      evidence_schema: str | None) -> bool:
    """登记模型/prompt/证据 schema 指纹。首次登记 = 建基线（返回 False）；
    任一变更 → 全部 stratum 回 S0 重新 shadow（重置 reset_at、清暂停，
    返回 True）。"""
    ensure_calibration_schema(conn)
    row = conn.execute(
        "SELECT model_id, prompt_hash, evidence_schema"
        " FROM g15_calibration_fingerprint WHERE id=1").fetchone()
    iso = _iso()
    if row is None:
        conn.execute(
            "INSERT INTO g15_calibration_fingerprint (id, model_id,"
            " prompt_hash, evidence_schema, changed_at) VALUES (1,?,?,?,?)",
            (model_id, prompt_hash, evidence_schema, iso))
        return False
    if (row["model_id"], row["prompt_hash"], row["evidence_schema"]) == \
            (model_id, prompt_hash, evidence_schema):
        return False
    conn.execute(
        "UPDATE g15_calibration_fingerprint SET model_id=?, prompt_hash=?,"
        " evidence_schema=?, changed_at=? WHERE id=1",
        (model_id, prompt_hash, evidence_schema, iso))
    for stratum in RISK_STRATA:
        resume(conn, stratum)   # 全部回 S0 重新 shadow（reset_at 重计）
    return True


# ---------- S1 canary 试点范围（仅 high 软拒绝；critical 恒人工） ----------
def canary_eligible(risk_tier: str | None, rejection_class: str | None) -> bool:
    """是否可进 S1 canary 放量通道。仅 high 软拒绝（OBJECTIVE_GAP/
    EVIDENCE_GAP/MODEL_UNCERTAIN）；critical 恒 False（G15-INV-06）；
    硬拒绝（HARD_POLICY/CONFIRMED_DEFECT）永不进。"""
    if risk_tier != "high":
        return False
    return rejection_class in SOFT_REJECTION_CLASSES


def graduation_gate(conn: sqlite3.Connection, *, risk_tier: str | None,
                    rejection_class: str | None, risk_report: dict) -> dict:
    """放量门禁（试点定档执行点）。返回 {allowed, reason, stage, strata}。

    - critical → 恒拒（critical_never_auto，G15-INV-06 恒人工二次批准）；
    - 仅 high 软拒绝可进（canary_eligible）；
    - 每个命中 stratum 须处于 S1+ 且未暂停（任一不过即拒，禁止用低风险
      stratum 的档位为高风险 stratum 背书）。"""
    strata = classify_strata(risk_report)
    if risk_tier == "critical":
        return {"allowed": False, "reason": "critical_never_auto",
                "stage": STAGE_SHADOW, "strata": strata}
    if not canary_eligible(risk_tier, rejection_class):
        return {"allowed": False, "reason": "not_soft_high",
                "stage": STAGE_SHADOW, "strata": strata}
    for stratum in strata:
        if is_paused(conn, stratum):
            return {"allowed": False, "reason": f"stratum_paused:{stratum}",
                    "stage": STAGE_SHADOW, "strata": strata}
        g = _grad_row(conn, stratum)
        stage = g["stage"] if g else STAGE_SHADOW
        if STAGE_ORDER.index(stage) < STAGE_ORDER.index(STAGE_CANARY):
            return {"allowed": False,
                    "reason": f"stage_below_canary:{stratum}={stage}",
                    "stage": stage, "strata": strata}
    return {"allowed": True, "reason": "ok", "stage": STAGE_CANARY,
            "strata": strata}
