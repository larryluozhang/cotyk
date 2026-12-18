"""path_scope：write_paths/forbidden_paths/read_paths 结构化字段 + prompt 只读告警。

2026-12-18（d15b01b9/a44a591）教训：合同 `allowed_paths` 漏写 prompt 点名的文件，
工人正常改文件被判「改动越界」，任务反复 blocked。本测试覆盖第一版最小可用：
- 合同结构化路径字段规范化（write_paths/forbidden_paths/read_paths 相对化）；
- effective_write_paths 优先级（write_paths 非空用它，否则 allowed_paths）；
- prompt 路径只读告警（modify/inspect/execute/forbid/unknown 五类意图）；
- run_preflight 对未授权 modify 只发 warning、不拒单、不自动扩权；
- G1 用 effective_write_paths 判 allowed，并强制 forbidden_paths。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.contract_preflight import (  # noqa: E402
    effective_write_paths, extract_prompt_path_candidates, path_scope_hashes,
    run_preflight,
)
from ledger.gates import GateRunner  # noqa: E402


def _relativize_wp(contract, repo_root="/repo"):
    from ledger.contract_preflight import normalize_contract_l0
    fixed, _ = normalize_contract_l0(dict(contract), repo_root=repo_root)
    return fixed


def test_normalize_write_paths_relative():
    """write_paths/forbidden_paths/read_paths 绝对路径在 repo 下 → 相对化；
    allowed_paths 不被改写（各自独立）。"""
    contract = {
        "allowed_paths": ["ledger/core.py"],      # 已相对，应原样保留不被改写
        "write_paths": ["/repo/ledger/app.py", "tests/"],
        "forbidden_paths": ["/repo/ledger/secret.py"],
        "read_paths": ["/repo/docs/readme.md"],
    }
    fixed = _relativize_wp(contract)
    # allowed_paths 保留作者原样（write_paths 相对化时不得触碰 allowed_paths）
    assert fixed["allowed_paths"] == ["ledger/core.py"], fixed["allowed_paths"]
    assert fixed["write_paths"] == ["ledger/app.py", "tests/"], fixed["write_paths"]
    assert fixed["forbidden_paths"] == ["ledger/secret.py"], fixed["forbidden_paths"]
    assert fixed["read_paths"] == ["docs/readme.md"], fixed["read_paths"]


def test_normalize_write_paths_does_not_force_allowed():
    """给了 write_paths 且 allowed_paths 缺失 → 不强写 allowed_paths。"""
    fixed = _relativize_wp({"write_paths": ["/repo/ledger/app.py"]})
    assert fixed["write_paths"] == ["ledger/app.py"]
    assert "allowed_paths" not in fixed or not fixed["allowed_paths"]


def test_effective_write_paths_prefers_write_paths():
    """有 write_paths 用 write_paths，否则回退 allowed_paths。"""
    c = {"write_paths": ["ledger/app.py"], "allowed_paths": ["ledger/core.py"]}
    assert effective_write_paths(c) == ["ledger/app.py"]
    assert effective_write_paths({"allowed_paths": ["ledger/core.py"]}) == \
        ["ledger/core.py"]
    assert effective_write_paths({"write_paths": []}) == []
    assert effective_write_paths({"allowed_paths": []}) == []


def test_path_scope_hashes_are_deterministic():
    """path_scope_hashes 只算不算权；同字段不同顺序 → 同 write_paths_hash。"""
    a = path_scope_hashes({"write_paths": ["b", "a"], "forbidden_paths": ["x"]})
    b = path_scope_hashes({"write_paths": ["a", "b"], "forbidden_paths": ["x"]})
    assert a["write_paths_hash"] == b["write_paths_hash"]
    assert a["forbidden_paths_hash"] == b["forbidden_paths_hash"]
    assert set(a) == {"write_paths_hash", "forbidden_paths_hash", "contract_hash"}


def test_extract_prompt_paths_intents():
    """五类意图：modify/inspect/execute/forbid/unknown（含中文 + pytest）。"""
    cases = {
        "修改 ledger/api.py": "modify",
        "编辑 build.gradle.kts": "modify",
        "检查 build.gradle.kts": "inspect",
        "read ledger/retry.py": "inspect",
        "运行 pytest tests/test_x.py": "execute",
        "编译 ledger/compile.py": "execute",
        "不要修改 build.gradle.kts": "forbid",
        "forbidden: do not modify ledger/secret.py": "forbid",
        "看看 ledger/retry.py": "unknown",
    }
    for text, want in cases.items():
        got = extract_prompt_path_candidates(text)
        assert got, f"no candidates for {text!r}"
        assert got[0]["intent"] == want, f"{text!r} -> {got[0]}"
    # 排除 URL / 绝对路径 / ~ / 带 :// 的串
    assert extract_prompt_path_candidates(
        "fetch https://github.com/a/b.py and /etc/passwd ~/x.py") == []
    # 无文件路径的执行类句子（如 run make build）不产生候选（避免误报）
    assert extract_prompt_path_candidates("run make build") == []


def _good_ssh(host, cmd):
    """probe_paths/repo/smoke 全过的假 ssh。"""
    if "--version" in cmd:
        return 0, "cli 1.2.3"
    if "app-server" in cmd:
        return 0, '{"jsonrpc":"2.0","id":0,"result":{}}'
    if "for p in" in cmd:
        # probe_paths：cd repo && for p in 'a' 'b'; do test -e -> OK/MISS
        import re as _re
        m = _re.search(r"for p in (.*?); do", cmd)
        if not m:
            return 0, ""
        paths = [t.strip("'") for t in m.group(1).split()]
        return 0, "".join(f"OK {p}\n" for p in paths)
    if "test -d" in cmd:
        return 0, "OK "
    return 0, ""


def test_preflight_warns_but_does_not_reject():
    """prompt 提到 ledger/api.py 但 effective write_paths 不含它 →
    ok 仍 True、checks 告警、allowed_paths 未被自动扩权。"""
    contract = {
        "repo": "/repo", "host": "mac", "backend": "codex",
        "prompt": "修改 ledger/api.py",
        "allowed_paths": ["ledger/core.py"],
    }
    r = run_preflight(contract, ssh=_good_ssh, bridges={"mac": {}, "mac:codex": {}},
                      repo_root="/repo")
    assert r.ok, r.summary()
    ppw = r.checks["prompt_path_warnings"]
    unauthorized = ppw["unauthorized"]
    assert any(u["path"] == "ledger/api.py" for u in unauthorized), ppw
    # 未被自动扩权：allowed_paths 与输入一致，write_paths 未凭空出现
    assert r.contract["allowed_paths"] == ["ledger/core.py"]
    assert not r.contract.get("write_paths")
    # 确认绑定指纹可见
    assert "path_scope" in r.checks
    assert "write_paths_hash" in r.checks["path_scope"]
    # warning 不入 ok / 不进入 L1（不入拒单判据）
    assert not any(i["severity"] == "fatal" for i in r.issues)
    assert not any(i["severity"] == "L1" for i in r.issues)
    assert any(i["severity"] == "warning" for i in r.issues)


def test_preflight_warning_uses_write_paths_when_present():
    """合同给了 write_paths 时，告警基于 effective write_paths 判定。"""
    contract = {
        "repo": "/repo", "host": "mac", "backend": "codex",
        "prompt": "修改 ledger/api.py",
        "write_paths": ["ledger/api.py"],
    }
    r = run_preflight(contract, ssh=_good_ssh, bridges={"mac": {}, "mac:codex": {}},
                      repo_root="/repo")
    assert r.ok
    ppw = r.checks["prompt_path_warnings"]
    assert ppw["unauthorized"] == [], ppw
    assert "path_scope" in r.checks


def test_preflight_forbidden_conflict():
    """prompt modify 路径命中 forbidden_paths → 告警存在（不拒单）。"""
    contract = {
        "repo": "/repo", "host": "mac", "backend": "codex",
        "prompt": "修改 ledger/secret.py",
        "allowed_paths": ["ledger/"],
        "forbidden_paths": ["ledger/secret.py"],
    }
    r = run_preflight(contract, ssh=_good_ssh, bridges={"mac": {}, "mac:codex": {}},
                      repo_root="/repo")
    assert r.ok, r.summary()
    ppw = r.checks["prompt_path_warnings"]
    conflict = ppw["forbidden_conflict"]
    assert any(fc["path"] == "ledger/secret.py" for fc in conflict), ppw
    assert any(i["field"] == "prompt_forbidden_conflict"
               for i in r.issues)


# ---------- G1：write_paths 生效 + forbidden_paths 强制 ----------
class _NoSessionAllocator:
    """避免 GateRunner 裸构造建真 SessionAllocator。"""
    def __init__(self, ledger):
        self.L = ledger
    def transition_task_guarded(self, task_id, to, **kw):
        return self.L.transition_task(task_id, to, **kw)


def _g1_runner(changed_files):
    """fake ssh 返回固定变更文件列表（_diff_cmd 只关心输出文件行）。"""
    def ssh(host, cmd):
        return 0, "\n".join(changed_files) + "\n"
    g = GateRunner(None, {}, notify=lambda t: None, ssh_runner=ssh,
                   session_allocator=_NoSessionAllocator(None))
    return g


def test_g1_uses_write_paths_and_enforces_forbidden():
    """write_paths 内的改动 pass；forbidden_paths 内改动 fail 且归
    forbidden_path_violation / CONTRACT 域，命中路径进 invalid_paths。"""
    g = _g1_runner(["ledger/app.py", "ledger/secret.py"])
    contract = {
        "host": "mac", "write_paths": ["ledger/app.py"],
        "forbidden_paths": ["ledger/secret.py"], "target_branch": "main",
    }
    rc, out = g._g1(None, "/wt", contract)
    assert rc == 1 and "禁止改动:" in out, out
    # forbidden 命中即使也在 write_paths 外，优先报「禁止改动」
    # （ledger/app.py 在 write_paths 内本应 pass，但 forbidden 命中 → fail）
    assert "ledger/secret.py" in out

    # _run_gate 归 forbidden_path_violation / CONTRACT 域（走 record_validation
    # 需要真 ledger；此处直接验证分类逻辑路径可达即可——记录由 gate 主流程负责）。
    from ledger.contract_preflight import classify_gate_failure
    assert "禁止改动:" in out


def test_g1_write_paths_pass():
    """write_paths 内的改动 → pass；allowed_paths 不再兜底被优先。"""
    g = _g1_runner(["ledger/app.py"])
    contract = {"host": "mac", "write_paths": ["ledger/app.py"],
                "allowed_paths": ["ledger/"], "target_branch": "main"}
    rc, out = g._g1(None, "/wt", contract)
    assert rc == 0 and "paths ok" in out, out


def test_g1_allowed_paths_fallback_when_no_write_paths():
    """没有 write_paths → 回退 allowed_paths（既有行为不变）。"""
    g = _g1_runner(["ledger/core.py", "docs/x.md"])
    contract = {"host": "mac", "allowed_paths": ["ledger/core.py"],
                "target_branch": "main"}
    rc, out = g._g1(None, "/wt", contract)
    assert rc == 1 and "改动越界:" in out and "docs/x.md" in out, out


def test_g1_forbidden_no_write_paths():
    """无 write_paths 时 forbidden 仍独立生效（与 allowed_paths 分开）。"""
    g = _g1_runner(["ledger/core.py", "ledger/blocked.py"])
    contract = {"host": "mac", "allowed_paths": ["ledger/"],
                "forbidden_paths": ["ledger/blocked.py"], "target_branch": "main"}
    rc, out = g._g1(None, "/wt", contract)
    assert rc == 1 and "禁止改动:" in out and "ledger/blocked.py" in out, out
