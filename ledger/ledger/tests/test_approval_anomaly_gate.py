"""APPROVAL-ANOMALY：批2 服务端确认闸门单测（API 层）。

验收路径：anomaly_flags 非空的 g15 卡 → 批2 无确认参数 → 409；
带 confirm_anomaly=true + confirm_note（≥10 字）→ 放行且写审计事件
（actor/理由/flags 快照）；confirm_note 不足 10 字 → 409。
正常单（flags 为空）不带确认参数照常放行，不受影响。

运行：cd task-ledger && PYTHONPATH=. python3 -m pytest ledger/tests/test_approval_anomaly_gate.py -q
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

try:
    from fastapi.testclient import TestClient
    from ledger.api import create_app
except ModuleNotFoundError:
    TestClient = None

from ledger import Ledger
from ledger.change_risk import ensure_pipeline_schema
from ledger.merge_gate import _hash


def _mk_blocked_mr(L, anomaly_flags=None):
    t = L.create_task("异常交付任务", json.dumps(
        {"repo": "/r", "prompt": "p", "host": "h", "target_branch": "main"}))
    L.transition_task(t, "pending", actor_type="planner")
    aid = L.create_attempt(t, dispatch_id=f"{t}:a1")
    for st in ("dispatched", "running", "reviewing", "awaiting_merge"):
        L.transition_task(t, st, actor_type="d")
    L.conn.execute("UPDATE attempts SET session_key='s1', host_id='h',"
                   " status='completed' WHERE attempt_id=?", (aid,))
    mr = "mr" + "0" * 29
    L.conn.execute(
        "INSERT INTO merge_requests (merge_request_id, task_id, attempt_id,"
        " head_sha, target_branch, target_base_sha, contract_hash, status,"
        " g15_status, g15_token, g15_token_hash, g15_expires_at, risk_tier,"
        " anomaly_flags, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mr, t, aid, "shaHEAD|fp", "main", "shaBASE", "sha256:x",
         "approved", "blocked", "tok2", _hash("tok2"),
         "2099-01-01T00:00:00+00:00", "critical",
         json.dumps(anomaly_flags, ensure_ascii=False)
         if anomaly_flags is not None else None,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    return t, aid, mr


VENV_FLAGS = [{"flag": "env_dir_delivery",
               "detail": "路径含环境目录: .venv-spike/lib/x.py"},
              {"flag": "burst_growth",
               "detail": "交付暴涨：969 个文件 / 248000 新增行"}]


@unittest.skipIf(TestClient is None, "需要 fastapi/httpx")
class AnomalyGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "ledger.db")
        self.ledger = Ledger(self.db)
        ensure_pipeline_schema(self.ledger.conn)
        self.old_db = os.environ.get("LEDGER_DB")
        os.environ["LEDGER_DB"] = self.db
        self.old_auth = os.environ.get("LEDGER_API_AUTH")
        os.environ["LEDGER_API_AUTH"] = "0"  # CP-AUTH-01 单测关鉴权
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        self.ledger.close()
        if self.old_db is None:
            os.environ.pop("LEDGER_DB", None)
            if self.old_auth is None:
                os.environ.pop("LEDGER_API_AUTH", None)
            else:
                os.environ["LEDGER_API_AUTH"] = self.old_auth
        else:
            os.environ["LEDGER_DB"] = self.old_db
        self.tmp.cleanup()

    def _conn(self):
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        return c

    # ---------- 验收主路径：venv 类异常卡批2 被拒（无确认参数） ----------
    def test_venv_anomaly_card_flags_visible_and_approve_rejected(self):
        _, _, mr = _mk_blocked_mr(self.ledger, VENV_FLAGS)
        # 1) inbox 卡带 anomaly_flags
        inbox = self.client.get("/api/v1/inbox").json()
        card = next(i for i in inbox["items"] if i["kind"] == "g15_approval")
        names = [f["flag"] for f in card["anomaly_flags"]]
        self.assertIn("env_dir_delivery", names)
        self.assertIn("burst_growth", names)
        # 2) 批2 无确认参数 → 409
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("异常", r.json()["detail"])
        # 3) 库内状态不变（仍 blocked，确认闸门只挡不写）
        c = self._conn()
        row = c.execute("SELECT g15_status FROM merge_requests").fetchone()
        c.close()
        self.assertEqual(row["g15_status"], "blocked")

    # ---------- confirm_anomaly 缺 true → 409（即使带了 note） ----------
    def test_confirm_flag_missing_true_rejected(self):
        _, _, mr = _mk_blocked_mr(self.ledger, VENV_FLAGS)
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval",
            "confirm_note": "已人工核实环境目录为项目自带"})
        self.assertEqual(r.status_code, 409, r.text)

    # ---------- confirm_note 不足 10 字 → 409 ----------
    def test_note_too_short_rejected(self):
        _, _, mr = _mk_blocked_mr(self.ledger, VENV_FLAGS)
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval",
            "confirm_anomaly": True, "confirm_note": "我看过了"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("10 字", r.json()["detail"])

    # ---------- 确认放行 + 审计事件（actor/理由/flags 快照） ----------
    def test_confirmed_approve_passes_and_audits(self):
        _, _, mr = _mk_blocked_mr(self.ledger, VENV_FLAGS)
        note = "已人工核实 .venv-spike 是合同要求封装的依赖快照"
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval",
            "confirm_anomaly": True, "confirm_note": note})
        self.assertEqual(r.status_code, 200, r.text)
        c = self._conn()
        row = c.execute("SELECT g15_status FROM merge_requests").fetchone()
        dec = c.execute("SELECT * FROM merge_decisions WHERE"
                        " decision='g15_manual_override'").fetchone()
        c.close()
        self.assertEqual(row["g15_status"], "approved")
        ev = json.loads(dec["evidence"])
        conf = ev["anomaly_confirmed"]
        self.assertEqual(conf["note"], note)
        self.assertEqual([f["flag"] for f in conf["flags"]],
                         ["env_dir_delivery", "burst_growth"])
        self.assertIn("actor", conf)
        self.assertEqual(ev["channel"], "app")

    # ---------- 正常单（flags 空）不带确认参数照常放行 ----------
    def test_clean_mr_unchanged_no_confirm_needed(self):
        _, _, mr = _mk_blocked_mr(self.ledger, None)
        inbox = self.client.get("/api/v1/inbox").json()
        card = next(i for i in inbox["items"] if i["kind"] == "g15_approval")
        self.assertEqual(card["anomaly_flags"], [])
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval"})
        self.assertEqual(r.status_code, 200, r.text)
        c = self._conn()
        dec = c.execute("SELECT evidence FROM merge_decisions WHERE"
                        " decision='g15_manual_override'").fetchone()
        c.close()
        # 正常单不夹带 anomaly_confirmed 审计
        self.assertNotIn("anomaly_confirmed", json.loads(dec["evidence"]))

    # ---------- flags 为 NULL 的旧库数据兼容（列后补，老行是 NULL） ----------
    def test_legacy_null_flags_row_treated_clean(self):
        _, _, mr = _mk_blocked_mr(self.ledger, None)
        self.ledger.conn.execute(
            "UPDATE merge_requests SET anomaly_flags=NULL"
            " WHERE merge_request_id=?", (mr,))
        self.ledger.conn.commit()
        r = self.client.post("/api/v1/approve", json={
            "mr_prefix": mr[:8], "token": "tok2", "kind": "g15_approval"})
        self.assertEqual(r.status_code, 200, r.text)


if __name__ == "__main__":
    unittest.main()
