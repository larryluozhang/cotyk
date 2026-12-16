"""ADR-REALM-v1 §7-5：Realm Epoch Fence + Memos Scope（2026-11-20）。

三件事（ADR §2 ADR-REALM-003 / §3）：
1. **Realm Fence**：realm_id + realm_epoch 贯穿所有对象（tasks/attempts/
   events/artifacts/validations[幂等]/capability_grants）。写入经 BEFORE
   INSERT 触发器自动盖当前 realm 戳（单进程多库，库选择来自验证后的
   Realm Context，绝不来自客户端 realm_id——D4）；消费端重验，旧 epoch
   实例/异步任务拒写（T6）。迁移兼容：无 realm 头的旧请求经 M5 适配器
   映射到 default realm 放行，realm_id 不突然变必填。
2. **控制面单写者租约**：realm_control_plane_lease 防备份恢复脑裂——
   恢复/迁移时 realm_epoch 递增，旧 epoch 持有者 renew 即被栅栏
   （复用 session_scheduler_leases 的 acquire/assert/renew 语义）。
   FIX-20261128（backlog d6bf770 实证）：holder 进程死亡后租约行残留，
   继任者被尸体反复围栏、owner 手工 DELETE 止血——现 acquire 按
   「过期 / 本机死 pid」双通道接管（leader_epoch+1 落 takeover 事件，
   旧 holder 复活凭旧 epoch 断言/续租即被栅栏，防双脑）；写者须按
   TTL/2 周期 renew 续租（lease_until 不再停滞）。
3. **Memos 隔离**：不做硬隔离，检索层过滤（语义检索之前，非 prompt 层）。
   scope = {realm_id, knowledge_scope, project_id, include_legacy}；
   判不了的存量标 legacy_unclassified，默认不参与检索，不清空历史。

时间引用统一东八区语义，存储仍 ISO（schema 惯例）；租约过期比较一律
解析 ISO 后按 UTC 时间比较，不做字符串比较（跨时区/格式偏移失真）。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from ledger.event_writer import insert_event

DEFAULT_REALM_ID = "default"
LEGACY_REALM_ID = DEFAULT_REALM_ID  # 列默认值残留的旧常量（REALM 改造前）

# Fence 覆盖表（ADR §2 对象清单中账本实际拥有的部分）
FENCED_TABLES = ("tasks", "attempts", "events", "artifacts",
                 "validations", "capability_grants")

LEASE_TTL_SECONDS = 120
CONTROL_PLANE_AGGREGATE = "control_plane_lease"


class RealmFenceError(RuntimeError):
    """realm_id/epoch 与当前 Realm Context 不符——T2/T3/T6 栅栏拒绝。"""


class ControlPlaneFenced(RuntimeError):
    """控制面租约被取代/过期/epoch 落后——旧写者必须停止写。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_instant(value) -> Optional[datetime]:
    """把 ISO8601 字符串/aware datetime 解析为 aware UTC instant。

    naive 按 UTC 解释；不可解析返回 None（调用方按保守策略处理）。
    租约比较统一走解析后的 instant，不做字符串比较——146 时钟漂移实证
    的 datetime('now') 与带时区 ISO 字符串混比失真防线。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _lease_live(lease_until, instant: datetime) -> bool:
    """现有租约在 instant 是否仍有效；解析失败按存活（保守，防误接管）。"""
    parsed = _parse_instant(lease_until)
    if parsed is None:
        return True
    return parsed > instant


def _holder_host_pid(holder: Optional[str],
                     holder_host: Optional[str] = None) -> Optional[int]:
    """本机 runner holder 返回 pid；跨机/异名 holder 返回 None（等过期）。"""
    if not holder or not str(holder).startswith("runner:"):
        return None
    suffix = str(holder)[len("runner:"):]
    if "@" in suffix:
        host, _, pid_text = suffix.rpartition("@")
        if host != socket.gethostname():
            return None  # holder 串自带主机且非本机
    else:
        pid_text = suffix
        if holder_host and holder_host != socket.gethostname():
            return None  # 行内 holder_host 表明跨机
    if not pid_text.isdigit():
        return None
    return int(pid_text)


def _holder_process_dead(holder: Optional[str],
                         holder_host: Optional[str] = None,
                         pid_alive=None) -> bool:
    """holder 是否为「本机 runner:<pid> 且进程已死」。pid_alive 可注入（测试）。"""
    pid = _holder_host_pid(holder, holder_host)
    if pid is None:
        return False
    if pid_alive is not None:
        return not pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False  # 进程存在但属他人
    except OSError:
        return False
    return False


def _ensure_lease_host_column(conn: sqlite3.Connection) -> None:
    """lease 行落 holder 主机名（跨机 holder 跳过本机 pid 存活性判定）。"""
    columns = {row[1] for row in conn.execute(
        "PRAGMA table_info(realm_control_plane_lease)")}
    if "holder_host" not in columns:
        conn.execute("ALTER TABLE realm_control_plane_lease"
                     " ADD COLUMN holder_host TEXT")


def _renew_interval(prev: Optional[float], ttl_seconds: int,
                    now_monotonic: float) -> Optional[float]:
    """续租节流：上次+TTL/2 到点返 now_monotonic（该续），否则返 prev；首次立即续。"""
    if ttl_seconds <= 0:
        return None
    interval = max(ttl_seconds / 2.0, 0.1)
    if prev is None or now_monotonic - prev >= interval:
        return now_monotonic
    return prev


def _ddl(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS realm_state ("
        " realm_id TEXT PRIMARY KEY,"
        " realm_epoch INTEGER NOT NULL DEFAULT 1,"
        " created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS realm_control_plane_lease ("
        " realm_id TEXT PRIMARY KEY,"
        " holder TEXT NOT NULL,"
        " leader_epoch INTEGER NOT NULL DEFAULT 1,"
        " lease_until TEXT NOT NULL,"
        " heartbeat_at TEXT NOT NULL)")


def _add_columns(conn: sqlite3.Connection) -> None:
    for table in FENCED_TABLES:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns:
            continue  # 表尚未建（migrate 顺序敏感时跳过，core 已先执行 schema.sql）
        if "realm_id" not in columns:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN realm_id TEXT"
                f" NOT NULL DEFAULT '{DEFAULT_REALM_ID}'")
        if "realm_epoch" not in columns:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN realm_epoch INTEGER"
                f" NOT NULL DEFAULT 1")


def _backfill_realm_drift(conn: sqlite3.Connection) -> None:
    """存量清扫：realm_state 已是 UUID 真源时，把 'default'/NULL 残留行
    统一回填为真源（幂等——真源行不受影响，可重复执行）。

    这是缝隙①的兜底：SQLite 不支持 ALTER COLUMN DEFAULT，旧库列默认值
    'default' 仍留在 schema 里，但新 INSERT 落下的 'default' 会被戳触发器
    即时改写（见 _install_stamping_triggers），本函数清掉触发器安装前
    落下的历史残留。
    """
    truth = conn.execute(
        "SELECT realm_id, realm_epoch FROM realm_state LIMIT 1").fetchone()
    if not truth or truth["realm_id"] == LEGACY_REALM_ID:
        return  # 真源尚为占位符（未做 M0 身份迁移）——不清扫
    for table in FENCED_TABLES:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns or "realm_id" not in columns:
            continue
        conn.execute(
            f"UPDATE {table} SET realm_id = ?, realm_epoch = ?"
            f" WHERE realm_id = ? OR realm_id IS NULL",
            (truth["realm_id"], truth["realm_epoch"], LEGACY_REALM_ID))


def _install_stamping_triggers(conn: sqlite3.Connection) -> None:
    """AFTER INSERT 触发器：新行 realm 戳与真源不符时即时改写。

    账本库即 Realm Context 真源（D4）：INSERT 落下的 realm_id 为 NULL
    或旧常量 'default'（含旧库列默认值落进来的行）时，无条件改写为
    realm_state 当前值（realm_id + realm_epoch），不要求 epoch=1——旧
    条件「='default' AND epoch=1」的缺陷是依赖 epoch 默认值恰好为 1，
    触发器未安装前的残留行与 epoch 默认值漂移时防线失效。显式提供
    非 default 值的 INSERT（跨 realm 栅栏测试/迁移工具）不受改写。
    AFTER INSERT：BEFORE 阶段行尚无 rowid，无法就地 UPDATE。
    """
    for table in FENCED_TABLES:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns or "realm_id" not in columns:
            continue
        # IF NOT EXISTS 幂等：多连接并发初始化同一账本库时，DROP+CREATE
        # 非原子会撞 "trigger already exists"（10 线程并发建 Ledger 实证
        # flaky）。触发器定义稳定，无需先 DROP——存在即跳过。
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS trg_{table}_realm_stamp"
            f" AFTER INSERT ON {table}"
            f" WHEN NEW.realm_id IS NULL"
            f"   OR NEW.realm_id = '{LEGACY_REALM_ID}'"
            f" BEGIN"
            f"  UPDATE {table} SET realm_id = (SELECT realm_id FROM realm_state"
            f"   LIMIT 1), realm_epoch = (SELECT realm_epoch FROM realm_state"
            f"   LIMIT 1) WHERE rowid = NEW.rowid;"
            f" END")


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等迁移：realm_state 默认行（M0）+ fenced 表加列（M5）
    + 戳触发器 + 存量 'default' 残留清扫（可重复执行）。"""
    _ddl(conn)
    if not conn.execute("SELECT 1 FROM realm_state LIMIT 1").fetchone():
        now = _now()
        conn.execute(
            "INSERT OR IGNORE INTO realm_state(realm_id, realm_epoch,"
            " created_at, updated_at) VALUES (?,?,?,?)",
            (os.environ.get("LEDGER_REALM_ID", DEFAULT_REALM_ID), 1, now, now))
    _add_columns(conn)
    _backfill_realm_drift(conn)
    _install_stamping_triggers(conn)
    _ensure_lease_host_column(conn)


def get_realm_state(conn: sqlite3.Connection) -> tuple[str, int]:
    row = conn.execute(
        "SELECT realm_id, realm_epoch FROM realm_state LIMIT 1").fetchone()
    if not row:
        raise RealmFenceError("realm_state 为空——账本库未完成 realm 迁移")
    return row["realm_id"], row["realm_epoch"]


def bump_realm_epoch(conn: sqlite3.Connection) -> int:
    """迁移/备份恢复时递增 epoch（ADR-REALM-001）；旧 epoch 实例随后被栅栏。

    同事务失效在租的控制面租约持有者（防脑裂的机制面）。
    """
    cur = conn.execute("BEGIN IMMEDIATE")
    try:
        realm_id, epoch = get_realm_state(conn)
        new_epoch = epoch + 1
        now = _now()
        conn.execute(
            "UPDATE realm_state SET realm_epoch=?, updated_at=? WHERE realm_id=?",
            (new_epoch, now, realm_id))
        conn.execute(
            "UPDATE realm_control_plane_lease SET leader_epoch=?"
            " WHERE realm_id=?", (new_epoch, realm_id))
        conn.execute("COMMIT")
        return new_epoch
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def verify_realm(conn: sqlite3.Connection,
                 claimed_realm_id: Optional[str],
                 claimed_epoch: Optional[int]) -> tuple[str, int]:
    """服务端建立 Verified Realm Context（ADR-REALM-002 的账本侧实现）。

    规则（T2/T3/T6）：
    - 未声明（旧客户端/M5 适配器）→ 映射 default realm，放行；
    - realm_id 不符 → RealmFenceError（拒绝，不泄露对侧信息）;
    - epoch 落后（旧 epoch 实例/旧异步消息）→ RealmFenceError；
    - epoch 超前 → RealmFenceError（伪造/异常）。
    """
    realm_id, epoch = get_realm_state(conn)
    if claimed_realm_id is None and claimed_epoch is None:
        return realm_id, epoch
    if claimed_realm_id is not None and claimed_realm_id != realm_id:
        raise RealmFenceError("realm mismatch")
    if claimed_epoch is None:
        return realm_id, epoch
    if claimed_epoch != epoch:
        raise RealmFenceError(
            f"realm epoch mismatch: claimed {claimed_epoch}, current {epoch}")
    return realm_id, epoch


# ---------- 控制面单写者租约 ----------

def acquire_control_plane_lease(conn: sqlite3.Connection, holder: str, *,
                                ttl_seconds: int = LEASE_TTL_SECONDS,
                                now: Optional[datetime] = None,
                                pid_alive=None,
                                takeover_reason_out: Optional[list] = None) -> int:
    """单写者租约：同刻只允许一个控制面（runner/调度器）写本 realm。

    备份恢复脑裂防线：epoch 已被 bump 的旧持有者 renew/assert 即 fenced。

    接管（takeover）判定——现有 holder 满足任一即接管（FIX-20261128）：
    a) lease_until 过期（解析 ISO 按 UTC instant 比较，非字符串比较）；
    b) holder 为本机 runner:<pid> 且进程已死（os.kill(pid, 0) 探测；
       跨机 holder 跳过此判定，只能靠过期）。接管把 leader_epoch+1 并落
       control_plane_lease_taken_over 事件（旧 holder 复活凭旧 epoch
       assert/renew 即被栅栏，防双脑）。pid_alive 可注入（测试）。
    """
    instant = now or datetime.now(timezone.utc)
    until = (instant + timedelta(seconds=ttl_seconds)).isoformat()
    timestamp = instant.isoformat()
    realm_id, _ = get_realm_state(conn)
    with_conn_immediate(conn)
    try:
        _ensure_lease_host_column(conn)
        row = conn.execute(
            "SELECT * FROM realm_control_plane_lease WHERE realm_id=?",
            (realm_id,)).fetchone()
        _, current_epoch = get_realm_state(conn)
        prev_epoch = int(row["leader_epoch"]) if row else 0
        holder_host = row["holder_host"] if row and "holder_host" in row.keys() \
            else None
        takeover_reason = None
        if row and row["holder"] != holder:
            if _lease_live(row["lease_until"], instant):
                if _holder_process_dead(row["holder"], holder_host, pid_alive):
                    takeover_reason = "holder_process_dead"
                else:
                    raise ControlPlaneFenced(
                        "another control-plane writer holds the lease:"
                        f" {row['holder']}")
            else:
                takeover_reason = "lease_expired"
        if row and prev_epoch < current_epoch and takeover_reason is None:
            raise ControlPlaneFenced(
                "lease holder epoch is behind current realm epoch")
        # 接管/换手/ realm epoch 落后一律 +1（fencing token 单调递增）；
        # 同 holder 租约仍存活的重获取幂等（同 epoch 仅顺延 lease_until）。
        takeover = row is not None and (
            takeover_reason is not None or prev_epoch < current_epoch)
        if not row:
            next_epoch = 1
        elif takeover or row["holder"] != holder \
                or not _lease_live(row["lease_until"], instant):
            next_epoch = prev_epoch + 1
        else:
            next_epoch = prev_epoch
        conn.execute(
            "INSERT INTO realm_control_plane_lease"
            " (realm_id, holder, leader_epoch, lease_until, heartbeat_at,"
            " holder_host)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(realm_id) DO UPDATE SET holder=excluded.holder,"
            " leader_epoch=excluded.leader_epoch, lease_until=excluded.lease_until,"
            " heartbeat_at=excluded.heartbeat_at,"
            " holder_host=excluded.holder_host",
            (realm_id, holder, next_epoch, until, timestamp,
             socket.gethostname()))
        if takeover:
            _record_lease_takeover(
                conn, realm_id, old_holder=row["holder"],
                old_epoch=prev_epoch, new_holder=holder,
                new_epoch=next_epoch,
                reason=takeover_reason or "realm_epoch_catchup",
                occurred_at=timestamp)
        if takeover_reason_out is not None:
            takeover_reason_out.append(takeover_reason)
        conn.execute("COMMIT")
        return next_epoch
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _record_lease_takeover(conn: sqlite3.Connection, realm_id: str, *,
                           old_holder: str, old_epoch: int, new_holder: str,
                           new_epoch: int, reason: str,
                           occurred_at: str) -> None:
    """接管事件：events 表追加（aggregate=realm_id，version=新 epoch）。

    同事务落账（acquire 的 BEGIN IMMEDIATE 内）；写失败不阻断接管本身。
    """
    # R2 单一口径：租约接管事件与全库事件同一 writer、同一 heads 版本轨道。
    # 原实现借 realm epoch 当 aggregate_version 直写 events：与 heads 轨道
    # 互不知情，漂移后同聚合下一个 writer 事件撞 UNIQUE，且守护测试红。
    # event_id 仍为 lease-takeover-<realm>-<epoch>：同 epoch 已留痕即跳过
    # （原 ON CONFLICT DO NOTHING 的幂等语义不变），epoch 只进 payload。
    event_id = f"lease-takeover-{realm_id}-{new_epoch}"
    try:
        if conn.execute("SELECT 1 FROM events WHERE event_id=?",
                        (event_id,)).fetchone() is None:
            insert_event(
                conn, CONTROL_PLANE_AGGREGATE, realm_id,
                "control_plane_lease_taken_over",
                actor_type="system", actor_id=new_holder,
                occurred_at=occurred_at, recorded_at=_now(), event_id=event_id,
                payload={"old_holder": old_holder, "old_epoch": old_epoch,
                         "new_holder": new_holder, "new_epoch": new_epoch,
                         "reason": reason})
    except sqlite3.Error as exc:
        print(f"[realm] lease takeover event write failed: {exc}", flush=True)


def with_conn_immediate(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def assert_control_plane_lease(conn: sqlite3.Connection, holder: str,
                               epoch: int) -> None:
    instant = datetime.now(timezone.utc)
    realm_id, current_epoch = get_realm_state(conn)
    row = conn.execute(
        "SELECT * FROM realm_control_plane_lease WHERE realm_id=?",
        (realm_id,)).fetchone()
    if (not row or row["holder"] != holder
            or int(row["leader_epoch"]) != epoch
            or int(row["leader_epoch"]) < current_epoch
            or not _lease_live(row["lease_until"], instant)):
        raise ControlPlaneFenced("control-plane identity/epoch/lease is stale")


def renew_control_plane_lease(conn: sqlite3.Connection, holder: str,
                              epoch: int,
                              ttl_seconds: int = LEASE_TTL_SECONDS,
                              now: Optional[datetime] = None) -> int:
    instant = now or datetime.now(timezone.utc)
    with_conn_immediate(conn)
    try:
        realm_id, current_epoch = get_realm_state(conn)
        row = conn.execute(
            "SELECT * FROM realm_control_plane_lease WHERE realm_id=?",
            (realm_id,)).fetchone()
        if (not row or row["holder"] != holder
                or int(row["leader_epoch"]) != epoch):
            raise ControlPlaneFenced("control-plane ownership changed")
        if epoch < current_epoch:
            raise ControlPlaneFenced("lease holder epoch is behind realm epoch")
        next_epoch = epoch + int(not _lease_live(row["lease_until"], instant))
        conn.execute(
            "UPDATE realm_control_plane_lease SET lease_until=?, heartbeat_at=?,"
            " leader_epoch=? WHERE realm_id=? AND holder=? AND leader_epoch=?",
            ((instant + timedelta(seconds=ttl_seconds)).isoformat(),
             instant.isoformat(), next_epoch, realm_id, holder, epoch))
        conn.execute("COMMIT")
        return next_epoch
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def renew_control_plane_lease_if_due(conn: sqlite3.Connection, holder: str,
                                     epoch: int, last_renew_monotonic,
                                     *, ttl_seconds: int = LEASE_TTL_SECONDS,
                                     now_monotonic: Optional[float] = None):
    """按 TTL/2 周期节流续租：到点 renew 返 (新 epoch, 新节流时刻)。

    返回 (epoch, last_renew_monotonic)——未到期原样返回，调用方每 tick
    无脑调用即可（2026-11-28 实证：holder 获得租约后 lease_until 停滞
    不续，租约半残后任何抖动都放大成围栏风暴）。
    """
    import time as _time
    now_mono = _time.monotonic() if now_monotonic is None else now_monotonic
    due = _renew_interval(last_renew_monotonic, ttl_seconds, now_mono)
    if due is None or due == last_renew_monotonic:
        return epoch, last_renew_monotonic
    new_epoch = renew_control_plane_lease(conn, holder, epoch,
                                          ttl_seconds=ttl_seconds)
    return new_epoch, due


# ---------- 异步任务消费端重验（T6） ----------

def fenced_tasks(conn: sqlite3.Connection,
                 task_ids: list[str]) -> dict[str, str]:
    """返回 {task_id: 拒绝原因}——对象 realm 戳与当前 Realm Context 不符的
    异步任务（旧 epoch 实例恢复后继续写的场景）。"""
    realm_id, epoch = get_realm_state(conn)
    fenced: dict[str, str] = {}
    for task_id in task_ids:
        row = conn.execute(
            "SELECT realm_id, realm_epoch FROM tasks WHERE task_id=?",
            (task_id,)).fetchone()
        if not row:
            continue
        obj_realm = row["realm_id"] or DEFAULT_REALM_ID
        if obj_realm != realm_id:
            fenced[task_id] = f"realm mismatch: {obj_realm}"
        elif int(row["realm_epoch"] or 1) != epoch:
            fenced[task_id] = (
                f"stale epoch: task {row['realm_epoch']}, realm {epoch}")
    return fenced


# ---------- Memos 检索层过滤（ADR §3） ----------

LEGACY_UNCLASSIFIED = "legacy_unclassified"
KNOWLEDGE_SCOPES = ("principal", "project", "realm", LEGACY_UNCLASSIFIED)


def build_memos_scope(realm_id: str, *, project_id: Optional[str] = None,
                      knowledge_scope: Optional[str] = None,
                      include_legacy: bool = False) -> dict:
    """构造检索前过滤 scope（发给 memos 服务，语义检索之前生效）。

    principal scope 单 Owner 时可跨项目用；project scope 默认限本项目。
    """
    scope: dict = {"realm_id": realm_id, "include_legacy": include_legacy}
    if project_id:
        scope["project_id"] = project_id
    if knowledge_scope:
        if knowledge_scope not in KNOWLEDGE_SCOPES:
            raise ValueError(f"unknown knowledge_scope: {knowledge_scope}")
        scope["knowledge_scope"] = knowledge_scope
    return scope


def classify_memo_metadata(item: dict, realm_id: str, *,
                           project_id: Optional[str] = None) -> dict:
    """存量渐进分类：有 realm_id 的补全缺省 scope；判不了的标
    legacy_unclassified，不清空历史（ADR §3）。"""
    meta = dict(item.get("metadata") or {})
    if not meta.get("realm_id"):
        return {"realm_id": realm_id,
                "knowledge_scope": LEGACY_UNCLASSIFIED,
                "project_id": meta.get("project_id") or project_id,
                **{k: v for k, v in meta.items()
                   if k not in ("realm_id", "knowledge_scope", "project_id")}}
    meta.setdefault("knowledge_scope", LEGACY_UNCLASSIFIED)
    meta.setdefault("project_id", project_id)
    return meta


def filter_memo_results(items: list, realm_id: str, *,
                        project_id: Optional[str] = None,
                        include_legacy: bool = False) -> list:
    """防御性二次过滤（memos 服务端过滤失守时的账本侧兜底）。

    - realm_id 不符 → 丢弃（T5：无法检索他 Realm 私有记忆）；
    - legacy_unclassified → 默认丢弃，include_legacy 显式开启才放行
      （存量渐进，不清空但也不默认进上下文）。
    """
    kept = []
    for item in items:
        meta = (item.get("metadata") or {}) if isinstance(item, dict) else {}
        item_realm = meta.get("realm_id")
        scope = meta.get("knowledge_scope")
        if item_realm is None:
            # 无 realm 元数据的裸记录：按 legacy_unclassified 处理
            # （保守侧默认排除，include_legacy 显式开启才放行）
            if not include_legacy:
                continue
        elif item_realm != realm_id:
            continue
        if scope == LEGACY_UNCLASSIFIED and not include_legacy:
            continue
        if scope == "project" and project_id \
                and meta.get("project_id") \
                and meta["project_id"] != project_id:
            continue
        kept.append(item)
    return kept


# ---------- CLI：python3 -m ledger.realm provision（ADR-REALM-v1 §7-6） ----------

def main(argv: Optional[list] = None) -> int:
    """realm 管理 CLI。

    provision --name family --display "家人"
        开通新 realm：全量迁移建库 + realm_state 注册 + 管理员 token
        （明文只写 data/realm-<id>.dispatcher.token 0600，绝不入库/入 git）。
    list
        列出已注册 realm（name/display/任务数/成员数/创建时间）。
    """
    import argparse
    import json as _json
    import sys as _sys
    from ledger.realm_db import RealmDatabaseRouter, from_env
    from ledger import realm_provision as _rp

    parser = argparse.ArgumentParser(prog="python3 -m ledger.realm")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_prov = sub.add_parser("provision", help="开通新 realm")
    p_prov.add_argument("--name", required=True,
                        help="realm_id（[a-z0-9][a-z0-9-]，如 family）")
    p_prov.add_argument("--display", default=None, help="展示名（如 家人）")
    p_prov.add_argument("--no-admin-token", action="store_true",
                        help="不签发管理员 token")
    p_list = sub.add_parser("list", help="列出已注册 realm")
    p_list.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    router = from_env()
    if args.cmd == "provision":
        try:
            result = _rp.provision_realm(
                router, args.name, display=args.display,
                admin_token=not args.no_admin_token)
        except (_rp.RealmProvisionError, Exception) as exc:  # noqa: BLE001
            print(f"provision 失败: {exc}", file=_sys.stderr)
            return 1
        print(f"realm 已开通: {result['realm_id']}"
              f"（epoch {result['realm_epoch']}，display={result['realm_display']}）")
        print(f"  库文件: {result['db_path']}")
        if result.get("token_file"):
            print(f"  管理员 token 文件: {result['token_file']}（0600，勿入 git）")
            if result.get("token"):
                print(f"  一次性展示 token（仅此一次，请立即复制保存）:")
                print(f"    {result['token']}")
        return 0
    if args.cmd == "list":
        realms = _rp.list_realms(router)
        if args.json:
            print(_json.dumps(realms, ensure_ascii=False, indent=2))
        else:
            for r in realms:
                print(f"{r['name']:<16} epoch={r['realm_epoch']}"
                      f"  tasks={r['task_count']}  members={r['member_count']}"
                      f"  display={r['realm_display']}"
                      f"  created={r['created_at']}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
