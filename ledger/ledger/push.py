"""Push 通知基建（安卓实时性第五刀·基建半刀，AND-RT-05A）。

组成：
- device_push 表：设备注册/注销/查询（app 端真接 FCM 留后续单，本刀只留接口位）；
- Push Dispatcher：订阅 events 生命周期事件，按事件类型生成 push_outbox 记录；
  只推重要事件（turn completed / approval required / blocked），绝不推 token delta；
- PushProvider 抽象：Mock（写 outbox 模拟发送，可审计）/ FCM 骨架（凭证从环境变量读，
  缺凭证 isAvailable=False 优雅降级）；OEM（华为/小米/OPPO/vivo）留接口注释；
- 发送重试：指数退避 3 次。

G0 验收见 ledger/tests/test_push_infra.py。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJT = timezone(timedelta(hours=8))

DDL_DEVICE_PUSH = """
CREATE TABLE IF NOT EXISTS device_push (
  device_id           TEXT PRIMARY KEY,
  push_provider       TEXT NOT NULL CHECK (push_provider IN
    ('mock', 'fcm', 'huawei', 'xiaomi', 'oppo', 'vivo', 'none')),
  push_token          TEXT NOT NULL,
  app_installation_id TEXT,
  registered_at       TEXT NOT NULL,
  last_seen_at        TEXT NOT NULL
)
"""

DDL_PUSH_OUTBOX = """
CREATE TABLE IF NOT EXISTS push_outbox (
  outbox_id       TEXT PRIMARY KEY,
  event_type      TEXT NOT NULL,           -- ledger events.event_type（来源事件）
  aggregate_type  TEXT NOT NULL,
  aggregate_id    TEXT NOT NULL,
  device_id       TEXT NOT NULL REFERENCES device_push(device_id),
  provider        TEXT NOT NULL,
  push_kind       TEXT NOT NULL,           -- turn_completed/approval_required/task_blocked
  payload_json    TEXT NOT NULL DEFAULT '{}',
  status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
    ('pending', 'sent', 'failed', 'skipped')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT,
  sent_at         TEXT,
  last_error      TEXT,
  created_at      TEXT NOT NULL
)
"""

DDL_OUTBOX_INDEXES = (
  "CREATE INDEX IF NOT EXISTS idx_push_outbox_pending "
  "ON push_outbox(status, next_attempt_at)",
  "CREATE INDEX IF NOT EXISTS idx_push_outbox_device "
  "ON push_outbox(device_id, created_at)",
)

_TABLES = ("device_push", "push_outbox")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bjt(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(BJT).isoformat()
    except ValueError:
        return iso


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def migrate_up(conn: sqlite3.Connection) -> None:
    """幂等升级：device_push + push_outbox 两张表与索引，重复跑不炸。"""
    if not all(_table_exists(conn, t) for t in _TABLES):
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(DDL_DEVICE_PUSH)
            conn.execute(DDL_PUSH_OUTBOX)
            for stmt in DDL_OUTBOX_INDEXES:
                conn.execute(stmt)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


# ---------- 设备注册（app 端接口位：Android 真接 FCM 后调这些入口） ----------

PROVIDERS = ("mock", "fcm", "huawei", "xiaomi", "oppo", "vivo", "none")


def register_device(conn: sqlite3.Connection, *, device_id: str,
                    push_provider: str, push_token: str,
                    app_installation_id: str | None = None) -> dict:
    """注册/刷新设备推送凭据（Upsert：同 device_id 刷新 token 与 last_seen）。"""
    if push_provider not in PROVIDERS:
        raise ValueError(f"非法 push_provider: {push_provider}")
    if not device_id.strip() or not push_token.strip():
        raise ValueError("device_id 与 push_token 不能为空")
    now = _now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO device_push (device_id, push_provider, push_token,"
            " app_installation_id, registered_at, last_seen_at)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(device_id) DO UPDATE SET push_provider=excluded.push_provider,"
            " push_token=excluded.push_token,"
            " app_installation_id=excluded.app_installation_id,"
            " last_seen_at=excluded.last_seen_at",
            (device_id, push_provider, push_token, app_installation_id, now, now),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    row = conn.execute("SELECT * FROM device_push WHERE device_id=?",
                       (device_id,)).fetchone()
    return device_dict(row)


def unregister_device(conn: sqlite3.Connection, device_id: str) -> bool:
    """注销设备（删除注册及其未发送 outbox，已发送记录保留审计）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "DELETE FROM push_outbox WHERE device_id=? AND status='pending'",
            (device_id,))
        cur = conn.execute("DELETE FROM device_push WHERE device_id=?", (device_id,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return cur.rowcount > 0


def list_devices(conn: sqlite3.Connection,
                 device_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM device_push"
    args: tuple = ()
    if device_id:
        sql += " WHERE device_id=?"
        args = (device_id,)
    rows = conn.execute(sql + " ORDER BY registered_at", args).fetchall()
    return [device_dict(r) for r in rows]


def device_dict(row: sqlite3.Row) -> dict:
    return {
        "device_id": row["device_id"],
        "push_provider": row["push_provider"],
        "push_token": row["push_token"],
        "app_installation_id": row["app_installation_id"],
        "registered_at": _bjt(row["registered_at"]),
        "last_seen_at": _bjt(row["last_seen_at"]),
    }


# ---------- Provider 抽象 ----------
# interface PushProvider { isAvailable(); register(); send(); }
# OEM 路线留接口位（spec §3.4）：HuaweiPushProvider/XiaomiPushProvider/
# OppoPushProvider/VivoPushProvider —— 各自实现本抽象即可接入，
# 无 GMS 设备按分发渠道选择；均不可用时回退 HTTP 补齐（现有 WebSocket 恢复协议）。

class PushProvider(ABC):
    name: str = "base"

    @abstractmethod
    def is_available(self) -> bool:
        """凭证/服务可用才返回 True；不可用时 dispatcher 跳过并降级。"""

    @abstractmethod
    def register(self) -> dict:
        """获取推送注册凭据（app 端 SDK 职责；服务端 mock 用）。"""

    @abstractmethod
    def send(self, push_token: str, payload: dict) -> dict:
        """发送一条 push；失败抛异常，由 dispatcher 记账并重试。"""


class MockPushProvider(PushProvider):
    """模拟通道：不外发，发送成功落 outbox（status=sent），全程可审计。"""

    name = "mock"

    def is_available(self) -> bool:
        return True

    def register(self) -> dict:
        return {"provider": self.name, "push_token": f"mock-{uuid.uuid4().hex}"}

    def send(self, push_token: str, payload: dict) -> dict:
        return {"ok": True, "provider": self.name, "mock": True,
                "token": push_token, "payload": payload}


class FcmPushProvider(PushProvider):
    """FCM 骨架：凭证从环境变量读（FCM_SERVER_KEY 或
    GOOGLE_APPLICATION_CREDENTIALS），缺凭证 is_available=False 优雅降级。
    真实 FCM 发送留后续单（无凭证环境不实现）。"""

    name = "fcm"

    def __init__(self, server_key: str | None = None):
        import os
        self._server_key = server_key or os.environ.get("FCM_SERVER_KEY")

    def is_available(self) -> bool:
        return bool(self._server_key)

    def register(self) -> dict:
        if not self.is_available():
            raise RuntimeError("FCM 凭证未配置（FCM_SERVER_KEY），无法注册")
        return {"provider": self.name,
                "push_token": f"fcm-pending-{uuid.uuid4().hex}"}

    def send(self, push_token: str, payload: dict) -> dict:
        if not self.is_available():
            raise RuntimeError("FCM 凭证未配置（FCM_SERVER_KEY）")
        # 骨架占位：真实 FCM HTTP v1 发送留后续单，避免无凭证环境伪造成功。
        raise RuntimeError("FCM 真实发送未实现（AND-RT-05A 骨架，留后续单）")


PROVIDER_REGISTRY: dict[str, PushProvider] = {
    "mock": MockPushProvider(),
    "fcm": FcmPushProvider(),
}


# ---------- Push Dispatcher ----------

# 只推重要事件（spec：turn completed / approval required / blocked）；
# 绝不推 token delta（events 里本就无 token 级事件，此映射为白名单，
# 未列出的事件一律不生成 push）。
PUSH_WORTHY = {
    # attempt 完成 = agent 一轮 turn 结束
    "attempt.completed": "turn_completed",
    # 需要人工审批（awaiting_merge）
    "task.awaiting_merge": "approval_required",
    # 任务被阻塞（含返工 attempt 耗尽/人工介入）
    "task.blocked": "task_blocked",
}

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1.0  # 指数退避：1s, 2s, 4s


class PushDispatcher:
    """订阅 events → 生成 outbox → 按 provider 发送（含重试）。

    事件游标用 events.rowid 增量拉取（事务性事件表天然有序）。
    """

    def __init__(self, conn: sqlite3.Connection,
                 providers: dict[str, PushProvider] | None = None,
                 sleep=time.sleep):
        self.conn = conn
        self.providers = providers or PROVIDER_REGISTRY
        self._sleep = sleep
        self._last_rowid = 0

    # --- 事件订阅 ---
    def scan_events(self) -> list[dict]:
        """增量读取新事件；对 push-worthy 事件按注册设备生成 outbox 行。

        返回本轮生成的 outbox 行数。
        """
        rows = self.conn.execute(
            "SELECT rowid, event_type, aggregate_type, aggregate_id,"
            " occurred_at, payload_json FROM events WHERE rowid > ?"
            " ORDER BY rowid", (self._last_rowid,)).fetchall()
        if not rows:
            return []
        generated: list[str] = []
        for row in rows:
            self._last_rowid = max(self._last_rowid, row["rowid"])
            kind = PUSH_WORTHY.get(row["event_type"])
            if not kind:
                continue  # 白名单外（含一切 token delta 类）绝不推
            for device in list_devices(self.conn):
                generated.append(self._enqueue(row, device, kind))
        return generated

    def _enqueue(self, event: sqlite3.Row, device: dict, kind: str) -> str:
        outbox_id = f"push-{uuid.uuid4().hex}"
        provider = device["push_provider"]
        # payload 最小化（spec §3.2）：不含敏感 transcript，仅定位信息
        payload = {
            "kind": kind,
            "aggregate_type": event["aggregate_type"],
            "aggregate_id": event["aggregate_id"],
            "event_type": event["event_type"],
            "occurred_at": _bjt(event["occurred_at"]),
        }
        # provider 不可用（如 FCM 缺凭证）→ 优雅降级：记账为 skipped，可审计
        prov = self.providers.get(provider)
        status = "pending" if prov and prov.is_available() else "skipped"
        self.conn.execute(
            "INSERT INTO push_outbox (outbox_id, event_type, aggregate_type,"
            " aggregate_id, device_id, provider, push_kind, payload_json,"
            " status, next_attempt_at, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (outbox_id, event["event_type"], event["aggregate_type"],
             event["aggregate_id"], device["device_id"], provider, kind,
             json.dumps(payload, ensure_ascii=False), status, _now(), _now()))
        return outbox_id

    # --- 发送（指数退避 3 次） ---
    def flush_outbox(self) -> dict:
        """发送所有到期 pending 行；失败退避重试，3 次后标 failed。"""
        now = _now()
        rows = self.conn.execute(
            "SELECT * FROM push_outbox WHERE status='pending'"
            " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            " ORDER BY created_at", (now,)).fetchall()
        sent = failed = 0
        for row in rows:
            if self._send_one(row):
                sent += 1
            else:
                failed += 1
        return {"sent": sent, "failed": failed}

    def _send_one(self, row: sqlite3.Row) -> bool:
        prov = self.providers.get(row["provider"])
        payload = json.loads(row["payload_json"])
        device = self.conn.execute(
            "SELECT push_token FROM device_push WHERE device_id=?",
            (row["device_id"],)).fetchone()
        if device is None:
            # 设备已注销：记账为 failed（注销时 pending 行已清理，此为兜底）
            self.conn.execute(
                "UPDATE push_outbox SET status='failed', attempts=?,"
                " last_error='设备已注销' WHERE outbox_id=?",
                (MAX_ATTEMPTS, row["outbox_id"]))
            return False
        push_token = device["push_token"]
        attempts = row["attempts"]
        while attempts < MAX_ATTEMPTS:
            attempts += 1
            try:
                if prov is None:
                    raise RuntimeError(f"无可用 provider: {row['provider']}")
                prov.send(push_token, payload)
                self.conn.execute(
                    "UPDATE push_outbox SET status='sent', attempts=?,"
                    " sent_at=?, last_error=NULL WHERE outbox_id=?",
                    (attempts, _now(), row["outbox_id"]))
                return True
            except Exception as exc:  # 记账后按指数退避重试
                last_error = f"attempt {attempts}: {exc}"
                if attempts >= MAX_ATTEMPTS:
                    self.conn.execute(
                        "UPDATE push_outbox SET status='failed', attempts=?,"
                        " last_error=? WHERE outbox_id=?",
                        (attempts, last_error, row["outbox_id"]))
                    return False
                delay = BACKOFF_BASE_SECONDS * (2 ** (attempts - 1))
                self._sleep(delay)
                self.conn.execute(
                    "UPDATE push_outbox SET attempts=?, last_error=?,"
                    " next_attempt_at=? WHERE outbox_id=?",
                    (attempts, last_error,
                     (datetime.now(timezone.utc)
                      + timedelta(seconds=delay)).isoformat(),
                     row["outbox_id"]))
        return False


def outbox_sample(conn: sqlite3.Connection, limit: int = 10) -> list[dict]:
    """审计视图：最近 outbox 行（时间为北京时间）。"""
    rows = conn.execute(
        "SELECT * FROM push_outbox ORDER BY created_at DESC LIMIT ?",
        (limit,)).fetchall()
    items = []
    for r in rows:
        items.append({
            "outbox_id": r["outbox_id"],
            "push_kind": r["push_kind"],
            "event_type": r["event_type"],
            "aggregate_id": r["aggregate_id"],
            "device_id": r["device_id"],
            "provider": r["provider"],
            "status": r["status"],
            "attempts": r["attempts"],
            "payload": json.loads(r["payload_json"]),
            "last_error": r["last_error"],
            "created_at": _bjt(r["created_at"]),
            "sent_at": _bjt(r["sent_at"]),
        })
    return items
