"""FIX-19 Dispatch Preflight Gate：合同笔误的结构性根治。

背景（2026-11-15~18 同期 5 起事故全是"合同未经验证就生效"）：
路径前缀少层 / g0 引用不存在文件 / allowed_paths 漏目录 / host-repo 跨机错配 /
g0 硬编码 cd 主克隆。本模块在入账前建硬闸：

- 结构化 Contract Schema：dispatch_contracts 表，Draft→Preflight→sealed；
  修改只许走 Revision（adopt 采纳 = 新 Revision）。
- 五项硬校验（run_preflight）：①repo 在 host 上存在 ②host:backend 桥在桥表
  ③allowed_paths 前缀存在 ④g0 静态提取的候选文件存在 ⑤合同 hash 一致。
- L0（确定性自动修，直接应用并展示）与 L1（建议，需人工/采纳端点应用）分离。
- 失败识别（classify_gate_failure）：G0/G1 infra 类失败改判 contract_infra_error，
  retry 预算豁免（recovery.py INFRA 类先例的合同版）。

纯函数可测：所有探测经注入的 ssh(host, cmd)->(rc, out)；无 ssh 时环境探测退化。
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import re
import shlex
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

BACKENDS = ("claude", "codex", "kimi")
PATH_SUFFIXES = (".py", ".sh", ".md", ".json", ".js", ".ts", ".kt", ".java",
                 ".xml", ".yaml", ".yml", ".toml", ".txt", ".go", ".rs")

# ---------- REL-RELEASE-GATES：发布类合同固化检查项 ----------
# 教训① rel-1.1.16：工人改了打包脚本但没产出/没更新产物资产与 latest.json
# 指针，合并后发布通道空转；② wire-canonical-01：代码合了但 canonical 消息
# API 没接线到 9102 端点。REL 合同在派单组装处自动附加双门禁：
# - REL-release-assets：产物资产 + latest.json 指针双件套（版本/sha256 一致）
# - REL-endpoint-wiring：新增 API/功能必须有端点注册或接线代码（diff 非空）
REL_RELEASE_GATES = ("REL-release-assets", "REL-endpoint-wiring")
_REL_WORD = re.compile(r"(?:^|[^a-z0-9])rel(?:[^a-z0-9]|$)", re.I)
_RELEASE_WORDS = ("release", "发版", "发布", "上线")

# REL-RELEASE-SCOPE（2026-12-22）：发布类判定只看"任务是什么"，不看 prompt 里
# 顺带提到的发布纪律。dc9c5108（压缩 P1，正文写"随 1.4.1 上线"）/ fdd09e7e
# （Android 模型选择器，正文写"发版由主对话统一核验，子任务只做代码+构建"）
# 都被全文子串命中 → 附加双 REL 门禁 → 每次都查不出 dist/latest.json → 三次
# attempt 全红 → blocked（fdd09e7e 还撞同指纹熔断）。真实发版单的 id/标题都以
# REL- 开头，且这类"顺带提及"恰恰是"本单不发版"的免责句。
_RELEASE_SIGNAL_FIELDS = ("title", "objective", "release_assets")


def is_release_contract(contract: dict, title: str = "") -> bool:
    """发布类合同识别：只看结构化发布信号，不扫 prompt 正文。

    命中任一即视为发布类：① 标题/objective 含 REL 词边界或发布词；
    ② 合同声明了 release_assets（显式发布指令）。prompt 正文里的"上线/
    发版纪律"只说明上下文或免责边界，不作为判据——否则任何提到发布纪律
    的普通任务都会被附加发布门禁而必然失败。
    """
    labels = " ".join(str(x or "") for x in (
        title, contract.get("title"), contract.get("objective"))).lower()
    if labels.strip():
        if any(w in labels for w in _RELEASE_WORDS):
            return True
        if _REL_WORD.search(labels):
            return True
    return bool(contract.get("release_assets"))


def release_gates_for(contract: dict, title: str = "") -> list[str]:
    """REL 合同应附加的发布类门禁清单；非 REL 合同返回 []。"""
    return list(REL_RELEASE_GATES) if is_release_contract(contract, title) else []


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def contract_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def verify_contract_hash(text: str, claimed: str) -> bool:
    return contract_hash(text) == claimed


# ---------- FIX-19b：五 Failure Domain 统一归责 ----------
FAILURE_DOMAINS = ("CONTRACT", "ENVIRONMENT", "BRIDGE", "WORKER", "PROVIDER")

# preflight issue field → 归责域（未列出的默认 CONTRACT）
FIELD_DOMAINS = {
    "repo": "ENVIRONMENT",            # host 上 repo 不存在＝工作区环境错配
    "bridge": "BRIDGE",
    "toolchain_smoke": "ENVIRONMENT",  # ssh/工具链/runtime 环境
    "allowed_paths": "CONTRACT",
    "g0_command": "CONTRACT",
    "contract_hash": "CONTRACT",
    "release_assets": "CONTRACT",
    "release_assets_remote": "ENVIRONMENT",
    "endpoint_wiring": "CONTRACT",
    "acceptance_tests": "CONTRACT",
}


def issue_domain(field: str) -> str:
    return FIELD_DOMAINS.get(field, "CONTRACT")


# ---------- FIX-19b：工具链模式级 smoke（146 事故教训：exec 能跑≠app-server 能跑） ----------
SMOKE_TIMEOUT_S = 30


def probe_backend_smoke(ssh, host: str, backend: str) -> tuple[bool, str]:
    """backend 级模式探测，返回 (ok, detail)。

    - codex：`codex app-server` 必须能回 initialize JSON-RPC 响应（2026-11-13
      146 事故：npm prune 清掉二进制，exec `codex --version` 能跑但
      app-server 挂死 120s——只验存在性不够，必须验协议回包）；
    - claude/kimi：CLI 存在且 --version 输出可解析版本号。
    """
    if backend == "codex":
        # clientInfo 必填（codex 0.170.0 实测：缺则回 -32600）；stdin 必须
        # 保持打开到收到回包——进程读到 EOF 会直接退出，来不及回 initialize。
        msg = ('{"jsonrpc":"2.0","id":0,"method":"initialize",'
               '"params":{"clientInfo":{"name":"ledger","version":"1"}}}')
        # CODEX_BIN 优先 / PATH 解析 / 常见安装位兜底（2026-12-12 实证）：
        # 146 非登录 shell 的 PATH 只有 /usr/local/bin:/usr/bin:/bin，而
        # codex 装在 /mnt/存储/codex/npm-global/bin——裸 `codex app-server`
        # 直接 "No such file or directory"，所有 146:codex 任务在入账/改
        # 合同时 preflight fatal（systemd 单元里有 CODEX_BIN 但旧代码没用）。
        resolve = (
            'CODEX=""; '
            'if [ -n "$CODEX_BIN" ] && [ -x "$CODEX_BIN" ]; then CODEX="$CODEX_BIN"; fi; '
            'if [ -z "$CODEX" ]; then CODEX="$(command -v codex 2>/dev/null || true)"; fi; '
            'if [ -z "$CODEX" ]; then '
            'for c in /mnt/存储/codex/npm-global/bin/codex '
            '"$HOME/.local/bin/codex" /usr/local/bin/codex; do '
            '[ -x "$c" ] && CODEX="$c" && break; done; fi; '
            'if [ -z "$CODEX" ]; then echo "__NO_CODEX_BIN__"; exit 127; fi; '
            'echo "__CODEX_BIN__=$CODEX"; '
        )
        cmd = (resolve
               + f"( printf '%s\\n' '{msg}'; sleep 8 ) | timeout {SMOKE_TIMEOUT_S}"
               " \"$CODEX\" app-server 2>/dev/null | head -c 4000")
        rc, out = _ssh_probe(ssh, host, cmd)
        if "__NO_CODEX_BIN__" in (out or "") or rc == 127:
            return False, ("codex 可执行文件不可解析（PATH 无 codex，"
                           "CODEX_BIN 未设且常见安装位均不存在）")
        # 回包判据不看 jsonrpc 回显：codex 0.170.0 的 initialize result 只有
        # {"id":0,"result":{...}}，原 `"jsonrpc" in out` 会误判为失败。
        if '"id"' not in (out or "") or '"result"' not in (out or ""):
            if rc == 124 or "timeout" in (out or "").lower():
                return False, "codex app-server initialize 无响应（挂死/超时）"
            tail = (out or "").strip()[-200:] or "无输出"
            return False, f"codex app-server initialize 未回合法 JSON-RPC 响应: {tail}"
        return True, "app-server initialize 回包正常"
    # claude/kimi：CLI 存在且 --version 可解析。同样优先读 <BACKEND>_BIN
    # （146 实测：claude 装 /usr/local/node22/bin，非登录 shell 的 PATH 里没有；
    # systemd 单元的 CLAUDE_BIN 旧代码从未被读取 → 所有 146:claude 任务
    # preflight fatal）。
    bin_var = f"{backend.upper()}_BIN"
    candidates = {
        "claude": ('/usr/local/node22/bin/claude "$HOME/.local/bin/claude"'
                   ' /usr/local/bin/claude'),
        "kimi": ('"$HOME/.kimi-code/bin/kimi" /home/larry/.kimi-code/bin/kimi'
                 ' "$HOME/.local/bin/kimi" /usr/local/bin/kimi'),
    }.get(backend, f'"$HOME/.local/bin/{backend}" /usr/local/bin/{backend}')
    cmd = (
        f'{backend.upper()}=""; '
        f'if [ -n "${bin_var}" ] && [ -x "${bin_var}" ]; then '
        f'{backend.upper()}="${bin_var}"; fi; '
        f'if [ -z "${backend.upper()}" ]; then '
        f'{backend.upper()}="$(command -v {backend} 2>/dev/null || true)"; fi; '
        f'if [ -z "${backend.upper()}" ]; then '
        f'for c in {candidates}; do eval "c=$c"; '
        f'[ -x "$c" ] && {backend.upper()}="$c" && break; done; fi; '
        f'if [ -z "${backend.upper()}" ]; then echo "__NO_{backend.upper()}_BIN__"; '
        f'exit 127; fi; '
        f'"${backend.upper()}" --version 2>/dev/null'
    )
    rc, out = _ssh_probe(ssh, host, cmd)
    if f"__NO_{backend.upper()}_BIN__" in (out or "") or rc == 127:
        return False, (f"{backend} 可执行文件不可解析（PATH 无 {backend}，"
                       f"{bin_var} 未设且常见安装位均不存在）")
    if not re.search(r"\d+\.\d+", out or ""):
        tail = (out or "").strip()[-200:] or "无输出"
        return False, f"{backend} CLI 版本不可解析: {tail}"
    return True, (out or "").strip().splitlines()[0][:80]


# ---------- L0：确定性自动修（直接应用） ----------
def normalize_contract_l0(contract: dict, repo_root: str = "") -> tuple[dict, list[str]]:
    """返回 (修后合同, L0 说明清单)。只做确定性无歧义的修正：
    ①g0 以 cd <绝对路径> 开头 → 剥掉（门禁 runner 已 cd 进 worktree，
      事故 2026-11-15：覆盖回主克隆致新文件类交付必然假失败）；
    ②allowed_paths 绝对路径若在 repo_root 下 → 相对化（G1 前缀匹配按相对路径）。"""
    fixed = dict(contract)
    notes: list[str] = []
    g0 = fixed.get("g0_command")
    if isinstance(g0, str):
        parts = g0.split("&&", 1)
        if len(parts) == 2 and re.match(r"^cd\s+/(Users|home|mnt)", parts[0].strip()):
            fixed["g0_command"] = parts[1].strip()
            notes.append(f"L0: g0 命令剥掉 cd 绝对路径前缀（{parts[0].strip()[:60]}）")
    if repo_root:
        repo_root = repo_root.rstrip("/")

        def _relativize(field_name: str) -> None:
            """field_name 列表里的绝对路径（在 repo_root 下）相对化；就地改写
            fixed[field_name]，保留作者原样顺序（不去重、不互覆盖）。"""
            entries = fixed.get(field_name)
            if not entries:
                return
            rel = []
            changed = False
            for pth in entries:
                if (isinstance(pth, str) and pth.startswith("/")
                        and pth.startswith(repo_root + "/")):
                    rel.append(pth[len(repo_root) + 1:])
                    changed = True
                else:
                    rel.append(pth)
            if changed:
                fixed[field_name] = rel
                notes.append(f"L0: {field_name} 绝对路径相对化到 repo 内")

        _relativize("allowed_paths")
        _relativize("write_paths")
        _relativize("forbidden_paths")
        _relativize("read_paths")
    return fixed, notes


# ---------- 结构化写路径：write_paths / effective_write_paths / path_scope_hashes ----------
def effective_write_paths(contract: dict) -> list[str]:
    """G1 实际采用的写路径集合：`write_paths` 非空时用它，否则回退 `allowed_paths`。

    背景（2026-12-18 账本教训 d15b01b9/a44a591）：合同里 `allowed_paths` 漏写 prompt
    点名的文件，工人正常改文件被判「改动越界」，任务反复 blocked；但**绝不**根据
    prompt / invalid_paths 自动扩权——授权只能来自合同。本函数只做「读取既有合同字段」，
    不授权、不修改任何字段：合同没写 write_paths 就沿用 allowed_paths，保持全部既有
    合同行为不变。返回原样列表（可能含 ./、glob、绝对路径——由 path_allowed 解释）。"""
    wp = [p for p in (contract.get("write_paths") or []) if p]
    if wp:
        return list(contract.get("write_paths") or [])
    return list(contract.get("allowed_paths") or [])


def path_scope_hashes(contract: dict) -> dict:
    """确认绑定用的路径范围指纹（只算不算权）：
    - `write_paths_hash`：sha256(排序后的 effective_write_paths)；
    - `forbidden_paths_hash`：sha256(排序后的 forbidden_paths)；
    - `contract_hash`：sha256(contract 规范 JSON)。

    任一项变化即旧确认失效（确认对象 = 合同版本 + write_paths_hash +
    prompt_path_warnings_hash，见 backlog/write-paths-and-prompt-warnings.md）。
    本函数纯计算，不读写、不授权。"""
    def _hash_list(items: list[str]) -> str:
        canonical = json.dumps(sorted(items), ensure_ascii=False)
        return contract_hash(canonical)
    wp = effective_write_paths(contract)
    fb = [p for p in (contract.get("forbidden_paths") or []) if p]
    return {
        "write_paths_hash": _hash_list(wp),
        "forbidden_paths_hash": _hash_list(fb),
        "contract_hash": contract_hash(
            json.dumps(contract, ensure_ascii=False, sort_keys=True)),
    }


# ---------- L1：静态提取 + 相似候选 ----------
def extract_g0_path_candidates(g0_command: str) -> list[str]:
    """从 g0 命令静态提取候选文件路径（启发式，宁滥勿缺：只用于探测存在性）。

    规则：按 &&/; 分段 → shlex 分词 → 保留含 '/' 或常见源码后缀的裸 token
    （剥引号；跳过 flag）；`python -m unittest a.b.c` 的点分模块转 a/b/c.py。
    """
    out: list[str] = []
    for seg in re.split(r"&&|;|\|", g0_command or ""):
        try:
            tokens = shlex.split(seg.strip())
        except ValueError:
            tokens = seg.strip().split()
        skip_next = False
        prev = ""
        for tok in tokens:
            if skip_next:
                skip_next = False
                prev = tok
                continue
            if prev == "cd":              # cd 目标目录不是文件候选
                prev = tok
                continue
            if tok.startswith("-"):
                skip_next = tok in ("-c",)
                continue
            tok = tok.strip("'\"")
            if "=" in tok and not tok.startswith("./") and "/" not in tok:
                continue
            m = re.match(r"^([\w.]+)\.py$", tok)
            if m and "." in m.group(1):    # unittest dotted module
                out.append(m.group(1).replace(".", "/") + ".py")
                continue
            if re.fullmatch(r"\w+(\.\w+)+", tok) and "." in tok:
                # -m unittest tests.test_x 等点分模块 → 候选路径
                out.append(tok.replace(".", "/") + ".py")
                continue
            if "/" in tok or tok.endswith(PATH_SUFFIXES):
                out.append(tok)
            prev = tok
    return sorted(dict.fromkeys(out))


# ---------- Prompt 路径只读告警：意图识别 + 授权匹配 ----------
# 教训（2026-12-18）：prompt 点名要改的文件若没进合同 allowed_paths，G1 判越界。
# 本模块只做「只读告警」：prompt 提及可能修改但合同未授权的路径 → warning，
# **绝不**自动扩权（授权只能来自合同）。意图判定保守：都不匹配 → unknown（不告警）。

# 禁止词：同行/邻句出现即判 forbid（最高优先级）
_PROMPT_FORBID_WORDS = (
    "不要修改", "禁止修改", "禁止改动", "勿动", "勿改", "只读",
    "forbidden", "do not modify", "don't modify", "do not edit",
    "read-only", "read only", "must not modify",
)
# 修改词：出现即判 modify（ unless 更高优先级 forbid）
_PROMPT_MODIFY_WORDS = (
    "修改", "新增", "创建", "编辑", "实现", "更新", "添加", "改写", "删",
    "modify", "edit", "add", "implement", "create", "update", "change",
    "write to", "写入",
)
# 检查/查看词（无修改词时 → inspect）
_PROMPT_INSPECT_WORDS = (
    "检查", "查看", "阅读", "确认", "核对", "审查",
    "read", "inspect", "verify", "check", "review", "examine", "look at",
)
# 执行词（无修改词时 → execute）
_PROMPT_EXECUTE_WORDS = (
    "运行", "执行", "跑", "编译", "构建",
    "run", "pytest", "compile", "build", "execute", "make",
)

# 形如 ledger/retry.py、tests/test_x.py、requirements.txt 的相对路径 token。
# 排除：绝对路径（/ 或 ~ 开头）、带 :// 的 URL、含空格/引号的串。
_PROMPT_PATH_TOKEN = re.compile(
    r"(?<![\w./~-])"                      # 左边界：非路径字符/非 -
    r"([A-Za-z0-9_][\w.-]*(?:/[\w.-]+)+)"  # 至少两段 a/b 形式
    r"(?![\w./-])"                        # 右边界
)
# 单段裸文件名带已知后缀（如 requirements.txt）也提取
_PROMPT_BARE_FILE = re.compile(
    r"(?<![\w./~-])"
    r"([A-Za-z0-9_][\w.-]*\.(?:py|sh|md|json|js|ts|kt|java|xml|yaml|yml|"
    r"toml|txt|go|rs|gradle|kts|cfg|ini|lock|sql|proto|cc|cpp|h|hpp))"
    r"(?![\w./-])"
)

def _is_repo_relative_path(tok: str) -> bool:
    """保守判 token 是否「看起来在仓库内」的相对路径：排除 URL（://）、
    绝对路径（/ ~ 或盘符）、含空格、明显非文件（纯数字/点结尾省略号）。"""
    if not tok or "://" in tok or tok.startswith(("/", "~")):
        return False
    if re.match(r"^[A-Za-z]:[\\/]", tok):          # Windows 盘符
        return False
    if tok.startswith("-") or tok.endswith("."):
        return False
    if " " in tok or "'" in tok or '"' in tok:
        return False
    if re.fullmatch(r"[\d.]+", tok):               # 纯版本号/数字
        return False
    return True

def extract_prompt_path_candidates(prompt: str) -> list[dict]:
    """从 prompt 文本提取路径 token 并判意图（保守，宁少勿滥）。

    返回 [{"path": ..., "intent": "modify"|"inspect"|"execute"|"forbid"|"unknown",
           "line": int}]，按出现行序去重（同 path 同 intent 只留首条）。
    意图判定（最小四类，保守）：
    - 同一行/邻句出现禁止词 → forbid；
    - 出现执行类（运行/执行/run/pytest/编译/compile/build）且无修改词 → execute；
    - 出现检查/查看/阅读/确认/read/inspect/verify 且无修改词 → inspect；
    - 出现修改/新增/创建/编辑/实现/更新/添加/... → modify；
    - 都不匹配 → unknown（**不告警**，避免误报）。"""
    if not prompt:
        return []
    results: list[dict] = []
    seen: set[tuple[str, str]] = set()
    lines = prompt.splitlines()
    for lineno, line in enumerate(lines, start=1):
        # 邻句窗口：本行 + 前后各一行（保守，避免跨段误判）
        ctx_lo = max(0, lineno - 2)
        ctx_hi = min(len(lines), lineno + 1)
        context = "\n".join(lines[ctx_lo:ctx_hi])
        # 同一行（精确）也作为 forbid/修改判定主依据
        local_ctx = line
        found = []
        seen_tokens: set[str] = set()
        for m in _PROMPT_PATH_TOKEN.finditer(line):
            tok = m.group(1)
            if tok in seen_tokens:
                continue
            seen_tokens.add(tok)
            found.append(tok)
        for m in _PROMPT_BARE_FILE.finditer(line):
            tok = m.group(1)
            if tok in seen_tokens:
                continue
            seen_tokens.add(tok)
            found.append(tok)
        for tok in found:
            if not _is_repo_relative_path(tok):
                continue
            intent = _classify_path_intent(tok, local_ctx, context)
            key = (tok, intent)
            if key in seen:
                continue
            seen.add(key)
            results.append({"path": tok, "intent": intent, "line": lineno})
    return results

def _classify_path_intent(path: str, local_ctx: str, context: str) -> str:
    """单 token 意图判定：forbid > execute > inspect > modify > unknown。
     forbid 最高优先；execute/inspect 要求无修改词；modify 仅需修改词。
     判定前把 path token 自身从上下文剔除——否则路径名里的英文子串
     （如 `build.gradle.kts` 里的 "build"）会误命中执行/修改关键词。"""
    def _strip(text: str) -> str:
        # 剔除路径本身及其末段文件名（避免 "build"/"retry" 等子串误判）
        text = text.replace(path, " ")
        tail = path.rsplit("/", 1)[-1]
        if tail:
            text = text.replace(tail, " ")
        return text.lower()
    lc = _strip(local_ctx)
    cc = _strip(context)
    if any(w in lc for w in _PROMPT_FORBID_WORDS) or \
       any(w in cc for w in _PROMPT_FORBID_WORDS):
        return "forbid"
    has_modify = any(w in lc for w in _PROMPT_MODIFY_WORDS) or \
                 any(w in cc for w in _PROMPT_MODIFY_WORDS)
    if not has_modify:
        if any(w in lc for w in _PROMPT_EXECUTE_WORDS) or \
           any(w in cc for w in _PROMPT_EXECUTE_WORDS):
            return "execute"
        if any(w in lc for w in _PROMPT_INSPECT_WORDS) or \
           any(w in cc for w in _PROMPT_INSPECT_WORDS):
            return "inspect"
    if has_modify:
        return "modify"
    return "unknown"

def prompt_path_authorized(path: str, patterns: list[str]) -> bool:
    """prompt 路径是否被 patterns 授权覆盖——与 gates.path_allowed 同语义：
    目录前缀 / glob（fnmatch，* 不跨目录）/ `./` = 仓库根放行一切。

    本函数是 gates.path_allowed 的合同侧镜像（contract_preflight 不能反向 import
    gates，避免循环）。语义必须保持一致；改 gates.path_allowed 时同步改这里。"""
    if not patterns:
        return False
    for a in patterns:
        if not a:
            continue
        aa = a[2:] if a.startswith("./") else a
        if aa in ("", "."):
            return True                          # "./" = 仓库根，放行一切
        if any(ch in aa for ch in "*?["):
            if fnmatch.fnmatchcase(path, aa):
                depth = aa.count("/")
                if path.count("/") == depth:
                    return True
            continue
        if path.startswith(aa):
            return True
    return False

def similar_candidates(bad: str, pool: list[str], n: int = 3) -> list[str]:
    """同族路径候选：先同末段，再前缀相似度（difflib），供 L1 建议。"""
    bad_tail = PurePosixPath(bad).name
    scored = []
    for c in pool:
        if c == bad:
            continue
        ratio = difflib.SequenceMatcher(None, bad, c).ratio()
        tail = PurePosixPath(c).name == bad_tail
        scored.append((0 if tail else 1, -ratio, c))
    scored.sort()
    return [c for _, _, c in scored[:n]]


def prefix_typo_match(bad: str, allowed: list[str]) -> bool:
    """越界路径是否"形如 allowed 前缀拼错"：剥/加一段路径层级或末段相似
    即视为前缀深度错列（contract_infra_error 判据之一）。"""
    segs = [s for s in PurePosixPath(bad).parts if s not in (".",)]
    for a in allowed:
        a = a[2:] if a.startswith("./") else a
        asegs = [s for s in PurePosixPath(a).parts if s not in (".",)]
        if not asegs:
            continue
        if segs[-len(asegs):] == asegs or asegs[-len(segs):] == segs:
            return True
        if PurePosixPath(bad).name == PurePosixPath(a).name:
            return True
        if difflib.SequenceMatcher(None, "/".join(segs), "/".join(asegs)).ratio() > 0.85:
            return True
    return False


# ---------- G0/G1 失败分类（gates 调用） ----------
G0_INFRA_MARKS = ("infra_error(files_not_found_in_worktree)", "No such file or directory",
                  "Can't list", "can't open file", "No module named")


def classify_gate_failure(gate: str, output: str,
                          allowed_paths: list[str]) -> tuple[bool, list[dict]]:
    """G0/G1 失败 → (是否 contract_infra_error, L1 建议[{bad, candidates}])。

    判据（红线：不动真实工人失败的判定）：
    - G0：输出含环境性文件缺失标记；
    - G1：改动越界且全部越界路径形如 allowed_paths 前缀拼错。
    """
    out = output or ""
    if gate == "G0":
        if any(m in out for m in G0_INFRA_MARKS):
            missing = re.findall(r"[\"']?([^\s\"':]+\.\w+)[\"']?: No such file", out) or \
                      re.findall(r"No module named '?([\w.]+)'?", out)
            sugg = [{"bad": m.replace(".", "/") + (".py" if "." not in m else ""),
                     "candidates": []} for m in missing[:5]]
            return True, sugg
        return False, []
    if gate == "G1":
        m = re.search(r"改动越界: \[(.*?)\]", out, re.S)
        if not m:
            return False, []
        bad = re.findall(r"'([^']+)'", m.group(1)) or m.group(1).split()
        allowed = [a for a in (allowed_paths or []) if a]
        if bad and all(prefix_typo_match(p, allowed) for p in bad):
            sugg = [{"bad": p, "candidates": similar_candidates(p, allowed)}
                    for p in bad[:5]]
            return True, sugg
        return False, []
    return False, []


# ---------- ssh 探测 ----------
def _ssh_probe(ssh, host: str, cmd: str) -> tuple[int, str]:
    if ssh is None:
        return 1, "no ssh runner"
    try:
        return ssh(host, cmd)
    except Exception as e:                     # 探测失败≠校验通过：明确拒单
        return 1, f"probe_error: {e}"


def probe_repo_exists(ssh, host: str, repo_root: str) -> bool:
    rc, _ = _ssh_probe(ssh, host, f"test -d '{repo_root}'")
    return rc == 0


def probe_paths(ssh, host: str, repo_root: str, paths: list[str]) -> dict[str, bool]:
    """批量存在性探测：cd repo && 逐个 test -e，返回 {path: exists}。"""
    if not paths:
        return {}
    lst = " ".join("'" + p + "'" for p in paths)
    cmd = (f"cd '{repo_root}' 2>/dev/null && for p in {lst}; do "
           "if test -e \"$p\"; then echo \"OK $p\"; else echo \"MISS $p\"; fi; done")
    rc, out = _ssh_probe(ssh, host, cmd)
    if rc != 0:
        return {p: False for p in paths}
    res = {}
    for line in out.splitlines():
        m = re.match(r"^(OK|MISS) (.+)$", line.strip())
        if m:
            res[m.group(2)] = m.group(1) == "OK"
    return {p: res.get(p, False) for p in paths}


def probe_listing(ssh, host: str, repo_root: str, dirpath: str) -> list[str]:
    """列目录条目（给缺失路径找相似候选）。"""
    cmd = (f"cd '{repo_root}' 2>/dev/null && ls -1 '{dirpath}' 2>/dev/null"
           " || find . -maxdepth 3 -type d 2>/dev/null | head -60")
    rc, out = _ssh_probe(ssh, host, cmd)
    if rc != 0:
        return []
    return [l.strip() for l in out.splitlines() if l.strip() and not l.startswith("./.")]


def probe_find_by_name(ssh, host: str, repo_root: str, path: str) -> list[str]:
    """全仓按文件名查找同名文件 → 前缀深度错列的直接候选。"""
    base = PurePosixPath(path).name
    cmd = (f"cd '{repo_root}' 2>/dev/null && find . -name '{base}'"
           " -not -path './.git/*' 2>/dev/null | head -10")
    rc, out = _ssh_probe(ssh, host, cmd)
    if rc != 0:
        return []
    return [l.strip()[2:] if l.strip().startswith("./") else l.strip()
            for l in out.splitlines() if l.strip()]


# ---------- REL-release-assets：产物资产 + latest.json 指针双件套 ----------
def normalize_release_assets_l0(contract: dict) -> tuple[dict, list[str]]:
    """release_assets.dist_dir 绝对路径在 repo 下 → 相对化（同 allowed_paths）。"""
    assets = contract.get("release_assets")
    repo = (contract.get("repo") or "").rstrip("/")
    if not isinstance(assets, dict) or not repo:
        return contract, []
    dist = assets.get("dist_dir")
    if isinstance(dist, str) and dist.startswith(repo + "/"):
        fixed = dict(contract)
        fixed["release_assets"] = {**assets, "dist_dir": dist[len(repo) + 1:]}
        return fixed, ["L0: release_assets.dist_dir 绝对路径相对化到 repo 内"]
    return contract, []


def _release_entries(doc: dict) -> list[dict]:
    """latest.json 里的发布条目：顶层自身 + 一层嵌套的平台段。

    实证（2026-12-22）：各仓发布指针格式本就不同——Android 是
    {android:{version_name,version_code,url,sha256}}，unwalled-api 是
    {channel,version,manifest,workspaces}，kimi-desktop 是扁平
    {version,sha256,file}。门禁只认扁平一种就把前两者全判缺件。
    """
    entries = [doc]
    for v in doc.values():
        if isinstance(v, dict):
            entries.append(v)
    return entries


def _entry_version(e: dict) -> str:
    for k in ("version", "version_name", "versionName", "tag", "tag_name",
              "release"):
        v = e.get(k)
        if isinstance(v, (str, int, float)) and str(v).strip():
            return str(v).strip()
    code = e.get("version_code", e.get("versionCode"))
    return str(code).strip() if isinstance(code, (int, str)) and str(code).strip() else ""


def _entry_sha(e: dict) -> str:
    for k in ("sha256", "sha", "digest", "checksum"):
        v = e.get(k)
        s = str(v or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", s):
            return s
    return ""


def _entry_file(e: dict) -> str:
    for k in ("file", "artifact", "filename", "asset"):
        v = e.get(k)
        if isinstance(v, str) and v.strip() and "://" not in v:
            return v.strip().lstrip("./")
    return ""


def probe_release_assets(ssh, host: str, repo_root: str,
                         dist_dir: str) -> dict:
    """探测分发目录：latest.json 原文、发布条目、产物是否在场。

    返回 {"dir_exists", "latest_exists", "latest_raw", "version",
    "sha256", "artifact_present", "dir_listing", "entries"}；一致性在本地
    复算（verify_release_assets），探测只负责取事实。
    """
    dist = dist_dir.strip("/") or "."
    facts = {"dist_dir": dist, "dir_exists": False, "latest_exists": False,
             "latest_raw": "", "version": "", "sha256": "",
             "artifact_present": False, "artifact_declared": False,
             "dir_listing": [], "entries": []}
    rc, out = _ssh_probe(
        ssh, host,
        f"cd '{repo_root}' 2>/dev/null && test -d '{dist}' && "
        f"ls -1 '{dist}' 2>/dev/null | head -40")
    if rc != 0:
        return facts
    facts["dir_exists"] = True
    facts["dir_listing"] = [l.strip() for l in out.splitlines() if l.strip()]
    rc, out = _ssh_probe(
        ssh, host,
        f"cd '{repo_root}' 2>/dev/null && cat '{dist}/latest.json'"
        " 2>/dev/null")
    if rc != 0 or not out.strip():
        return facts
    facts["latest_exists"] = True
    facts["latest_raw"] = out.strip()
    try:
        doc = json.loads(out)
    except json.JSONDecodeError:
        return facts
    if not isinstance(doc, dict):
        return facts
    entries = [e for e in _release_entries(doc) if _entry_version(e)]
    facts["entries"] = [{k: e.get(k) for k in
                         ("version", "version_name", "version_code",
                          "versionCode", "sha256", "url", "file")}
                        for e in entries]
    if not entries:
        return facts
    # 代表条目：优先带 sha256 的（可复算产物），否则第一个有版本的
    primary = next((e for e in entries if _entry_sha(e)), entries[0])
    facts["version"] = _entry_version(primary)
    facts["sha256"] = _entry_sha(primary)
    fname = _entry_file(primary)
    facts["artifact_declared"] = bool(fname)
    if fname:
        rc, out = _ssh_probe(
            ssh, host,
            f"cd '{repo_root}' 2>/dev/null && test -f '{dist}/{fname}'"
            f" && shasum -a 256 '{dist}/{fname}' 2>/dev/null | cut -d' ' -f1")
        if rc == 0 and out.strip():
            facts["artifact_present"] = True
            facts["artifact_sha256"] = out.strip().lower()
    return facts


def verify_release_assets(facts: dict) -> list[str]:
    """双件套一致性复算：缺哪件列哪件（缺失项清单供打回/证据链标缺）。

    REL-RELEASE-SCOPE（2026-12-22）：判据与 latest.json 的具体形状无关——
    只要求 ①分发目录存在 ②有可解析的 latest.json ③至少一个条目声明了版本，
    且 ④声明了 (sha256, 本地产物) 的条目必须产物在场且 digest 复算一致。
    这样各仓自有发布指针格式（扁平 / 按平台分段）都能过，而"改了打包脚本
    却没产出产物、没更新指针"（rel-1.1.16）仍被拦下。
    """
    missing: list[str] = []
    if not facts.get("dir_exists"):
        missing.append(f"分发目录 {facts.get('dist_dir')!r} 不存在")
        return missing
    if not facts.get("latest_exists"):
        missing.append(f"{facts.get('dist_dir')}/latest.json 指针文件缺失")
        return missing
    if not facts.get("version"):
        missing.append("latest.json 无可识别的发布条目（缺 version/"
                       "version_name 等版本字段，或不是合法 JSON）")
    if facts.get("sha256") and not re.fullmatch(r"[0-9a-f]{64}",
                                                facts["sha256"]):
        missing.append(f"latest.json sha256 格式非法: {facts['sha256'][:24]!r}")
    if facts.get("sha256"):
        if not facts.get("artifact_declared"):
            # 指针只给远端下载地址（如 Android 的 url 指向 GitHub Release），
            # 本地产物不在仓内是常态：digest 由发布侧校验，门禁只认版本字段。
            return missing
        if not facts.get("artifact_present"):
            missing.append("latest.json 声明的本地产物不在分发目录"
                           "（或不可读，无法复算 sha256）")
        elif facts.get("artifact_sha256") and \
                facts["artifact_sha256"] != facts["sha256"]:
            missing.append(
                f"latest.json sha256={facts['sha256'][:16]}… 与产物实际 "
                f"sha256={facts['artifact_sha256'][:16]}… 不一致（指针陈旧）")
    return missing


# ---------- REL-endpoint-wiring：新增 API/功能必须有端点注册或接线 ----------
_API_PATTERN = re.compile(
    r"@(app|router|bp|blueprint)\.(get|post|put|delete|patch|route|websocket)"
    r"|\.(get|post|put|delete|patch)\(['\"]/"
    r"|add_(url_rule|route|endpoint)\(|register_(route|handler|blueprint)\("
    r"|path\(['\"]|re_path\(['\"]|handle_(get|post|put|delete)\("
    r"|def (handle_|on_)_(message|request|event)"
    r"|HTTPServer|BaseHTTPRequestHandler|aiohttp\.web|fastapi|flask",
    re.I)
# 路由表/注册函数侧的信号：新增 API 命中且这些行也有新增 → 接线成立
# （.route( 单独出现不算——装饰器定义自身就含 .route(，不能"自接线"）
_WIRING_PATTERN = re.compile(
    r"include_router|add_(url_rule|route|endpoint)|register_|mount\(|"
    r"router\.|urlpatterns|ROUTES|route_table|wire_|"
    r"listen\(|serve\(|9102|endpoint", re.I)


def endpoint_wiring_gate_check(diff_text: str) -> dict:
    """REL-endpoint-wiring 门禁：交付 diff 中新增 API/功能必须有接线代码。

    输入 unified diff；返回 {"ok", "apis", "wiring_hits", "missing"}。
    无新增 API 信号 → 自动放行（ok=True, apis=[]）；有 API 无注册/接线
    行（路由表/注册函数 diff 为空）→ ok=False 并列缺失项。
    """
    added = [l[1:] for l in (diff_text or "").splitlines()
             if l.startswith("+") and not l.startswith("+++")]
    apis = sorted({l.strip()[:160] for l in added if _API_PATTERN.search(l)})
    if not apis:
        return {"ok": True, "apis": [], "wiring_hits": [],
                "missing": [], "note": "diff 中无新增 API 信号，自动放行"}
    api_set = set(apis)
    wiring = sorted({l.strip()[:160] for l in added
                     if _WIRING_PATTERN.search(l) and l.strip()
                     and l.strip()[:160] not in api_set})
    if wiring:
        return {"ok": True, "apis": apis, "wiring_hits": wiring[:10],
                "missing": []}
    return {"ok": False, "apis": apis, "wiring_hits": [],
            "missing": [
                "diff 新增 API/功能 %d 处，但无端点注册或接线代码"
                "（路由表/注册函数 diff 为空）——wire-canonical-01 教训："
                "代码合了≠端点通了" % len(apis)]}


def default_ssh(host: str, cmd: str) -> tuple[int, str]:
    """真 ssh 执行器（BatchMode）：core 入口闸与 adopt 复验共用。"""
    import subprocess
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                       capture_output=True, text=True, timeout=120)
    return p.returncode, (p.stdout + p.stderr)[-4000:]


def load_bridge_table(repo_root: Path) -> dict[str, dict]:
    """runner 桥表（data/runner.json bridges；缺文件返回空表）。"""
    f = repo_root / "data" / "runner.json"
    try:
        cfg = json.loads(f.read_text())
        return cfg.get("bridges") or {}
    except (OSError, json.JSONDecodeError):
        return {}


# ---------- 报告 ----------
@dataclass
class PreflightReport:
    ok: bool
    contract: dict                       # L0 修后合同
    l0_notes: list[str] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)   # fatal/L1
    checks: dict = field(default_factory=dict)

    def summary(self) -> str:
        lines = [f"preflight {'PASS' if self.ok else 'REJECT'}"
                 f"（checks={json.dumps(self.checks, ensure_ascii=False)}）"]
        for n in self.l0_notes:
            lines.append("  " + n)
        for i in self.issues:
            lines.append(f"  [{i['severity']}] {i['field']}: {i['message']}")
            for s in i.get("suggestions", []):
                cand = ", ".join(s.get("candidates", [])) or "（无相似候选，需人工确认）"
                lines.append(f"      {s['bad']} → 候选: {cand}")
        return "\n".join(lines)


def run_preflight(contract: dict, *, ssh=None, bridges=None,
                  repo_root: str = "", task_id: str = "") -> PreflightReport:
    """入账前五项硬校验。bridges=None 时读 runner.json 桥表；
    ②⑤之外任一失败 → ok=False（拒单，不入账不建任务）。

    REL 合同（标题/objective 含 REL/发版/release）额外预检：
    - REL-release-assets：分发目录产物资产 + latest.json 指针双件套；
    - REL-endpoint-wiring：交付 diff 新增 API 必须有端点注册/接线。"""
    fixed, l0 = normalize_contract_l0(contract, repo_root or contract.get("repo", ""))
    issues: list[dict] = []
    checks: dict = {}
    host = fixed.get("host", "mac")
    backend = fixed.get("backend", "claude")
    repo = fixed.get("repo", "")

    # ⑦ REL-release-gates：发布类合同固化检查项（派单组装处自动附加 gate，
    #    preflight 在入账前把两件套验一遍；缺席即打回，带缺失项清单——
    #    rel-1.1.16 发布通道空转 + wire-canonical-01 端点没通的教训）
    rel_gates = release_gates_for(fixed, task_id)
    rel_assets_cfg = fixed.get("release_assets") or {}
    if "REL-release-assets" in rel_gates or rel_assets_cfg:
        l0_extra = []
        fixed, l0_extra = normalize_release_assets_l0(fixed)
        l0.extend(l0_extra)
        dist = (fixed.get("release_assets") or {}).get("dist_dir", "").strip("/") or "."
        findings = {"rel_contract": "REL-release-assets" in rel_gates,
                    "declared": {"dist_dir": dist}}
        if ssh is None or not checks.get("repo_exists", bool(repo)):
            # 无 ssh 探测器或 repo 探测未过（repo 缺失已归 ENVIRONMENT 域）：
            # 双件套无法验，标 undetermined（放行，不重复拒单）
            findings["status"] = "undetermined"
            checks["rel_release_assets"] = findings
        else:
            facts = probe_release_assets(ssh, host, repo, dist)
            missing = verify_release_assets(facts)
            findings.update({
                "dist_dir": facts["dist_dir"], "version": facts["version"],
                "sha256": facts["sha256"],
                "artifact_present": facts["artifact_present"],
                "dir_listing": facts["dir_listing"][:10],
                "missing": missing,
                "status": "pass" if not missing else "failed",
            })
            checks["rel_release_assets"] = findings
            if missing:
                issues.append({
                    "severity": "fatal", "field": "release_assets",
                    "message": "发布类合同产物双件套预检未过（"
                               f"{len(missing)} 项缺失）："
                               + "；".join(missing),
                    "suggestions": [{"bad": m, "candidates": []} for m in missing]})
    if "REL-endpoint-wiring" in rel_gates:
        # diff 取 branch_base→HEAD（本地可读时）；取不到只标 undetermined——
        # 硬闸在 gates.py 的 REL-endpoint-wiring 门禁（reviewing 阶段）
        findings = {"rel_contract": True, "status": "undetermined"}
        try:
            import subprocess as _sp
            base = fixed.get("branch_base", "main")
            p = _sp.run(["git", "-C", repo, "diff", f"{base}...HEAD"],
                        capture_output=True, text=True, timeout=60)
            if p.returncode == 0:
                res = endpoint_wiring_gate_check(p.stdout)
                findings.update({"status": "pass" if res["ok"] else "failed",
                                 "apis": res["apis"][:10],
                                 "wiring_hits": res["wiring_hits"],
                                 "missing": res["missing"]})
        except (OSError, ValueError, RuntimeError):
            pass
        checks["rel_endpoint_wiring"] = findings
        if findings["status"] == "failed":
            issues.append({
                "severity": "fatal", "field": "endpoint_wiring",
                "message": "REL 合同端点接线预检未过："
                           + "；".join(findings["missing"]),
                "suggestions": [{"bad": m, "candidates": []}
                                for m in findings["missing"]]})

    # ⑧ G-accept 控制面验收测试预检：合同含 acceptance_tests 时校验规范性 +
    #    控制面文件 sha256 pin（可信测试文件被篡改/缺失不能派单）。预检失败
    #    记 fatal 拒单；正常则写 checks 供派单组装处展示。
    if fixed.get("acceptance_tests"):
        from ledger.trusted_acceptance import (normalize_tests, verify_pinned,
                                               ledger_root)
        try:
            tests = normalize_tests(fixed)
        except ValueError as e:
            issues.append({
                "severity": "fatal", "field": "acceptance_tests",
                "message": f"acceptance_tests 规范校验未过：{e}",
                "suggestions": []})
        else:
            checks["acceptance_tests"] = {
                "count": len(tests),
                "names": [t["name"] for t in tests]}
            bad = verify_pinned(ledger_root(), tests)
            if bad:
                lines = [f"- {b['name']} {b['file']}: {b['reason']}" for b in bad]
                issues.append({
                    "severity": "fatal", "field": "acceptance_tests",
                    "message": "控制面验收测试 pin 校验未过：\n" + "\n".join(lines),
                    "suggestions": []})

    # ① repo 在 host 上存在（host-repo 跨机错配在此拦下）
    checks["repo_exists"] = bool(repo) and probe_repo_exists(ssh, host, repo)
    if not checks["repo_exists"]:
        issues.append({"severity": "fatal", "field": "repo",
                       "message": f"repo {repo!r} 在 host {host} 上不存在"
                                  "（疑似 host-repo 跨机错配）",
                       "suggestions": [{"bad": f"{host}:{repo}", "candidates": []}]})

    # ② host:backend 桥在 runner 桥表（不 ssh，纯本地表查）
    table = bridges if bridges is not None else load_bridge_table(
        Path(__file__).resolve().parent.parent)
    route = f"{host}:{backend}"
    checks["bridge_registered"] = host in table or route in table
    if not checks["bridge_registered"]:
        issues.append({"severity": "fatal", "field": "bridge",
                       "message": f"桥 {route} 不在 runner 桥表 {sorted(table)}",
                       "suggestions": [{"bad": route, "candidates": sorted(table)}]})

    # ③ allowed_paths 前缀在 repo 内存在（缺失给 L1 建议：疑似前缀深度错列）
    allowed = [p for p in (fixed.get("allowed_paths") or []) if p]
    if allowed and checks["repo_exists"]:
        ex = probe_paths(ssh, host, repo, [a[2:] if a.startswith("./") else a
                                           for a in allowed])
        checks["allowed_paths"] = ex
        for a, okp in ex.items():
            if okp:
                continue
            rel = a[2:] if a.startswith("./") else a
            cands = probe_find_by_name(ssh, host, repo, rel)
            issues.append({"severity": "L1", "field": "allowed_paths",
                           "message": f"allowed 前缀 {a!r} 在 repo 内不存在"
                                      "（疑似前缀深度错列）",
                           "suggestions": [{"bad": a, "candidates": cands}]})
    elif allowed:
        checks["allowed_paths"] = {a: None for a in allowed}

    # ④ g0 命令静态提取的候选文件路径存在
    g0 = fixed.get("g0_command")
    g0_paths = extract_g0_path_candidates(g0) if g0 else []
    checks["g0_required_paths"] = {}
    if g0_paths and checks["repo_exists"]:
        ex = probe_paths(ssh, host, repo, g0_paths)
        checks["g0_required_paths"] = ex
        for p, okp in ex.items():
            if okp:
                continue
            cands = probe_find_by_name(ssh, host, repo, p)
            issues.append({"severity": "L1", "field": "g0_command",
                           "message": f"g0 引用的文件 {p!r} 不存在",
                           "suggestions": [{"bad": p, "candidates": cands}]})

    # ⑤ 合同 hash 与内容一致（task 关联校验；入账前由 caller 传入既有 hash）

    # ⑥ FIX-19b 工具链模式级 smoke（ENVIRONMENT 域拒单；无 ssh 探测器时跳过）
    if ssh is not None and backend in BACKENDS:
        ok_smoke, detail = probe_backend_smoke(ssh, host, backend)
        checks["toolchain_smoke"] = {"backend": backend, "ok": ok_smoke,
                                     "detail": detail}
        if not ok_smoke:
            issues.append({
                "severity": "fatal", "field": "toolchain_smoke",
                "message": f"host {host} 的 {backend} 工具链 smoke 未过：{detail}"
                           f"（exec 能跑≠app-server 能跑，146 事故教训）",
                "suggestions": [{"bad": f"{host}:{backend}", "candidates": []}]})

    # ⑧ Prompt 路径只读告警（severity=warning，不影响 ok / 不拒单 / 不扩权）
    # 教训（2026-12-18）：prompt 点名要改的文件没进合同 → G1 判越界反复 blocked。
    # 这里只发只读告警，**绝不**改 fixed["allowed_paths"]/fixed["write_paths"]，
    # 授权只能来自合同。modify 意图的路径既不在 effective write_paths 也不在
    # forbidden_paths → warning（可能漏授权，建议人工确认）；modify 命中
    # forbidden_paths → warning（prompt 要改 + 合同禁止改，要求人工确认合同）。
    prompt_path_warnings: dict = {"unauthorized": [], "forbidden_conflict": [],
                                  "warnings_hash": ""}
    prompt = fixed.get("prompt", "") or ""
    candidates = extract_prompt_path_candidates(prompt)
    effective = effective_write_paths(fixed)
    forbidden = [p for p in (fixed.get("forbidden_paths") or []) if p]
    unauthorized: list[dict] = []
    forbidden_conflict: list[dict] = []
    for cand in candidates:
        if cand["intent"] != "modify":
            continue
        pth = cand["path"]
        if prompt_path_authorized(pth, forbidden):
            # 合同禁止改动优先：prompt 要改 + 合同禁止 → 要求人工确认合同。
            # 即使该路径也在 effective write_paths 内，仍以 forbidden_conflict 记
            # （禁止边界高于授权边界）。
            forbidden_conflict.append({"path": pth, "line": cand["line"]})
        elif prompt_path_authorized(pth, effective):
            continue                     # 已授权且未被禁止 → 不告警
        else:
            unauthorized.append({"path": pth, "line": cand["line"]})
    if unauthorized:
        msg = ("prompt 提及可能修改但未在合同授权 write_paths/allowed_paths 内："
               + "、".join(u["path"] for u in unauthorized)
               + "；建议（仅建议，不授权）：确认是否属于任务范围")
        issues.append({"severity": "warning", "field": "prompt_path_warnings",
                       "message": msg,
                       "details": {"unauthorized": unauthorized}})
        prompt_path_warnings["unauthorized"] = unauthorized
    if forbidden_conflict:
        msg = ("prompt 要求修改但合同 forbidden_paths 明确禁止："
               + "、".join(fc["path"] for fc in forbidden_conflict)
               + "；要求人工确认合同（prompt 与合同冲突）")
        issues.append({"severity": "warning", "field": "prompt_forbidden_conflict",
                       "message": msg,
                       "details": {"forbidden_conflict": forbidden_conflict}})
        prompt_path_warnings["forbidden_conflict"] = forbidden_conflict
    prompt_path_warnings["warnings_hash"] = contract_hash(
        json.dumps({"unauthorized": prompt_path_warnings["unauthorized"],
                    "forbidden_conflict": prompt_path_warnings["forbidden_conflict"]},
                   ensure_ascii=False, sort_keys=True))
    checks["prompt_path_warnings"] = prompt_path_warnings
    # 确认绑定：路径范围指纹（只算不算权）写进 checks，供后续审批 UI 绑定
    checks["path_scope"] = path_scope_hashes(fixed)

    for i in issues:
        i.setdefault("domain", issue_domain(i["field"]))
    fatal = any(i["severity"] == "fatal" for i in issues)
    l1 = [i for i in issues if i["severity"] == "L1"]
    return PreflightReport(ok=not fatal and not l1, contract=fixed,
                           l0_notes=l0, issues=issues, checks=checks)


# ---------- 结构化合同落库（Draft / sealed / Revision） ----------
def register_contract(conn, task_id: str | None, contract: dict, *,
                      revision: int = 1, sealed: bool = False,
                      validation_status: str = "draft") -> str:
    """自由文本合同 → dispatch_contracts Draft/valid 行（adapter）。"""
    cid = uuid.uuid4().hex
    now = _now()
    repo = contract.get("repo", "")
    repo_id = (PurePosixPath(repo).name or repo)[:64] + "@" + \
        hashlib.sha256(repo.encode()).hexdigest()[:8]
    conn.execute(
        "INSERT INTO dispatch_contracts (contract_id, task_id, repo_id,"
        " repo_root, host_id, bridge_id, requested_backend, allowed_paths,"
        " g0_required_paths, validation_status, sealed, revision,"
        " contract_hash, contract_json, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cid, task_id, repo_id, repo, contract.get("host", ""),
         f"{contract.get('host', '')}:{contract.get('backend', '')}",
         contract.get("backend", ""),
         json.dumps(contract.get("allowed_paths") or [], ensure_ascii=False),
         json.dumps(extract_g0_path_candidates(contract.get("g0_command", "")),
                    ensure_ascii=False),
         validation_status, 1 if sealed else 0, revision,
         contract_hash(json.dumps(contract, ensure_ascii=False, sort_keys=True)),
         json.dumps(contract, ensure_ascii=False), now, now))
    return cid


def latest_revision(conn, task_id: str) -> int:
    r = conn.execute(
        "SELECT COALESCE(MAX(revision),0) m FROM dispatch_contracts"
        " WHERE task_id=?", (task_id,)).fetchone()
    return int(r["m"])


def apply_suggestions(contract: dict, suggestions: list[dict],
                      field_name: str) -> tuple[dict, list[str]]:
    """把 L1 建议应用到合同字段（采纳）。唯一候选才自动替换；多候选取第一个
    但记录 ambiguous。返回 (新合同, 应用的替换清单)。"""
    fixed = json.loads(json.dumps(contract, ensure_ascii=False))
    applied = []
    if field_name == "allowed_paths":
        paths = [p for p in (fixed.get("allowed_paths") or []) if p]
        for s in suggestions:
            cands = [c for c in s.get("candidates", []) if c]
            if cands and s["bad"] in paths:
                paths[paths.index(s["bad"])] = cands[0]
                applied.append(f"{s['bad']} → {cands[0]}")
        fixed["allowed_paths"] = paths
    elif field_name == "g0_command":
        g0 = fixed.get("g0_command", "")
        for s in suggestions:
            cands = [c for c in s.get("candidates", []) if c]
            if cands and s["bad"] in g0:
                g0 = g0.replace(s["bad"], cands[0])
                applied.append(f"{s['bad']} → {cands[0]}")
        fixed["g0_command"] = g0
    return fixed, applied


def _apply_contract_revision(conn, task_id: str, new_contract: dict, applied: list[str],
                             field_name: str, *, artifact_id: str | None = None,
                             auto: bool = False,
                             preflight_ssh=None) -> dict:
    """应用合同修正的共同路径：重过 preflight → 新 Revision → 重派 → 留痕事件。
    explicit 采纳记 task.contract_revision；自动采纳记 contract_auto_adopted
    （FIX-19b KPI 据此统计 auto_adoption_count）。"""
    text = json.dumps(new_contract, ensure_ascii=False)
    report = run_preflight(new_contract, ssh=preflight_ssh, task_id=task_id)
    now = _now()
    if not report.ok:
        return {"ok": False, "reason": "preflight_rejected",
                "task_id": task_id, "issues": report.issues}
    rev = latest_revision(conn, task_id) + 1
    conn.execute(
        "UPDATE tasks SET contract=?, contract_hash=?, version=version+1,"
        " updated_at=? WHERE task_id=?", (text, contract_hash(text), now, task_id))
    register_contract(conn, task_id, new_contract, revision=rev,
                      sealed=True, validation_status="valid")
    if artifact_id:
        meta = json.loads(conn.execute(
            "SELECT meta_json FROM artifacts WHERE artifact_id=?",
            (artifact_id,)).fetchone()["meta_json"] or "{}")
        conn.execute(
            "UPDATE artifacts SET meta_json=? WHERE artifact_id=?",
            (json.dumps({**meta, "adopted": 1, "applied": applied,
                         "revision": rev, "auto": auto}, ensure_ascii=False),
             artifact_id))
    # 重派：changes_requested/blocked/failed → pending（新 attempt 重跑门禁）
    cur = conn.execute("SELECT status, version FROM tasks WHERE task_id=?",
                       (task_id,)).fetchone()
    if cur["status"] in ("changes_requested", "blocked", "failed"):
        c = conn.execute(
            "UPDATE tasks SET status='pending', version=version+1, updated_at=?"
            " WHERE task_id=? AND status=? AND version=?",
            (now, task_id, cur["status"], cur["version"]))
        if c.rowcount == 1:
            # R2.5：版本走统一 writer（heads upsert RETURNING），
            # 不再借 tasks.version（CAS 列与事件版本彻底分离）
            from ledger import event_writer as _event_writer
            _event_writer.insert_event(
                conn, "task", task_id, "task.redispatched", actor_type="system",
                occurred_at=now, recorded_at=now,
                payload={"reason": "contract_auto_adopted" if auto
                         else "contract_adopted", "revision": rev})
    event_type = "contract_auto_adopted" if auto else "task.contract_revision"
    # 负版本段旁路（R2.5 登记例外，理由见 docs/allocator-exceptions.md）：
    # 合同采纳修正是带外审计留痕，不参与 task 状态机重放——同样采纳重放
    # 两次语义不同（revision 已推进），混入正版本段会污染状态序列。
    from ledger import event_writer as _event_writer
    _event_writer.insert_negative_version_event(
        conn, "task", task_id, event_type, actor_type="system",
        occurred_at=now, recorded_at=now,
        payload={"revision": rev, "artifact_id": artifact_id,
                 "applied": applied, "field": field_name})
    conn.commit()
    return {"ok": True, "task_id": task_id, "revision": rev,
            "applied": applied, "auto": auto}


def adopt_artifact(conn, artifact_id: str, *, preflight_ssh=None) -> dict:
    """一键采纳修正：新 Revision 合同 + 更新 tasks.contract/hash + 重派。
    返回 {ok, task_id, revision, applied, issues}；校验不过不采纳。"""
    art = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?",
                       (artifact_id,)).fetchone()
    if art is None:
        raise LookupError(f"artifact 不存在: {artifact_id}")
    meta = json.loads(art["meta_json"] or "{}")
    if meta.get("adopted"):
        return {"ok": False, "reason": "already_adopted",
                "task_id": art["task_id"]}
    task_id = art["task_id"]
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if task is None:
        raise LookupError(f"task 不存在: {task_id}")
    contract = json.loads(task["contract"])
    field_name = meta.get("field", "allowed_paths")
    new_contract, applied = apply_suggestions(contract, meta.get("suggestions", []),
                                              field_name)
    if not applied:
        return {"ok": False, "reason": "no_applicable_suggestion",
                "task_id": task_id}
    result = _apply_contract_revision(conn, task_id, new_contract, applied,
                                      field_name, artifact_id=artifact_id,
                                      preflight_ssh=preflight_ssh)
    # 显式采纳 → 指纹计数（满 3 次第 4 次起自动采纳）
    if result.get("ok"):
        from ledger.observability import write_event
        for s in meta.get("suggestions", []):
            for c in s.get("candidates", [])[:1]:
                fp = suggestion_fingerprint(
                    contract.get("repo", ""), field_name, s["bad"], c,
                    contract_profile_version())
                trusted = record_suggestion_adopted(conn, fp, repo=contract.get("repo", ""),
                                                    field=field_name,
                                                    from_value=s["bad"], to_value=c)
                write_event(conn, event_type="contract.suggestion_adopted",
                            aggregate_type="contract", aggregate_id=task_id,
                            actor_type="human",
                            payload={"fingerprint": fp, "trusted_now": trusted,
                                     "field": field_name, "from": s["bad"],
                                     "to": c})
    return result


def auto_adopt_from_artifact(conn, artifact_id: str, *,
                             profile_version: str | None = None,
                             preflight_ssh=None) -> dict:
    """FIX-19b 指纹信任分级：同一指纹显式采纳满 3 次 → 第 4 次起自动采纳。

    采纳前复验信任状态与失效条件（合同声明固定 host / 指纹已作废则不自动），
    走 _apply_contract_revision 同一 preflight 重验路径并留痕
    contract_auto_adopted 事件（每日 digest 从事件流聚合通知）。
    """
    art = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?",
                       (artifact_id,)).fetchone()
    if art is None:
        raise LookupError(f"artifact 不存在: {artifact_id}")
    meta = json.loads(art["meta_json"] or "{}")
    if meta.get("adopted"):
        return {"ok": False, "reason": "already_adopted",
                "task_id": art["task_id"]}
    task_id = art["task_id"]
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if task is None:
        raise LookupError(f"task 不存在: {task_id}")
    contract = json.loads(task["contract"])
    if contract.get("pinned_host") or contract.get("fixed_host"):
        return {"ok": False, "reason": "pinned_host",
                "task_id": task_id}
    field_name = meta.get("field", "allowed_paths")
    pv = profile_version or contract_profile_version()
    trusted_applied = []          # [(fp, bad, to)] 仅保留已信任指纹的建议
    for s in meta.get("suggestions", []):
        cands = [c for c in s.get("candidates", []) if c]
        if not cands:
            continue
        fp = suggestion_fingerprint(contract.get("repo", ""), field_name,
                                    s["bad"], cands[0], pv)
        if fingerprint_trusted(conn, fp):
            trusted_applied.append((fp, s["bad"], cands[0]))
    if not trusted_applied:
        return {"ok": False, "reason": "fingerprint_not_trusted",
                "task_id": task_id}
    new_contract, applied = apply_suggestions(
        contract, [{"bad": b, "candidates": [t]} for _, b, t in trusted_applied],
        field_name)
    if not applied:
        return {"ok": False, "reason": "no_applicable_suggestion",
                "task_id": task_id}
    result = _apply_contract_revision(conn, task_id, new_contract, applied,
                                      field_name, artifact_id=artifact_id,
                                      auto=True, preflight_ssh=preflight_ssh)
    if result.get("ok"):
        for fp, b, t in trusted_applied:
            bump_auto_adopt_count(conn, fp)
    return result


# ---------- FIX-19b：建议指纹信任分级 ----------
AUTO_ADOPT_THRESHOLD = 3       # Owner 显式采纳满 3 次 → 第 4 次起自动采纳
DEFAULT_PROFILE_VERSION = "v1"

DDL_SUGGESTION_TRUST = """
CREATE TABLE IF NOT EXISTS suggestion_trust (
  fingerprint      TEXT PRIMARY KEY,
  repo             TEXT NOT NULL DEFAULT '',
  field            TEXT NOT NULL DEFAULT '',
  from_value       TEXT NOT NULL DEFAULT '',
  to_value         TEXT NOT NULL DEFAULT '',
  profile_version  TEXT NOT NULL DEFAULT '',
  adopt_count      INTEGER NOT NULL DEFAULT 0,
  auto_adopt_count INTEGER NOT NULL DEFAULT 0,
  status           TEXT NOT NULL DEFAULT 'active',
  invalid_reason   TEXT,
  invalidated_at   TEXT,
  updated_at       TEXT NOT NULL
)"""


def migrate_up(conn) -> None:
    conn.execute(DDL_SUGGESTION_TRUST)


def contract_profile_version() -> str:
    """合同 profile 版本（指纹五元组之一；版本变更 → 旧指纹全量作废）。"""
    import os
    return os.environ.get("LEDGER_CONTRACT_PROFILE_VERSION",
                          DEFAULT_PROFILE_VERSION)


def suggestion_fingerprint(repo: str, field: str, from_value: str,
                           to_value: str, profile_version: str) -> str:
    """建议指纹五元组：repo + type(field) + from + to + profile_version。"""
    raw = "\x1f".join((repo, field, from_value, to_value, profile_version))
    return hashlib.sha256(raw.encode()).hexdigest()


def _trust_row(conn, fingerprint: str) -> dict | None:
    r = conn.execute("SELECT * FROM suggestion_trust WHERE fingerprint=?",
                     (fingerprint,)).fetchone()
    return dict(r) if r else None


def fingerprint_trusted(conn, fingerprint: str) -> bool:
    """指纹是否已达信任阈值（显式采纳 ≥3 且未作废）。"""
    row = _trust_row(conn, fingerprint)
    return bool(row and row["status"] == "active"
                and row["adopt_count"] >= AUTO_ADOPT_THRESHOLD)


def record_suggestion_adopted(conn, fingerprint: str, *, repo: str = "",
                              field: str = "", from_value: str = "",
                              to_value: str = "",
                              profile_version: str | None = None) -> bool:
    """记录一次显式采纳；返回采纳后是否达到信任阈值。"""
    now = _now()
    conn.execute(
        "INSERT INTO suggestion_trust (fingerprint, repo, field, from_value,"
        " to_value, profile_version, adopt_count, updated_at)"
        " VALUES (?,?,?,?,?,?,1,?)"
        " ON CONFLICT(fingerprint) DO UPDATE SET adopt_count=adopt_count+1,"
        " status='active', invalid_reason=NULL, invalidated_at=NULL,"
        " updated_at=excluded.updated_at",
        (fingerprint, repo, field, from_value, to_value,
         profile_version or contract_profile_version(), now))
    return fingerprint_trusted(conn, fingerprint)


def bump_auto_adopt_count(conn, fingerprint: str) -> None:
    conn.execute(
        "UPDATE suggestion_trust SET auto_adopt_count=auto_adopt_count+1,"
        " updated_at=? WHERE fingerprint=?", (_now(), fingerprint))


def invalidate_fingerprints(conn, reason: str, *, repo: str | None = None,
                            field: str | None = None,
                            profile_version: str | None = None) -> int:
    """指纹失效：profile 版本变 / canonical remote 变 / 目标 host 权限变 /
    合同声明固定 host——任一满足即按维度作废重新累计。返回作废条数。"""
    where, args = ["status='active'"], []
    if repo:
        where.append("repo=?")
        args.append(repo)
    if field:
        where.append("field=?")
        args.append(field)
    if profile_version:
        where.append("profile_version=?")
        args.append(profile_version)
    c = conn.execute(
        f"UPDATE suggestion_trust SET status='invalidated', invalid_reason=?,"
        f" invalidated_at=?, updated_at=? WHERE {' AND '.join(where)}",
        (reason, _now(), _now(), *args))
    return c.rowcount


def domain_breakdown(conn, task_id: str | None = None,
                     attempt_id: str | None = None) -> dict[str, int]:
    """五 Failure Domain 归责统计（按域分列）：扫 validations 证据的
    failure_domain 标注，返回 {domain: count}（只计非空标注）。"""
    q = ("SELECT evidence_json FROM validations WHERE status IN"
         " ('failed','error')")
    args: list = []
    if task_id:
        q += " AND attempt_id IN (SELECT attempt_id FROM attempts WHERE task_id=?)"
        args.append(task_id)
    if attempt_id:
        q += " AND attempt_id=?"
        args.append(attempt_id)
    out: dict[str, int] = {}
    for r in conn.execute(q, args):
        ev = json.loads(r["evidence_json"] or "{}")
        d = ev.get("failure_domain")
        if d:
            out[d] = out.get(d, 0) + 1
    return out


def inbox_contract_suggestions(conn) -> list[dict]:
    """L1 修正建议 → inbox 卡（kind=contract_suggestion，未采纳的）。"""
    items = []
    for r in conn.execute(
            "SELECT a.artifact_id, a.task_id, a.meta_json, a.created_at,"
            " t.title AS task_title FROM artifacts a"
            " LEFT JOIN tasks t ON t.task_id=a.task_id"
            " WHERE a.kind='contract_fix_suggestion'"
            " ORDER BY a.created_at DESC"):
        meta = json.loads(r["meta_json"] or "{}")
        if meta.get("adopted"):
            continue
        items.append({
            "kind": "contract_suggestion",
            "severity": "medium",
            "artifact_id": r["artifact_id"],
            "task_id": r["task_id"],
            "task_title": r["task_title"],
            "field": meta.get("field", ""),
            "reason": meta.get("reason", ""),
            "suggestions": meta.get("suggestions", []),
            "created_at": r["created_at"],
        })
    return items
