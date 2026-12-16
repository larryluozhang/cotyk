"""Retry Budget + 成本归集（v1.0 规格书 §5 资源治理，AUTO-2）。

- resource_usage 表：三源 token 成本（claude/codex/kimi），cost_confidence
  三档（measured/estimated/unknown），zcode 免费窗记 quota_unit 不记钱；
- 日预算窗口：默认 80% 新任务 / 20% 重试，SQLite 持久化（按北京时间自然日
  分桶，重启不清零，跨日自然翻窗）；
- 重试份额耗尽 → 停止自动返工，保留现场转人工（RetryManager 据此转 blocked）。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 北京时间（全局时间规矩：一切预算/统计以 UTC+8 自然日分桶）
CST = timezone(timedelta(hours=8))

BUDGET_DAILY_USD = float(os.environ.get("RETRY_BUDGET_DAILY_USD", "10"))
NEW_SHARE = float(os.environ.get("RETRY_BUDGET_NEW_SHARE", "0.8"))
RETRY_SHARE = float(os.environ.get("RETRY_BUDGET_RETRY_SHARE", "0.2"))

# 粗略估价表（USD / 1M tokens，estimated 档兜底；无价的记 unknown 不记钱）
EST_RATE_PER_MTOK = {
    "claude": {"input": 3.0, "output": 15.0},
    "codex": {"input": 1.25, "output": 10.0},
}

DDL_RESOURCE_USAGE = """
CREATE TABLE IF NOT EXISTS resource_usage (
  usage_id        TEXT PRIMARY KEY,
  day             TEXT NOT NULL,              -- 北京时间 YYYY-MM-DD
  source          TEXT NOT NULL CHECK (source IN ('claude','codex','kimi','zcode')),
  session_ref     TEXT NOT NULL,
  attempt_id      TEXT,
  task_id         TEXT,
  kind            TEXT NOT NULL DEFAULT 'new' CHECK (kind IN ('new','retry')),
  input_tokens    INTEGER NOT NULL DEFAULT 0,
  output_tokens   INTEGER NOT NULL DEFAULT 0,
  quota_units     REAL NOT NULL DEFAULT 0,    -- zcode 免费窗：只记额度单位
  cost_usd        REAL,                       -- NULL = 不记钱（unknown/免费）
  cost_confidence TEXT NOT NULL DEFAULT 'unknown'
                  CHECK (cost_confidence IN ('measured','estimated','unknown')),
  recorded_at     TEXT NOT NULL,
  UNIQUE(source, session_ref, day)
)"""

DDL_BUDGET_INDEX = "CREATE INDEX IF NOT EXISTS idx_resource_usage_day ON resource_usage(day, kind)"


def today_cst(now: datetime | None = None) -> str:
    d = now or datetime.now(CST)
    return d.astimezone(CST).strftime("%Y-%m-%d")


def migrate_up(conn) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                        " AND name='resource_usage'").fetchone():
        conn.execute(DDL_RESOURCE_USAGE)
    else:
        cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(resource_usage)")}
        if "kind" not in cols:
            conn.execute("ALTER TABLE resource_usage ADD COLUMN kind TEXT"
                         " NOT NULL DEFAULT 'new'")
    conn.execute(DDL_BUDGET_INDEX)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RetryBudget:
    def __init__(self, conn, notify=None, *, daily_usd: float = BUDGET_DAILY_USD,
                 new_share: float = NEW_SHARE, retry_share: float = RETRY_SHARE):
        self.conn = conn
        self.notify = notify or (lambda t: print(t))
        self.daily_usd = daily_usd
        self.new_share = new_share
        self.retry_share = retry_share
        migrate_up(conn)

    # ---------- 记账 ----------
    def record_cost(self, source: str, session_ref: str, *,
                    input_tokens: int = 0, output_tokens: int = 0,
                    quota_units: float = 0.0, cost_usd: float | None = None,
                    cost_confidence: str = "unknown",
                    attempt_id: str | None = None, task_id: str | None = None,
                    kind: str | None = None, day: str | None = None) -> None:
        """幂等 upsert：同 (source, session_ref, day) 重算覆盖，重启不清零。"""
        day = day or today_cst()
        if kind is None and attempt_id:
            att = self.conn.execute(
                "SELECT attempt_no FROM attempts WHERE attempt_id=?",
                (attempt_id,)).fetchone()
            kind = "retry" if att and int(att["attempt_no"] or 1) > 1 else "new"
        kind = kind or "new"
        self.conn.execute(
            "INSERT INTO resource_usage (usage_id, day, source, session_ref,"
            " attempt_id, task_id, kind, input_tokens, output_tokens,"
            " quota_units, cost_usd, cost_confidence, recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(source, session_ref, day) DO UPDATE SET"
            " input_tokens=excluded.input_tokens,"
            " output_tokens=excluded.output_tokens,"
            " quota_units=excluded.quota_units,"
            " cost_usd=excluded.cost_usd,"
            " cost_confidence=excluded.cost_confidence,"
            " attempt_id=COALESCE(excluded.attempt_id, attempt_id),"
            " task_id=COALESCE(excluded.task_id, task_id),"
            " kind=excluded.kind, recorded_at=excluded.recorded_at",
            (uuid.uuid4().hex, day, source, session_ref, attempt_id, task_id,
             kind, input_tokens, output_tokens, quota_units, cost_usd,
             cost_confidence, _now()))
        # FIX-BUDGET-LOCK：记账是旁路动作，必须立刻放锁。原实现只 INSERT
        # 不提交，调用方（G15 worker 的 LLM 线程）随后要等 90s 网络返回，
        # 期间这个写事务一直占着库 —— 同一个 worker 主线程写回结论时
        # 撞 "database is locked"，job 永久停在 REVIEWING（2026-12-08 实测）。
        self.conn.commit()

    def spent(self, kind: str, day: str | None = None) -> float:
        day = day or today_cst()
        r = self.conn.execute(
            "SELECT COALESCE(SUM(COALESCE(cost_usd, 0)), 0) s FROM"
            " resource_usage WHERE day=? AND kind=?", (day, kind)).fetchone()
        return float(r["s"])

    # ---------- 预算闸 ----------
    def check(self, kind: str, day: str | None = None) -> bool:
        """预算份额是否还有余量（新任务/重试各自闸）。"""
        share = self.new_share if kind == "new" else self.retry_share
        return self.spent(kind, day) < self.daily_usd * share

    def exhausted(self, kind: str, day: str | None = None) -> bool:
        return not self.check(kind, day)


# ---------- 三源成本归集 ----------
def collect_claude_usage(projects_root: str | Path) -> list[dict]:
    """~/.claude/projects/**/*.jsonl：逐行 message.usage 累加（measured tokens，
    费用按估价表 estimated）。返回 [{session_ref, input, output}]。"""
    root = Path(projects_root)
    if not root.is_dir():
        return []
    out = {}
    for f in root.glob("**/*.jsonl"):
        inp = outp = 0
        try:
            for line in f.read_text(errors="replace").splitlines():
                try:
                    u = (json.loads(line).get("message") or {}).get("usage") or {}
                except json.JSONDecodeError:
                    continue
                inp += int(u.get("input_tokens") or 0)
                outp += int(u.get("output_tokens") or 0)
        except OSError:
            continue
        if inp or outp:
            out[f.stem] = (inp, outp)
    rate = EST_RATE_PER_MTOK["claude"]
    return [{"source": "claude", "session_ref": ref, "input_tokens": i,
             "output_tokens": o, "cost_usd": (i * rate["input"]
                                              + o * rate["output"]) / 1e6,
             "cost_confidence": "estimated"}
            for ref, (i, o) in sorted(out.items())]


def collect_codex_usage(sessions_root: str | Path) -> list[dict]:
    """~/.codex/sessions/**/rollout-*.jsonl：token_count 事件累加
    （measured tokens，费用 estimated）。"""
    root = Path(sessions_root)
    if not root.is_dir():
        return []
    out = {}
    for f in root.glob("**/rollout-*.jsonl"):
        inp = outp = 0
        try:
            for line in f.read_text(errors="replace").splitlines():
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") != "event_msg":
                    payload = ev.get("payload") or {}
                else:
                    payload = ev.get("payload") or {}
                if (payload.get("type") != "token_count"
                        and ev.get("type") != "token_count"):
                    continue
                tu = payload.get("info") or payload.get("total_token_usage") or {}
                inp += int(tu.get("input_tokens") or 0)
                outp += int(tu.get("output_tokens") or 0)
        except OSError:
            continue
        if inp or outp:
            out[f.stem] = (inp, outp)
    rate = EST_RATE_PER_MTOK["codex"]
    return [{"source": "codex", "session_ref": ref, "input_tokens": i,
             "output_tokens": o, "cost_usd": (i * rate["input"]
                                              + o * rate["output"]) / 1e6,
             "cost_confidence": "estimated"}
            for ref, (i, o) in sorted(out.items())]


def collect_kimi_usage(usage_root: str | Path) -> list[dict]:
    """kimi 桥 session usage：usage.json（{session_ref: {quota_units}}）或
    目录下逐文件。免费窗只记 quota_unit 不记钱 → cost_usd=None/unknown。"""
    root = Path(usage_root)
    if not root.is_dir():
        return []
    entries = []
    for f in sorted(root.glob("**/usage.json")):
        try:
            data = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict) and "quota_units" in data:
            data = {f.parent.name: data}
        if not isinstance(data, dict):
            continue
        for ref, u in data.items():
            if not isinstance(u, dict):
                continue
            entries.append({
                "source": "kimi", "session_ref": ref,
                "input_tokens": int(u.get("input_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0),
                "quota_units": float(u.get("quota_units") or 0),
                "cost_usd": None, "cost_confidence": "unknown"})
    return entries


def sync_costs(conn, *, claude_root=None, codex_root=None, kimi_root=None,
               budget: RetryBudget | None = None) -> int:
    """扫描三源 → resource_usage 幂等入账（session_ref 关联 attempt 定 kind）。
    返回入账条数。"""
    b = budget or RetryBudget(conn)
    entries = []
    if claude_root:
        entries += collect_claude_usage(claude_root)
    if codex_root:
        entries += collect_codex_usage(codex_root)
    if kimi_root:
        entries += collect_kimi_usage(kimi_root)
    n = 0
    for e in entries:
        att = conn.execute(
            "SELECT attempt_id, task_id, attempt_no FROM attempts"
            " WHERE session_key=? ORDER BY attempt_no DESC LIMIT 1",
            (e["session_ref"],)).fetchone()
        b.record_cost(
            e["source"], e["session_ref"],
            input_tokens=e["input_tokens"], output_tokens=e["output_tokens"],
            quota_units=e.get("quota_units", 0.0),
            cost_usd=e.get("cost_usd"), cost_confidence=e["cost_confidence"],
            attempt_id=att["attempt_id"] if att else None,
            task_id=att["task_id"] if att else None,
            kind=("retry" if att and int(att["attempt_no"] or 1) > 1
                  else "new"))
        n += 1
    return n
