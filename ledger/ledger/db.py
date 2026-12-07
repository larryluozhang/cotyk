"""SQLite 连接统一纪律（FIX-LOCKSTORM 2026-11-28）：全仓唯一 connect helper。

背景：调度器 '[lock-heal] exit42' 每晚 170+ 次——多写者（scheduler tick /
API server / G15 评审线程池共享 sqlite 连接）并发写同一库，
busy_timeout 不足 + 连接跨线程共享 → SQLITE_BUSY 即自杀。

纪律（本模块为唯一落点）：
1. 连接禁止跨线程共享：本模块创建的每个连接记录 owner 线程；在其它线程
   使用即抛 CrossThreadConnectionError（早发现，不再静默中毒）。确实需要
   多线程的调用方用 per_thread_connection()（threading.local 每线程一条）。
2. PRAGMA 统一：WAL + busy_timeout ≥ 30000ms + synchronous=NORMAL。
3. 锁冲突重试替代自杀：exec_with_lock_retry() 对 SQLITE_BUSY/LOCKED
   指数退避重试（默认 3 次，总预算 ≤10s），仍失败才上抛；
   [lock-heal] exit42 保留为最后手段，预期触发率归零。
4. 观测：锁等待耗时直方图（p50/p99）进 healthz/stats（db_lock_stats()）。
5. LOCK-CRASH-WAVE3（2026-11-30）：进程级连接登记簿（__init__ 即登记，
   关闭即注销）——锁错误瞬间可 dump 进程内全部连接的 in_transaction
   状态（crash-loop 三波 lsof 只见'自己'的连接，病灶却在进程内某个
   残留事务/旧读快照上，外部 lsof 永远看不见自己线程的事务态）。
   每次锁重试打 [lock-retry] 观测行（waited_ms/attempt/连接标识/
   in_transaction），慢写者是谁从日志直接可读。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time

# ---------- PRAGMA 统一 ----------
BUSY_TIMEOUT_MS = 30000          # 任务铁律：≥ 30000ms
LOCK_RETRY_BUDGET_S = 10.0       # 锁重试总预算（指数退避 3 次 ≤10s）
LOCK_RETRY_ATTEMPTS = 3


def apply_pragmas(conn: sqlite3.Connection, *, read_only: bool = False) -> None:
    """所有连接统一 PRAGMA：WAL（只读连接跳过 journal 切换）+
    busy_timeout≥30s + synchronous=NORMAL（只读连接同样跳过——
    ro 连接上设 synchronous 会 unable to open database file，
    test_backup_restore 实证）。"""
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if not read_only:
        # WAL/synchronous 均为写侧属性；对 ro 连接执行会报错
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA journal_mode = WAL")


# ---------- 连接线程归属（跨线程共享检测） ----------

class CrossThreadConnectionError(sqlite3.ProgrammingError):
    """连接在创建线程之外的线程被使用（4490c3d 病灶：G15/LLM 线程池
    共享主线程连接 → 写必 BUSY 且进程内不可逆中毒）。"""


class GuardedConnection:
    """包装 sqlite3.Connection：记录 owner 线程，跨线程使用即抛错。

    透明代理全部属性/方法（execute/commit/close/in_transaction/...），
    对既有代码零侵入；row_factory 等属性读写透传到底层连接。
    """

    __slots__ = ("_raw", "_owner", "_db_path", "_allow_cross", "_conn_id",
                 "_component", "_closed")

    def __init__(self, raw: sqlite3.Connection, db_path: str,
                 component: str = ""):
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_owner", threading.get_ident())
        object.__setattr__(self, "_db_path", db_path)
        object.__setattr__(self, "_allow_cross", False)
        object.__setattr__(self, "_conn_id",
                           f"{os.getpid()}-{id(raw):x}")
        object.__setattr__(self, "_component", component)
        object.__setattr__(self, "_closed", False)
        _register_conn(self)

    @property
    def conn_id(self) -> str:
        return object.__getattribute__(self, "_conn_id")

    def describe(self) -> str:
        """锁诊断/日志用的连接标识：组件名 + 线程 + 路径尾。"""
        comp = object.__getattribute__(self, "_component") or "?"
        return (f"{comp}#{object.__getattribute__(self, '_conn_id')}"
                f"@t{object.__getattribute__(self, '_owner')}"
                f"({object.__getattribute__(self, '_db_path')})")

    def allow_cross_thread(self) -> None:
        """显式关闭跨线程守卫（逃生门）。

        仅用于"确知在多线程间串行复用同一连接"的合法场景（如并发串行化
        语义测试、看门狗阻塞观测测试）——调用即声明放弃病灶防护，责任
        在调用方。生产代码路径不得调用。
        """
        object.__setattr__(self, "_allow_cross", True)

    def _check_thread(self) -> None:
        if self._allow_cross:
            return
        if threading.get_ident() != self._owner:
            raise CrossThreadConnectionError(
                f"sqlite 连接禁止跨线程使用（owner={self._owner}, "
                f"current={threading.get_ident()}, db={self._db_path}）；"
                f"请用 ledger.db.per_thread_connection() 每线程独立连接，"
                f"或确知串行语义时显式 allow_cross_thread()")

    def execute(self, *args, **kwargs):
        self._check_thread()
        sql = args[0] if args else ""
        # FIX-LOCKSTORM 兜底：autocommit 单语句写锁冲突指数退避重试，不再
        # 只靠 busy_timeout 死等（超时即 BUSY 上抛正是 exit42 病灶）。
        # 仅限非事务中（in_transaction=False）——事务内写由 Ledger._tx 整体
        # 重试，此层若重试会部分重放破坏原子性。
        if _is_write_sql(sql) and not self._raw.in_transaction:
            return exec_with_lock_retry(
                lambda: self._raw.execute(*args, **kwargs), conn=self._raw)
        return self._raw.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._check_thread()
        sql = args[0] if args else ""
        if _is_write_sql(sql) and not self._raw.in_transaction:
            return exec_with_lock_retry(
                lambda: self._raw.executemany(*args, **kwargs), conn=self._raw)
        return self._raw.executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        self._check_thread()
        return self._raw.executescript(*args, **kwargs)

    def commit(self):
        self._check_thread()
        return self._raw.commit()

    def rollback(self):
        self._check_thread()
        return self._raw.rollback()

    def close(self):
        self._check_thread()
        try:
            return self._raw.close()
        finally:
            object.__setattr__(self, "_closed", True)
            _unregister_conn(self)

    def __getattr__(self, name):
        # row_factory / in_transaction / isolation_level 等透传
        return getattr(object.__getattribute__(self, "_raw"), name)

    def __setattr__(self, name, value):
        setattr(self._raw, name, value)

    def __enter__(self):
        self._check_thread()
        self._raw.__enter__()
        return self

    def __exit__(self, *exc):
        self._check_thread()
        return self._raw.__exit__(*exc)


def raw_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    """取 GuardedConnection 内部裸连接（仅限确知线程安全的底层场景）。"""
    if isinstance(conn, GuardedConnection):
        return object.__getattribute__(conn, "_raw")
    return conn


def connect(db_path, *, read_only: bool = False, timeout_s: float = 30.0,
            isolation_level: str | None = "", uri: bool = False,
            guard: bool = True, component: str = "") -> sqlite3.Connection:
    """全仓唯一连接入口：统一 PRAGMA + 线程归属守卫。

    - read_only=True：mode=ro URI 打开（不切换 journal_mode，不建 WAL）；
    - guard=True：跨线程使用即抛 CrossThreadConnectionError（默认开；
      多线程调用方应改用 per_thread_connection 而非关守卫）。
    """
    path = str(db_path)
    # check_same_thread=False：C 层线程检查交给 GuardedConnection 守卫统一
    # 裁决（默认拦跨线程；合法串行场景经 allow_cross_thread 放行）。若保留
    # True，守卫放行后仍被 C 层拦截，逃生门失效。
    if read_only and not uri:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=timeout_s, check_same_thread=False,
                               isolation_level=isolation_level)
    else:
        conn = sqlite3.connect(path if not uri else path, timeout=timeout_s,
                               check_same_thread=False,
                               isolation_level=isolation_level, uri=uri)
    try:
        apply_pragmas(conn, read_only=read_only)
    except sqlite3.Error:
        conn.close()
        raise
    return GuardedConnection(conn, path, component=component) if guard else conn


# ---------- 进程级连接登记簿（LOCK-CRASH-WAVE3） ----------
# 调度器 crash-loop 三波（2026-11-30）的悖论形态：lsof 只见'自己'，
# 病灶是进程内某个残留事务/旧读快照——lsof 看不见进程内事务态。
# 每个 GuardedConnection 创建即登记、close 即注销；锁错误时
# dump_conn_states() 一把列出进程内所有连接的 in_transaction，
# 持锁/持快照者从日志直接可读，不再靠猜。
_registry_lock = threading.Lock()
_conn_registry: list[GuardedConnection] = []


def _register_conn(conn: "GuardedConnection") -> None:
    with _registry_lock:
        _conn_registry.append(conn)


def _unregister_conn(conn: "GuardedConnection") -> None:
    with _registry_lock:
        try:
            _conn_registry.remove(conn)
        except ValueError:
            pass


def dump_conn_states() -> str:
    """进程内全部已登记连接的即时状态（锁错误观测用；只读，永不抛出）。"""
    lines = []
    with _registry_lock:
        conns = list(_conn_registry)
    for conn in conns:
        try:
            raw = object.__getattribute__(conn, "_raw")
            in_tx = bool(raw.in_transaction)
            closed = bool(object.__getattribute__(conn, "_closed"))
            comp = object.__getattribute__(conn, "_component") or "?"
            cid = object.__getattribute__(conn, "_conn_id")
            owner = object.__getattribute__(conn, "_owner")
            path = object.__getattribute__(conn, "_db_path")
            cur = " main-thread" if owner == threading.get_ident() else ""
            lines.append(f"{comp}#{cid}@t{owner}{cur}"
                         f" in_transaction={in_tx} closed={closed}"
                         f" db={os.path.basename(str(path))}")
        except Exception as e:
            lines.append(f"<conn state unreadable: {type(e).__name__}>")
    if not lines:
        lines.append("<no registered connections>")
    return "\n".join(lines)


# ---------- per-thread 连接（threading.local） ----------

_thread_conns = threading.local()
_thread_conns_lock = threading.Lock()
_all_thread_conns: list[sqlite3.Connection] = []   # 进程级登记（close_all 用）


def per_thread_connection(db_path, *, read_only: bool = False) -> sqlite3.Connection:
    """每线程独立连接（threading.local）：同线程复用，跨线程各开各的。

    解决 G15/LLM 线程池"共享主线程连接"病灶——线程池 worker 首次取连接时
    在本线程新建，此后本线程内复用；无任何跨线程共享。
    """
    key = f"{db_path}|ro={read_only}"
    conn = getattr(_thread_conns, "conns", {}).get(key)
    if conn is not None:
        # 底层连接可能已被对端关闭（如测试 teardown）；失效即重开
        try:
            conn.execute("SELECT 1")
            return conn
        except sqlite3.Error:
            _thread_conns.conns.pop(key, None)
    conn = connect(db_path, read_only=read_only)
    if not hasattr(_thread_conns, "conns"):
        _thread_conns.conns = {}
    _thread_conns.conns[key] = conn
    with _thread_conns_lock:
        _all_thread_conns.append(raw_connection(conn))
    return conn


def close_thread_connections() -> None:
    """关闭当前线程经 per_thread_connection 打开的全部连接。"""
    conns = getattr(_thread_conns, "conns", {})
    for conn in conns.values():
        try:
            conn.close()
        except sqlite3.Error:
            pass
    conns.clear()


# ---------- 锁冲突重试（指数退避，替代 exit42 自杀） ----------

_lock_stats_lock = threading.Lock()
_lock_wait_ms: list[float] = []          # 每次重试的等待耗时样本（ms）
_lock_retries = 0                        # 重试总次数
_lock_exhausted = 0                      # 预算耗尽仍失败（上抛）次数
_LOCK_SAMPLE_CAP = 4096                  # 样本上限（环形覆盖，防内存膨胀）


def _is_write_sql(sql: str) -> bool:
    """粗判写语句（INSERT/UPDATE/DELETE/REPLACE/DDL/事务控制）。

    仅用于决定是否给单语句加锁重试；BEGIN/COMMIT/ROLLBACK 等事务控制
    不重试（由 Ledger._tx 整体编排），SELECT/PRAGMA/EXPLAIN 只读直接放行。
    """
    head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    return head in ("INSERT", "UPDATE", "DELETE", "REPLACE",
                    "CREATE", "DROP", "ALTER")


def _is_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def exec_with_lock_retry(fn, *, attempts: int = LOCK_RETRY_ATTEMPTS,
                         budget_s: float = LOCK_RETRY_BUDGET_S,
                         sleeper=time.sleep, conn=None):
    """锁冲突指数退避重试：fn() 抛 SQLITE_BUSY/LOCKED 时 0.1s→0.4s→1.6s
    （总预算 ≤budget_s，默认 10s）重试，非锁错误或预算耗尽原样上抛。

    fn 必须幂等或可整体重入（事务函数典型形态：内部自带 BEGIN/COMMIT/
    ROLLBACK，失败后已回滚干净）。返回 fn 的返回值。

    BUSY-SNAPSHOT-HEAL（2026-11-30）：传入 conn 时，重试前先 ROLLBACK
    重置连接读快照——WAL 下连接若持旧读快照再写入会立即 SQLITE_BUSY
    （busy_timeout 不适用），同连接不回滚重试永不成功（runner.py
    LOCK-HEAL v2 实证的'连接级中毒'源头之一）；回滚后重试即可恢复，
    不再走到 exit42。conn 未传或无打开事务时为零成本 no-op。
    """
    global _lock_retries, _lock_exhausted
    delay = 0.1
    spent = 0.0
    for attempt in range(attempts + 1):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc) or attempt >= attempts:
                if _is_lock_error(exc):
                    with _lock_stats_lock:
                        _lock_exhausted += 1
                raise
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # 回滚失败不遮蔽原始锁错误，按原路径退避重试
            wait = min(delay, max(budget_s - spent, 0.0))
            if wait <= 0:
                with _lock_stats_lock:
                    _lock_exhausted += 1
                raise
            started = time.monotonic()
            sleeper(wait)
            waited_ms = (time.monotonic() - started) * 1000.0
            spent += waited_ms / 1000.0
            # LOCK-CRASH-WAVE3 观测：每次锁重试打一行——等待时长、第几次、
            # 哪个连接、是否事务中、连接标识。三波 crash-loop 缺的就是
            # '谁在等、等了多久、等时谁持锁'的直接证据。
            try:
                desc = (conn.describe() if isinstance(conn, GuardedConnection)
                        else (f"conn={type(conn).__name__}" if conn is not None
                              else "conn=None"))
                in_tx = bool(conn.in_transaction) if conn is not None else "?"
                print(f"[lock-retry] attempt={attempt + 1}/{attempts}"
                      f" waited_ms={waited_ms:.1f} in_transaction={in_tx}"
                      f" {desc}", flush=True)
            except Exception:
                pass
            with _lock_stats_lock:
                _lock_retries += 1
                _lock_wait_ms.append(waited_ms)
                if len(_lock_wait_ms) > _LOCK_SAMPLE_CAP:
                    del _lock_wait_ms[: len(_lock_wait_ms) - _LOCK_SAMPLE_CAP]
            delay *= 4
    raise AssertionError("unreachable")


def _percentile(sorted_samples: list[float], pct: float) -> float:
    if not sorted_samples:
        return 0.0
    idx = min(len(sorted_samples) - 1,
              max(0, int(round(pct / 100.0 * (len(sorted_samples) - 1)))))
    return sorted_samples[idx]


def db_lock_stats() -> dict:
    """锁等待观测：重试/耗尽计数 + 等待耗时 p50/p99（ms）。healthz/stats 用。"""
    with _lock_stats_lock:
        samples = sorted(_lock_wait_ms)
        return {
            "lock_retries_total": _lock_retries,
            "lock_exhausted_total": _lock_exhausted,
            "lock_wait_samples": len(samples),
            "lock_wait_p50_ms": round(_percentile(samples, 50), 2),
            "lock_wait_p99_ms": round(_percentile(samples, 99), 2),
        }


def reset_lock_stats() -> None:
    """测试专用：清零观测计数。"""
    global _lock_retries, _lock_exhausted
    with _lock_stats_lock:
        _lock_wait_ms.clear()
        _lock_retries = 0
        _lock_exhausted = 0
