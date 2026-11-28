"""FED-P0c：registry_reconcile 对账逻辑单测（mock registry 响应）。"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
spec = importlib.util.spec_from_file_location(
    "registry_reconcile", ROOT / "scripts" / "registry_reconcile.py")
rr = importlib.util.module_from_spec(spec)
sys.modules["registry_reconcile"] = rr
spec.loader.exec_module(rr)

NOW = 1_800_000_000
FRESH = NOW - 30      # 心跳新鲜（< 90s）
STALE = NOW - 120     # 心跳超窗（> 90s）


def reg(bridge_id, last_seen=FRESH, status="online"):
    return {"bridge_id": bridge_id, "last_seen": last_seen, "status": status}


LOCAL = {"mac", "mac:codex", "146"}


def test_all_aligned():
    bridges = [reg("mac"), reg("mac:codex"), reg("146")]
    result = rr.reconcile(LOCAL, bridges, now=NOW)
    assert result == {"unregistered": [], "ghost": [], "offline": []}
    assert rr.exit_code(result) == 0


def test_unregistered():
    # 只注册了一座 → 2 座未注册，退出码含 2
    result = rr.reconcile(LOCAL, [reg("mac")], now=NOW)
    assert result["unregistered"] == ["146", "mac:codex"]
    assert result["ghost"] == []
    assert rr.exit_code(result) & rr.EXIT_UNREGISTERED


def test_ghost():
    # 注册表里有清单外的桥 → 幽灵注册，退出码含 3
    result = rr.reconcile(LOCAL, [reg("mac"), reg("rogue-bridge")], now=NOW)
    assert result["ghost"] == ["rogue-bridge"]
    assert result["unregistered"] == ["146", "mac:codex"]
    assert rr.exit_code(result) & rr.EXIT_GHOST


def test_offline_heartbeat():
    # last_seen 超 90s / status=offline → 心跳异常，退出码含 4
    bridges = [reg("mac"), reg("mac:codex", last_seen=STALE), reg("146", status="offline")]
    result = rr.reconcile(LOCAL, bridges, now=NOW)
    assert result["offline"] == ["146", "mac:codex"]
    assert rr.exit_code(result) & rr.EXIT_OFFLINE


def test_combined_exit_code():
    # 未注册 + 幽灵 + 心跳同时发生 → 按位或 2|3|4 = 7
    bridges = [reg("mac", last_seen=STALE), reg("rogue")]
    result = rr.reconcile(LOCAL, bridges, now=NOW)
    assert rr.exit_code(result) == 7


def test_dry_run_sends_no_alert(monkeypatch, capsys):
    # --dry-run 不得触碰飞书通道
    called = []
    monkeypatch.setattr(rr, "send_alert", lambda text, runner: called.append(text) or True)
    monkeypatch.setattr(rr, "fetch_registry_bridges",
                        lambda url, realm, token: [reg("mac")])
    code = rr.main(["--dry-run"])
    assert code == 2
    assert called == []          # dry-run 零告警
    out = capsys.readouterr().out
    assert "--dry-run" in out and "未注册" in out


def test_non_dry_run_sends_alert(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(rr, "send_alert", lambda text, runner: called.append(text) or True)
    monkeypatch.setattr(rr, "fetch_registry_bridges",
                        lambda url, realm, token: [reg("mac")])
    code = rr.main([])
    assert code == 2
    assert called and "未注册桥" in called[0]


def test_local_bridge_ids_app_bridges(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "ROOT", tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data/runner.json").write_text(
        '{"bridges":{"mac":{},"146":{}},"feishu":{}}')
    # app-bridges.json 不存在 → 跳过并记日志
    runner = rr.load_json(tmp_path / "data/runner.json")
    ids, notes = rr.local_bridge_ids(runner, None)
    assert ids == {"mac", "146"} and any("app-bridges" in n for n in notes)
    # 存在则并入期望集合
    (tmp_path / "data/app-bridges.json").write_text(
        '{"bridges":[{"bridge_id":"mac:kimi-native"}]}')
    app = rr.load_json(tmp_path / "data/app-bridges.json")
    ids, notes = rr.local_bridge_ids(runner, app)
    assert ids == {"mac", "146", "mac:kimi-native"}
