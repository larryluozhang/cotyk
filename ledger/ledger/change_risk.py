"""AUTO-3 G1.5 确定性变更风险分析 + Candidate/Staging 管道 schema。

规格（docs/autonomy-v1.0-spec.md §4）：
- 风险四档 low/standard/high/critical；G1.5 位于既有 G0/G1/G2 下游，
  是合并闸之上的新增确定性闸（无 AST v1）；
- 检查项：路径越界 / 新增依赖(lockfile) / 网络出口(URL/socket) / 密钥模式
  / 测试删除 / 二进制大文件 / submodule-symlink；
- high/critical → G1.5 阻断，需既有 required_approvals 之外的二次人工批准；
- candidate/<mr8> sha 固定 → S0 编译级重验 → 通过才进 main；
- S0 通过记 deployment manifest（部署 ≠ 合并，AUTO-3.5 用）；
- merge_decisions 表绑 head/base sha + 政策版本。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone

POLICY_VERSION = "g1.5-v1.0"
BINARY_LARGE_BYTES = 1 * 1024 * 1024        # 二进制大文件阈值 1MB
TIER_ORDER = {"low": 0, "standard": 1, "high": 2, "critical": 3}
BLOCKING_TIERS = ("high", "critical")

# 网络出口模式（对 diff 新增行扫描；排除 diff 头部 +++/--- 行）
EGRESS_PATTERNS = [
    ("url", re.compile(r"https?://(?!localhost|127\.0\.0\.1)", re.I)),
    ("socket", re.compile(r"\bsocket\.socket\s*\(")),
    ("http_client", re.compile(r"\b(requests\.(get|post|put|delete)|urllib\.request|"
                               r"httpx\.|fetch\s*\(|curl\s+-[A-Za-z])")),
]
# FIX-24：XML 命名空间/Schema 声明不是网络出口——Android 布局
# xmlns="http://schemas.android.com/apk/res/android" 曾被 url 模式误报 high
# 阻断（2026-11-19 MOB-1.2 实证），整行跳过。
BENIGN_URL_LINE = re.compile(
    r"xmlns|schemas\.android\.com|www\.w3\.org|schemaLocation", re.I)
# 密钥模式：赋值形态的敏感字段 / 私钥块 / 高熵长 hex
SECRET_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("credential_assign", re.compile(
        r"(?i)(api[_-]?key|secret|passwd|password|access[_-]?token|"
        r"auth[_-]?token)\s*[:=]\s*['\"]?[^'\"\s]{8,}")),
]
DEPENDENCY_FILES = re.compile(
    r"(^|/)(requirements[\w.-]*\.txt|pyproject\.toml|setup\.py|setup\.cfg|"
    r"package(-lock)?\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|"
    r"Cargo\.(toml|lock)|go\.(mod|sum)|Gemfile(\.lock)?|pom\.xml|"
    r"build\.gradle|Package\.swift|composer\.(json|lock))$")
TEST_FILE = re.compile(
    r"(^|/)(tests?/|test_[^/]+\.py$|[^/]+_test\.(py|go|ts|js)$)")
DOC_FILE = re.compile(r"\.(md|rst|txt)$|^docs/")
# critical 路径：桥/账本/权限/发版（规格 §4：永远人工）
CRITICAL_PATHS = (
    "ledger/", "bridge", "circuit_breaker", "merge_gate", "schema.sql",
    "auth", "permission", "release", "deploy", ".gitmodules", "sandbox",
)
HIGH_PATHS = ("payment", "billing", "Dockerfile", "Makefile",
              "requirements", "package.json", "pyproject.toml", "go.mod")

_NEW_MR_SQL = """
CREATE TABLE IF NOT EXISTS merge_requests (
  merge_request_id   TEXT PRIMARY KEY,
  task_id            TEXT NOT NULL REFERENCES tasks(task_id),
  attempt_id         TEXT NOT NULL REFERENCES attempts(attempt_id),
  head_sha           TEXT NOT NULL,
  target_branch      TEXT NOT NULL,
  target_base_sha    TEXT NOT NULL,
  contract_hash      TEXT NOT NULL,
  g0_validation_id   TEXT,
  g1_validation_id   TEXT,
  g2_validation_id   TEXT,
  status             TEXT NOT NULL DEFAULT 'open' CHECK (status IN
    ('open','approved','expired','revoked','merge_conflict','merged',
     'g15_blocked','s0_failed')),
  approval_token_hash TEXT,
  approval_expires_at TEXT,
  approved_by        TEXT,
  approved_at        TEXT,
  required_approvals INTEGER NOT NULL DEFAULT 1,
  decision_record    TEXT,
  risk_tier          TEXT,
  risk_report        TEXT,
  g15_status         TEXT,
  g15_token          TEXT,
  g15_token_hash     TEXT,
  g15_expires_at     TEXT,
  candidate_ref      TEXT,
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);
"""


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


# ---------- schema 迁移（幂等） ----------
def ensure_pipeline_schema(conn) -> None:
    """扩 merge_requests status 枚举（含新增列）+ 建 deploy_manifests/
    merge_decisions。全部幂等。"""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE"
                       " type='table' AND name='merge_requests'").fetchone()
    existing_sql = (row[0] if row and row[0] else "") or ""
    if "g15_blocked" not in existing_sql:
        old_cols = [r[1] for r in conn.execute(
            "PRAGMA table_info(merge_requests)")]
        if old_cols:                       # 已有旧表 → 重建迁移
            rows = conn.execute("SELECT * FROM merge_requests").fetchall()
            conn.execute("DROP TABLE merge_requests")
            conn.execute(_NEW_MR_SQL)
            if rows:
                # FEISHU-RETIRE：旧表可能带 feishu_chat_id/feishu_message_id
                # 历史列，新表已剔除——迁移时丢弃这两列（飞书通道已退役）。
                keep = [c for c in old_cols
                        if c not in ("feishu_chat_id", "feishu_message_id")]
                ph = ",".join("?" for _ in keep)
                conn.executemany(
                    f"INSERT INTO merge_requests ({','.join(keep)})"
                    f" VALUES ({ph})",
                    [[r[c] for c in keep] for r in rows])
            # 重建后补新增列（老列清单里没有的），防"枚举未扩旧表"路径漏列
            have = {r[1] for r in conn.execute(
                "PRAGMA table_info(merge_requests)")}
            for col, typ in (("anomaly_flags", "TEXT"),):
                if col not in have:
                    conn.execute(f"ALTER TABLE merge_requests"
                                 f" ADD COLUMN {col} {typ}")
        else:
            conn.execute(_NEW_MR_SQL)
    else:
        # 旧结构但枚举已扩：只补缺失列
        have = {r[1] for r in conn.execute(
            "PRAGMA table_info(merge_requests)")}
        for col, typ in (("risk_tier", "TEXT"), ("risk_report", "TEXT"),
                         ("g15_status", "TEXT"), ("g15_token", "TEXT"),
                         ("g15_token_hash", "TEXT"),
                         ("g15_expires_at", "TEXT"), ("candidate_ref", "TEXT"),
                         # APPROVAL-ANOMALY：批2 异常标志（JSON 列表），
                         # inbox 卡字段 + 服务端强制确认的数据源
                         ("anomaly_flags", "TEXT")):
            if col not in have:
                try:
                    conn.execute(f"ALTER TABLE merge_requests"
                                 f" ADD COLUMN {col} {typ}")
                except Exception:
                    pass
    conn.execute("""
        CREATE TABLE IF NOT EXISTS deploy_manifests (
          manifest_id   TEXT PRIMARY KEY,
          repo          TEXT NOT NULL,
          release_id    TEXT NOT NULL,
          commit_sha    TEXT NOT NULL,
          target        TEXT NOT NULL,
          health_status TEXT NOT NULL DEFAULT 'pending',
          previous_sha  TEXT,
          created_at    TEXT NOT NULL,
          ledger_url    TEXT          -- REALM-DISC s1：账本地址随 manifest 下发
        )""")
    # REALM-DISC s1：老库 CREATE TABLE IF NOT EXISTS 不补新列 → ALTER 幂等补
    if "ledger_url" not in {r[1] for r in conn.execute(
            "PRAGMA table_info(deploy_manifests)")}:
        conn.execute("ALTER TABLE deploy_manifests ADD COLUMN ledger_url TEXT")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS merge_decisions (
          decision_id      TEXT PRIMARY KEY,
          merge_request_id TEXT NOT NULL,
          task_id          TEXT,
          decision         TEXT NOT NULL,
          tier             TEXT,
          policy_version   TEXT NOT NULL,
          head_sha         TEXT NOT NULL,
          base_sha         TEXT NOT NULL,
          evidence         TEXT,
          created_at       TEXT NOT NULL
        )""")


# ---------- 分析器（纯函数，确定性，无 AST v1） ----------
def _added_lines(diff_text: str) -> list[str]:
    out = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:])
    return out


def _path_flags(path: str) -> tuple[bool, bool]:
    """路径分量精确匹配（FIX-23）。曾用裸子串：docs/cotyk-bridge-report.md
    因文件名含 'bridge' 被误升 critical 阻断。规则：目录分量与文件 stem
    精确等于旗标才命中；含 '/' 的旗标（如 'ledger/'）按目录前缀匹配。"""
    norm = path.lstrip("/").lower()
    parts = norm.split("/")
    stem = parts[-1].rsplit(".", 1)[0] if "." in parts[-1] else parts[-1]
    comps = set(parts) | ({stem} if stem else set())

    def hit(flags) -> bool:
        for f in flags:
            f = f.strip().strip("/").lower()
            if not f:
                continue
            if "/" in f:
                if norm == f or norm.startswith(f + "/"):
                    return True
            elif f in comps:
                return True
        return False

    return hit(CRITICAL_PATHS), hit(HIGH_PATHS)


def analyze(files: list[tuple[str, str]], diff_text: str = "",
            binary_sizes: dict[str, int] | None = None,
            allowed_paths: list[str] | None = None) -> dict:
    """对一次变更做 G1.5 七项确定性检查。

    files: [(status, path)]，status ∈ A/M/D/R...
    返回 risk_report（dict，可 JSON 落 artifact）。
    """
    binary_sizes = binary_sizes or {}
    hits: list[dict] = []
    passed: list[str] = []
    paths = [p for _, p in files]
    added = _added_lines(diff_text)
    # FIX-28：纯文档 diff 无执行面，egress/secrets/dependencies 三类
    # 可执行性检查是假阳性（SPLIT-3 实证：runbook 正文含 curl 示例被误升
    # high 必批2）。仅"全部文件"为文档时豁免；混合 diff 照常检查；
    # 越界文档仍由 path_scope 拦截。
    doc_exempt = bool(paths) and all(DOC_FILE.search(p) for p in paths)

    def hit(check: str, severity: str, detail: str) -> None:
        hits.append({"check": check, "severity": severity,
                     "detail": detail[:800]})

    # 1. 路径越界
    bad_scope = []
    if allowed_paths:
        for p in paths:
            norm = p.lstrip("/")
            if ".." in norm.split("/"):
                bad_scope.append(f"{p}（相对路径逃逸）")
                continue
            for a in allowed_paths:
                root = a.rstrip("/")
                if root in ("", "."):        # "./"=仓库根，放行一切
                    break
                if norm == root or norm.startswith(root + "/"):
                    break
            else:
                bad_scope.append(p)
        if bad_scope:
            hit("path_scope", "high", "越界路径: " + ", ".join(bad_scope[:10]))
        else:
            passed.append("path_scope")
    else:
        passed.append("path_scope(unconstrained)")

    # 2. 新增依赖
    dep_files = [p for p in paths if DEPENDENCY_FILES.search(p)]
    if dep_files:
        hit("dependencies", "high",
            "依赖文件变更: " + ", ".join(dep_files[:10]))
    else:
        passed.append("dependencies" if not doc_exempt
                      else "dependencies(doc-exempt)")

    # 3. 网络出口
    if doc_exempt:
        egress = []
        passed.append("network_egress(doc-exempt)")
    else:
        egress = []
        for line in added:
            if BENIGN_URL_LINE.search(line):
                continue  # FIX-24 命名空间/Schema 声明行
            for name, pat in EGRESS_PATTERNS:
                if pat.search(line):
                    egress.append(f"{name}: {line.strip()[:120]}")
                    break
        if egress:
            hit("network_egress", "high", "; ".join(egress[:8]))
        else:
            passed.append("network_egress")

    # 4. 密钥模式
    if doc_exempt:
        secrets = []
        passed.append("secrets(doc-exempt)")
    else:
        secrets = []
        for line in added:
            for name, pat in SECRET_PATTERNS:
                if pat.search(line):
                    secrets.append(f"{name}: {line.strip()[:120]}")
                    break
        if secrets:
            hit("secrets", "critical", " | ".join(secrets[:8]))
        else:
            passed.append("secrets")

    # 5. 测试删除
    deleted_tests = [p for s, p in files
                     if s in ("D", "R") and TEST_FILE.search(p)]
    if deleted_tests:
        hit("test_deletion", "high",
            "删除测试: " + ", ".join(deleted_tests[:10]))
    else:
        passed.append("test_deletion")

    # 6. 二进制大文件
    big = {p: s for p, s in binary_sizes.items()
           if s > BINARY_LARGE_BYTES}
    if big:
        hit("binary_large", "high",
            ", ".join(f"{p}({s}B)" for p, s in
                      sorted(big.items(), key=lambda kv: -kv[1])[:10]))
    passed.append("binary_large" if not big else "binary_large(skip-ok)")

    # 7. submodule / symlink
    sub = [p for p in paths if p == ".gitmodules"]
    # git diff --raw: ":旧mode 新mode sha旧 sha新 状态\t路径"，按新 mode 判定
    for old_m, new_m, rpath in re.findall(
            r"^:(\d{6}) (\d{6}) [0-9a-f]+ [0-9a-f]+ [A-Z]\t(.+)$",
            diff_text, re.M):
        if new_m == "160000":
            sub.append(f"{rpath}(submodule)")
        elif new_m == "120000":
            sub.append(f"{rpath}(symlink)")
    if sub:
        hit("submodule_symlink", "critical",
            "submodule/symlink 变更: " + ", ".join(sub[:10]))
    else:
        passed.append("submodule_symlink")

    # ---------- tier 建议 ----------
    severities = {h["severity"] for h in hits}
    tier = "low"
    if "critical" in severities:
        tier = "critical"
    elif "high" in severities:
        tier = "high"
    else:
        if not paths or all(DOC_FILE.search(p) for p in paths):
            # FIX-23：纯文档（报告/RFC/README）无执行面，直接 low，
            # 不做文件名扫描（防 stem 含关键字的文档被误升）
            tier = "low"
        else:
            for p in paths:
                crit, high = _path_flags(p)
                if crit:
                    tier = "critical"
                    break
                if high:
                    tier = "high"
            if tier == "low":
                tier = "standard"

    return {
        "policy_version": POLICY_VERSION,
        "tier": tier,
        "suggested_tier": tier,
        "blocking": tier in BLOCKING_TIERS,
        "passed": passed,
        "hits": hits,
        "files": paths,
        "sha256": _sha256(json.dumps({"files": paths, "hits": hits},
                                     ensure_ascii=False, sort_keys=True)),
        "generated_at": _iso(),
    }


# ---------- ssh 侧采集（给 merge_gate 用） ----------
# EVIDENCE-DEGRADE（2026-11-24，backlog/evidence-collect-degrade.md）：
# 一次 ssh 瞬断曾把 22KB 干净 diff 静默降级为 ""，LLM 按纪律误拒、
# 人工擦屁股（MR 6a334d50）。采集侧加预检探针 + 有限重试；
# 仍失败由调用方标 evidence_degraded 下一 tick 自动重采，不送 LLM。
COLLECT_PROBE_RETRY_DELAY_S = 2.0   # ssh 探针失败后等待
COLLECT_MAX_ATTEMPTS = 2            # 预检 + 采集序列整体重试上限


def _default_sleep(seconds: float) -> None:
    import time
    time.sleep(seconds)


def _ssh_probe(ssh, host: str, where: str) -> bool:
    """cheap ssh 探针：采集序列前确认通道可用（git rev-parse HEAD）。"""
    try:
        rc, _out = ssh(host, f"cd {where} && git rev-parse HEAD")
    except Exception:
        return False
    return rc == 0


def _collect_once(ssh, host: str, repo: str, base_sha: str, head_sha: str,
                  rng: str, where: str) -> dict | None:
    """单趟采集（无重试）。任一步失败返回 (None, 失败步骤名)。"""
    q = "-c core.quotepath=false"
    rc, out = ssh(host, f"cd {where} && git {q} diff --name-status {rng}")
    if rc != 0:
        return None, "name_status"
    files = []
    for line in out.splitlines():
        parts = line.strip().split("\t")
        if parts and parts[0]:
            status = parts[0][0]
            path = parts[-1]
            if path and not path.startswith("warning"):
                files.append((status, path))
    # 摘要 diff/numstat 保持历史软失败语义（diff_text 缺了 judge 只看
    # 清单与全量 diff，不构成"未提供"误判；numstat 缺=无大小信息）。
    rc, out = ssh(host, f"cd {where} && git {q} diff {rng}")
    diff_text = out if rc == 0 else ""
    rc, out = ssh(host, f"cd {where} && git {q} diff --numstat {rng}")
    binary = []
    if rc == 0:
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0] == "-":
                binary.append(parts[2])
    sizes = {}
    for p in binary:
        rc, out = ssh(host, f"cd {repo} && git cat-file -s"
                            f" {head_sha}:{p} 2>/dev/null")
        if rc == 0 and out.strip().isdigit():
            sizes[p] = int(out.strip())
    # JUDGE-EVPACK：LLM judge 证据带全量 diff（排除二进制/锁文件，
    # 防清单无货被保守误拒）。critical/high 必带，成本由
    # verifier_config per_call/daily_budget 兜底，不另造护栏。
    # 全量 diff 采集失败（rc!=0）按硬失败处理：绝不再静默降级为 ""
    # 送 LLM（"未提供"案误拒实证）；空输出=真空 diff，属正常。
    full, full_meta = collect_full_diff(ssh, host, where, rng)
    if full_meta.get("error"):
        return None, "full_diff"
    return {"files": files, "diff_text": diff_text,
            "binary_sizes": sizes, "full_diff": full,
            "full_diff_meta": full_meta}, ""


def collect_diff_via_ssh(ssh, host: str, repo: str, base_sha: str,
                         head_sha: str, cwd: str = "",
                         sleep=None) -> dict | None:
    """采集 base...head 的变更清单/diff/二进制大小。失败返回 None。
    cwd 为空用主克隆；传入 worktree 路径更稳（head 未必被主克隆可达——
    worktree 与主克隆共享对象库但 refs 不同，G1.5 曾因主克隆 cat-file
    不到 head 而 diff collection failed 误升 critical，2026-11-19 实证）。

    EVIDENCE-DEGRADE：先探针后采集；探针失败等 2s 重试，采集序列任一
    步失败整体重试一次（COLLECT_MAX_ATTEMPTS=2）。失败信息挂在函数
    属性 last_error（{stage, attempts, detail}），成功时清空——供调用
    方落 merge_decisions.full_diff_meta 查空值原因。sleep 可注入（测试）。"""
    # FIX-20a：管道指纹先规范化，防止 "sha|fp" 被当 git ref
    from .sha_norm import norm_sha
    base_sha = norm_sha(base_sha)
    head_sha = norm_sha(head_sha)
    rng = f"{base_sha}...{head_sha}"
    where = cwd or repo
    _s = sleep or _default_sleep
    attempts = 0
    stage, detail = "", ""
    for attempt in range(1, COLLECT_MAX_ATTEMPTS + 1):
        attempts = attempt
        if not _ssh_probe(ssh, host, where):
            stage, detail = "probe", "ssh probe failed (git rev-parse HEAD)"
            if attempt < COLLECT_MAX_ATTEMPTS:
                _s(COLLECT_PROBE_RETRY_DELAY_S)
            continue
        data, stage = _collect_once(ssh, host, repo, base_sha, head_sha,
                                    rng, where)
        if data is not None:
            collect_diff_via_ssh.last_error = None
            return data
        detail = f"collect step failed: {stage}"
        if attempt < COLLECT_MAX_ATTEMPTS:
            _s(COLLECT_PROBE_RETRY_DELAY_S)
    collect_diff_via_ssh.last_error = {"stage": stage, "attempts": attempts,
                                       "detail": detail}
    return None


collect_diff_via_ssh.last_error = None


# 全量 diff 排除模式：二进制 + 锁文件（依赖变更只看清单即可，正文撑 prompt）
FULL_DIFF_EXCLUDE = re.compile(
    r"\.(png|jpe?g|gif|webp|ico|pdf|zip|gz|tar|tgz|jar|apk|so|dll|dylib|"
    r"class|woff2?|ttf|otf|mp[34]|mov|db|sqlite3?)$|"
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|"
    r"Cargo\.lock|go\.sum|Gemfile\.lock|composer\.lock|"
    r"requirements.*\.txt)$")
FULL_DIFF_MAX_CHARS = 80 * 1024      # 80KB 截断上限（标注 truncated）


def _split_diff_files(diff_text: str) -> list[tuple[str, str]]:
    """把 git diff 输出切成 [(file_header, hunk_text)]，header 到首个 @@ 前。"""
    chunks = []
    cur_header, cur = None, []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur_header is not None:
                chunks.append((cur_header, "".join(cur)))
            cur_header = line
            cur = []
        else:
            cur.append(line)
    if cur_header is not None:
        chunks.append((cur_header, "".join(cur)))
    return chunks


def _path_from_diff_header(header: str) -> str:
    m = re.search(r" b/(.+)$", header.strip())
    return m.group(1) if m else ""


def collect_full_diff(ssh, host: str, where: str, rng: str) -> tuple[str, dict]:
    """采集排除二进制/锁文件后的全量 diff，超 FULL_DIFF_MAX_CHARS 截断。

    返回 (diff_text, meta)；meta = {excluded, truncated, original_chars}。
    EVIDENCE-DEGRADE：ssh/命令失败（rc!=0）返回 ("", {"error": ...})——
    调用方据此重试或标 evidence_degraded，绝不再静默当空 diff 送 LLM；
    rc=0 但输出为空 = 真实空 diff，返回 ("", {})（合法，非降级）。"""
    q = "-c core.quotepath=false"
    rc, out = ssh(host, f"cd {where} && git {q} diff {rng}")
    if rc != 0:
        return "", {"error": "git diff rc!=0"}
    if not out.strip():
        return "", {}
    kept, excluded = [], 0
    for header, body in _split_diff_files(out):
        if FULL_DIFF_EXCLUDE.search(_path_from_diff_header(header)):
            excluded += 1
            continue
        kept.append(header + body)
    original_chars = sum(len(c) for c in kept)
    full = "".join(kept)
    truncated = len(full) > FULL_DIFF_MAX_CHARS
    if truncated:
        full = full[:FULL_DIFF_MAX_CHARS]
    return full, {"excluded": excluded, "truncated": truncated,
                  "original_chars": original_chars}


def report_summary(report: dict) -> str:
    """给通知卡的单行摘要。"""
    if report["hits"]:
        hs = "; ".join(f"{h['check']}({h['severity']})"
                       for h in report["hits"])
    else:
        hs = "七项全过"
    return f"tier={report['tier']} [{hs}]"


# ---------- G15 超期 + 人工拒绝（2026-11-24 三问查实改） ----------
G15_STALE_AFTER_S = 24 * 3600  # 批2 过期后超过 24h 未处理 → 提醒卡


def g15_stale_hours(expires_at: str | None, now: datetime | None = None) -> float | None:
    """批2 过期后的未处理小时数；未过期返回 None。"""
    if not expires_at:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    exp = datetime.fromisoformat(expires_at)
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp >= now:
        return None
    return (now - exp).total_seconds() / 3600.0


def g15_reject_reason_summary(conn: sqlite3.Connection,
                              mr_id: str) -> str | None:
    """最近一条 owner_reject 的拒因摘要（提醒卡展示用）。"""
    row = conn.execute(
        "SELECT evidence FROM merge_decisions WHERE merge_request_id=?"
        " AND decision='owner_reject' ORDER BY created_at DESC LIMIT 1",
        (mr_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        evidence = json.loads(row[0])
    except json.JSONDecodeError:
        return None
    reason = evidence.get("reason")
    return (reason or "")[:200] if reason else None
