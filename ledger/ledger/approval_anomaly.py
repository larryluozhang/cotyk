"""APPROVAL-ANOMALY：G1.5 批2 审批卡的交付异常启发式（2026-11-24）。

背景（7d593a30 实证）：工人把整个 .venv-spike（969 文件/24.8 万行）当交
付，G0/G1/空交付防御全漏，LLM 又恰遇模型链全挂 fail-closed——全靠人工亲
验 diff 才拦住。而现实是：人根本不会逐一审查，批2 必然退化为顺手点。本
模块让"异常单"在批2 按钮层慢下来：anomaly_flags 非空的卡，/api/v1/approve
必须带 confirm_anomaly=true + confirm_note（≥10 字理由），否则 409；每次
确认写审计事件（actor/理由/flags 快照）。

启发式清单（后续新增走登记制，进 docs/approval-anomaly.md）：
1. burst_growth       文件数 >100 或新增行数 >10000（暴涨）
2. env_dir_delivery   路径含 .venv/venv/node_modules/dist/build 等环境目录
3. remote_mismatch    交付分支 remote 与合同 repo 不符
4. schema_migration   schema.sql/迁移类文件变更（合同 objective 明确要求的豁免）
5. landmark_missing   合同 objective 要求交付的 docs/*.md 标志性文件缺失

所有启发式为纯函数/纯查询（ssh 注入，可测）；计算失败一律保守跳过
（宁慢一步启发式，不误伤一张正常卡）。
"""
from __future__ import annotations

import re

# ---------- 启发式 1：暴涨阈值 ----------
BURST_FILE_COUNT = 100      # 文件数阈值（.venv-spike 实证 969）
BURST_ADDED_LINES = 10000   # 新增行数阈值（.venv-spike 实证 24.8 万）

# ---------- 启发式 2：环境目录 ----------
# 目录分量精确匹配（防 "build.gradle" 之类的文件名误伤）
ENV_DIR_COMPONENTS = frozenset({
    ".venv", "venv", "env", ".env.d", "node_modules", "dist", "build",
    "__pycache__", ".tox", ".eggs", "site-packages", "third_party/vendor",
})

# ---------- 启发式 4：schema/迁移类文件 ----------
SCHEMA_MIGRATION_FILE = re.compile(
    r"(^|/)(schema|[^/]*_schema|[^/]*schema)\.sql$|"
    r"(^|/)(migrations?|alembic|db/migrate|db/migration)(/|$)", re.I)
# 合同 objective 关键词命中即豁免 schema_migration（防 77b4a379 式误伤：
# 合同明确要求改 schema/migration 的单不应被自身要求绊住）
SCHEMA_CONTRACT_EXEMPT = re.compile(
    r"schema\.?sql|数据库迁移|迁移脚本|schema migration|migration file|"
    r"建表|ddl|建库|改表", re.I)

# ---------- 启发式 5：objective 标志性文件 ----------
# objective 文本里的 docs/*.md 路径（任务合同的验收锚点）
_OBJECTIVE_DOC_PATH = re.compile(r"docs/[\w./-]*?\.md")


def compute_anomaly_flags(ssh, host: str, repo: str, branch: str,
                          files: list[tuple[str, str]],
                          added_lines: int, diff_text: str,
                          objective: str = "",
                          wt: str = "") -> list[dict]:
    """计算 G1.5 批2 审批卡的 anomaly_flags。

    files: [(status, path)]；added_lines: diff 新增行数；
    objective: 任务合同 objective/title 文本（关键词豁免 + 标志性文件抽查）；
    wt: 交付 worktree 路径（启发式 3 定位 origin 用；空 → 该项保守跳过）。
    返回 [{"flag","detail"}, ...]（可为空列表）。
    """
    flags: list[dict] = []
    paths = [p for _, p in files]
    if _burst_growth(paths, added_lines):
        flags.append({
            "flag": "burst_growth",
            "detail": (f"交付暴涨：{len(paths)} 个文件 / {added_lines} 新增行"
                       f"（阈值 {BURST_FILE_COUNT} 文件 /"
                       f" {BURST_ADDED_LINES} 行）")})
    env_hits = _env_dir_hits(paths)
    if env_hits:
        flags.append({
            "flag": "env_dir_delivery",
            "detail": "路径含环境目录: " + ", ".join(env_hits[:10])})
    remote_detail = _remote_mismatch(ssh, host, repo, branch, wt)
    if remote_detail:
        flags.append({"flag": "remote_mismatch", "detail": remote_detail})
    schema_hits = _schema_migration_hits(paths, objective)
    if schema_hits:
        flags.append({
            "flag": "schema_migration",
            "detail": "schema/迁移类变更: " + ", ".join(schema_hits[:10])})
    missing = _landmark_missing(paths, objective)
    if missing:
        flags.append({
            "flag": "landmark_missing",
            "detail": "合同要求交付的标志文件缺失: " + ", ".join(missing[:10])})
    return flags


def _burst_growth(paths: list[str], added_lines: int) -> bool:
    return len(paths) > BURST_FILE_COUNT or added_lines > BURST_ADDED_LINES


def _env_dir_hits(paths: list[str]) -> list[str]:
    hits = set()
    for p in paths:
        for comp in p.lstrip("/").split("/"):
            # 分量精确匹配 + 前缀匹配：.venv-spike（2026-11-24 实证形态）
            # 命中 .venv；myvenv 命中 venv。无 '.' 的普通名（venv/dist/build）
            # 只匹配无 '.' 的分量——它们是目录名，不得命中文件扩展名
            # （Dockerfile.dist、build.gradle 不误伤）；'.' 开头的标记
            # （.venv）对 '.' 开头分量做前缀匹配。
            if comp in ENV_DIR_COMPONENTS or any(
                    comp.startswith(e) and (e.startswith(".") or "." not in comp)
                    for e in ENV_DIR_COMPONENTS):
                hits.add(p)
                break
    return sorted(hits)


def _remote_mismatch(ssh, host: str, repo: str, branch: str,
                     wt: str = "") -> str:
    """交付分支所属 remote 与合同 repo 不符（origin 漂移 = push 中心仓收不到）。

    只在能同时拿到两端信息时才判：worktree remote get-url origin 与合同
    repo 都不是 URL 时无法可靠比较 → 跳过（宁慢一步，不误伤）。返回详情
    字符串；无异常返回 ""。

    FIX-25（2026-11-27 全量误伤实证）：ls-remote 必须 cd 进交付 worktree
    ——原实现漏了 cd，ssh 落在登录 home（非 git 仓库）时
    `git ls-remote --get-url origin <branch>` 会把 'origin' 当字面 URL
    原样回显（rc=0），'origin' ≠ 合同 URL → 每张卡都误报 remote_mismatch。
    """
    if not (ssh and repo and branch and wt):
        return ""
    if repo.startswith(("ssh://", "git@", "https://", "http://")):
        canonical = repo          # 合同 repo 本身是 URL：直接比较
    else:
        try:
            rc, out = ssh(host, f"cd {repo} && git remote get-url origin")
        except Exception:
            return ""
        if rc != 0 or not out.strip():
            return ""
        canonical = out.strip().splitlines()[0]
        if not canonical.startswith(("ssh://", "git@", "https://", "http://")):
            return ""            # 本地路径型合同 repo：无 URL 可比，保守跳过
    try:
        rc, out = ssh(host, f"cd {wt} && git ls-remote --get-url origin")
    except Exception:
        return ""
    if rc != 0 or not out.strip():
        return ""
    wt_remote = out.strip().splitlines()[0]
    # 防御：回显不含 '/' 或 ':'（如非仓库环境下 git 原样回显 'origin'）
    # = 没解析出真 URL → 保守跳过，不得当 mismatch
    if "/" not in wt_remote and ":" not in wt_remote:
        return ""
    if wt_remote != canonical:
        return (f"交付分支 remote={wt_remote!r} 与合同 repo={canonical!r} 不符"
                f"（origin 漂移，push 中心仓收不到）")
    return ""


def _schema_migration_hits(paths: list[str], objective: str) -> list[str]:
    hits = [p for p in paths if SCHEMA_MIGRATION_FILE.search(p)]
    if hits and objective and SCHEMA_CONTRACT_EXEMPT.search(objective):
        return []                # 合同 objective 明确要求：豁免
    return hits


def _landmark_missing(paths: list[str], objective: str) -> list[str]:
    """objective 里的 docs/*.md 标志路径，交付 diff 中必须出现（A/M 任一）。

    纯抽查：objective 常是散文，只认显式写的 docs/ 路径。路径以仓库根
    为基准做后缀匹配（合同常写绝对 worktree 路径，取最后若干段对齐）。
    """
    if not objective:
        return []
    delivered = {p.lstrip("/") for p in paths}
    missing = []
    for m in _OBJECTIVE_DOC_PATH.finditer(objective):
        want = m.group(0).rstrip("。，,；;)")
        want_norm = want.lstrip("/")
        want_tail = "/".join(want_norm.split("/")[-2:])
        if any(p == want_norm or p.endswith("/" + want_norm) or
               (want_tail and "/".join(p.split("/")[-2:]) == want_tail)
               for p in delivered):
            continue
        missing.append(want)
    return missing


def count_added_lines(diff_text: str) -> int:
    return sum(1 for line in (diff_text or "").splitlines()
               if line.startswith("+") and not line.startswith("+++"))
