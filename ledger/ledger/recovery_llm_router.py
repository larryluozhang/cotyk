"""RC-07：Recovery 分诊/审查 LLM 路由层（ADR-RECOVERY-v1 阶段二 Assisted 第一单）。

职责：决定每次 Recovery LLM 调用用哪个模型、失败如何降级、预算怎么熔断。
- 配置面：消费 RC-07a verifier_llm_config 三级覆盖（tier > gate > global > 内置）。
  RC-07a 未合并/模块缺失/表缺失时回退内置默认（同表结构直读，行为对齐，
  RC-07a 合并后自动切换到其 resolver）。
- 降级链（定稿红线：模型不可用致重派=0）：
  - 429（限流）→ 退同族下一档模型（zcode → glm 主力 → kimi-k2.8）；
  - 5xx（网关错）/conn_error → 同档指数退避 1s/2s/4s 最多 3 次，再换档；
  - timeout → 直接换档（不重试同档）；
  - 全档走完仍失败 → fail-closed：返回 suggested_action='ESCALATE_HUMAN'，
    绝不静默重派（分诊模型 429 ≠ 任务失败，RECOVERY_PENDING 语义）。
- 调用隔离（定稿 §4）：LLM 调用走独立队列线程（并发上限可配），绝不在
  调度 tick / 任何写事务内联——调用方只传只读快照，写投影在 future 返回后做。
- 每档尝试记录进调用日志（attempts 列表，model_id 留真实生效模型）；
  recovery_decisions 表存在时经 apply_decision_model_id 回填 model_id。
- 传输：curl 子进程（unwalled 网关对 urllib 稳定 502，禁 urllib/requests）。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

RESOLVE_TTL_S = 60

# 同族降级档位（429/timeout 换档顺序）。env RECOVERY_LLM_LADDER 可覆盖，
# 逗号分隔；RC-07a 显式 model_id 存在时以其为首档，去重接续后续档。
BUILTIN_LADDER = ("zcode", "glm-5.3-flash", "kimi-k2.8")

# 5xx/conn_error 同档退避序列（秒，最多 3 次）
BACKOFF_SEQ_S = (1.0, 2.0, 4.0)

FAILURE_CLASSES = ("rate_limited", "gateway_error", "timeout", "conn_error")

GATE = "recovery_triage"

# 内置默认（= RC-07a BUILTIN_DEFAULT 对齐；无配置行时行为不变）
BUILTIN_DEFAULT = {
    "model_id": None,
    "gateway_url": None,
    "concurrency_limit": 2,
    "timeout_s": 170,
    "per_call_budget_usd": 0.5,
    "daily_budget_usd": 5.0,
}

# 与 RC-07a 相同的表结构（RC-07a 未合并时路由器直读同 schema）
VERIFY_CFG_DDL = """
CREATE TABLE IF NOT EXISTS verifier_llm_config (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  realm_id           TEXT NOT NULL DEFAULT 'default',
  scope              TEXT NOT NULL CHECK (scope IN ('global','gate','tier')),
  gate               TEXT,
  risk_tier          TEXT CHECK (risk_tier IS NULL OR risk_tier IN ('low','high')),
  model_id           TEXT NOT NULL,
  gateway_url        TEXT,
  concurrency_limit  INTEGER,
  timeout_s          INTEGER,
  per_call_budget_usd REAL,
  daily_budget_usd   REAL,
  version            INTEGER NOT NULL,
  updated_by         TEXT,
  updated_at         TEXT NOT NULL,
  UNIQUE (realm_id, scope, gate, risk_tier, version)
);
"""


class RouterError(RuntimeError):
    """路由层配置/传输不可恢复错误（非模型失败）。"""


# ---------- 失败分类（四类） ----------

def classify_failure(http_code: int | None, curl_rc: int | None = None,
                     stderr: str = "") -> str:
    """curl 结果 → rate_limited / gateway_error / timeout / conn_error。"""
    text = (stderr or "").lower()
    if http_code == 429:
        return "rate_limited"
    if http_code is not None and http_code >= 500:
        return "gateway_error"
    if curl_rc == 28 or "timed out" in text or "timeout" in text:
        return "timeout"
    if curl_rc in (6, 7, 35, 56, 22):
        return "conn_error"
    if http_code is not None and http_code >= 400:
        return "gateway_error"
    return "conn_error"


# ---------- 配置解析（三级覆盖，60s 缓存） ----------

def _realm_id() -> str:
    return os.environ.get("LEDGER_REALM") or "default"


def _verifier_config_module():
    """RC-07a 已合并则用其 resolver；未合并返回 None（本地直读同表）。"""
    try:
        from ledger import verifier_config
        return verifier_config
    except ImportError:
        return None


def _resolve_local(conn, gate: str, risk_tier: str | None,
                   realm_id: str) -> dict:
    """RC-07a 缺席时的三级展开（与 verifier_config.resolve 同语义/同表）。"""
    merged = dict(BUILTIN_DEFAULT)
    merged.update({"gate": gate, "source": "builtin", "version": None,
                   "updated_by": None, "updated_at": None})
    try:
        layers = [
            ("global", conn.execute(
                "SELECT * FROM verifier_llm_config WHERE realm_id=? AND"
                " scope='global' ORDER BY version DESC LIMIT 1",
                (realm_id,)).fetchone()),
            ("gate", conn.execute(
                "SELECT * FROM verifier_llm_config WHERE realm_id=? AND"
                " scope='gate' AND gate=? ORDER BY version DESC LIMIT 1",
                (realm_id, gate)).fetchone()),
            ("tier", conn.execute(
                "SELECT * FROM verifier_llm_config WHERE realm_id=? AND"
                " scope='tier' AND gate=? AND risk_tier=? ORDER BY version"
                " DESC LIMIT 1", (realm_id, gate, risk_tier)).fetchone()),
        ]
    except Exception:
        return merged
    for scope, row in layers:
        if row is None or (scope == "tier" and risk_tier is None):
            continue
        for k in ("model_id", "gateway_url", "concurrency_limit",
                  "timeout_s", "per_call_budget_usd", "daily_budget_usd"):
            if row[k] is not None:
                merged[k] = row[k]
        merged.update({"source": scope, "version": row["version"]})
    return merged


_config_cache: dict = {}
_config_lock = threading.Lock()


def invalidate_config_cache() -> None:
    """配置变更即时生效入口（写覆盖方调用；60s TTL 兜底）。"""
    with _config_lock:
        _config_cache.clear()


def resolve_config(risk_tier: str | None, conn=None) -> dict:
    """委托 RC-07a 的单级、版本穿透缓存；仅在模块缺席时本地降级。"""
    mod = _verifier_config_module()
    if mod is not None:
        return mod.resolve_cached(GATE, risk_tier, conn=conn)
    realm = _realm_id()
    key = (realm, id(conn), risk_tier)
    now = time.time()
    with _config_lock:
        entry = _config_cache.get(key)
        if entry and now - entry[0] < RESOLVE_TTL_S:
            return entry[1]
    opened = False
    try:
        if conn is None:
            from ledger.api import _connect, _db_path
            conn = _connect(_db_path())
            opened = True
        resolved = _resolve_local(conn, GATE, risk_tier, realm)
    except Exception:
        resolved = dict(BUILTIN_DEFAULT)
        resolved.update({"gate": GATE, "source": "builtin", "version": None})
    finally:
        if opened and conn is not None:
            conn.close()
    with _config_lock:
        _config_cache[key] = (now, resolved)
    return resolved


def ladder_for(cfg: dict) -> tuple[str, ...]:
    """生效降级档位：显式 model_id 为首档（去重）接内置链。"""
    custom = os.environ.get("RECOVERY_LLM_LADDER")
    base = tuple(m.strip() for m in custom.split(",") if m.strip()) \
        if custom else BUILTIN_LADDER
    primary = cfg.get("model_id")
    if primary:
        # 显式配置永远首档，即使它恰好也是内置梯队成员；随后接其余档去重。
        return (primary,) + tuple(m for m in base if m != primary)
    return base


# ---------- 网关传输（curl，可注入） ----------

def _curl_gateway(url: str, model_id: str, prompt: str, system: str | None,
                  timeout_s: int) -> tuple[int | None, int | None, str, str]:
    """POST /v1/chat/completions。返回 (http_code, curl_rc, stdout, stderr)。"""
    api_key = os.environ.get("FREELLMAPI_API_KEY", "")
    payload = json.dumps({"model": model_id,
                          "messages": ([{"role": "system", "content": system}]
                                       if system else [])
                                       + [{"role": "user",
                                           "content": prompt}]})
    # HOTFIX 2026-11-29：payload 走 stdin（-d @-）不进 argv——大 MR 的 diff
    # 证据塞命令行会撞 E2BIG（Argument list too long），curl 未发出即失败，
    # LLM 复核 fail-closed 转人工、预审为空（dbcdcb50 实证，900+行 diff）。
    cmd = [
        "curl", "-sS", "-X", "POST", f"{url}/v1/chat/completions",
        "-H", "Content-Type: application/json",
        "-H", f"Authorization: Bearer {api_key}",
        "-d", "@-",
        "-m", str(timeout_s),
        "-w", "\n%{http_code}",
    ]
    try:
        proc = subprocess.run(cmd, input=payload, capture_output=True,
                              text=True, timeout=timeout_s + 10)
    except subprocess.TimeoutExpired:
        return None, 28, "", "curl timed out"
    out = proc.stdout
    code = None
    body = out
    if "\n" in out:
        body, _, tail = out.rpartition("\n")
        if tail.strip().isdigit():
            code = int(tail.strip())
    if proc.returncode != 0:
        return code, proc.returncode, body, proc.stderr
    return code, 0, body, proc.stderr


@dataclass
class Attempt:
    model_id: str
    error_class: str | None   # None = 成功
    detail: str = ""
    http_code: int | None = None
    at: str = ""


@dataclass
class RouteResult:
    status: str               # 'ok' | 'fail_closed'
    text: str = ""
    model_id: str | None = None
    attempts: list[Attempt] = field(default_factory=list)
    suggested_action: str | None = None   # fail-closed 时 'ESCALATE_HUMAN'
    reason: str | None = None             # ladder_exhausted / budget_exhausted
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    config: dict = field(default_factory=dict)
    config_cache_hit: bool = False
    daily_spent_usd: float | None = None
    usage: dict = field(default_factory=dict)

    @property
    def attempt_log(self) -> list[dict]:
        """稳定审计形状，避免消费者依赖 dataclass 序列化细节。"""
        return [{"model_id": a.model_id, "error_class": a.error_class,
                 "detail": a.detail, "http_code": a.http_code, "at": a.at}
                for a in self.attempts]

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def apply_decision_model_id(conn, decision_id: str, model_id: str | None) -> bool:
    """把真实生效模型回填 recovery_decisions.model_id（RC-04 未合并则 False）。"""
    try:
        cur = conn.execute(
            "UPDATE recovery_decisions SET model_id=? WHERE decision_id=?",
            (model_id, decision_id))
        return cur.rowcount > 0
    except Exception:
        return False


# ---------- 预算熔断（内存 + 可选持久化） ----------

class BudgetGuard:
    """per_call 上限拒收 + daily 上限熔断；有 conn 时落 resource_usage。"""

    def __init__(self, conn=None, session_ref: str = "recovery-router"):
        self.conn = conn
        self.session_ref = session_ref
        self._daily_spent = 0.0
        self._lock = threading.Lock()

    def allowed(self, daily_budget_usd: float) -> bool:
        return self.spent < daily_budget_usd

    @property
    def spent(self) -> float:
        with self._lock:
            spent = self._daily_spent
        if self.conn is not None:
            try:
                from ledger.budget import RetryBudget, today_cst
                spent += RetryBudget(self.conn).spent("retry", today_cst())
            except Exception:
                pass
        return spent

    def record(self, cfg: dict, usage: dict, model_id: str) -> bool:
        """记账并判定本调用是否超 per_call 上限（超限返回 False，调用方
        视为本档失败，不计入成功结果）。"""
        inp = int((usage or {}).get("input_tokens") or 0)
        outp = int((usage or {}).get("output_tokens") or 0)
        # 粗估档（无网关价目）：$3/M input + $15/M output，与 budget.py 同表
        cost = (inp * 3.0 + outp * 15.0) / 1e6
        with self._lock:
            self._daily_spent += cost
        if self.conn is not None:
            try:
                from ledger.budget import RetryBudget
                RetryBudget(self.conn).record_cost(
                    "zcode", f"{self.session_ref}:{model_id}",
                    input_tokens=inp, output_tokens=outp,
                    cost_usd=cost, cost_confidence="estimated", kind="retry")
            except Exception:
                pass
        cap = float(cfg.get("per_call_budget_usd") or 0.5)
        return cost <= cap


# ---------- 路由器 ----------

class RecoveryLLMRouter:
    """分诊/审查 LLM 调用统一入口。transport 可注入供测试。"""

    def __init__(self, conn=None, transport=None, sleeper=time.sleep,
                 ladder=None):
        # FIX-LOCKSTORM：conn 可为 callable 工厂（惰性连接）。route() 会被
        # RecoveryLLMQueue 提交到 recovery-llm-* 线程池执行，连接必须在
        # worker 线程内取（per_thread_connection），绝不可把主线程连接
        # 透进线程池（4490c3d 跨线程共享病灶）。
        # 注意：sqlite3.Connection 自身实现了 __call__（callable() 为 True），
        # 必须用"非连接对象的可调用"判定工厂，否则真连接被误当工厂。
        import sqlite3 as _sq
        from ledger import db as _dbmod
        _is_conn = isinstance(conn, (_sq.Connection, _dbmod.GuardedConnection))
        self._conn_factory = conn if (callable(conn) and not _is_conn) else None
        self._conn_value = None if self._conn_factory is not None else conn
        self.transport = transport or _curl_gateway
        self.sleeper = sleeper
        self._ladder = tuple(ladder) if ladder else None
        self.budget = BudgetGuard(conn)
        self._queue: RecoveryLLMQueue | None = None
        self._queue_lock = threading.Lock()
        self._worker_router: RecoveryLLMRouter | None = None
        self._queue_version = None
        self._retired_queues: list[RecoveryLLMQueue] = []

    @property
    def conn(self):
        """实际连接：callable 工厂则当前线程内惰性取（per-thread）。"""
        if self._conn_factory is not None:
            return self._conn_factory()
        return self._conn_value

    # --- 配置 ---
    def config(self, risk_tier: str | None = None) -> dict:
        return resolve_config(risk_tier, conn=self.conn)

    def ladder(self, cfg: dict) -> tuple[str, ...]:
        if self._ladder:
            return self._ladder
        # G15 二审：调用方可显式给梯队（已排除一审模型），必须优先于
        # 全局 RECOVERY_LLM_LADDER —— 否则「不与一审同模型」的红线会被
        # 环境变量悄悄绕过。
        explicit = (cfg or {}).get("_second_pass_ladder")
        if explicit:
            return tuple(explicit)
        return ladder_for(cfg)

    def gateway_url(self, cfg: dict) -> str:
        return (cfg.get("gateway_url")
                or os.environ.get("UNWALLED_GATEWAY_URL")
                or "http://100.111.255.71:3001").rstrip("/")

    # --- 主入口 ---
    def route(self, prompt: str, system: str | None = None,
              risk_tier: str | None = None,
              decision_id: str | None = None,
              _config: dict | None = None) -> RouteResult:
        """走完整降级链。所有调用前先过日预算闸；全档失败 → fail-closed
        （ESCALATE_HUMAN，绝不静默重派）。"""
        cfg = _config if _config is not None else self.config(risk_tier)
        if not self.budget.allowed(float(cfg.get("daily_budget_usd") or 5.0)):
            return RouteResult(
                status="fail_closed", suggested_action="ESCALATE_HUMAN",
                reason="budget_exhausted", model_id=None, config=cfg,
                config_cache_hit=bool(cfg.get("cache_hit")),
                daily_spent_usd=self.budget.spent)
        url = self.gateway_url(cfg)
        timeout_s = int(cfg.get("timeout_s") or 170)
        ladder = self.ladder(cfg)
        attempts: list[Attempt] = []
        for model_id in ladder:
            tries = 0
            while True:
                code, rc, body, stderr = self.transport(
                    url, model_id, prompt, system, timeout_s)
                err = classify_failure(code, rc, stderr) if rc else None
                if rc == 0 and code is not None and 200 <= code < 300:
                    try:
                        data = json.loads(body)
                        usage = data.get("usage") or {}
                        text = ((data.get("choices") or [{}])[0]
                                .get("message") or {}).get("content") or ""
                    except (json.JSONDecodeError, IndexError):
                        err, detail = "gateway_error", "响应不是合法 JSON"
                    else:
                        if not text.strip():
                            err, detail = "gateway_error", "响应无文本内容"
                        else:
                            attempts.append(Attempt(
                                model_id=model_id, error_class=None,
                                at=self._ts()))
                            if not self.budget.record(cfg, usage, model_id):
                                return RouteResult(
                                    status="fail_closed",
                                    suggested_action="ESCALATE_HUMAN",
                                    reason="per_call_budget_exceeded",
                                    attempts=attempts, config=cfg,
                                    config_cache_hit=bool(cfg.get("cache_hit")),
                                    daily_spent_usd=self.budget.spent,
                                    usage=usage)
                            return RouteResult(
                                status="ok", text=text.strip(),
                                model_id=model_id, attempts=attempts,
                                config=cfg,
                                config_cache_hit=bool(cfg.get("cache_hit")),
                                daily_spent_usd=self.budget.spent, usage=usage)
                if err is None:
                    err = classify_failure(code, rc, stderr)
                detail = (stderr or body or "")[-200:]
                attempts.append(Attempt(model_id=model_id,
                                        error_class=err, detail=detail,
                                        http_code=code, at=self._ts()))
                if err in ("rate_limited", "timeout"):
                    break               # 换档（429/timeout 不在同档重试）
                if tries >= len(BACKOFF_SEQ_S):
                    break
                self.sleeper(BACKOFF_SEQ_S[tries])
                tries += 1
                if tries >= 3:
                    break               # 3 次尝试用完（4s 为换档前冷却）
        result = RouteResult(
            status="fail_closed", suggested_action="ESCALATE_HUMAN",
            reason="ladder_exhausted", attempts=attempts, model_id=None,
            config=cfg, config_cache_hit=bool(cfg.get("cache_hit")),
            daily_spent_usd=self.budget.spent)
        if decision_id and self.conn is not None:
            apply_decision_model_id(self.conn, decision_id, None)
        return result

    @staticmethod
    def _ts() -> str:
        from datetime import datetime, timezone, timedelta
        return datetime.now(timezone(timedelta(hours=8))) \
            .isoformat(timespec="seconds")

    # --- 队列化隔离（定稿 §4：绝不在调度 tick / 写事务内联） ---
    def submit(self, prompt: str, system: str | None = None,
               risk_tier: str | None = None) -> Future:
        """投递到独立恢复队列线程；调用方拿 future，写投影在其返回后做。"""
        with self._queue_lock:
            cfg = self.config(risk_tier)
            version = (cfg.get("source"), cfg.get("version"),
                       cfg.get("model_id"), cfg.get("concurrency_limit"),
                       cfg.get("timeout_s"), cfg.get("gateway_url"),
                       cfg.get("per_call_budget_usd"), cfg.get("daily_budget_usd"))
            if self._queue is None or self._queue_version != version:
                # 不取消旧队列中正在执行的 future；worker 已独立持有预算快照。
                # 当前/最近版本队列保存供 shutdown 显式回收。
                if self._queue is not None:
                    self._retired_queues.append(self._queue)
                self._worker_router = RecoveryLLMRouter(
                    conn=None, transport=self.transport, sleeper=self.sleeper,
                    ladder=self._ladder)
                self._worker_router.budget._daily_spent = self.budget.spent
                self._queue = RecoveryLLMQueue(
                    self._worker_router,
                    max_workers=int(cfg.get("concurrency_limit") or 2))
                self._queue_version = version
            return self._queue.submit(prompt, system, risk_tier,
                                      config=cfg)

    def shutdown_queue(self) -> None:
        with self._queue_lock:
            if self._queue is not None:
                self._queue.shutdown()
                self._queue = None
                self._worker_router = None
            for queue in self._retired_queues:
                queue.shutdown()
            self._retired_queues.clear()
            self._queue_version = None


class RecoveryLLMQueue:
    """独立 LLM 调用队列（并发上限=配置 concurrency_limit）。

    调度 tick 只 submit + 收 future，不内联等待慢调用拖死全循环。
    """

    def __init__(self, router: RecoveryLLMRouter, max_workers: int = 2):
        self.router = router
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, max_workers),
            thread_name_prefix="recovery-llm")
        self._lock = threading.Lock()

    def submit(self, prompt: str, system: str | None = None,
               risk_tier: str | None = None, config: dict | None = None) -> Future:
        return self._pool.submit(self.router.route, prompt, system, risk_tier,
                                 _config=config)

    def shutdown(self, wait: bool = True) -> None:
        self._pool.shutdown(wait=wait)
