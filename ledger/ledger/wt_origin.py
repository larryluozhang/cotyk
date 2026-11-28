"""FIX-WT-ORIGIN（2026-11-21 P0）：worktree origin 归属诊断。

病灶：调度器/桥建的 worktree 是从本地 hub 克隆（如 cp-port-01/task-ledger）创建的，
git remote origin 指向本地路径而非中心仓（ssh://larry@100.111.255.71/~/git-repos/
task-ledger.git）。工人 `git push origin` 推到 hub → 中心仓分支永远没有提交 →
门禁/验收 empty_delivery（白名单/CP-WEB-01/RC-08/EVIDENCE-CHAIN 四单实证）。

本模块只做只读诊断与返工文案；origin 校正用 scripts/ensure_worktree_origin.sh。
"""
from __future__ import annotations

import subprocess

# 中心仓 canonical URL（task-ledger 家族合同 repo 为本地路径时的兜底目标）
CENTRAL_DEFAULT = "ssh://larry@100.111.255.71/~/git-repos/task-ledger.git"

_URL_SCHEMES = ("ssh://", "git@", "https://", "http://")


def resolve_canonical(repo: str, host: str = "", ssh=None) -> str:
    """Resolve the central URL for the exact contract repository on its host.

    Local paths are not all task-ledger: Android and bridge contracts must use
    their own main clone's origin.  Unknown remotes retain the historical
    task-ledger fallback rather than pretending to know a repository.
    """
    if (repo or "").startswith(_URL_SCHEMES):
        return repo
    if repo and host:
        try:
            rc, origin = _run_git(
                host, f"cd {repo} && git remote get-url origin", ssh=ssh)
            origin = origin.strip().splitlines()[0] if origin.strip() else ""
            if rc == 0 and origin and origin != repo and not is_local_origin(origin):
                return origin
            if rc == 0 and origin and origin != repo:
                name = origin.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
                return CENTRAL_DEFAULT.rsplit("/", 1)[0] + "/" + name + ".git"
        except (OSError, subprocess.SubprocessError):
            pass
    return CENTRAL_DEFAULT


def is_local_origin(url: str) -> bool:
    """origin 指向本地文件系统路径 = 从本地克隆建的 worktree（漂移实锤）。"""
    u = (url or "").strip()
    return u.startswith("/") or u.startswith("file:")


def origin_drifted(url: str, canonical: str) -> bool:
    """origin 不指向 canonical 中心仓（本地路径或指向别的远端）即为漂移。"""
    u = (url or "").strip().rstrip("/")
    c = (canonical or "").strip().rstrip("/")
    if not u:
        return True          # 没有 origin 也算漂移：push 必然无处可推
    if is_local_origin(u):
        return True
    return u != c


def origin_drift_comment(canonical: str, wt_path: str) -> str:
    """origin 漂移的返工评语：指出根因 + 一步校正命令 + 校正后动作。"""
    return (
        "[origin_drift] worktree 的 git remote origin 指向本地克隆而非中心仓，"
        "你的 push 中心仓根本收不到——这是此前多单 empty_delivery 的真根因。"
        f"在 worktree {wt_path} 内执行：\n"
        f"  git remote set-url origin {canonical}\n"
        "然后重新 `git push origin HEAD`，并确认输出里出现中心仓地址。"
        "不要推到任何本地路径。"
    )


def _run_git(host: str, cmd: str, ssh=None) -> tuple[int, str]:
    """与 dispatch 同款 ssh 执行模式；ssh=None 时走本机 subprocess。"""
    if ssh is not None:
        return ssh(host, cmd)
    if not host:
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                           timeout=60)
        return r.returncode, r.stdout + r.stderr
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                       capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def diagnose(wt_path: str, repo: str, host: str = "", branch: str = "",
             ssh=None) -> dict:
    """只读诊断 worktree origin 归属。

    返回 {status, origin_url, canonical, branch, central_has_branch, detail}。
    status: ok | origin_drift | unknown（查不出环境时不冤枉，交由既有门禁兜底）。
    """
    canonical = resolve_canonical(repo, host=host, ssh=ssh)
    if not wt_path:
        return {"status": "unknown", "origin_url": "", "canonical": canonical,
                "branch": branch, "central_has_branch": None,
                "detail": "worktree 路径未知，跳过 origin 诊断"}
    rc, out = _run_git(host, f"git -C {wt_path} remote get-url origin"
                             f" && git -C {wt_path} rev-parse --abbrev-ref HEAD",
                       ssh=ssh)
    if rc != 0:
        return {"status": "unknown", "origin_url": "", "canonical": canonical,
                "branch": branch, "central_has_branch": None,
                "detail": f"origin 查询失败 rc={rc}: {(out or '')[-200:]}"}
    lines = (out or "").strip().splitlines()
    origin_url = lines[0].strip() if lines else ""
    wt_branch = lines[1].strip() if len(lines) > 1 else branch
    if not wt_branch:
        rc2, out2 = _run_git(host, f"git -C {wt_path} rev-parse --abbrev-ref HEAD",
                             ssh=ssh)
        wt_branch = out2.strip() if rc2 == 0 else ""
    if origin_drifted(origin_url, canonical):
        return {"status": "origin_drift", "origin_url": origin_url,
                "canonical": canonical, "branch": wt_branch,
                "central_has_branch": None,
                "detail": f"origin={origin_url!r} 不指向中心仓 {canonical!r}"
                          "（push 中心仓收不到）"}
    central_has_branch = None
    if wt_branch:
        rc3, out3 = _run_git("", f"git ls-remote {canonical} "
                                 f"refs/heads/{wt_branch}", ssh=ssh)
        central_has_branch = rc3 == 0 and bool(out3.strip())
    return {"status": "ok", "origin_url": origin_url, "canonical": canonical,
            "branch": wt_branch, "central_has_branch": central_has_branch,
            "detail": ""}
