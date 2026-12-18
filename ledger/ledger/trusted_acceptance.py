"""可信 Acceptance 门禁（G-accept）——控制面持有验收测试文件。

架构（2026-12-19 评审结论，d15b01b9/a44a591）：
G0（既有测试新失败）与 G1（改动路径）只证明"测试断言还在"，工人仍可
改自己 worktree 里的测试让断言消失。G-accept 把验收测试文件放在账本
控制面仓库（本模块所在 repo 的 trusted_acceptance/），门禁注入到
worktree 的受控位置执行后再清理，并用合同里固定的 sha256 校验控制面
测试文件本身未被篡改。

第一版只做"合同级可信测试文件"：不做 LLM 生成测试、不做自动推断。
本模块全是纯函数 + 可注入 ssh，便于单测。
"""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import PurePosixPath

_INJECT_DIR = ".trusted_acceptance"
_NAME_RE = re.compile(r"^[a-z0-9_]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def ledger_root() -> "Path":
    """控制面仓库根（= ledger 包的上一级 = 账本 repo 根）。"""
    from pathlib import Path
    return Path(__file__).resolve().parent.parent


def normalize_tests(contract: dict) -> list[dict]:
    """校验合同 acceptance_tests 项，返回规范化测试列表。

    每项必须含：name（`[a-z0-9_]+`）、file（相对 ledger_root() 的
    `trusted_acceptance/...` 路径，禁止 `..`/绝对路径）、sha256（64 hex）、
    command（非空字符串且必须含占位符 `{test_path}`）。
    不合法 → 抛 ValueError（gate 侧转失败证据；preflight 侧作 fatal/忽略）。
    """
    raw = contract.get("acceptance_tests")
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("acceptance_tests 必须是 list[dict]")
    out = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"acceptance_tests[{idx}] 必须是 dict")
        name = item.get("name") or ""
        if not _NAME_RE.match(name):
            raise ValueError(
                f"acceptance_tests[{idx}] name {name!r} 不合法："
                "须匹配 [a-z0-9_]+")
        file = item.get("file") or ""
        if not isinstance(file, str) or not file:
            raise ValueError(f"acceptance_tests[{idx}] file 为空")
        p = PurePosixPath(file)
        if p.is_absolute() or ".." in p.parts or p.parts[0] != "trusted_acceptance":
            raise ValueError(
                f"acceptance_tests[{idx}] file {file!r} 不合法："
                "须为相对 ledger_root() 的 trusted_acceptance/... 路径，"
                "禁止 .. 与绝对路径")
        sha256 = item.get("sha256") or ""
        if not isinstance(sha256, str) or not _SHA_RE.match(sha256):
            raise ValueError(
                f"acceptance_tests[{idx}] sha256 不合法：须为 64 位 hex")
        command = item.get("command") or ""
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"acceptance_tests[{idx}] command 为空")
        if "{test_path}" not in command:
            raise ValueError(
                f"acceptance_tests[{idx}] command 必须含占位符 {{test_path}}")
        out.append({"name": name, "file": file, "sha256": sha256.lower(),
                    "command": command})
    return out


def verify_pinned(ledger_root_path, tests: list[dict]) -> list[dict]:
    """逐个算控制面文件的 sha256；与 pin 不一致或文件不存在 → 返回错误列表。

    返回 [{"name","file","reason"}]；空列表 = 全过。
    """
    errors = []
    for t in tests:
        p = ledger_root_path / t["file"]
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            errors.append({"name": t["name"], "file": t["file"],
                           "reason": "file_not_found"})
            continue
        except OSError as e:
            errors.append({"name": t["name"], "file": t["file"],
                           "reason": f"read_error: {e}"})
            continue
        actual = hashlib.sha256(data).hexdigest()
        if actual != t["sha256"]:
            errors.append({"name": t["name"], "file": t["file"],
                           "reason": f"sha256_mismatch expected={t['sha256'][:16]}"
                                     f" actual={actual[:16]}"})
    return errors


def _injected_rel(name: str, file: str) -> str:
    """worktree 内注入路径（相对，供 prepare_commands 与 cleanup 对齐）。"""
    return f"{_INJECT_DIR}/{name}/{PurePosixPath(file).name}"


def prepare_commands(tests: list[dict]) -> list[dict]:
    """为每个测试生成 {"name","file","command"}，command 中 {test_path} 已替换为
    worktree 内注入路径 `.trusted_acceptance/<name>/<basename>`（相对）。"""
    out = []
    for t in tests:
        injected = _injected_rel(t["name"], t["file"])
        out.append({"name": t["name"], "file": t["file"],
                    "command": t["command"].replace("{test_path}", injected)})
    return out


def inject_ssh(ssh, host, ledger_path, wt_path, tests) -> list[str]:
    """通过 ssh 把每个控制面测试文件复制到
    `wt_path/.trusted_acceptance/<name>/<basename>`（先 mkdir -p）。

    ssh(host, cmd) 须返回 (rc, out)。返回注入的相对路径列表。
    复制失败 → 抛 RuntimeError。
    """
    injected = []
    for t in tests:
        src = ledger_path / t["file"]
        basename = PurePosixPath(t["file"]).name
        dest = f"{wt_path}/{_INJECT_DIR}/{t['name']}/{basename}"
        b64 = base64.b64encode(src.read_bytes()).decode()
        mk = f"mkdir -p {wt_path}/{_INJECT_DIR}/{t['name']}"
        rc, out = ssh(host, mk)
        if rc != 0:
            raise RuntimeError(
                f"trusted_inject_failed: mkdir {t['name']} rc={rc}: {out[-200:]}")
        put = (f"echo '{b64}' | base64 -d > {dest}")
        rc, out = ssh(host, put)
        if rc != 0:
            raise RuntimeError(
                f"trusted_inject_failed: write {t['name']} rc={rc}: {out[-200:]}")
        injected.append(_injected_rel(t["name"], t["file"]))
    return injected


def cleanup_ssh(ssh, host, wt_path):
    """尽力而为清理注入目录；清理失败不覆盖主结果。"""
    if not wt_path:
        return
    try:
        ssh(host, f"rm -rf {wt_path}/{_INJECT_DIR}")
    except Exception:
        pass
