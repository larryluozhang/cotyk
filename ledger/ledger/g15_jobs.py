"""G15 v2：异步二审 job（表/状态机/委托授权门/证据覆盖核验）。

ADR：docs/g15-v2-adr.md（2026-11-25 ChatGPT 评审定稿，六条不变量
G15-INV-01..06）。本模块是确定性层：

- merge_gate.tick 只做【入队（enqueue）】与【收结果（collect_jobs）】，
  绝不同步调 LLM（tick 停摆病史，FIX-TICK-HB 只观测不根治）；
- G15 Worker（ledger/g15_worker.py）独立进程写 llm_* 列并落终态；
  LLM 结论=最终裁决的只有"转人工"这一条路是免授权的（INV-01）；
- 委托自动批准必须过 EligibilityChecker 全条件矩阵（INV-02）；
- 二审不得覆盖硬阻断/异常标记（INV-03）；
- 结果绑定 (mr_head_sha, diff_hash, objective_hash, risk_scan_hash,
  g15_job_id, delegation_epoch, policy_version)，收结果全量重验，
  epoch 任一变化 → stale 拒收（INV-04）；
- worker 只写 g15_jobs 与不可变 merge_decisions，不碰 MR 状态/合并
  （INV-05）；critical 恒人工（INV-06）。

契约持久化列与状态机评审定稿："【交付协议 codex】单测：epoch 失效/
超时语义/覆盖检查/授权门全条件矩阵"，本文件+test_g15_jobs.py 落该合同。

NEEDS_EVIDENCE 闭环（本任务新增）：二审输出 required_evidence 清单 →
merge_gate 收结果时经白名单工具（SUPPLEMENT_TOOLS，禁模型自定义任意命令）
补证 → 新证据包落 g15_evidence_packs（hash 绑定 job 七元组）→ 同一 job
回 PENDING 重新审查。补证绝不自动转正：新 job 全量重跑 LLM 复核 +
EligibilityChecker 全条件矩阵。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone

from .sha_norm import norm_sha

# ---------- 状态机（ADR 定稿；DELEGATED_APPROVED 与 MERGED 分离） ----------
JOB_PENDING = "PENDING"
JOB_REVIEWING = "REVIEWING"
JOB_ELIGIBILITY = "ELIGIBILITY_CHECK"
JOB_NEED_EVIDENCE = "NEEDS_EVIDENCE"          # 终态：证据覆盖不全，重采后自动重审
JOB_REJECTED = "REJECTED"                     # 终态：stale/幂等让位，拒收结果
JOB_ABSTAIN = "ABSTAIN"                       # 终态：LLM fail-closed/软超时（保持 blocked）
JOB_TIMEOUT = "REVIEW_TIMEOUT"                # 终态：硬期限到期（保持 blocked，不判拒不判批）
JOB_DELEGATED = "DELEGATED_APPROVED"          # 终态：授权门全过 → 与人工批2 同效
JOB_HUMAN = "HUMAN_REQUIRED"                  # 终态：其余一切（LLM REJECT/critical/门槛不过）

TERMINAL_STATUSES = (JOB_NEED_EVIDENCE, JOB_REJECTED, JOB_ABSTAIN,
                     JOB_TIMEOUT, JOB_DELEGATED, JOB_HUMAN)
ACTIVE_STATUSES = (JOB_PENDING, JOB_REVIEWING, JOB_ELIGIBILITY)

DECISION_JOB = "g15_llm_review"               # job 审计决策（INV-01 结论落账）
DECISION_STALE = "g15_stale_rejected"         # stale 拒收审计决策
DECISION_DELEGATED = "g15_delegated_approve"  # 委托批准决策（同 ADR）
DECISION_HUMAN = "g15_human_required"         # 转人工审计决策
DECISION_EVIDENCE = "g15_evidence_supplement"  # 补证执行审计决策

G15_POLICY_VERSION = "g15-v2-adr/1.0"

# 租约/期限/幂等
# FIX-G15-DEADLINE：原软超时 25s / 硬期限 60s 与 RecoveryLLMRouter 自身
# timeout_s（默认 120s）打架——网关稍慢就必然被判「迟到结论不可信」作废成
# ABSTAIN，一次网络抖动被永久升级成人工干预。二审要读全量 diff（可达
# 80KB），必须给足时间：软超时 90s / 硬期限 180s（> router timeout 120s，
# 留出重试余量）。这两个值只是缺省，可按 job 覆盖。
LEASE_S = 300
SOFT_TIMEOUT_S = 90
HARD_DEADLINE_S = 180
DEFAULT_LEASE_S = LEASE_S

# 二审模型：必须与一审不同（红线——不能让同一个模型自己核自己）。
# 一审用 auto:check（见 merge_gate._g15_llm_review），二审固定走 review01。
# review01 被限流/冷却时按 SECOND_PASS_FALLBACK 继续找**另一个**模型；
# 部署侧可用 RECOVERY_LLM_LADDER 覆盖，但 second_pass_ladder() 会强制把
# 一审模型从梯队里剔除，任何覆盖都不能让二审退回自审。
SECOND_PASS_MODEL = "auto:review01"
SECOND_PASS_FALLBACK = "auto:review02"

GATE_G2 = "G2"  # 合同显式声明时才会被核查


def _iso(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


def _risk_scan_hash(report: dict) -> str:
    """risk_scan_hash 稳定化：analyze 报告含 generated_at/sha256 等
    每次重算都变的字段，剥掉后 hash 才对"同一扫描"稳定（INV-04 重验）。"""
    stable = {k: v for k, v in (report or {}).items()
              if k not in ("generated_at", "sha256")}
    return _sha(json.dumps(stable, ensure_ascii=False, sort_keys=True))


# ---------- schema（幂等；老库升级走 ALTER 补列 + CREATE TABLE IF NOT EXISTS） ----------
def ensure_g15_jobs_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_jobs (
          g15_job_id      TEXT PRIMARY KEY,
          merge_request_id TEXT NOT NULL,
          task_id         TEXT NOT NULL,
          risk_tier       TEXT,
          status          TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING','REVIEWING','NEEDS_EVIDENCE','REJECTED',
              'ABSTAIN','ELIGIBILITY_CHECK','DELEGATED_APPROVED','HUMAN_REQUIRED',
              'REVIEW_TIMEOUT')),
          mr_head_sha     TEXT NOT NULL,
          diff_hash       TEXT NOT NULL,
          objective_hash  TEXT NOT NULL,
          risk_scan_hash  TEXT NOT NULL,
          policy_version  TEXT NOT NULL,
          delegation_epoch INTEGER NOT NULL DEFAULT 0,
          idempotency_key TEXT UNIQUE,
          enqueued_at     TEXT NOT NULL,
          deadline_at     TEXT,
          leased_by       TEXT,
          leased_until    TEXT,
          soft_timeout_s  INTEGER NOT NULL DEFAULT 25,
          hard_deadline_s INTEGER NOT NULL DEFAULT 60,
          prompt_json     TEXT,
          files_json      TEXT,
          file_list_json  TEXT,
          binary_list_json TEXT,
          review_state_json TEXT,
          evidence_packs_json TEXT,
          llm_verdict     TEXT,
          llm_reason      TEXT,
          llm_model_id    TEXT,
          llm_error       TEXT,
          llm_elapsed_s   REAL,
          llm_soft_timed_out INTEGER NOT NULL DEFAULT 0,
          result_json     TEXT,
          stale_at        TEXT,
          stale_reason    TEXT,
          transitioned_at TEXT,
          created_at      TEXT NOT NULL,
          updated_at      TEXT NOT NULL
        )""")
    # 幂等补列（老库升级）
    for col in ("evidence_packs_json", "rejection_class", "required_evidence_json",
                "second_pass_json"):
        try:
            conn.execute(f"ALTER TABLE g15_jobs ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    # ADR-REALM-v1 M5（ADR-REALM-003 异步消息条款）：job 携带 origin_realm_id
    # ——入队时从当前 Realm Context（库 realm_state 真源）盖戳，worker 执行
    # 时重验（旧 epoch/跨 realm 消息拒执行）。NULL=存量 job（迁移前），按
    # 当前 realm 放行（渐进，不推翻历史）。
    try:
        conn.execute("ALTER TABLE g15_jobs ADD COLUMN origin_realm_id TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE g15_jobs ADD COLUMN origin_realm_epoch INTEGER")
    except sqlite3.OperationalError:
        pass
    # NEEDS_EVIDENCE 闭环证据包（追加式；hash 绑定 job 七元组）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS g15_evidence_packs (
          pack_id        TEXT PRIMARY KEY,
          g15_job_id     TEXT NOT NULL,
          merge_request_id TEXT NOT NULL,
          kind           TEXT NOT NULL,
          content_hash   TEXT NOT NULL,
          content_json   TEXT NOT NULL,
          collected_by   TEXT NOT NULL,
          collected_at   TEXT NOT NULL,
          created_at     TEXT NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_packs_job"
                 " ON g15_evidence_packs(g15_job_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_jobs_mr"
                 " ON g15_jobs(merge_request_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_g15_jobs_status"
                 " ON g15_jobs(status)")


# ---------- 入队（merge_gate tick；幂等，绝不重复送审） ----------
def _idem_key(mr_id: str, head: str, diff_hash: str) -> str:
    return f"{mr_id}:{norm_sha(head)[:12]}:{diff_hash[:12]}"


def _already_covered(conn: sqlite3.Connection, mr_id: str,
                     head: str, diff_hash: str) -> bool:
    """幂等：同一 (mr, head, diff_hash) 已有活动 job 或终态，不再入队。
    head/diff 任一变 → 新证据哈希 → 新 job 自动重审（INV-04 的另一面）。"""
    for st in ACTIVE_STATUSES:
        if conn.execute(
                "SELECT 1 FROM g15_jobs WHERE merge_request_id=? AND status=?"
                " AND mr_head_sha=? AND diff_hash=? LIMIT 1",
                (mr_id, st, norm_sha(head), diff_hash)).fetchone():
            return True
    if conn.execute(
            "SELECT 1 FROM g15_jobs WHERE merge_request_id=? AND status=?"
            " AND mr_head_sha=? AND diff_hash=? LIMIT 1",
            (mr_id, JOB_DELEGATED, norm_sha(head), diff_hash)).fetchone():
        return True
    return False


def enqueue(conn: sqlite3.Connection, mr_id: str, task_id: str, *,
            head_sha: str, diff_text: str, objective: str,
            risk_report: dict, prompt_json: dict, files: list,
            file_list: list, binary_list: list, tier: str,
            policy_version: str,
            hard_deadline_s: int = HARD_DEADLINE_S) -> str | None:
    """入队一个二审 job；被幂等键挡住（重复送审）返回 None。

    FIX-G15-DIFF-PERSIST：原实现把 diff_text 只哈希成 diff_hash 就丢掉，
    worker 侧再也拿不到 diff 正文——二审只能读到一审的结论 JSON，等于让
    第二个模型复读第一个模型的判断（正是红线要防的自证）。现在把送审
    材料（diff 正文 + 文件清单 + objective + tier）完整持久化到
    prompt_json.evidence，worker 据此重建含真实 diff 的复核 prompt。
    """
    ensure_g15_jobs_schema(conn)
    diff_hash = _sha(diff_text or "")
    risk_scan_hash = _risk_scan_hash(risk_report)
    idem = _idem_key(mr_id, head_sha, diff_hash)
    if _already_covered(conn, mr_id, head_sha, diff_hash):
        return None
    now = time.time()
    job_id = f"g15-{secrets.token_hex(8)}"
    owner_epoch = 0
    try:
        from ledger.g15_revoke import current_epoch as _owner_epoch
        owner_epoch = _owner_epoch(conn)
    except Exception:
        owner_epoch = 0
    # 送审材料落库（worker 离线也要能看见真实 diff，不依赖 ssh 重采）
    stored_prompt = dict(prompt_json or {})
    stored_prompt["evidence"] = {
        "diff_text": diff_text or "",
        "files": files or [],
        "file_list": file_list or [],
        "tier": tier,
        "policy_version": policy_version,
    }
    # ADR-REALM-003 异步消息条款：job 携带 origin_realm_id/epoch（入队时
    # 从库 realm_state 真源盖戳，绝不来自消息正文/客户端自报）。
    origin_realm_id, origin_realm_epoch = None, None
    try:
        from ledger import realm as _realm
        origin_realm_id, origin_realm_epoch = _realm.get_realm_state(conn)
    except Exception:
        pass  # 老库无 realm_state：留 NULL，执行端按存量放行
    try:
        conn.execute(
            "INSERT INTO g15_jobs (g15_job_id, merge_request_id, task_id,"
            " risk_tier, status, mr_head_sha, diff_hash, objective_hash,"
            " risk_scan_hash, policy_version, delegation_epoch,"
            " idempotency_key, enqueued_at, deadline_at, soft_timeout_s,"
            " hard_deadline_s, prompt_json, files_json, file_list_json,"
            " binary_list_json, result_json, origin_realm_id,"
            " origin_realm_epoch, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, mr_id, task_id, tier, JOB_PENDING, norm_sha(head_sha),
             diff_hash, _sha(objective or ""), risk_scan_hash, policy_version,
             delegation_epoch(conn), idem, _iso(now),
             _iso(now + hard_deadline_s), SOFT_TIMEOUT_S, hard_deadline_s,
             json.dumps(stored_prompt, ensure_ascii=False),
             json.dumps(files or [], ensure_ascii=False),
             json.dumps(file_list or [], ensure_ascii=False),
             json.dumps(binary_list or [], ensure_ascii=False),
             json.dumps({"owner_revoke_epoch": owner_epoch}),
             origin_realm_id, origin_realm_epoch,
             _iso(now), _iso(now)))
    except sqlite3.IntegrityError:
        return None                       # 并发入队同幂等键：先到先得
    return job_id


# ---------- 租约认领（worker 重入安全；过期租约可接管） ----------
def claim_job(conn: sqlite3.Connection, worker_id: str,
              lease_s: int = DEFAULT_LEASE_S) -> dict | None:
    now = time.time()
    iso_now = _iso(now)
    # 硬期限清扫：到期未完成的 REVIEWING job → REVIEW_TIMEOUT（保持 blocked，
    # 不判拒不判批；merge_gate 侧另有兜底，见 collect_jobs 的 idempotency
    # 让位语义）。
    conn.execute(
        "UPDATE g15_jobs SET status=?, result_json=?, transitioned_at=?,"
        " updated_at=? WHERE status=? AND deadline_at IS NOT NULL"
        " AND deadline_at < ?",
        (JOB_TIMEOUT,
         json.dumps({"note": "hard deadline reached before completion"},
                    ensure_ascii=False),
         iso_now, iso_now, JOB_REVIEWING, iso_now))
    row = conn.execute(
        "SELECT * FROM g15_jobs WHERE status=? AND (deadline_at IS NULL"
        " OR deadline_at >= ?) ORDER BY created_at LIMIT 1",
        (JOB_PENDING, iso_now)).fetchone()
    if row is None:
        return None
    cur = conn.execute(
        "UPDATE g15_jobs SET status=?, leased_by=?, leased_until=?,"
        " updated_at=? WHERE g15_job_id=? AND status=?",
        (JOB_REVIEWING, worker_id, _iso(now + lease_s), iso_now,
         row["g15_job_id"], JOB_PENDING))
    if cur.rowcount != 1:
        return None
    job = dict(row)
    # ADR-REALM-003 异步消息条款（M5）：消费端重验 origin_realm——job 携带
    # 的 origin_realm_id/epoch 与当前 Realm Context 不符（跨 realm 消息/
    # 旧 epoch 残留）即拒执行，标记 REJECTED 终态不烧租约。
    if not verify_job_realm_origin(conn, job):
        _mark_terminal(conn, job, JOB_REJECTED,
                       {"note": "realm fence: origin_realm 与当前 Realm "
                                "Context 不符（跨 realm/旧 epoch 异步消息"
                                "拒执行）", "fenced": True})
        return None
    return job


def verify_job_realm_origin(conn: sqlite3.Connection, job: dict) -> bool:
    """异步 job realm 重验（T6 消费端）：origin_realm_id/epoch 与库
    realm_state 真源比对。NULL（存量 job）放行；不符即拒。"""
    origin_realm = job.get("origin_realm_id")
    if not origin_realm:
        return True  # 存量 job（M5 前入队）：渐进放行，不推翻历史
    try:
        from ledger import realm as _realm
        realm_id, epoch = _realm.get_realm_state(conn)
    except Exception:
        return True  # 无 realm_state 的老库：无法判定，放行（不放大故障）
    if origin_realm != realm_id:
        return False
    origin_epoch = job.get("origin_realm_epoch")
    if origin_epoch is not None and int(origin_epoch) != int(epoch):
        return False
    return True


def record_review(conn: sqlite3.Connection, job_id: str, *,
                  verdict: str | None, reason: str, model_id: str | None,
                  elapsed_s: float | None, error: str | None,
                  soft_timed_out: bool, expected_lease: str | None = None) -> bool:
    """worker 写回 LLM 结论。租约被接管（expected_lease 不符）→ False 拒收。
    终态：APPROVE/REJECT → ELIGIBILITY_CHECK（merge_gate 收）；其余（含
    fail-closed/软超时）→ ABSTAIN。绝不在此处判批/判拒。"""
    row = conn.execute(
        "SELECT leased_by, deadline_at FROM g15_jobs WHERE g15_job_id=?",
        (job_id,)).fetchone()
    if row is None:
        return False
    if expected_lease is not None and row["leased_by"] != expected_lease:
        return False
    iso_now = _iso()
    if row["deadline_at"] and row["deadline_at"] < iso_now:
        conn.execute(
            "UPDATE g15_jobs SET status=?, result_json=?, transitioned_at=?,"
            " updated_at=? WHERE g15_job_id=? AND status=?",
            (JOB_TIMEOUT,
             json.dumps({"note": "hard deadline reached before write-back"},
                        ensure_ascii=False),
             iso_now, iso_now, job_id, JOB_REVIEWING))
        return False
    if verdict in ("APPROVE", "REJECT") and not error and not soft_timed_out:
        status = JOB_ELIGIBILITY
    else:
        status = JOB_ABSTAIN
    conn.execute(
        "UPDATE g15_jobs SET status=?, llm_verdict=?, llm_reason=?,"
        " llm_model_id=?, llm_error=?, llm_elapsed_s=?,"
        " llm_soft_timed_out=?, transitioned_at=?, updated_at=?"
        " WHERE g15_job_id=? AND status=?",
        (status, verdict, (reason or "")[:500], model_id, error, elapsed_s,
         1 if soft_timed_out else 0, iso_now, iso_now, job_id, JOB_REVIEWING))
    return True


# ---------- delegation_epoch（INV-04；owner 撤回/恢复委托即递增） ----------
def delegation_epoch(conn: sqlite3.Connection) -> int:
    """realm 委托事件计数快照：revoke/restore 各计一次 epoch 递增。
    owner 撤回即旧 job 结果 stale（收结果全量重验时拒收）。"""
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type='realm'"
            " AND event_type IN ('approval_delegation.revoked',"
            " 'approval_delegation.restored')").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        return 0                          # 老库无 events 表：默认 epoch 0


def _mark_terminal(conn: sqlite3.Connection, job: dict, status: str,
                   result: dict) -> None:
    iso_now = _iso()
    conn.execute(
        "UPDATE g15_jobs SET status=?, result_json=?, transitioned_at=?,"
        " updated_at=? WHERE g15_job_id=?",
        (status, json.dumps(result, ensure_ascii=False, sort_keys=True),
         iso_now, iso_now, job["g15_job_id"]))


# ---------- 授权门全量重验（INV-04；收结果前置） ----------
def revalidate_job(conn: sqlite3.Connection, job: dict,
                   now: str | None = None, cwd: str = "") -> dict:
    """七元组全量重验 + 硬期限。任一不符 → terminal_stale（stale 拒收）：
    job 终态 REJECTED + g15_stale_rejected 审计决策 + MR 转 NEEDS_EVIDENCE
    语义（下一 tick 按新证据自动重审）。epoch 变化旧审批失效即此函数。"""
    iso_now = now or _iso()
    checks = []
    ok = True

    def check(name: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        checks.append({"check": name, "passed": bool(passed),
                       "detail": detail})
        ok = ok and bool(passed)

    # 0) ADR-REALM-003 异步消息条款（M5）：origin_realm 重验——job 入队
    # 时盖戳的 realm/epoch 与当前 Realm Context 不符即 stale（T6 旧
    # epoch 实例/跨 realm 消息拒收）。
    check("origin_realm", verify_job_realm_origin(conn, job),
          f"origin={job.get('origin_realm_id') or 'legacy'}"
          f"@{job.get('origin_realm_epoch')}")

    mr = conn.execute(
        "SELECT * FROM merge_requests WHERE merge_request_id=?",
        (job["merge_request_id"],)).fetchone()
    if mr is None:
        check("mr_exists", False, "merge_request 不存在")
        return {"ok": False, "reason": "mr_missing", "checks": checks,
                "terminal_stale": True}
    job_id = job["g15_job_id"]
    base = norm_sha(mr["target_base_sha"])
    head = norm_sha(mr["head_sha"])
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                        (job["task_id"],)).fetchone()
    try:
        contract = json.loads((task["contract_json"] if task is not None and
                               "contract_json" in task.keys() else
                               (task["contract"] if task is not None else ""))
                              or "{}")
    except (json.JSONDecodeError, TypeError):
        contract = {}

    # 1) mr_head_sha（现场重算）
    check("mr_head_sha", norm_sha(job["mr_head_sha"]) == head,
          f"job={norm_sha(job['mr_head_sha'])[:12]} mr={head[:12]}")
    # 2) diff_hash + 4) risk_scan_hash：现场按**入队同一条采集链**重采
    # G15-DIFF-CANON（2026-12-10 实证，MR 8557eb5b）：原实现现场跑裸
    # `git diff` 取全文算 diff_hash，又用空 binary_sizes 重跑 analyze 算
    # risk_scan_hash——而入队时两者分别来自 change_risk.collect_full_diff()
    # 的产物（排除二进制/锁文件 + 80KB 截断）与带真实 binary_sizes 的
    # analyze。三处口径互不相等，于是**每一个** high/critical 二审 job 收
    # 结果时都判 stale_binding 拒收。现在整条链与入队同源：同一
    # collect_diff_via_ssh、同一 analyze 入参。
    ssh_fn = globals().get("_SSH_FN")
    if ssh_fn is None:
        check("diff_hash", False,
              "ssh 通道未注入（configure_ssh 缺失）：无法核验交付证据")
        check("risk_scan_hash", False, "ssh 通道未注入")
        return {"ok": False, "reason": "ssh_channel_missing", "checks": checks,
                "terminal_stale": True}
    from ledger.change_risk import collect_diff_via_ssh
    data = collect_diff_via_ssh(ssh_fn, contract.get("host", ""),
                                contract.get("repo", ""), base, head,
                                cwd=cwd or "")
    if data is None:
        check("diff_hash", False, "交付证据采集失败")
        check("risk_scan_hash", False, "交付证据采集失败")
        return {"ok": False, "reason": "collect_failed", "checks": checks,
                "terminal_stale": True}
    live_diff = data.get("full_diff") or ""
    meta = data.get("full_diff_meta") or {}
    check("diff_hash", "error" not in meta and job["diff_hash"] == _sha(live_diff),
          f"excluded={meta.get('excluded', 0)}"
          if "error" not in meta else str(meta.get("error")))
    # 3) objective_hash（任务标题 + 合同 objective）
    objective = (((task["title"] if task else "") or "") + " "
                 + (contract.get("objective") or ""))
    check("objective_hash", job["objective_hash"] == _sha(objective))
    # 4) risk_scan_hash（现场确定性重扫，入参口径与 _run_g15 一致）
    try:
        from ledger.change_risk import analyze
        live_report = analyze(data.get("files") or [], data.get("diff_text") or "",
                              data.get("binary_sizes") or {},
                              contract.get("allowed_paths"))
    except Exception:
        live_report = None
    if live_report is None:
        check("risk_scan_hash", False, "risk rescan unavailable")
    else:
        check("risk_scan_hash",
              job["risk_scan_hash"] == _risk_scan_hash(live_report),
              f"job_tier={job['risk_tier']} live_tier={live_report['tier']}")
        if job["risk_tier"] != live_report["tier"]:
            checks[-1]["detail"] += " tier_drift"
    # 5) owner 三档撤回 epoch（g15_revoke_state.epoch；撤回即递增 →
    # 在途 job 结果失效；入队时快照在 result_json.owner_revoke_epoch）
    try:
        from ledger.g15_revoke import current_epoch as _owner_epoch
        oe = _owner_epoch(conn)
        recorded = None
        try:
            recorded = json.loads(job.get("result_json") or "{}") \
                .get("owner_revoke_epoch")
        except (json.JSONDecodeError, TypeError):
            recorded = None
        check("owner_revoke_epoch",
              recorded is None or int(recorded) == oe,
              f"job={recorded} live={oe}")
    except Exception:
        check("owner_revoke_epoch", True)     # 老库无撤回表：不因版本假 stale
    # 6) delegation_epoch（撤回/恢复即递增）
    check("delegation_epoch", job["delegation_epoch"] == delegation_epoch(conn),
          f"job={job['delegation_epoch']} live={delegation_epoch(conn)}")
    # 6) policy_version
    # FIX-G15-POLICY-VERSION：job 入队时存的是 G15 自己的政策版本
    # （merge_gate 传 g15_jobs.G15_POLICY_VERSION），这里却拿 change_risk
    # 的扫描器版本（g1.5-v1.0）比对——两个常量永远不等，导致**每一条**
    # job 收结果时都被判 stale_binding 拒收，二审机制整条失效。
    # 语义上要防的是「G15 政策变了，旧结论不再可信」，故必须比 G15 版本。
    check("policy_version", job["policy_version"] == G15_POLICY_VERSION,
          f"job={job['policy_version']} live={G15_POLICY_VERSION}")
    # 7) g15_job_id 恒真（job 身份本身）
    check("g15_job_id", bool(job_id))
    # 8) 硬期限（到期未收 → REVIEW_TIMEOUT）
    deadline_passed = bool(job["deadline_at"]) and job["deadline_at"] < iso_now
    if deadline_passed and job["status"] == JOB_REVIEWING:
        return {"ok": False, "reason": "review_timeout", "checks": checks,
                "terminal_stale": True}
    return {"ok": ok, "reason": None if ok else "stale_binding",
            "checks": checks, "terminal_stale": not ok}


def _ssh(mr, contract: dict, cmd: str):
    """复用 merge_gate 的 ssh 通道约定（模块级注入，worker/测试可替）。"""
    fn = globals().get("_SSH_FN")
    if fn is None:
        return 1, ""
    return fn(contract.get("host", ""), cmd)


def _job_stale_result(job: dict, live: dict) -> dict:
    return {"kind": "stale", "job_id": job["g15_job_id"],
            "reason": live["reason"], "checks": live["checks"]}


# ---------- 确定性授权门（INV-02/03/06；全条件矩阵） ----------
class EligibilityChecker:
    """全条件矩阵（ADR 定稿）。全过才可 DELEGATED_APPROVED；任一不过 →
    HUMAN_REQUIRED（证据覆盖不全 → NEEDS_EVIDENCE）。critical 恒 HUMAN
    （INV-06，永不自动）。全确定性、纯读，无副作用。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.ensure = ensure_g15_jobs_schema

    def check(self, job: dict) -> dict:
        self.ensure(self.conn)
        mr = self.conn.execute(
            "SELECT * FROM merge_requests WHERE merge_request_id=?",
            (job["merge_request_id"],)).fetchone()
        task = self.conn.execute("SELECT * FROM tasks WHERE task_id=?",
                                 (job["task_id"],)).fetchone()
        contract = {}
        if task is not None:
            raw = (task["contract_json"] if "contract_json" in task.keys()
                   else task["contract"]) or ""
            try:
                contract = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                contract = {}
        checks = []
        ok = True

        def c(name: str, passed: bool, detail: str = "") -> None:
            nonlocal ok
            checks.append({"check": name, "passed": bool(passed),
                           "detail": detail})
            ok = ok and bool(passed)

        # 1) 异常标记（INV-03：二审不得覆盖异常标记）
        flags = []
        try:
            flags = json.loads(mr["anomaly_flags"] or "[]") if mr else []
        except (json.JSONDecodeError, TypeError):
            flags = []
        c("no_anomaly_flags", not flags,
          ",".join(f.get("flag", "?") for f in flags))
        # 2) 硬阻断（INV-03：二审不得覆盖硬阻断）——仅 critical 档的 blocking
        # 是不可解除硬阻断；high 档 blocking=True 是 LLM 批准的正常前提
        # （analyze 的 blocking 与 tier 同义），二审 APPROVE 正是为 high 服务。
        blocking = False
        tier_now = ""
        try:
            report = json.loads(mr["risk_report"] or "{}") if mr else {}
            blocking = bool(report.get("blocking"))
            tier_now = report.get("tier") or ""
        except (json.JSONDecodeError, TypeError):
            blocking = False
        hard_block = blocking and tier_now == "critical"
        c("not_blocking", not hard_block,
          f"tier={tier_now} blocking={blocking}")
        # 3) G0/G1（+合同声明的 G2）通过证据
        head = norm_sha(mr["head_sha"]) if mr else ""
        gates = contract.get("gates", ["G0", "G1"])
        missing = []
        for gate in gates:
            row = self.conn.execute(
                "SELECT 1 FROM validations WHERE attempt_id=? AND gate=?"
                " AND status='passed' AND subject_sha LIKE ? LIMIT 1",
                (mr["attempt_id"], gate, head + "%")).fetchone() if mr else None
            if row is None:
                missing.append(gate)
        c("g0_g1_passed", not missing, ",".join(missing))
        # 4) 证据覆盖完整（git tree 变更清单 vs 送审清单；worker 先算）
        review_state = {}
        try:
            review_state = json.loads(job.get("review_state_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            review_state = {}
        uncovered = review_state.get("uncovered_paths") or []
        if "uncovered_paths" not in review_state:
            # worker 未产出（旧/异常 job）→ 视为覆盖未知，不落 NEEDS_EVIDENCE
            # 假阴性，直接走人工（宁慢不错放）。
            uncovered = None
        c("evidence_complete", uncovered is not None and not uncovered,
          "" if uncovered is None else ",".join(uncovered[:10]))
        # 5) LLM APPROVE 且非 fail-closed
        c("llm_approve", job.get("llm_verdict") == "APPROVE"
          and not job.get("llm_error")
          and not int(job.get("llm_soft_timed_out") or 0),
          job.get("llm_error") or "")
        # 5b) 二审必须真的看过 diff（FIX-G15-DIFF-PERSIST）。
        # 没有 diff 的二审只是"第二个模型表态"，不构成独立复核——
        # 无论它 APPROVE 与否都不授权，转人工。这是红线的最后一道闸。
        try:
            _pj = json.loads(job.get("prompt_json") or "{}")
            _diff = ((_pj.get("evidence") or {}).get("diff_text") or "")
        except (json.JSONDecodeError, TypeError):
            _diff = ""
        c("reviewed_with_diff", bool(_diff),
          "" if _diff else "job 未持久化 diff 正文（历史 job）")
        # 6) 风险档（critical 恒人工）
        c("tier_not_critical", job.get("risk_tier") != "critical",
          job.get("risk_tier") or "")
        # 7) policy scope 匹配（委托未撤回、无 owner 红线、政策版本一致）
        scope_ok, scope_detail = self._policy_scope(mr, task, job)
        c("policy_scope", scope_ok, scope_detail)
        verdict = (JOB_DELEGATED if ok and uncovered is not None
                   else JOB_NEED_EVIDENCE if uncovered
                   else JOB_HUMAN)
        return {"eligible": ok and uncovered is not None, "checks": checks,
                "verdict": verdict, "uncovered": uncovered}

    def _policy_scope(self, mr, task, job: dict) -> tuple[bool, str]:
        try:
            from ledger.g15_revoke import is_revoked as owner_revoked
            hit, hit_scope = owner_revoked(self.conn,
                                           tier=job.get("risk_tier"),
                                           mr_id=job.get("merge_request_id"))
            if hit:
                return False, f"owner_revoked:{hit_scope}"
        except Exception:
            pass                                # 老库无撤回表不阻断
        try:
            from ledger.approval_delegation import (POLICY_VERSION as
                                                    DELEGATION_POLICY,
                                                    match_redline,
                                                    is_delegation_revoked)
            if is_delegation_revoked(self.conn):
                return False, "delegation_revoked"
            redline = match_redline(self.conn, mr, dict(task) if task else {})
            if redline:
                return False, f"owner_redline:{redline['redline_id']}"
            # g15 job 绑定 G15_POLICY_VERSION（二审架构政策版本），
            # 与 change_risk.POLICY_VERSION（一审扫描政策）分轨
            if job.get("policy_version") != G15_POLICY_VERSION:
                return False, f"policy_version:{job.get('policy_version')}"
            return True, ""
        except Exception as e:
            return False, f"policy_scope_error:{type(e).__name__}"


# ---------- NEEDS_EVIDENCE 补证白名单工具（禁模型自定义任意命令） ----------
SUPPLEMENT_TOOL_GIT_STATUS = "git_status"          # worktree 状态指纹
SUPPLEMENT_TOOL_GIT_DIFF = "git_diff_full"         # 全量 diff（截断同送审口径）
SUPPLEMENT_TOOL_GIT_LS_TREE = "git_ls_tree"        # git tree 变更清单
SUPPLEMENT_TOOLS = (SUPPLEMENT_TOOL_GIT_STATUS, SUPPLEMENT_TOOL_GIT_DIFF,
                    SUPPLEMENT_TOOL_GIT_LS_TREE)
# 模型 REQUIRED_EVIDENCE 自由文本 → 白名单工具映射（关键词命中即补；
# 未命中不映射——绝不允许模型把任意字符串拼进命令）
_EVIDENCE_TOOL_HINTS = (
    (SUPPLEMENT_TOOL_GIT_STATUS,
     ("status", "工作区", "指纹", "porcelain", "未跟踪", "untracked")),
    (SUPPLEMENT_TOOL_GIT_DIFF,
     ("diff", "全量", "正文", "truncat", "截断", "hunk")),
    (SUPPLEMENT_TOOL_GIT_LS_TREE,
     ("清单", "文件列表", "file list", "tree", "ls-tree", "变更清单")),
)


def map_required_evidence(required: list[str]) -> list[str]:
    """模型 required_evidence 自由文本 → 白名单工具名（去重保序）。
    未命中任何 hint 的条目被丢弃（只记审计，不执行）——白名单是闭合集。"""
    tools: list[str] = []
    for item in required or []:
        low = str(item).lower()
        for tool, hints in _EVIDENCE_TOOL_HINTS:
            if tool in tools:
                continue
            if any(h in low for h in hints):
                tools.append(tool)
    return tools


def run_supplement_tools(ssh, mr, contract: dict, tools: list[str],
                         cwd: str = "") -> list[dict]:
    """经白名单工具补证：每个工具一条确定性命令（参数只来自 MR/合同现场，
    模型输入只决定"用不用"，绝不进命令行）。返回 evidence 片段列表。"""
    repo = contract.get("repo", "")
    host = contract.get("host", "")
    where = cwd or repo
    base = norm_sha(mr["target_base_sha"])
    head = norm_sha(mr["head_sha"])
    rng = f"{base}...{head}"
    out = []
    for tool in tools:
        if tool == SUPPLEMENT_TOOL_GIT_STATUS:
            rc, text = ssh(host, f"git -C {where} status --porcelain"
                                 f" --untracked-files=no")
            out.append({"tool": tool, "ok": rc == 0, "content": text[:8000]})
        elif tool == SUPPLEMENT_TOOL_GIT_DIFF:
            from ledger.change_risk import collect_full_diff
            full, meta = collect_full_diff(ssh, host, where, rng)
            out.append({"tool": tool, "ok": "error" not in meta,
                        "content": full, "meta": meta})
        elif tool == SUPPLEMENT_TOOL_GIT_LS_TREE:
            rc, text = ssh(host, f"git -C {repo} diff --name-status {rng}")
            out.append({"tool": tool, "ok": rc == 0, "content": text[:8000]})
        else:                               # 白名单外一律拒绝执行
            out.append({"tool": tool, "ok": False,
                        "error": "tool_not_in_whitelist"})
    return out


def record_evidence_pack(conn: sqlite3.Connection, job: dict, *,
                         kind: str, fragments: list[dict],
                         collected_by: str) -> str:
    """证据包追加落账（g15_evidence_packs 只 INSERT 不 UPDATE）。"""
    ensure_g15_jobs_schema(conn)
    now = _iso()
    content = {"fragments": fragments}
    blob = json.dumps(content, ensure_ascii=False, sort_keys=True)
    pack_id = f"ep-{secrets.token_hex(8)}"
    conn.execute(
        "INSERT INTO g15_evidence_packs (pack_id, g15_job_id,"
        " merge_request_id, kind, content_hash, content_json, collected_by,"
        " collected_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (pack_id, job["g15_job_id"], job["merge_request_id"], kind,
         _sha(blob), blob, collected_by, now, now))
    return pack_id


def list_evidence_packs(conn: sqlite3.Connection, job_id: str) -> list[dict]:
    ensure_g15_jobs_schema(conn)
    rows = conn.execute(
        "SELECT * FROM g15_evidence_packs WHERE g15_job_id=?"
        " ORDER BY created_at", (job_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["content"] = json.loads(d.pop("content_json") or "{}")
        except json.JSONDecodeError:
            d["content"] = {}
        out.append(d)
    return out


def requeue_for_supplement(conn: sqlite3.Connection, job_id: str,
                           pack_id: str, required_evidence: list[str],
                           tools: list[str]) -> bool:
    """NEEDS_EVIDENCE 闭环：证据包落账后同一 job 回 PENDING 重审。
    仅允许从 NEEDS_EVIDENCE 终态回捞（其余终态不可回捞——补证不转正）。"""
    cur = conn.execute(
        "UPDATE g15_jobs SET status=?, result_json=?, llm_verdict=NULL,"
        " llm_reason=NULL, llm_model_id=NULL, llm_error=NULL,"
        " llm_elapsed_s=NULL, llm_soft_timed_out=0, leased_by=NULL,"
        " leased_until=NULL, updated_at=? WHERE g15_job_id=? AND status=?",
        (JOB_PENDING,
         json.dumps({"requeued_for_supplement": True, "pack_id": pack_id,
                     "required_evidence": required_evidence,
                     "whitelist_tools": tools}, ensure_ascii=False),
         _iso(), job_id, JOB_NEED_EVIDENCE))
    return cur.rowcount == 1


# ---------- 二审输出解析（docs/g15-prompts.md §4 六字段；缺字段→ABSTAIN） ----------
_SECOND_PASS_KEYS = ("objective_coverage", "uncovered_requirements",
                     "counterexamples_attempted", "independent_risks",
                     "evidence_gaps", "anomaly_flags")
_HARD_REJECTION_CLASSES = ("HARD_POLICY", "CONFIRMED_DEFECT")


def parse_second_pass(text: str) -> tuple[str | None, str, list[str], dict | None]:
    """解析二审输出 → (verdict, reason, required_evidence, six_fields)。
    六字段缺失/非法类型/counterexamples 为空 → (None, ...) 调用方落 ABSTAIN。"""
    import re as _re
    m = _re.search(r"VERDICT\s*:\s*(APPROVE|REJECT|NEEDS_EVIDENCE|ABSTAIN)",
                   text or "", _re.IGNORECASE)
    verdict = m.group(1).upper() if m else None
    reason = ""
    for line in (text or "").splitlines():
        if line.upper().startswith("REASON"):
            reason = line.split(":", 1)[-1].strip()
            break
    required: list[str] = []
    for line in (text or "").splitlines():
        if line.upper().startswith("REQUIRED_EVIDENCE"):
            raw = line.split(":", 1)[-1].strip()
            required = [x.strip() for x in _re.split(r"[,，;；]", raw)
                        if x.strip()]
            break
    six = None
    jm = _re.search(r"```json\s*(\{.*?\})\s*```", text or "", _re.DOTALL)
    blob = jm.group(1) if jm else None
    if blob is None:
        bm = _re.search(r"(\{[^{}]*objective_coverage.*\})", text or "",
                        _re.DOTALL)
        blob = bm.group(1) if bm else None
    if blob:
        try:
            cand = json.loads(blob)
            if all(k in cand for k in _SECOND_PASS_KEYS) and isinstance(
                    cand.get("counterexamples_attempted"), list)                     and cand["counterexamples_attempted"]:
                six = {k: cand[k] for k in _SECOND_PASS_KEYS}
        except (json.JSONDecodeError, TypeError):
            six = None
    return verdict, reason[:500], required, six


def hard_rejection_recorded(conn: sqlite3.Connection, mr_id: str) -> dict | None:
    """一审硬拒绝留痕查询（INV-03 prompt 侧表达）：merge_decisions 中
    llm_g15_judge evidence 带 rejection_class=HARD_POLICY/CONFIRMED_DEFECT。
    命中即硬阻断——二审 APPROVE 不得解除（解除权只在人工+新证据绑定）。"""
    try:
        rows = conn.execute(
            "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
            " AND decision='llm_g15_judge' ORDER BY created_at",
            (mr_id,)).fetchall()
    except sqlite3.OperationalError:
        return None
    for r in rows:
        try:
            ev = json.loads(r["evidence"] or "{}")
        except json.JSONDecodeError:
            continue
        rc = ev.get("rejection_class")
        if rc in _HARD_REJECTION_CLASSES:
            return {"rejection_class": rc, "reason": ev.get("reason")}
    return None


def sweep_expired_leases(conn: sqlite3.Connection) -> int:
    """失败清扫：REVIEWING 且租约过期（worker 崩溃/失联）→ 回 PENDING
    重审（租约接管语义的显式入口；硬期限到期的由 claim_job 清扫）。"""
    iso_now = _iso()
    cur = conn.execute(
        "UPDATE g15_jobs SET status=?, leased_by=NULL, leased_until=NULL,"
        " updated_at=? WHERE status=? AND leased_until IS NOT NULL"
        " AND leased_until < ? AND (deadline_at IS NULL OR deadline_at >= ?)",
        (JOB_PENDING, iso_now, JOB_REVIEWING, iso_now, iso_now))
    return cur.rowcount


def sweep_expired_pending(conn: sqlite3.Connection) -> int:
    """过期 PENDING 清扫：deadline 已过且从未被认领 → REVIEW_TIMEOUT 终态。

    FIX-G15-ZOMBIE：`claim_job` 只认 `deadline_at >= now`，而原清扫只扫
    REVIEWING —— 过期 PENDING 既不执行也不终结，成了永久僵尸（146 上
    2026-11-25 起积压 20 条，对应 MR 早已 merged/revoked）。worker 每轮
    开头调用本函数，让队列头不再被死条目卡住。

    只碰 PENDING；REVIEWING/ELIGIBILITY/终态一律不动（租约语义由
    sweep_expired_leases 负责）。"""
    iso_now = _iso()
    cur = conn.execute(
        "UPDATE g15_jobs SET status=?, result_json=?, transitioned_at=?,"
        " updated_at=? WHERE status=? AND deadline_at IS NOT NULL"
        " AND deadline_at < ?",
        (JOB_TIMEOUT,
         json.dumps({"note": "pending deadline expired before any worker "
                             "claimed it"}, ensure_ascii=False),
         iso_now, iso_now, JOB_PENDING, iso_now))
    return cur.rowcount


_SSH_FN = None


def configure_ssh(fn) -> None:
    """注入 host 命令通道（产品化入口）。

    `_write_review_state` / 补证工具需要一个「在某台主机上执行只读 git
    命令」的能力。此前只有一个模块级 `_SSH_FN` 却从未有人赋值，导致
    review_state 永远为空、授权门第 4 条恒不过。现在由各运行环境显式
    注入：

    - 账本调度器（runner.py）：复用其既有 ssh 通道；
    - 独立 worker 进程（g15_worker.py）：用 `ssh -o BatchMode=yes`
      子进程实现，主机名来自任务合同 `contract["host"]`；
    - 测试：注入 fake。

    没有注入时 `_write_review_state` 保持「覆盖未知」语义（不伪造通过）。
    """
    global _SSH_FN
    _SSH_FN = fn


# ---------- 二审 prompt 组装（worker 侧；必须让模型看见真实 diff） ----------
def second_pass_ladder(first_pass_model: str | None = None,
                       configured: str | None = None) -> tuple[str, ...]:
    """二审模型梯队：保证与一审不同（红线：不能自己核自己）。

    `configured` 来自 `RECOVERY_LLM_LADDER`（部署侧可覆盖），缺省
    `SECOND_PASS_MODEL`。无论如何都把 `first_pass_model` 从梯队里剔除；
    若剔除后为空，退回 SECOND_PASS_MODEL，仍为空则抛出——宁可不审（转
    人工）也不允许自审。
    """
    raw = configured if configured is not None else os.environ.get(
        "RECOVERY_LLM_LADDER", "")
    ladder = tuple(m.strip() for m in (raw or "").split(",") if m.strip())
    if not ladder:
        # 缺省梯队：主档 + 备用档（都必须是「不同于一审」的独立模型）
        ladder = (SECOND_PASS_MODEL, SECOND_PASS_FALLBACK)
    first = (first_pass_model or "").strip()
    filtered = tuple(m for m in ladder if m != first)
    if not filtered and first:
        filtered = tuple(m for m in (SECOND_PASS_MODEL,
                                     SECOND_PASS_FALLBACK) if m != first)
    if not filtered:
        raise ValueError(
            "二审模型梯队为空：无法在排除一审模型后找到可用模型")
    return filtered


def _job_evidence(job: dict) -> dict:
    """从 job 行取送审材料（FIX-G15-DIFF-PERSIST 写入的 evidence 段）。"""
    def _load(value, default):
        try:
            return json.loads(value) if value else default
        except (json.JSONDecodeError, TypeError):
            return default

    prompt_json = _load(job.get("prompt_json"), {})
    evidence = prompt_json.get("evidence") or {}
    return {
        "prompt_json": prompt_json,
        "diff_text": evidence.get("diff_text", ""),
        "files": _load(job.get("files_json"), []) or evidence.get("files", []),
        "file_list": (_load(job.get("file_list_json"), [])
                      or evidence.get("file_list", [])),
        "tier": job.get("risk_tier") or evidence.get("tier"),
    }


def build_second_pass_prompt(job: dict) -> str:
    """二审送审 prompt：一审结论 + 目标 + **真实 diff 全量** + 文件清单。

    复用一审的 `g15_llm_review.build_review_prompt`（同一套红线措辞与
    截断纪律），避免两套 prompt 各说各话。
    """
    from ledger.g15_llm_review import build_review_prompt

    ev = _job_evidence(job)
    prompt_json = ev["prompt_json"]
    first_pass = prompt_json.get("first_pass") or {}
    # 二审的职责是独立判断，不是复述一审：明确要求以 diff 为准。
    prelude = (
        "【二审职责】下面是另一个模型（一审）的初判，仅供参考。"
        "你必须独立审阅 diff 全文自行判断；与一审结论不符时以你的判断"
        "为准，并在 REASON 里说明分歧点。\n"
        f"【一审结论】{first_pass.get('verdict') or '未提供'}"
        f"——{first_pass.get('reason') or '（无理由）'}\n"
        f"【任务目标】{prompt_json.get('objective') or '（未提供）'}\n"
    )
    files = ev["files"]
    # 入队时 files 是 [(status, path), ...]（change_risk.analyze 口径）。
    # 但不能假设：老 job / 其它调用方可能只给路径字符串，或给字典。
    # 全部归一成 (status, path)，否则 build_review_prompt 取 f[0] 会
    # 把 "A"/"M" 当成路径显示（真实踩过）。
    normalized = []
    for f in files:
        if isinstance(f, dict):
            normalized.append((str(f.get("status") or "M"),
                               str(f.get("path") or f.get("file") or "")))
        elif isinstance(f, (list, tuple)) and len(f) >= 2:
            normalized.append((str(f[0]), str(f[1])))
        elif isinstance(f, (list, tuple)) and len(f) == 1:
            normalized.append(("M", str(f[0])))
        else:
            normalized.append(("M", str(f)))
    normalized = [(s, p) for s, p in normalized if p]

    # 旧 job（FIX-G15-DIFF-PERSIST 之前入队）没有 evidence 段，diff 无从
    # 取得。此时**不能**假装二审有效：明确标注"缺 diff"，并让下游把结论
    # 当不可授权（授权门第 5 条要求非 fail-closed）。
    has_diff = bool(ev["diff_text"])
    if not has_diff:
        prelude += ("【重要】本 job 未持久化 diff 正文（历史 job）。"
                    "你无法看到真实改动，只能给出倾向性意见；"
                    "任何结论都不会被自动授权，最终转人工。\n")

    data = {
        "files": normalized,
        "diff_text": ev["diff_text"],
        "full_diff": ev["diff_text"],
        "acceptance": prompt_json.get("acceptance") or "",
    }
    report = {
        "tier": ev["tier"],
        "blocking": ev["tier"] in ("high", "critical"),
        "hits": [{"severity": "high", "check": c, "detail": ""}
                 for c in (prompt_json.get("scan_hits") or [])],
    }
    mr = {
        "merge_request_id": job.get("merge_request_id") or "",
        "task_id": job.get("task_id") or "",
        "target_branch": "（见证据）",
        "target_base_sha": "",
        "head_sha": norm_sha(job.get("mr_head_sha") or ""),
    }
    return prelude + build_review_prompt(mr, report, data)


def _second_pass_config(router, job: dict, first_pass_model: str | None) -> dict:
    """构造二审生效配置：强制排除一审模型，并把二审梯队钉进 cfg。

    `RecoveryLLMRouter.route(_config=...)` 会跳过 `config()` 直接用它；
    这里保留 verifier_config 解析出的其余字段（网关地址/超时/预算），
    只替换 model_id 与档次。mock router（测试）没有 config()，就退化
    成最小配置——测试只关心收到的 prompt 与模型。
    """
    try:
        cfg = dict(router.config(
            "high" if job.get("risk_tier") == "high" else "low") or {})
    except Exception:
        cfg = {}
    ladder = second_pass_ladder(first_pass_model)
    cfg["model_id"] = ladder[0]
    cfg["_second_pass_ladder"] = ladder
    return cfg


def _write_review_state(conn: sqlite3.Connection, job: dict) -> None:
    """现场重采 git tree 变更清单，与入队时送审清单比对，落
    review_state_json={uncovered_paths:[...]}。

    ssh 通道未注入 / 采集失败时什么都不写（保持覆盖未知 → 授权门转人工，
    绝不落假阴性放行）。"""
    fn = globals().get("_SSH_FN")
    if fn is None:
        return
    mr = conn.execute(
        "SELECT * FROM merge_requests WHERE merge_request_id=?",
        (job["merge_request_id"],)).fetchone()
    if mr is None:
        return
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                        (job["task_id"],)).fetchone()
    contract = {}
    if task is not None:
        raw = (task["contract_json"] if "contract_json" in task.keys()
               else task["contract"]) or ""
        try:
            contract = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            contract = {}
    base = norm_sha(mr["target_base_sha"])
    head = norm_sha(mr["head_sha"])
    rc, out = fn(contract.get("host", ""),
                 f"git -C {contract.get('repo', '')} diff --name-status"
                 f" {base}...{head}")
    if rc != 0 or not out.strip():
        return                              # 采集失败：覆盖未知，不落假阴性
    live = []
    for line in out.splitlines():
        parts = line.strip().split("\t")
        if parts and parts[0]:
            live.append(parts[-1])
    try:
        submitted = json.loads(job.get("file_list_json") or "[]")
    except (json.JSONDecodeError, TypeError):
        submitted = []
    submitted_set = set(submitted)
    uncovered = [p for p in live if p not in submitted_set]
    state = {"uncovered_paths": uncovered,
             "live_file_count": len(live),
             "submitted_file_count": len(submitted_set),
             "checked_at": _iso()}
    conn.execute(
        "UPDATE g15_jobs SET review_state_json=?, updated_at=?"
        " WHERE g15_job_id=?",
        (json.dumps(state, ensure_ascii=False), _iso(), job["g15_job_id"]))
    # FIX-G15-WRITELOCK：claim_job 的 UPDATE 已开启写事务。若带着这个
    # 未提交事务去调 LLM（可达 90s+），整个库的写者都被堵在外面——实测
    # 网关稍慢就出现 "database is locked"，写回自己反而失败。核验结果
    # 先落盘再放锁，LLM 调用期间不持有任何写事务。
    conn.commit()


# ---------- worker 一轮：租约 → LLM → 写回（worker 进程调） ----------
def run_job_once(conn: sqlite3.Connection, worker_id: str, *, router,
                 sleep=None, lease_s: int = DEFAULT_LEASE_S,
                 soft_timeout_s: int = SOFT_TIMEOUT_S) -> dict | None:
    """认领一个 PENDING job，调 LLM，写回结论。返回 {job_id, status}
    或 None（无待办）。LLM 调用在守护线程内执行：软超时看门只标记
    （软超时后返回的结论不授权——迟到结论不可信，落 ABSTAIN）；硬期限
    由 deadline_at 落库，record_review 与 merge_gate 收结果双兜底。

    FIX-G15-SECOND-PASS：送审内容改为「真实 diff + 文件清单 + 一审结论」
    （`build_second_pass_prompt`），不再是"把 prompt_json 原样丢给模型"
    ——后者让二审只能复读一审，红线形同虚设。同时强制二审模型 != 一审
    模型（`second_pass_ladder`），杜绝自己核自己。
    """
    from ledger.g15_llm_review import load_system_prompt
    ensure_g15_jobs_schema(conn)
    conn.commit()
    job = claim_job(conn, worker_id, lease_s=lease_s)
    if job is None:
        return None
    job_id = job["g15_job_id"]
    sleep = sleep or time.sleep
    # 证据覆盖核验（worker 侧确定性，非模型）：git tree 变更清单 vs
    # 送审清单。采集失败不落 uncovered（覆盖未知 → 授权门走人工，
    # 宁慢不错放）；只有实测出不一致才落 uncovered_paths → NEEDS_EVIDENCE。
    try:
        _write_review_state(conn, job)
    except Exception:
        pass                                # 覆盖核验失败不阻断送审
    # 组 prompt 在认领后立即做：失败要落 fail-closed，不能让 job 空转
    try:
        prompt = build_second_pass_prompt(job)
    except Exception as e:
        record_review(conn, job_id, verdict=None,
                      reason=f"prompt build failed: {e}", model_id=None,
                      elapsed_s=0.0,
                      error=f"prompt_build_failed:{type(e).__name__}",
                      soft_timed_out=False, expected_lease=worker_id)
        return {"job_id": job_id, "status": JOB_ABSTAIN}

    done = threading.Event()
    box: dict = {}
    # FIX-G15-WRITELOCK：认领 + 证据核验后立即提交并放锁。LLM 调用可能
    # 长达软超时（90s），期间绝不能让本线程的写事务堵住整个库。
    conn.commit()

    def _call():
        try:
            from ledger.recovery_llm_router import RecoveryLLMRouter
            # FIX-LOCKSTORM 4490c3d：LLM 评审在 g15-* 守护线程内跑，绝不可
            # 共享 worker 主线程的 sqlite 连接（旧写法 r=RecoveryLLMRouter(
            # conn=conn) 把主线程 conn 递进线程池 → resolve_config/BudgetGuard
            # 跨线程写 → SQLITE_BUSY 中毒）。线程内用 per_thread_connection
            # 每线程独立连接；注入的 router（测试 mock）原样使用不动。
            if router is not None:
                r = router
            else:
                from ledger import db as _db
                from ledger.g15_worker import _db_path
                # 本函数已在 g15-* 线程内，per_thread_connection 取的是
                # 本线程独立连接（非 worker 主线程 conn），零共享。
                # row_factory 必须设：verifier_config.resolve 用
                # row["version"] 取列，裸连接会 TypeError 被吞成 ABSTAIN。
                _conn = _db.per_thread_connection(_db_path())
                if getattr(_conn, "row_factory", None) is not sqlite3.Row:
                    _conn.row_factory = sqlite3.Row
                r = RecoveryLLMRouter(conn=_conn)
            # 二审模型：来自 job 的一审模型必须被排除（红线）
            first_pass = (_job_evidence(job)["prompt_json"]
                          .get("first_pass") or {}).get("model_id")
            result = r.route(
                prompt,
                system=load_system_prompt(),
                risk_tier="high" if job["risk_tier"] == "high" else "low",
                _config=_second_pass_config(r, job, first_pass))
            box["result"] = result
        except Exception as e:
            box["error"] = e
        finally:
            done.set()

    t = threading.Thread(target=_call, daemon=True, name=f"g15-{job_id[-6:]}")
    started = time.monotonic()
    t.start()
    soft_fired = not done.wait(timeout=soft_timeout_s)
    # 软超时后按硬期限再等（最多到 deadline），仍未返回 → ABSTAIN（看门兜底）
    if soft_fired:
        conn.commit()
        live = conn.execute(
            "SELECT status, leased_by, deadline_at FROM g15_jobs"
            " WHERE g15_job_id=?", (job_id,)).fetchone()
        if live is None or live["status"] != JOB_REVIEWING \
                or live["leased_by"] != worker_id:
            return {"job_id": job_id, "status": "lease_lost"}
        remain = HARD_DEADLINE_S - (time.monotonic() - started)
        if remain > 0:
            done.wait(timeout=remain)
    if not done.is_set():
        # 看门兜底（record_review 的 deadline 判定同样兜底，双保险）
        record_review(conn, job_id, verdict=None, reason="", model_id=None,
                      elapsed_s=round(time.monotonic() - started, 3),
                      error="guardian_no_return", soft_timed_out=True,
                      expected_lease=worker_id)
        return {"job_id": job_id, "status": JOB_ABSTAIN}
    elapsed = round(time.monotonic() - started, 3)
    if "error" in box:
        record_review(conn, job_id, verdict=None,
                      reason=f"router exception: {box['error']}",
                      model_id=None, elapsed_s=elapsed,
                      error=f"router_exception:{type(box['error']).__name__}",
                      soft_timed_out=soft_fired, expected_lease=worker_id)
        return {"job_id": job_id, "status": JOB_ABSTAIN}
    result = box["result"]
    from ledger.g15_llm_review import parse_verdict
    if not result.ok:
        record_review(conn, job_id, verdict=None,
                      reason=result.reason or "llm call failed",
                      model_id=result.model_id, elapsed_s=elapsed,
                      error=f"router_fail_closed:{result.reason}",
                      soft_timed_out=soft_fired, expected_lease=worker_id)
        return {"job_id": job_id, "status": JOB_ABSTAIN}
    verdict, reason = parse_verdict(result.text)
    if verdict is None or soft_fired:
        # 软超时后返回的结论不授权；解析失败同 fail-closed
        record_review(conn, job_id, verdict=verdict, reason=reason,
                      model_id=result.model_id, elapsed_s=elapsed,
                      error=None if soft_fired else "verdict_parse_failed",
                      soft_timed_out=soft_fired, expected_lease=worker_id)
        return {"job_id": job_id, "status": JOB_ABSTAIN}
    record_review(conn, job_id, verdict=verdict, reason=reason,
                  model_id=result.model_id, elapsed_s=elapsed, error=None,
                  soft_timed_out=False, expected_lease=worker_id)
    return {"job_id": job_id, "status": JOB_ELIGIBILITY}
