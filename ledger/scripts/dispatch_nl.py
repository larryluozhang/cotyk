#!/usr/bin/env python3
"""一句话派工入口：任何 CLI/agent 只需会跑一条命令，零上下文派单。

用法（在 deck 上，或经 ssh）：
    python3 scripts/dispatch_nl.py "给桌面的 ModeBar 加一个深色模式开关" [--dry-run] [--backend codex]

机制：GLM 扩合同 + 校验 + 兜底（关键词推断 repo），
      账本项目关键词：bridge/app/移动端/手机 → kimi-mobile-app；ledger/账本/任务账 → task-ledger；
      desktop/桌面 → kimi-desktop。推断不出会明确报错让你补 repo，绝不瞎派。

凭证：FREELLMAPI_API_KEY 从 ~/.openclaw/gateway.systemd.env 读。
退出码：0=成功（打印 T-xxxx）；2=参数错；1=解析/入账失败（打印原因）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger.core import Ledger  # noqa: E402
from ledger.delivery_protocol import (inject_delivery_protocol,  # noqa: E402
                                      inject_sensitive_files_guard)

GATEWAY_URL = "http://100.111.255.71:3001/v1/responses"
GATEWAY_MODEL = "zcode-glm-5.3-flash"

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
9. 禁推 main 铁律（2026-12-21 事故）：prompt 中**绝不可**要求执行者 `git push origin main` / `git push github main` / 合并到 main / `git checkout main && git merge`。交付一律留在 worktree 分支（`bridge/<wsid>`），由账本 merge gate 经 candidate → S0 → G1/G1.5 → 合并入 main。直推 main 会绕过 G0/G1/S0/二审全部门禁，且账本永远收不到交付信号（273a800c / 2a1253ac 实证：代码已进 main、任务却停在 blocked）。升级版本号、更新 CHANGELOG 照做，但**只提交不推送 main**

backend 不确定用 codex；repo 无法从话中判断（bridge/移动端/ledger/账本/desktop/桌面）就留空，由派单器兜底推断。"""

# G0 冒烟命令加固（2026-11-29 四起事故：中文命令、裸 pytest、缺 G0_OK 哨兵、
# 非代码仓空交付连击）。生成模板硬约束 + 落库前 lint，不过则回退保守默认命令。
G0_FALLBACK = ("cd {repo} && python3 -m pytest tests -q --co -k dummy "
               "2>/dev/null; echo G0_OK")
# CJK 统一表意文字区（含扩展主区起点到鿿），与合同 lint 同口径
G0_CJK_RE = re.compile(r"[一-鿿]")
# 代码仓清单（REPO_KEYWORDS 目标路径）：不在清单内的任务按外部交付处理
CODE_REPOS = {paths[0] for paths, _ in REPO_KEYWORDS}


# 2026-12-21 事故闸：合同若要求直推 main，交付会绕过 merge gate 全部审核。
# 只认「推/合并到 main」这类明确动作，避免误伤「target_branch: main」这种正常配置。
_PUSH_MAIN_PATTERNS = (
    re.compile(r"git\s+push\s+(?:-{1,2}[\w-]+\s+)*(?:\S+\s+)*?main\b"),
    re.compile(r"git\s+push\s+\S+\s+HEAD:main\b"),
    re.compile(r"push\s+(?:origin|github)\s+main\b"),
    re.compile(r"git\s+checkout\s+main\s*&&\s*git\s+merge\b"),
    re.compile(r"git\s+merge\s+\S+\s*&&\s*git\s+push\b"),
    re.compile(r"直接(?:合并|推送|推)到\s*main\b"),
    re.compile(r"(?:合并|推送)进\s*main\b"),
)

_NEGATION_RE = re.compile(r"(严禁|禁止|不要|不得|绝不可|绝不|勿|不可|不允许)\s*$")

def lint_push_main(prompt: str) -> list[str]:
    """2026-12-21 事故闸：合同不得要求执行者直推 main。

    273a800c / 2a1253ac 实证：合同写「push origin main」后工人直接 ff 推上去，
    账本 merge_requests 零行、validations 零条，G0/G1/S0/二审全部门禁被绕过，
    而任务状态停在 blocked（账本永远收不到交付信号）。交付必须留在 worktree
    分支，由 merge gate 经 candidate → S0 → G1 → 合并入 main。

    否定语境（「严禁 push origin main」这类正面警示）不算违规。
    返回命中的危险片段（空列表=通过）。
    """
    text = prompt or ""
    spans = []
    for pat in _PUSH_MAIN_PATTERNS:
        for m in pat.finditer(text):
            spans.append((m.start(), m.end()))
    if not spans:
        return []
    # 多个模式会重叠命中同一短语（`git push origin main` ⊃ `push origin main`）。
    # 先合并成互不包含的区间，再对每个区间判否定——否则外层被「严禁」排除后，
    # 内层因起点不同仍会误报。
    spans.sort()
    merged = [list(spans[0])]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    hits = []
    for s, e in merged:
        if _NEGATION_RE.search(text[max(0, s - 12):s]):
            continue
        hits.append(text[s:e].strip())
    return hits


def lint_g0_command(cmd: str) -> bool:
    """G0 命令落库前 lint：必须含 G0_OK 哨兵 / 无中文字符 /
    开头不得是裸 pytest|gradlew。"""
    if not cmd or "G0_OK" not in cmd:
        return False
    if G0_CJK_RE.search(cmd):
        return False
    first = cmd.strip().split("&&", 1)[0].strip()
    tokens = first.split()
    if tokens and tokens[0] in ("pytest", "gradlew"):
        return False
    return True


def harden_g0_command(g0: str, repo: str) -> tuple[str, bool]:
    """按模板硬约束规范化 G0 命令，返回 (命令, 是否走了 fallback)。

    约束：'cd 绝对路径 &&' 开头 / 明确可执行入口（python3 -m pytest、
    ./gradlew）/ 结尾 '&& echo G0_OK' 哨兵 / 中文字符禁止进入命令体。
    含中文或 lint 不过 → 回退 G0_FALLBACK 并置 g0_lint_fallback=true。
    """
    s = (g0 or "").strip()
    if s.startswith("```"):  # 剥掉可能的代码围栏
        s = re.sub(r"^```[a-z]*\s*|\s*```$", "", s, flags=re.S).strip()
    s = s.strip('"').strip("'").strip()
    if not s or s == "true" or G0_CJK_RE.search(s):
        return G0_FALLBACK.format(repo=repo), True
    # 裸 pytest/gradlew → 明确可执行入口（含 && / ; / | 之后的段首）
    s = re.sub(r"(^|&&|;|\|)\s*pytest\b", r"\1 python3 -m pytest", s)
    s = re.sub(r"(^|&&|;|\|)\s*gradlew\b", r"\1 ./gradlew", s)
    s = s.strip()
    if not re.match(r"^cd\s+/", s):
        s = f"cd {repo} && {s}"
    if "G0_OK" not in s:
        s = s + " && echo G0_OK"
    if lint_g0_command(s):
        return s, False
    return G0_FALLBACK.format(repo=repo), True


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
    g0, g0_fallback = harden_g0_command(g0, repo)
    contract["g0_command"] = g0
    if g0_fallback:
        contract["g0_lint_fallback"] = True
    if repo not in CODE_REPOS:
        # 非代码仓任务（发版/运维类）：跳过分支提交检测，走人工验收卡
        contract["delivery_kind"] = "external"
    contract["prompt"] = inject_delivery_protocol(contract["prompt"], cli=backend)
    contract["prompt"] = inject_sensitive_files_guard(contract["prompt"])
    # 2026-12-21 事故闸：直推 main 的合同一律拒收，交付必须走 merge gate
    hits = lint_push_main(contract["prompt"])
    if hits:
        raise ValueError(
            "合同要求执行者直推 main（会绕过 G0/G1/S0/二审全部门禁，"
            "且账本收不到交付信号）："
            + "; ".join(repr(h) for h in hits)
            + " —— 请删除该指令，交付留在 worktree 分支由 merge gate 合并。")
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


def load_gateway_key() -> None:
    env_file = Path.home() / ".openclaw" / "gateway.systemd.env"
    if os.environ.get("FREELLMAPI_API_KEY"):
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line.startswith("FREELLMAPI_API_KEY="):
            os.environ["FREELLMAPI_API_KEY"] = line.split("=", 1)[1].strip('"').strip("'")
            return


def main() -> int:
    p = argparse.ArgumentParser(prog="dispatch_nl.py",
                                description="一句话派工：GLM 扩合同 → 账本入账")
    p.add_argument("sentence", help="一句话任务描述")
    p.add_argument("--dry-run", action="store_true", help="只扩合同不入账")
    p.add_argument("--backend", default="", help="强制 backend（codex/claude/kimi）")
    p.add_argument("--host", default="", help="强制 host（mac/146）")
    p.add_argument("--title", default="", help="强制标题")
    p.add_argument("--force-dup", action="store_true",
                   help="H7 查重旁路：确认需并行重复执行，留审计后入账")
    p.add_argument("--deps", default="", help="DEP-GATE-01 依赖任务 id 前缀，逗号分隔")
    p.add_argument("--parallel-confirm", action="store_true",
                   help="DEP-GATE-01：确认无内容依赖、接受冲突风险并行（服务端记审计留痕）")
    args = p.parse_args()

    load_gateway_key()
    try:
        # zcode 免费优先，glm-5.2 兜底，各给两次机会（上游按请求掷骰抖动，交替尝试命中率高）
        expanded = call_gateway(args.sentence,
                                models=[GATEWAY_MODEL, "glm-5.2",
                                        GATEWAY_MODEL, "glm-5.2"])
    except Exception as e:
        print(f"❌ 合同扩写失败（网关，含回落模型）: {type(e).__name__}: {e}", file=sys.stderr)
        print("可重试；或改用 scripts/dispatch_cli.py 手写合同", file=sys.stderr)
        return 1

    try:
        title, contract = build_contract(expanded, args.sentence)
    except ValueError as e:
        print(f"❌ 合同校验失败: {e}", file=sys.stderr)
        print("提示：在话里带上目标仓库关键词（app/账本/桌面/bridge）或改用 dispatch_cli.py --repo", file=sys.stderr)
        return 1

    if args.backend:
        contract["backend"] = args.backend
    if args.host:
        contract["host"] = args.host
    if args.title:
        title = args.title

    if args.dry_run:
        import json
        print(json.dumps({"title": title, "contract": contract}, ensure_ascii=False, indent=1))
        return 0

    import json
    db = REPO_ROOT / "data" / "task-ledger.db"
    L = Ledger(db)

    # DEP-GATE-01：派单入口同仓依赖强制闸门——入账前（create_task 前置）执行。
    from ledger.dep_gate import (DepGateRejected, find_inflight_same_repo,
                                 record_parallel_confirm)
    deps_prefixes = [d.strip() for d in (args.deps or "").split(",") if d.strip()]
    inflight = find_inflight_same_repo(L.conn, contract)
    if inflight and not deps_prefixes and not args.parallel_confirm:
        print(str(DepGateRejected(inflight)), file=sys.stderr)
        return 1

    tid = L.create_task(title, json.dumps(contract, ensure_ascii=False),
                        actor="dispatch_nl", force_dup=args.force_dup)
    if inflight and args.parallel_confirm:
        # DEP-GATE-01 parallel-confirm 审计：独立写事务落 events。
        L.conn.execute("BEGIN IMMEDIATE")
        try:
            record_parallel_confirm(L.conn, tid, inflight, actor="dispatch_nl")
            L.conn.execute("COMMIT")
        except BaseException:
            L.conn.execute("ROLLBACK")
            raise
    L.transition_task(tid, "pending", actor_type="system", actor_id="dispatch_nl")
    print(f"✅ 已派 T-{tid[:8]}（{contract['backend']}@{contract['host']}）：{title}")
    print(f"   查看进度：app「待处理」区；取消："
          f"curl -X POST deck:9300/api/v1/tasks/{tid[:8]}/action -d '{{\"action\":\"cancel\"}}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
