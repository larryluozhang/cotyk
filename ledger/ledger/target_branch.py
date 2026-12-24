"""目标分支解析：合同声明 → 仓库实际存在的分支。

2026-12-22 定因（MR 2c9f9572 / c519d3be 双双 `blocked: empty_delivery`）：
派单层 `dispatch_plan_wrap.py` 把缺省 `branch_base` 写死 "main"，而
`unwalled-api`（默认分支 `che`）、`skill-library`（`master`）等仓库根本没有
main。下游 `merge_gate` 拿 `git rev-list --count main..<branch>` 求差，ref
不存在返回 128，被「空交付」判定当成「分支无新提交」——两份真交付被误杀，
且 `merge_conflict` 重验第一步就是 `git fetch origin main`，同样失败即
`continue`，永远不会自愈。

纪律（与 `contract_preflight.py` 的 undetermined 口径一致）：
- **只在远端探测**，探测不到返回空串，绝不再静默回落 "main"；调用方必须
  自己决定「探测失败怎么办」（显式报错转人工，而不是猜）。
- 合同声明了目标分支但该分支在仓库里**不存在**时，改用探测到的默认分支
  并标记 ``source="healed"``，让上层把纠正落库（MR 行 / 事件）。
- 探测只用只读 git 命令（`ls-remote`），不改任何 ref，单次 ssh 往返。
"""
from __future__ import annotations

import shlex

#: 合同里表达「目标分支」的键：运行时键优先于计划期基线键
TARGET_KEYS = ("target_branch", "branch_base")


def contract_target_branch(contract: dict) -> str:
    """合同里声明的目标分支；未声明返回空串（不猜）。"""
    for key in TARGET_KEYS:
        value = (contract or {}).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _parse_symref(out: str) -> str:
    """解析 `git ls-remote --symref <remote> HEAD`：`ref: refs/heads/che\tHEAD`。"""
    for line in (out or "").splitlines():
        if not line.startswith("ref:"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
            return parts[1][len("refs/heads/"):]
    return ""


def probe_repo(ssh, host: str, repo: str, declared: str = "",
               remote: str = "origin") -> dict:
    """一次 ssh 往返取回：远端默认分支 + 声明分支是否存在。

    返回 ``{"ok": bool, "default": str, "declared_exists": bool}``。
    ``ok=False`` 表示探测本身失败（目录不在 / 非 git 仓 / ssh 不通），此时
    两个字段都不可信。
    """
    empty = {"ok": False, "default": "", "declared_exists": False}
    if not (ssh and host and repo):
        return empty
    quote_declared = shlex.quote(declared) if declared else "''"
    cmd = (f"cd {shlex.quote(repo)} 2>/dev/null && {{"
           f" git ls-remote --symref {remote} HEAD 2>/dev/null;"
           f" git ls-remote {remote} refs/heads/{quote_declared} 2>/dev/null;"
           f" }}")
    try:
        rc, out = ssh(host, cmd)
    except Exception:
        return empty
    if rc != 0:
        return empty
    default = _parse_symref(out)
    declared_exists = bool(
        declared and any(line.rstrip().endswith(f"refs/heads/{declared}")
                         for line in out.splitlines()
                         if not line.startswith("ref:")))
    return {"ok": True, "default": default,
            "declared_exists": declared_exists}


def probe_repo_local(repo: str, declared: str = "",
                     remote: str = "origin") -> dict:
    """本地直查版本（派单 CLI 在账本主机上跑时用，免一次 ssh）。

    语义与 `probe_repo` 一致；目录不存在/非 git 仓返回 `ok=False`。
    """
    import subprocess
    empty = {"ok": False, "default": "", "declared_exists": False}
    if not repo:
        return empty
    try:
        p = subprocess.run(
            ["git", "-C", repo, "ls-remote", "--symref", remote, "HEAD"],
            capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return empty
        default = _parse_symref(p.stdout)
        declared_exists = False
        if declared:
            q = subprocess.run(
                ["git", "-C", repo, "ls-remote", remote,
                 f"refs/heads/{declared}"],
                capture_output=True, text=True, timeout=30)
            declared_exists = bool(q.returncode == 0
                                   and q.stdout.strip())
        return {"ok": True, "default": default,
                "declared_exists": declared_exists}
    except Exception:
        return empty


def resolve_target_branch(ssh, host: str, repo: str, contract: dict,
                          remote: str = "origin") -> tuple[str, str]:
    """决定本次交付的目标分支，返回 ``(branch, source)``。

    source 取值：
    - ``"contract"``：合同声明，且远端确认存在（或探测本身不可用——
      声明值是我们唯一的证据，沿用它，不因探测失败就否定合同）；
    - ``"healed"``：合同声明的分支远端确认**不存在**，改用远端默认分支；
    - ``"detected"``：合同未声明，用远端默认分支；
    - ``""``：无法确定（branch 为空，调用方必须显式处理，不得回落 "main"）。
    """
    declared = contract_target_branch(contract)
    probed = probe_repo(ssh, host, repo, declared=declared, remote=remote)
    if declared and probed["declared_exists"]:
        return declared, "contract"
    if probed["ok"] and probed["default"]:
        if declared:
            # 确认声明的分支不存在 → 按仓库真实默认分支纠正
            return probed["default"], "healed"
        return probed["default"], "detected"
    if declared:
        # 探测不可用（目录不在/非 git 仓/ssh 不通）或远端无默认分支信息：
        # 沿用合同声明值。后续 rev-list 若因 ref 不存在失败，会被门禁归为
        # rev_list_failed（环境/配置），不会被误判成 empty_delivery。
        return declared, "contract"
    return "", ""
