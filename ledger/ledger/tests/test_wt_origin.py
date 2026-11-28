"""FIX-WT-ORIGIN 测试：worktree origin 诊断与 empty_delivery 打回归因。"""
import json

import pytest

from ledger import wt_origin
from ledger.core import Ledger
from ledger.dispatch import Dispatcher


def test_resolve_canonical_url_passthrough():
    url = "ssh://larry@100.111.255.71/~/git-repos/task-ledger.git"
    assert wt_origin.resolve_canonical(url) == url


def test_resolve_canonical_local_path_falls_to_central():
    assert wt_origin.resolve_canonical("/home/larry/task-ledger") == \
        wt_origin.CENTRAL_DEFAULT


def test_origin_drifted_local_path():
    assert wt_origin.origin_drifted("/home/larry/cp-port-01/task-ledger",
                                    wt_origin.CENTRAL_DEFAULT)
    assert wt_origin.origin_drifted("", wt_origin.CENTRAL_DEFAULT)


def test_origin_drifted_central_ok():
    assert not wt_origin.origin_drifted(wt_origin.CENTRAL_DEFAULT,
                                        wt_origin.CENTRAL_DEFAULT)
    assert not wt_origin.origin_drifted(wt_origin.CENTRAL_DEFAULT + "/",
                                        wt_origin.CENTRAL_DEFAULT)


def test_diagnose_drifted_origin_via_fake_ssh():
    # 模拟 worker 主机：worktree origin 指向本地 hub 克隆
    def fake_ssh(host, cmd):
        if "remote get-url" in cmd:
            return 0, "/home/larry/cp-port-01/task-ledger\nbridge/abc\n"
        return 0, ""
    d = wt_origin.diagnose("/mnt/x/wt", "/home/larry/task-ledger",
                           host="asus", ssh=fake_ssh)
    assert d["status"] == "origin_drift"
    assert d["origin_url"] == "/home/larry/cp-port-01/task-ledger"


def test_diagnose_ok_origin():
    def fake_ssh(host, cmd):
        if "remote get-url" in cmd:
            return 0, wt_origin.CENTRAL_DEFAULT + "\nbridge/abc\n"
        if "ls-remote" in cmd:
            return 0, "abc123\trefs/heads/bridge/abc\n"
        return 1, "err"
    d = wt_origin.diagnose("/mnt/x/wt", "/home/larry/task-ledger",
                           host="asus", ssh=fake_ssh)
    assert d["status"] == "ok"
    assert d["central_has_branch"] is True


def test_diagnose_unknown_when_wt_path_empty():
    d = wt_origin.diagnose("", "/home/larry/task-ledger", ssh=lambda h, c: (0, ""))
    assert d["status"] == "unknown"


def test_origin_drift_comment_names_canonical_and_command():
    c = wt_origin.origin_drift_comment(wt_origin.CENTRAL_DEFAULT, "/wt/x")
    assert "origin_drift" in c
    assert "set-url" in c and wt_origin.CENTRAL_DEFAULT in c


def _mk_ledger(tmp_path):
    return Ledger(str(tmp_path / "ledger.db"))


def test_empty_delivery_origin_drift_comment_reaches_rework(tmp_path, monkeypatch):
    """空交付 + origin 漂移 → rework_feedback 带 origin_drift 评语与诊断证据。"""
    ledger = _mk_ledger(tmp_path)
    contract = {"repo": "/home/larry/task-ledger", "prompt": "p"}
    task_id = ledger.create_task("wt-origin-test", json.dumps(contract),
                                 force_dup=True)
    attempt_id = ledger.create_attempt(task_id, backend="claude",
                                       dispatch_id="disp-wt-origin-1")
    ledger.transition_attempt(attempt_id, "launching", actor_type="dispatcher")
    ledger.transition_attempt(attempt_id, "running", actor_type="dispatcher")
    for st in ("pending", "dispatched", "running"):
        ledger.transition_task(task_id, st, actor_type="dispatcher")

    disp = Dispatcher(ledger, bridges={}, notify=lambda *_: None,
                      ssh=lambda host, cmd: (0, ""))
    monkeypatch.setattr(disp, "_deliverable_files_done", lambda a: False)
    monkeypatch.setattr(disp, "_commit_delivery", lambda a: False)
    monkeypatch.setattr(disp, "_cumulative_delivery", lambda a: False)
    monkeypatch.setattr(disp, "_detect_dir_drift",
                        lambda a, repo: (False, "", "/mnt/x/wt"))
    monkeypatch.setattr(wt_origin, "diagnose",
                        lambda *a, **k: {"status": "origin_drift",
                                         "origin_url": "/hub/clone",
                                         "canonical": wt_origin.CENTRAL_DEFAULT,
                                         "branch": "bridge/x",
                                         "central_has_branch": None,
                                         "detail": "drift"})

    # reject-feedback-01 之后 Dispatcher._sa/_st 走 guarded 转换（断言
    # scheduler 租约）；单测先认领租约再触发完成路径。
    disp.session_allocator._claim_scheduler()
    disp._complete_attempt(attempt_id)

    rows = list(ledger.conn.execute(
        "SELECT kind, meta_json, attempt_id, task_id FROM artifacts"
        " WHERE task_id=? OR attempt_id=?", (task_id, attempt_id)))
    kinds = [r["kind"] for r in rows]
    assert "origin_drift" in kinds
    fb = [json.loads(r["meta_json"])["comments"][0]
          for r in rows if r["kind"] == "rework_feedback"]
    assert any("set-url" in c and wt_origin.CENTRAL_DEFAULT in c for c in fb)
    ev = [r for r in rows if r["kind"] == "origin_drift"][0]
    assert json.loads(ev["meta_json"])["origin_diag"]["origin_url"] == "/hub/clone"
