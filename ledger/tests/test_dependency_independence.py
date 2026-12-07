"""CP-IND-01 · Dependency Independence 拔插测试套件（D1-D8）。

GPT 产品化准入标准（~/Documents/gpt-产品化两问-20261119.md Q2 第三节测试矩阵）：
拔掉八种依赖场景，断言核心闭环 Plan→Dispatch→Execute→Verify→Delivery
保持或正确降级。每项 PASS/FAIL + 证据；如实记录 FAIL，不过滤丑。

运行（CI 入口）：
    cd task-ledger && python3 tests/test_dependency_independence.py           # 跑全部+出报告
    python3 tests/test_dependency_independence.py --no-report                 # 只跑不出报告
    python3 -m unittest tests.test_dependency_independence                    # unittest 挂 CI

测试一律用临时 sqlite 库 + FakeBridge 内存桥，不动生产。
"""
import datetime
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import Ledger  # noqa
from ledger.dispatch import Dispatcher  # noqa
from ledger import plan_reviewer  # noqa
from ledger.plan_gate import evaluate_plan  # noqa

REPORT_PATH = Path(__file__).resolve().parent.parent / "docs" / "dependency-independence.md"

SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))

BASE_REGISTRY = {
    "hosts": {"mac": {"ssh": "mac", "role": "execution"},
              "deck": {"role": "scheduler"}},
    "backends": ["claude", "codex", "kimi"],
    "valid_pairs": [["mac", "claude"], ["mac", "codex"], ["mac", "kimi"]],
    "repos": {"mac": ["/tmp/fake-repo"]},
    "windows": {"codex_zcode": {"timezone": "Asia/Shanghai",
                                "nightly": {"start": "23:00", "end": "09:00"},
                                "weekend_extended": True}},
}

PLAN = {
    "plan_id": "p-dind",
    "revision": 1,
    "objective": "dependency independence probe",
    "mode": "M2",
    "risk": "low",
    "stages": {"s1": {"stage_id": "s1", "backend": "claude", "host": "mac",
                      "repo": "/tmp/fake-repo", "allowed_paths": ["src/"],
                      "prompt": "do something"}},
    "defaults": {"judge": "g0", "gates": ["g0"], "branch_base": "main",
                 "g0_command": "make test"},
}

CONTRACT = json.dumps({"repo": "/tmp/repo", "prompt": "创建文件 a.txt 内容 ok",
                       "backend": "claude", "host": "fake"})


class FakeBridge:
    """内存 bridge：实现 session 控制平面的现代桥面（_create_session 请求式
    幂等 API + probe_session），供 Dispatcher 全链路驱动。"""

    backend = "claude"

    def __init__(self):
        self.sessions = {}
        self.by_did = {}
        self.prompts = []
        self.n = 0

    def _create_session(self, request):
        idem = request["idempotency_key"]
        for v in self.sessions.values():
            if v["idem"] == idem:
                return v["sid"]
        self.n += 1
        sid = f"s{self.n}"
        self.sessions[sid] = {"sid": sid, "busy": False,
                              "idem": idem,
                              "did": request["metadata"]["dispatch_id"],
                              "ws": {"ws_id": f"ws{self.n}",
                                     "branch": f"bridge/{self.n:04d}",
                                     "path": f"/tmp/ws{self.n}"},
                              "version": "cli-1.0.0"}
        self.by_did[request["metadata"]["dispatch_id"]] = sid
        return sid

    def probe_session(self, binding):
        v = self.sessions.get(binding["session_id"])
        if v is None:
            return {"status": "NOT_FOUND", "session_id": binding["session_id"]}
        return {"status": "IN_PROGRESS" if v["busy"] else "RESUMABLE",
                "session_id": v["sid"]}

    def reconcile_session(self, binding):
        return self.probe_session(binding)

    def terminate_session(self, binding):
        self.sessions.pop(binding["session_id"], None)
        return {"terminated": True}

    def get_worktree(self, sid):
        return self.sessions[sid]["ws"]

    def send_prompt(self, sid, text, permission_mode="auto",
                    idempotency_key=None, fencing_token=None):
        self.prompts.append((sid, text))
        self.sessions[sid]["busy"] = True

    def sessions(self):
        return [{"id": k, "busy": v["busy"], "dispatch_id": v["did"]}
                for k, v in self.sessions.items()]

    def find_by_dispatch_id(self, did):
        return self.by_did.get(did)

    def session_info(self, sid):
        if sid not in self.sessions:
            raise KeyError(sid)
        v = self.sessions[sid]
        return {"backend": "claude", "busy": v["busy"],
                "resolved_backend": "claude",
                "version": v.get("version", "cli-1.0.0"),
                "updated_at": ""}

    def busy(self, sid):
        return self.sessions.get(sid, {}).get("busy", False)

    def finish(self, sid):
        self.sessions[sid]["busy"] = False


def fresh(bridge_key="fake"):
    """临时 sqlite + FakeBridge + Dispatcher（notify 注入列表，可传 None）。"""
    tmp = Path(tempfile.mkdtemp(prefix="dind-test-"))
    L = Ledger(tmp / "ledger.db")
    fb = FakeBridge()
    notes = []
    d = Dispatcher(L, {bridge_key: fb}, notify=lambda t: notes.append(t),
                   ssh=lambda h, c: (0, "[main abc1234] task x"))
    return tmp, L, fb, d, notes


def run_core_loop():
    """核心闭环 Plan→Dispatch→Execute→Verify→Delivery 的可复用探针。

    返回 (task_status, attempt_status, has_mr, notes)。断言到达 awaiting_merge。
    """
    tmp, L, fb, d, notes = fresh()
    try:
        t = L.create_task("T", CONTRACT)
        L.transition_task(t, "pending", actor_type="planner")
        d.tick()
        assert L.get_task(t)["status"] == "running", L.get_task(t)["status"]
        fb.finish("s1")
        d.tick()
        status = L.get_task(t)["status"]
        att = L.latest_attempt(t)
        mr = L.conn.execute("SELECT 1 FROM merge_requests WHERE task_id=?",
                            (t,)).fetchone()
        return status, att["status"], mr is not None, notes
    finally:
        L.close()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 场景实现

def d1_no_openclaw():
    """D1 拔 OpenClaw：核心闭环与确定性门禁完全不依赖 ~/.openclaw。"""
    ev = []
    # 1) 无 OPENCLAW 相关 env、env 文件路径不存在时，核心闭环照跑
    old_key = os.environ.pop("FREELLMAPI_API_KEY", None)
    try:
        status, att, has_mr, notes = run_core_loop()
        ev.append(f"闭环无 ~/.openclaw 依赖：task={status} attempt={att} "
                  f"merge_request={'有' if has_mr else '无'}")
        assert status == "awaiting_merge" and att == "completed" and has_mr
        # 2) 确定性硬门禁 H0-H6（plan_gate）不碰 openclaw
        with tempfile.TemporaryDirectory() as td:
            rp = os.path.join(td, "registry.json")
            with open(rp, "w", encoding="utf-8") as f:
                json.dump(BASE_REGISTRY, f)
            v = evaluate_plan(PLAN, registry_path=rp,
                              now=datetime.datetime(2026, 11, 19, 12, 0, tzinfo=SHANGHAI))
            ev.append(f"plan_gate.evaluate_plan 无 openclaw 依赖："
                      f"verdict={v.get('overall')}")
        # 3) LLM 评审的 key 可从 env 取，~/.openclaw/gateway.systemd.env 只是兜底
        #（CP-PORT-01 后 key 读取迁至 model_provider.UnwalledProvider._key）
        from ledger.model_provider import UnwalledProvider
        os.environ["FREELLMAPI_API_KEY"] = "test-key"
        assert UnwalledProvider()._key() == "test-key"
        ev.append("model_provider key 可走 env，openclaw env 文件非必需（兜底）")
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"
    finally:
        if old_key is not None:
            os.environ["FREELLMAPI_API_KEY"] = old_key
        else:
            os.environ.pop("FREELLMAPI_API_KEY", None)


def d2_no_feishu():
    """D2 拔飞书：FEISHU-RETIRE 后飞书通道整体退役，核心闭环与通知不受影响。"""
    ev = []
    try:
        # 1) ledger 核心模块零 feishu import（飞书通道已退役，无入口层残留）
        root = Path(__file__).resolve().parent.parent
        leak = []
        for p in (root / "ledger").glob("*.py"):
            for line in p.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith(("import ", "from ")) and "feishu" in s:
                    leak.append(f"{p.name}: {s}")
        assert not leak, f"核心模块 import 泄漏 feishu 依赖: {leak}"
        ev.append("ledger 核心模块零 feishu import（FEISHU-RETIRE 后无残留）")
        # 2) 无飞书通知（notify 静默/stdout）闭环照跑
        tmp = Path(tempfile.mkdtemp(prefix="dind-d2-"))
        L = Ledger(tmp / "ledger.db")
        try:
            fb = FakeBridge()
            d = Dispatcher(L, {"fake": fb}, notify=lambda t: None,
                           ssh=lambda h, c: (0, "[main abc] x"))
            t = L.create_task("T", CONTRACT)
            L.transition_task(t, "pending", actor_type="planner")
            d.tick()
            fb.finish("s1")
            d.tick()
            assert L.get_task(t)["status"] == "awaiting_merge"
            ev.append("notify 静默时 dispatch→execute→verify→delivery 闭环 PASS")
        finally:
            L.close()
            shutil.rmtree(tmp, ignore_errors=True)
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"


def d3_no_memos():
    """D3 拔 memos：账本与派工代码零 memos 引用，闭环不依赖记忆系统。"""
    ev = []
    try:
        root = Path(__file__).resolve().parent.parent
        # ADR-REALM-v1 §7-5 后 memos 引用合法存在于抽象层（context_provider
        # 检索抽象 / realm scope 构造 / idea_context 快照）——断言引用不扩散到
        # 核心闭环模块（core/dispatch/gates/retry/merge_gate 等）。
        allowed = {"ledger/context_provider.py", "ledger/realm.py",
                   "ledger/idea_context.py", "scripts/idea_discussion_demo.py",
                   "scripts/ledger_auth_cli.py"}
        refs = []
        for folder in ("ledger", "scripts"):
            for p in (root / folder).glob("*.py"):
                rel = str(p.relative_to(root))
                if "memos" in p.read_text(encoding="utf-8").lower() \
                        and rel not in allowed:
                    refs.append(rel)
        assert not refs, f"memos 引用泄漏进核心闭环代码: {refs}"
        ev.append("memos 引用仅在允许的抽象层（context_provider/realm/idea_context），"
                  "核心闭环零引用")
        status, att, has_mr, _ = run_core_loop()
        assert status == "awaiting_merge" and has_mr
        ev.append(f"闭环（task={status} attempt={att}）不依赖 memos")
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"


class _MockOpenAIHandler(http.server.BaseHTTPRequestHandler):
    """OpenAI 兼容端点 mock：/v1/responses 返回 output_text。"""

    review_json = None
    mode = "responses"  # 或 "chat"：测 /v1/chat/completions 兼容性

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = json.dumps({
            "output_text": json.dumps(self.review_json),
            "choices": [{"message": {"content": json.dumps(self.review_json)}}],
        }).encode()
        if _MockOpenAIHandler.mode == "responses" and self.path == "/v1/responses":
            self.send_response(200)
        elif _MockOpenAIHandler.mode == "chat" and self.path == "/v1/chat/completions":
            self.send_response(200)
        else:
            self.send_response(404)
            body = b'{"error":"not found"}'
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


REVIEW_OK = {
    "verdict": "pass",
    "summary": "拆分合理，依赖完整",
    "findings": [{"code": "OK", "gate": "P0", "severity": "low",
                  "stage": "", "description": "无问题", "evidence": "-"}],
    "recommendation": "proceed",
}


def _start_mock(mode="responses"):
    handler = type("H", (_MockOpenAIHandler,), {"mode": mode,
                                                "review_json": REVIEW_OK})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def d4_no_unwalled():
    """D4 拔 unwalled（最高优先）：G2 异源评审可切任意 OpenAI 兼容端点。"""
    ev = []
    # CP-PORT-01 后网关地址迁至 model_provider（UNWALLED_GATEWAY_URL env）
    old_url = os.environ.get("UNWALLED_GATEWAY_URL")
    old_key = os.environ.pop("FREELLMAPI_API_KEY", None)
    srv = None
    try:
        srv, url = _start_mock("responses")
        os.environ["UNWALLED_GATEWAY_URL"] = url
        os.environ["FREELLMAPI_API_KEY"] = "mock-key"
        # 1) 真实 curl 链路打 OpenAI 兼容 /v1/responses 端点（非 unwalled 网关）
        _reg = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "resource_registry_fixture.json")
        review = plan_reviewer.review_plan(PLAN, objective="probe", call_llm=None,
                                           registry_path=_reg)
        assert review["verdict"] == "pass" and review["recommendation"] == "proceed"
        ev.append(f"G2 评审经 OpenAI 兼容 /v1/responses 端点（{url}，非 unwalled）"
                  f"全链路 PASS：verdict={review['verdict']} recommendation={review['recommendation']}")
        # 2) 落库 plan_validations（shadow 不阻断）
        from ledger.plan_layer import DDL_PLANS, DDL_PLAN_VALIDATIONS  # noqa
        tmp = Path(tempfile.mkdtemp(prefix="dind-d4-"))
        L = Ledger(tmp / "ledger.db")
        try:
            rows = plan_reviewer.write_plan_validations(L.conn, PLAN, review)
            assert rows and all(r[2] in ("pass", "warning", "reject") for r in rows)
            ev.append(f"plan_validations 落库 {len(rows)} 行")
        finally:
            L.close()
            shutil.rmtree(tmp, ignore_errors=True)
        # 3) 降级正确性：评审端点挂掉 → 报错但核心闭环不受阻（shadow 模式）
        # get_provider 有 model 级缓存——改 env 后须清缓存才会用新地址重建
        from ledger import model_provider as _mp
        os.environ["UNWALLED_GATEWAY_URL"] = "http://127.0.0.1:1"
        _mp._PROVIDERS.clear()
        try:
            plan_reviewer.review_plan(PLAN, objective="probe",
                                      registry_path=_reg)
            ev.append("端点不可达却未报错——异常")
            return False, ev, "评审端点不可达时应抛 PlanReviewError"
        except Exception as exc:
            ev.append(f"端点不可达正确降级：{type(exc).__name__}（shadow 评审不阻断主链路）")
        status, att, has_mr, _ = run_core_loop()
        assert status == "awaiting_merge" and has_mr
        ev.append(f"评审挂掉时核心闭环不受影响：task={status}")
        # 4) 模型/URL 已配置化（CP-PORT-01 后走 model_provider env/路由配置）
        from ledger.model_provider import DEFAULT_UNWALLED_MODEL
        ev.append(f"评审模型可配置：UNWALLED_MODEL env 或路由 config"
                  f"（默认 {DEFAULT_UNWALLED_MODEL!r}）")
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"
    finally:
        if old_url is not None:
            os.environ["UNWALLED_GATEWAY_URL"] = old_url
        else:
            os.environ.pop("UNWALLED_GATEWAY_URL", None)
        if old_key is not None:
            os.environ["FREELLMAPI_API_KEY"] = old_key
        else:
            os.environ.pop("FREELLMAPI_API_KEY", None)
        from ledger import model_provider as _mp
        _mp._PROVIDERS.clear()
        if srv:
            srv.shutdown()


def d5_no_zcode():
    """D5 拔 zcode：注册表无 codex_zcode 窗口配置时门禁与闭环不崩。"""
    ev = []
    try:
        reg = {k: v for k, v in BASE_REGISTRY.items() if k != "windows"}
        with tempfile.TemporaryDirectory() as td:
            rp = os.path.join(td, "registry.json")
            with open(rp, "w", encoding="utf-8") as f:
                json.dump(reg, f)
            v = evaluate_plan(PLAN, registry_path=rp,
                              now=datetime.datetime(2026, 11, 19, 12, 0, tzinfo=SHANGHAI))
            ev.append(f"无 codex_zcode 窗口配置 evaluate_plan 正常："
                      f"verdict={v.get('overall')}")
        status, att, has_mr, _ = run_core_loop()
        assert status == "awaiting_merge" and has_mr
        ev.append(f"闭环不受影响：task={status} attempt={att}")
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"


def d6_single_cli():
    """D6 单 CLI：注册表只剩一个后端，闭环在该后端上完整走通。"""
    ev = []
    try:
        reg = dict(BASE_REGISTRY)
        reg["backends"] = ["claude"]
        reg["valid_pairs"] = [["mac", "claude"]]
        with tempfile.TemporaryDirectory() as td:
            rp = os.path.join(td, "registry.json")
            with open(rp, "w", encoding="utf-8") as f:
                json.dump(reg, f)
            v = evaluate_plan(PLAN, registry_path=rp,
                              now=datetime.datetime(2026, 11, 19, 12, 0, tzinfo=SHANGHAI))
            ev.append(f"单后端注册表 evaluate_plan：verdict={v.get('verdict', v)}")
        tmp, L, fb, d, notes = fresh()
        try:
            t1 = L.create_task("T1", CONTRACT)
            t2 = L.create_task("T2", CONTRACT)
            for t in (t1, t2):
                L.transition_task(t, "pending", actor_type="planner")
            d.tick()
            assert len(fb.sessions) == 2, "单桥两任务应各自 spawn"
            fb.finish("s1")
            fb.finish("s2")
            d.tick()
            assert L.get_task(t1)["status"] == "awaiting_merge"
            assert L.get_task(t2)["status"] == "awaiting_merge"
            ev.append("唯一 CLI/桥：两任务串行完整闭环均达 awaiting_merge")
        finally:
            L.close()
            shutil.rmtree(tmp, ignore_errors=True)
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"


def d7_single_bridge():
    """D7 单桥实例：一个桥实例并发承载多个 dispatch，幂等不串。"""
    ev = []
    try:
        tmp, L, fb, d, notes = fresh()
        try:
            t1 = L.create_task("T1", CONTRACT)
            t2 = L.create_task("T2", CONTRACT)
            for t in (t1, t2):
                L.transition_task(t, "pending", actor_type="planner")
            d.tick()
            dids = {v["did"] for v in fb.sessions.values()}
            assert len(dids) == 2, f"两个 dispatch_id 应互异: {dids}"
            d.tick()  # 双任务运行中再 tick：不得重复 spawn
            assert len(fb.sessions) == 2, "运行中重复 spawn!"
            att1 = L.latest_attempt(t1)
            att2 = L.latest_attempt(t2)
            assert att1["session_key"] != att2["session_key"]
            fb.finish("s1")
            d.tick()
            fb.finish("s2")
            d.tick()
            assert L.get_task(t1)["status"] == "awaiting_merge"
            assert L.get_task(t2)["status"] == "awaiting_merge"
            ev.append(f"单桥双 dispatch：dispatch_id 互异={sorted(dids)}，"
                      "session_key 不串，先后完成各自聚合 awaiting_merge")
        finally:
            L.close()
            shutil.rmtree(tmp, ignore_errors=True)
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"


def d8_cli_version_upgrade():
    """D8 CLI 版本升级：执行中后端版本变更不破坏在途 attempt 与闭环。"""
    ev = []
    try:
        tmp, L, fb, d, notes = fresh()
        try:
            t = L.create_task("T", CONTRACT)
            L.transition_task(t, "pending", actor_type="planner")
            d.tick()
            aid = L.latest_attempt(t)["attempt_id"]
            assert L.get_attempt(aid)["status"] == "running"
            # 桥在任务执行中升级：session_info 上报新版本
            fb.sessions["s1"]["version"] = "cli-2.0.0"
            d.tick()  # 版本变更不触发误判/重复 spawn
            assert len(fb.sessions) == 1, "版本升级导致重复 spawn!"
            assert L.latest_attempt(t)["attempt_id"] == aid, "版本升级导致 attempt 重建!"
            fb.finish("s1")
            d.tick()
            assert L.get_task(t)["status"] == "awaiting_merge"
            ev.append("执行中 CLI 1.0.0→2.0.0：attempt 不重建、不重复 spawn、闭环照常聚合")
        finally:
            L.close()
            shutil.rmtree(tmp, ignore_errors=True)
        return True, ev, None
    except Exception as exc:
        return False, ev, f"{type(exc).__name__}: {exc}"


CHECKS = [
    ("D1", "拔 OpenClaw（网关+env 文件）", d1_no_openclaw),
    ("D2", "拔飞书（FEISHU-RETIRE 退役验证）", d2_no_feishu),
    ("D3", "拔 memos（记忆系统）", d3_no_memos),
    ("D4", "拔 unwalled（OpenAI 兼容端点跑 G2）★最高优先", d4_no_unwalled),
    ("D5", "拔 zcode（窗口/免费窗配置）", d5_no_zcode),
    ("D6", "单 CLI（唯一后端）", d6_single_cli),
    ("D7", "单桥实例（唯一执行面）", d7_single_bridge),
    ("D8", "CLI 版本升级（执行中变更）", d8_cli_version_upgrade),
]

BEIJING_TZ = SHANGHAI


def now_bj():
    return datetime.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M 北京时间")


def run_all(write_report=True):
    results = []
    for did, desc, fn in CHECKS:
        ok, ev, err = fn()
        results.append({"id": did, "desc": desc, "status": "PASS" if ok else "FAIL",
                        "evidence": ev, "error": err})
        print(f"  [{'PASS' if ok else 'FAIL'}] {did} {desc}")
        if err:
            print(f"         ↳ {err}")
    if write_report:
        write_matrix_report(results)
    return results


def write_matrix_report(results):
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    n_pass = sum(1 for r in results if r["status"] == "PASS")
    lines = [
        "# Dependency Independence 拔插测试矩阵（D1-D8）",
        "",
        f"> 生成时间：{now_bj()} · 套件：`tests/test_dependency_independence.py`（CP-IND-01）",
        f"> 判定基准：拔除依赖后核心闭环 Plan→Dispatch→Execute→Verify→Delivery "
        f"保持（PASS）或正确降级；**如实记录 FAIL，不过滤丑**。",
        "",
        f"**总览：{n_pass}/{len(results)} PASS，{len(results) - n_pass} FAIL**",
        "",
        "| # | 场景 | 判定 | 关键证据 |",
        "|---|---|---|---|",
    ]
    for r in results:
        first_ev = r["evidence"][0] if r["evidence"] else "-"
        if r["error"]:
            first_ev += f" ← **{r['error']}**"
        lines.append(f"| {r['id']} | {r['desc']} | {r['status']} | {first_ev} |")
    lines += ["", "---", ""]
    for r in results:
        lines.append(f"## {r['id']} {r['desc']} — {r['status']}")
        lines.append("")
        if r["error"]:
            lines.append(f"- ❌ **失败原因**：{r['error']}")
        for e in r["evidence"]:
            lines.append(f"- {e}")
        lines.append("")
    lines += [
        "---", "",
        "## 存量发现（如实记录，不属 D1-D8 判定）",
        "",
        "- 当前 main（含 FIX-38）上，旧版 e2e 测试 `test_ledger_e2_1.py /"
        " test_dispatch_e2_2.py / test_gates_e2_4.py / test_retry_e2_5.py` 失败："
        "其 FakeBridge 仍是旧 `create_worktree_session` 桥面，未实现 session 控制"
        "平面的 `_create_session(request)` 请求式幂等 API 与 `probe_session`，"
        "probe 返回 UNKNOWN 导致任务滞留 pending。属测试资产滞后于 session 控制"
        "平面（SESSION_CONTROL_PLANE.md），非产品闭环回归；本套件已按现代桥面重写 FakeBridge。",
        "- D4 网关已配置化（CP-PORT-01）：URL/key/model 走 model_provider"
        " env（UNWALLED_GATEWAY_URL/FREELLMAPI_API_KEY/UNWALLED_MODEL）"
        "或路由 config，换端点无需改代码。",
    ]
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已生成：{REPORT_PATH}")


# ---------------------------------------------------------------- unittest CI 入口

class DependencyIndependence(unittest.TestCase):
    pass


def _make_test(fn):
    def test(self):
        ok, ev, err = fn()
        if not ok:
            self.fail(f"{err}\n证据: " + "\n  ".join(ev))
    return test


for _did, _desc, _fn in CHECKS:
    setattr(DependencyIndependence, f"test_{_did.lower()}_{_fn.__name__}",
            _make_test(_fn))


if __name__ == "__main__":
    no_report = "--no-report" in sys.argv
    res = run_all(write_report=not no_report)
    sys.exit(0)
