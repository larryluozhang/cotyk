"""CONFIG-DRIFT 配置对账单测（2026-11-29 双幽灵实证）。

覆盖：
1. realm 幽灵：data/realms/<name>/task-ledger.db 存在但 realms.json
   未登记 → medium 卡（detail 含目录名 + 修复指引）；登记后自动核销；
2. registry↔runner 桥漂移：valid_pairs 有 pair 无 runner 条目 → medium
   卡（detail 含建议条目模板）；runner 有、registry 无 pair → low 卡；
3. 桥健康：连续 N 次不可达 → low 卡（含 base 与最后错误）；未达阈值
   不产卡；恢复可达自动核销；
4. 去重：同一漂移项（kind+主体）已有未决卡不重复刷（仍一张卡）；
5. 漂移消失自动核销：修复配置后下一轮对账卡转 resolved，inbox 投影
   不再出卡；
6. provision_realm「库已存在但未注册」报错文案含修复指引。

运行：cd task-ledger && PYTHONPATH=. python3 tests/test_config_reconcile.py
"""
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import config_reconcile as cr  # noqa
from ledger.config_reconcile import (ConfigReconcileHook,  # noqa
                                     inbox_config_drift_cards, reconcile)

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def fresh_env():
    """临时 data_root + runner.json + resource_registry.json + 内存库。"""
    tmp = Path(tempfile.mkdtemp(prefix="config-reconcile-test-"))
    data_root = tmp / "data"
    (data_root / "realms").mkdir(parents=True)
    runner_cfg = tmp / "runner.json"
    registry = tmp / "resource_registry.json"
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return tmp, data_root, runner_cfg, registry, conn


def write_runner(path: Path, bridges: dict):
    path.write_text(json.dumps({"bridges": bridges}))


def write_registry(path: Path, pairs: list):
    path.write_text(json.dumps({"valid_pairs": pairs}))


def mk_realm_dir(data_root: Path, name: str, *, registered: bool):
    d = data_root / "realms" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "task-ledger.db").write_bytes(b"SQLite format 3\x00")
    reg_path = data_root / "realms" / "realms.json"
    registry = {"realms": {}}
    if reg_path.exists():
        registry = json.loads(reg_path.read_text())
    if registered:
        registry["realms"][name] = {"realm_epoch": 1}
    reg_path.write_text(json.dumps(registry))


def open_cards(conn):
    return [c for c in inbox_config_drift_cards(conn)]


# ---------- 1. realm 幽灵 ----------
def test_realm_ghost_card_and_actionable():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        mk_realm_dir(data_root, "family", registered=False)
        write_runner(runner_cfg, {})
        write_registry(registry, [])
        result = reconcile(conn, data_root=data_root,
                           runner_cfg_path=runner_cfg,
                           registry_path=registry, probe=False)
        cards = open_cards(conn)
        assert len(cards) == 1, cards
        card = cards[0]
        assert card["kind"] == "config_drift"
        assert card["drift_kind"] == "realm_ghost"
        assert card["severity"] == "medium"
        assert card["subject"] == "family"
        assert "family" in card["detail"] and "realms.json" in card["detail"]
        # 指引可直接照抄：含补登记 JSON 片段与 provision 重跑
        assert '"family"' in card["suggested_action"]
        assert "realm_epoch" in card["suggested_action"]
        assert "provision_realm" in card["suggested_action"]
        assert result["drift_count"] == 1
        ok("realm 幽灵产卡且指引可照抄")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_realm_ghost_registered_no_card():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        mk_realm_dir(data_root, "family", registered=True)
        write_runner(runner_cfg, {})
        write_registry(registry, [])
        result = reconcile(conn, data_root=data_root,
                           runner_cfg_path=runner_cfg,
                           registry_path=registry, probe=False)
        assert result["drift_count"] == 0
        assert open_cards(conn) == []
        ok("realm 已登记零卡")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 2. registry↔runner 桥漂移 ----------
def test_bridge_missing_in_runner_card():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        # 146:codex 桥实际在跑（registry 有 pair）但 runner.json 漏配
        write_runner(runner_cfg, {"mac": {"base": "http://mac:9100",
                                          "token_file": "data/bridge-mac.token"}})
        write_registry(registry, [["mac", "claude"], ["146", "codex"]])
        result = reconcile(conn, data_root=data_root,
                           runner_cfg_path=runner_cfg,
                           registry_path=registry, probe=False)
        cards = open_cards(conn)
        missing = [c for c in cards
                   if c["drift_kind"] == "bridge_missing_in_runner"]
        assert len(missing) == 1, cards
        card = missing[0]
        assert card["severity"] == "medium"
        assert card["subject"] == "146:codex"
        assert "146:codex" in card["detail"]
        # 建议条目模板可照抄
        assert '"146:codex"' in card["suggested_action"]
        assert "base" in card["suggested_action"]
        assert "token_file" in card["suggested_action"]
        ok("registry 有 pair 无 runner 条目产 medium 卡含模板")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_missing_in_registry_card():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        write_runner(runner_cfg, {"146:codex": {"base": "http://146:9101",
                                                "token_file": "t"}})
        write_registry(registry, [["mac", "claude"]])   # 无 [146,codex]
        result = reconcile(conn, data_root=data_root,
                           runner_cfg_path=runner_cfg,
                           registry_path=registry, probe=False)
        cards = open_cards(conn)
        stale = [c for c in cards
                 if c["drift_kind"] == "bridge_missing_in_registry"]
        assert len(stale) == 1, cards
        assert stale[0]["severity"] == "low"
        assert stale[0]["subject"] == "146:codex"
        ok("runner 有、registry 无 pair 产 low 卡")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_route_for_semantics_bare_host():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        # 裸 host 键 "mac" 经 route_for = mac:claude → pair [mac,claude] 不算漂移
        write_runner(runner_cfg, {"mac": {"base": "http://mac:9100",
                                          "token_file": "t"}})
        write_registry(registry, [["mac", "claude"]])
        result = reconcile(conn, data_root=data_root,
                           runner_cfg_path=runner_cfg,
                           registry_path=registry, probe=False)
        assert result["drift_count"] == 0, open_cards(conn)
        ok("裸 host 键 route_for 语义归一不误报")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 3. 桥健康 ----------
def test_bridge_unhealthy_after_threshold(monkeypatch=None):
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        write_runner(runner_cfg, {"146:codex": {"base": "http://146:9101",
                                                "token_file": "t"}})
        write_registry(registry, [["146", "codex"]])
        # 桥不可达：连续 2 次不产卡，第 3 次产卡
        orig = cr.probe_bridge
        cr.probe_bridge = lambda base, timeout=3.0: (False, "ConnectionRefused")
        try:
            for i in (1, 2):
                result = reconcile(conn, data_root=data_root,
                                   runner_cfg_path=runner_cfg,
                                   registry_path=registry,
                                   unhealthy_threshold=3)
                assert not [c for c in open_cards(conn)
                            if c["drift_kind"] == "bridge_unhealthy"], i
            result = reconcile(conn, data_root=data_root,
                               runner_cfg_path=runner_cfg,
                               registry_path=registry,
                               unhealthy_threshold=3)
        finally:
            cr.probe_bridge = orig
        cards = [c for c in open_cards(conn)
                 if c["drift_kind"] == "bridge_unhealthy"]
        assert len(cards) == 1, open_cards(conn)
        card = cards[0]
        assert card["severity"] == "low"
        assert card["subject"] == "146:codex"
        assert "http://146:9101" in card["detail"]
        assert "ConnectionRefused" in card["detail"]
        assert "http://146:9101" in card["suggested_action"]
        ok("桥连续 3 次不可达产 low 卡含 base 与最后错误")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_unhealthy_recovers_auto_resolve():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        write_runner(runner_cfg, {"146:codex": {"base": "http://146:9101",
                                                "token_file": "t"}})
        write_registry(registry, [["146", "codex"]])
        orig = cr.probe_bridge
        cr.probe_bridge = lambda base, timeout=3.0: (False, "timeout")
        try:
            for _ in range(3):
                reconcile(conn, data_root=data_root,
                          runner_cfg_path=runner_cfg,
                          registry_path=registry, unhealthy_threshold=3)
        finally:
            cr.probe_bridge = orig
        assert [c for c in open_cards(conn)
                if c["drift_kind"] == "bridge_unhealthy"]
        # 桥恢复可达 → 下一轮对账自动核销
        cr.probe_bridge = lambda base, timeout=3.0: (True, "")
        try:
            result = reconcile(conn, data_root=data_root,
                               runner_cfg_path=runner_cfg,
                               registry_path=registry,
                               unhealthy_threshold=3)
        finally:
            cr.probe_bridge = orig
        assert not [c for c in open_cards(conn)
                    if c["drift_kind"] == "bridge_unhealthy"]
        assert any("bridge_unhealthy" in cid for cid in result["resolved"])
        ok("桥恢复可达自动核销")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 4. 去重 ----------
def test_dedup_same_drift_not_duplicated():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        mk_realm_dir(data_root, "family", registered=False)
        write_runner(runner_cfg, {})
        write_registry(registry, [])
        for _ in range(3):
            reconcile(conn, data_root=data_root,
                      runner_cfg_path=runner_cfg,
                      registry_path=registry, probe=False)
        cards = open_cards(conn)
        assert len(cards) == 1, cards     # 同一漂移项刷 3 轮仍一张卡
        row = conn.execute(
            "SELECT COUNT(*) FROM config_drift_cards WHERE status='open'"
        ).fetchone()
        assert row[0] == 1
        ok("同一漂移项已有未决卡不重复刷")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 5. 漂移消失自动核销 ----------
def test_drift_gone_auto_resolve_full():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        mk_realm_dir(data_root, "family", registered=False)
        write_runner(runner_cfg, {})                       # 漏配 146:codex
        write_registry(registry, [["146", "codex"]])
        reconcile(conn, data_root=data_root, runner_cfg_path=runner_cfg,
                  registry_path=registry, probe=False)
        kinds = {c["drift_kind"] for c in open_cards(conn)}
        assert kinds == {"realm_ghost", "bridge_missing_in_runner"}, kinds
        # 修复：realms.json 登记 + runner.json 补条目 → 下一轮全核销
        mk_realm_dir(data_root, "family", registered=True)
        write_runner(runner_cfg, {"146:codex": {"base": "http://146:9101",
                                                "token_file": "t"}})
        result = reconcile(conn, data_root=data_root,
                           runner_cfg_path=runner_cfg,
                           registry_path=registry, probe=False)
        assert open_cards(conn) == []
        assert len(result["resolved"]) == 2
        # 已核销卡保留历史（status=resolved）
        rows = conn.execute(
            "SELECT status FROM config_drift_cards").fetchall()
        assert all(r["status"] == "resolved" for r in rows)
        ok("漂移消失自动核销（含验收：移除 146:codex 产卡、加回核销）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 6. provision_realm 报错文案含指引 ----------
def test_provision_error_carries_guidance():
    from ledger.realm_db import RealmDatabaseRouter
    from ledger.realm_provision import (RealmProvisionError,
                                        provision_realm)
    tmp = Path(tempfile.mkdtemp(prefix="provision-guidance-test-"))
    try:
        router = RealmDatabaseRouter(tmp / "data")
        # 手工造 family 幽灵目录（不登记）
        ghost = tmp / "data" / "realms" / "family"
        ghost.mkdir(parents=True)
        (ghost / "task-ledger.db").write_bytes(b"SQLite format 3\x00")
        try:
            provision_realm(router, "family", admin_token=False)
            raise AssertionError("应抛 RealmProvisionError")
        except RealmProvisionError as exc:
            msg = str(exc)
        assert "已存在但未注册" in msg
        assert "realms.json" in msg and "realm_epoch" in msg
        assert "provision" in msg and ("归档" in msg or "残留" in msg)
        ok("provision_realm 报错文案含修复指引")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- 低频钩子节流 ----------
def test_hook_throttle_and_first_run():
    tmp, data_root, runner_cfg, registry, conn = fresh_env()
    try:
        mk_realm_dir(data_root, "family", registered=False)
        write_runner(runner_cfg, {})
        write_registry(registry, [])
        hook = ConfigReconcileHook(interval_s=3600)
        # 启动第一次必跑
        r1 = hook.maybe_run(conn, data_root=data_root,
                            runner_cfg_path=runner_cfg,
                            registry_path=registry, now_mono=1000.0)
        assert r1 is not None and r1["drift_count"] == 1
        # 间隔内不再跑
        r2 = hook.maybe_run(conn, data_root=data_root,
                            runner_cfg_path=runner_cfg,
                            registry_path=registry, now_mono=1000.0 + 20)
        assert r2 is None
        # 到点再跑
        r3 = hook.maybe_run(conn, data_root=data_root,
                            runner_cfg_path=runner_cfg,
                            registry_path=registry, now_mono=1000.0 + 3601)
        assert r3 is not None
        ok("低频钩子：启动即跑 + 间隔节流")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_realm_ghost_card_and_actionable()
    test_realm_ghost_registered_no_card()
    test_bridge_missing_in_runner_card()
    test_bridge_missing_in_registry_card()
    test_bridge_route_for_semantics_bare_host()
    test_bridge_unhealthy_after_threshold()
    test_bridge_unhealthy_recovers_auto_resolve()
    test_dedup_same_drift_not_duplicated()
    test_drift_gone_auto_resolve_full()
    test_provision_error_carries_guidance()
    test_hook_throttle_and_first_run()
    print(f"\n配置对账单测全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
