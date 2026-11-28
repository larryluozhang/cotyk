"""飞书群派工监听（E2.7）：群消息「派工：<一句话>」→ 自动入账本派单。

机制（复用 merge_gate.FeishuBot 的 recent_messages 轮询模式）：
- systemd 常驻（deck），每 30s 拉一次群消息（群/凭证读 data/runner.json feishu 段）；
- 匹配「派工：/派工:」前缀新消息，按 message_id 去重（已处理 id 存 data/dispatched.json）；
- 一句话经 unwalled 网关（GLM）扩成合同 JSON {title, backend, repo, prompt, g0_command}，
  system prompt 内嵌合同模板与六条纪律（参照 docs/dispatch_sop.md）；
- 校验必填字段 → ledger.core 入账（create_task + pending）→ 群回复
  「✅ 已派 T-xxxx（backend@host）：标题」；失败回复错误原因；
- 兜底：backend=codex host=mac judge=kimi gates=[G0,G1] allowed_paths=[./]；
  repo 缺省按关键词推断（bridge/ledger/desktop），推断不出回复问用户。

独立运行：python ledger/feishu_dispatch.py（见 docs/feishu-dispatch.service）。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from pathlib import Path

from .delivery_protocol import (inject_delivery_protocol,
                                inject_sensitive_files_guard)
from . import Ledger
from .merge_gate import FeishuBot

ROOT = Path(__file__).resolve().parent.parent

GATEWAY_URL = "http://100.111.255.71:3001/v1/responses"
GATEWAY_MODEL = "zcode-glm-5.3-flash"
DISPATCH_RE = re.compile(r"^派工[：:]\s*(.+)$", re.S)
# AUTO-4 兼容：「自动：」前缀保持直派（不减速），不经计划审批
AUTO_DISPATCH_RE = re.compile(r"^自动[：:]\s*(.+)$", re.S)
# 计划审批三命令（T6a 副通道，与 app inbox 计划卡共享同一 approval_token）
APPROVE_PLAN_RE = re.compile(r"^批计划\s+(\S+)\s+(\S+)\s*$")
BATCH_APPROVE_RE = re.compile(r"^批组\s+(\S+)\s+(\S+)\s*$")  # T6b 批组整批
REJECT_PLAN_RE = re.compile(r"^拒计划\s+(\S+)\s+(\S+)(?:\s+(.+))?$")
REVISE_PLAN_RE = re.compile(r"^改计划\s+(\S+)\s+(\S+)(?:\s+(.+))?$", re.S)
POLL_SECONDS = 30

REPO_KEYWORDS = [
    (("/Users/cherrot/kimi-mobile-app",),
     ("bridge", "移动", "手机", "app")),
    (("/Users/cherrot/task-ledger",),
     ("ledger", "账本", "任务账")),
    (("/Users/cherrot/kimi-desktop",),
     ("desktop", "桌面")),
]

# 合同模板 + 六条纪律（参照 docs/dispatch_sop.md），内嵌进 GLM system prompt
SYSTEM_PROMPT = """你是派单合同生成器。把用户的一句话任务扩写成合同 JSON，只输出严格 JSON，不要任何其他文字或代码块标记。

输出字段（全部字符串或字符串数组）：
{"title": "不超过20字的任务标题", "backend": "codex|claude", "repo": "仓库绝对路径，不确定则留空字符串", "prompt": "给执行 agent 的完整任务描述（含验收要点，保留用户原意，不虚构需求）", "g0_command": "G0 冒烟验收命令（如 pytest/编译检查），不确定给 'true'"}

六条纪律（写进 prompt 时必须体现）：
1. 不越界：只做任务描述内的事，不顺手重构；
2. 小步交付：改动最小化，优先单文件/单模块；
3. 事实验证：结论必须可验证，禁止口头"已完成"；
4. 结果未知不重复：外部动作结果未知时先对账，禁止盲目重试不可逆操作；
5. 禁改铁律：不修改账本状态机/安全约束相关代码（除非任务本身就是改它）；
6. 可回滚：所有改动走 git 分支，不留不可逆变更。
7. 交付协议：prompt 末尾必须包含 COTYK_DELIVERY_REPORT_V1 交付报告要求（每 turn 结束都输出报告）
8. 敏感文件铁律：提交前必须 git status 自查：data/*.key、data/*.db、*.token、.env 及任何含密钥/凭证/本地数据库的文件不得入库；发现误加必须 git rm --cached 后重提；MR 描述必须含 git status --porcelain 输出尾段（证明工作区干净）

backend 不确定用 codex；repo 无法从话中判断（bridge/移动端/ledger/账本/desktop/桌面）就留空，由派单器兜底推断。"""


def infer_repo(text: str) -> str | None:
    low = text.lower()
    for paths, kws in REPO_KEYWORDS:
        for kw in kws:
            if kw in low:
                return paths[0]
    return None


def build_contract(d: dict, sentence: str) -> tuple[str, dict]:
    """校验 GLM 输出 + 兜底，返回 (title, contract)。校验失败抛 ValueError。"""
    if not isinstance(d, dict):
        raise ValueError("GLM 输出不是 JSON 对象")
    title = str(d.get("title") or "").strip() or sentence[:30]
    backend = str(d.get("backend") or "codex").strip() or "codex"
    repo = str(d.get("repo") or "").strip()
    prompt = str(d.get("prompt") or "").strip()
    g0 = str(d.get("g0_command") or "true").strip() or "true"
    if not backend:
        raise ValueError("backend 缺失")
    if not prompt:
        raise ValueError("prompt 缺失（GLM 未扩写任务描述）")
    if not repo:
        repo = infer_repo(sentence)
        if not repo:
            raise ValueError("repo 未知（无法从关键词推断）")
    contract = {
        "backend": backend, "host": "mac", "judge": "kimi",
        "gates": ["G0", "G1"], "allowed_paths": ["./"],
        "repo": repo, "prompt": prompt, "branch_base": "main",
        "g0_command": g0,
    }
    contract["prompt"] = inject_delivery_protocol(contract["prompt"], cli=backend)
    contract["prompt"] = inject_sensitive_files_guard(contract["prompt"])
    return title, contract


def call_gateway(sentence: str, models: list[str] | None = None) -> dict:
    """调 unwalled 网关把一句话扩成合同 JSON。失败/非 JSON 抛异常。

    models：尝试顺序（默认 [GATEWAY_MODEL]）。用 curl 子进程而非 urllib：
    该网关节点对 urllib 的请求稳定返回 502（同 body 同头 curl 全过，原因未查明），
    且 zcode 上游按请求掷骰抖动——curl --retry 两头都治。"""
    import subprocess
    key = os.environ.get("FREELLMAPI_API_KEY", "")
    auth = f"Authorization: Bearer {key}" if key else ""
    last_err: Exception | None = None
    d = None
    for model in (models or [GATEWAY_MODEL]):
        body = json.dumps({"model": model, "instructions": SYSTEM_PROMPT,
                           "input": sentence})
        r = subprocess.run(
            ["curl", "-sS", "-m", "170", "--retry", "2", "--retry-all-errors",
             "-X", "POST", GATEWAY_URL,
             "-H", "Content-Type: application/json",
             *(["-H", auth] if auth else []),
             "-d", "@-", "-o", "-"],
            input=body.encode(), capture_output=True)
        if r.returncode == 0 and r.stdout.strip():
            try:
                d = json.loads(r.stdout.decode())
                break
            except json.JSONDecodeError as e:
                last_err = e
        else:
            last_err = RuntimeError(f"curl rc={r.returncode}: {r.stderr.decode()[:120]}")
        time.sleep(4)
    if d is None and last_err is not None:
        raise last_err
    # Responses API 兼容两种返回：output_text 直接给 / output 数组拼 text
    text = d.get("output_text") or ""
    if not text:
        for item in d.get("output") or []:
            for c in item.get("content") or []:
                if c.get("type") == "output_text":
                    text += c.get("text") or ""
    text = text.strip()
    # 剥掉可能的 ```json 围栏
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text, flags=re.S)
    return json.loads(text)


class FeishuDispatch:
    def __init__(self, ledger: Ledger, bot: FeishuBot,
                 dispatched_path: str | Path = ROOT / "data" / "dispatched.json",
                 poll_seconds: int = POLL_SECONDS, expand=None,
                 plan_db: str | Path | None = None):
        self.L = ledger
        self.bot = bot
        self.dispatched_path = Path(dispatched_path)
        self.poll_seconds = poll_seconds
        self.expand = expand or call_gateway
        self.plan_db = plan_db or ROOT / "data" / "task-ledger.db"

    # ---------- 计划审批三命令（T6a） ----------
    def _handle_plan_command(self, text: str) -> str | None:
        """匹配批/拒/改计划前缀；命中返回回复文本，未命中返回 None。"""
        from ledger import plan_flow
        m = BATCH_APPROVE_RE.match(text)
        if m:
            from ledger import batch_merge
            try:
                r = batch_merge.approve_batch(m.group(1), m.group(2),
                                              actor="feishu",
                                              db=self.plan_db,
                                              notify=lambda *_: None)
                return ("✅ 批组已批准：%s 共 %d 个 MR 置 approved，"
                        "合并由 merge gate 逐个执行"
                        % (r["plan_id"], r["approved_count"]))
            except batch_merge.BatchMergeError as e:
                return f"❌ 批组失败：{e.detail}"
            except Exception as e:
                return f"❌ 批组失败：{type(e).__name__}: {e}"
        m = APPROVE_PLAN_RE.match(text)
        if m:
            try:
                r = plan_flow.approve_plan(m.group(1), m.group(2), actor="feishu",
                                           db=self.plan_db, notify=lambda *_: None)
                return ("✅ 计划已批准并物化：%d 个任务入账（%s Rev%d）"
                        % (r["task_count"], r["plan_id"], r["revision"]))
            except plan_flow.PlanFlowError as e:
                return f"❌ 批计划失败：{e.detail}"
            except Exception as e:
                return f"❌ 批计划失败：{type(e).__name__}: {e}"
        m = REJECT_PLAN_RE.match(text)
        if m:
            try:
                r = plan_flow.reject_plan(m.group(1), m.group(2),
                                          (m.group(3) or "").strip(),
                                          actor="feishu", db=self.plan_db,
                                          notify=lambda *_: None)
                return "❌ 计划已拒绝：%s Rev%d" % (r["plan_id"], r["revision"])
            except plan_flow.PlanFlowError as e:
                return f"❌ 拒计划失败：{e.detail}"
            except Exception as e:
                return f"❌ 拒计划失败：{type(e).__name__}: {e}"
        m = REVISE_PLAN_RE.match(text)
        if m:
            try:
                plan_flow.revise_plan(m.group(1), m.group(2),
                                      (m.group(3) or "").strip(),
                                      actor="feishu", db=self.plan_db,
                                      notify=lambda *_: None)
                return ("🔁 改计划请求已收到，等待主控对话修订出新 revision")
            except plan_flow.PlanFlowError as e:
                return f"❌ 改计划失败：{e.detail}"
            except Exception as e:
                return f"❌ 改计划失败：{type(e).__name__}: {e}"
        return None

    # ---------- 已处理 message_id 持久化 ----------
    def _load_seen(self) -> list[str]:
        try:
            return json.loads(self.dispatched_path.read_text())
        except Exception:
            return []

    def _save_seen(self, seen: list[str]) -> None:
        self.dispatched_path.parent.mkdir(parents=True, exist_ok=True)
        self.dispatched_path.write_text(
            json.dumps(seen[-5000:], ensure_ascii=False))

    # ---------- 单条消息处理 ----------
    # 对话补派 H7：同句（近义）重复直接拒；「force_dup：」前缀显式旁路并留审计
    FORCE_DISPATCH_RE = re.compile(r"^force_dup[：:]\s*(.+)$", re.I | re.S)

    def _handle(self, msg: dict) -> None:
        try:
            content = json.loads((msg.get("body") or {}).get("content") or "{}")
        except Exception:
            return
        text = str(content.get("text") or "")
        plan_reply = self._handle_plan_command(text.strip())
        if plan_reply is not None:
            try:
                self.bot.send(plan_reply)
            except Exception as e:
                print(f"[dispatch] feishu reply failed: {e}", flush=True)
            return
        m = (self.FORCE_DISPATCH_RE.match(text.strip())
             or DISPATCH_RE.match(text.strip())
             or AUTO_DISPATCH_RE.match(text.strip()))
        if not m:
            return
        sentence = m.group(1).strip()
        via_plan = DISPATCH_RE.match(text.strip()) is not None
        force_dup = self.FORCE_DISPATCH_RE.match(text.strip()) is not None
        reply = self._dispatch_sentence(sentence, via_plan=via_plan,
                                        force_dup=force_dup)
        try:
            self.bot.send(reply)
        except Exception as e:
            print(f"[dispatch] feishu reply failed: {e}", flush=True)

    def _dispatch_sentence(self, sentence: str, via_plan: bool,
                           force_dup: bool = False) -> str:
        """一句话 → 派工。via_plan=True（「派工：」）走计划审批；否则直派。

        直派经 create_task 的 H7 任务级查重（force_dup 旁路留审计）。"""
        try:
            contract_json = self.expand(sentence)
            title, contract = build_contract(contract_json, sentence)
            if via_plan:
                # FIX-26：先入 plan（awaiting_approval），批计划即执行；
                # 同句重发 plan_id 相同，幂等不重复建
                from ledger.dispatch_plan_wrap import submit_wrapped
                r = submit_wrapped(title, contract, db=self.plan_db,
                                   actor="feishu_dispatch",
                                   notify=lambda *_: None)
                if r.get("idempotent"):
                    return ("ℹ️ 计划已存在，不重复提交：%s Rev%d（%s）"
                            % (r["plan_id"], r["revision"], r["status"]))
                token = r.get("approval_token") or ""
                return ("🗳 派工已入计划待审批：%s Rev%d\n%s\n批计划即执行："
                        "回复「批计划 %s %s」"
                        % (r["plan_id"], r["revision"],
                           r.get("route_summary") or "", r["plan_id"], token))
            tid = self.L.create_task(
                title, json.dumps(contract, ensure_ascii=False),
                actor="feishu_dispatch", force_dup=force_dup)
            self.L.transition_task(tid, "pending",
                                   actor_type="system",
                                   actor_id="feishu_dispatch")
            return (f"✅ 已派 T-{tid[:8]}（{contract['backend']}@"
                    f"{contract['host']}）：{title}")
        except ValueError as e:
            return (f"❌ 派工解析失败：{e}。请按「派工：<一句话>」重发，"
                    "或补上目标仓库说明。")
        except Exception as e:
            return f"❌ 派工入账失败：{type(e).__name__}: {e}"

    def tick(self) -> None:
        seen = self._load_seen()
        seen_set = set(seen)
        for msg in reversed(self.bot.recent_messages() or []):  # 旧→新
            mid = msg.get("message_id") or ""
            if not mid or mid in seen_set:
                continue
            self._handle(msg)
            seen.append(mid)
            seen_set.add(mid)
        self._save_seen(seen)

    # ---------- 常驻主循环（异常隔离，永不退出） ----------
    def serve(self) -> None:
        print(f"feishu-dispatch up: chat={self.bot.chat_id} "
              f"poll={self.poll_seconds}s", flush=True)
        while True:
            try:
                self.tick()
            except Exception as e:
                print(f"[tick error] {type(e).__name__}: {e}", flush=True)
            time.sleep(self.poll_seconds)


def main() -> int:
    cfg = json.loads((ROOT / "data" / "runner.json").read_text())
    L = Ledger(ROOT / cfg["ledger_db"])
    fcfg = cfg["feishu"]
    chat_id = fcfg.get("dispatch_chat_id") or fcfg["chat_id"]
    bot = FeishuBot(fcfg["app_id"], fcfg["app_secret"], chat_id)
    FeishuDispatch(L, bot).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
