"""preflight 工具链探测：可执行文件解析顺序与 codex 回包判据。

2026-12-12 实证：146 非登录 shell 的 PATH 只有 /usr/local/bin:/usr/bin:/bin，
而 codex 装在 /mnt/存储/codex/npm-global/bin、claude 装在 /usr/local/node22/bin。
systemd 单元里有 CODEX_BIN / CLAUDE_BIN，但旧探测只用裸 `command -v <backend>`，
于是所有 146:codex / 146:claude 任务在入账与改合同时 preflight fatal。

另一处：codex 0.170.0 的 initialize 回包是 `{"id":0,"result":{...}}`，
没有 `jsonrpc` 字段；旧判据要求 `"jsonrpc" in out` 会把它误判成失败。
且 stdin 读到 EOF 时进程直接退出、来不及回包，必须保持打开一段时间。

运行：cd task-ledger && python3 -m pytest tests/test_preflight_bin_resolve.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger import contract_preflight as cp  # noqa: E402


class _FakeSsh:
    """记录命令并按预设返回 (rc, out)；不真连远端。"""

    def __init__(self, rc=0, out=""):
        self.rc = rc
        self.out = out
        self.cmds = []

    def __call__(self, host, cmd):
        self.cmds.append(cmd)
        return self.rc, self.out


def test_codex_smoke_accepts_result_without_jsonrpc_echo():
    ssh = _FakeSsh(0, '{"id":0,"result":{"userAgent":"x"}}\n')
    ok, detail = cp.probe_backend_smoke(ssh, "146", "codex")
    assert ok is True, detail


def test_codex_smoke_reports_unresolvable_bin():
    ssh = _FakeSsh(127, "__NO_CODEX_BIN__\n")
    ok, detail = cp.probe_backend_smoke(ssh, "146", "codex")
    assert ok is False
    assert "codex 可执行文件不可解析" in detail


def test_codex_smoke_rejects_empty_output():
    ssh = _FakeSsh(0, "")
    ok, detail = cp.probe_backend_smoke(ssh, "146", "codex")
    assert ok is False
    assert "未回合法 JSON-RPC 响应" in detail


def test_codex_smoke_command_prefers_codex_bin_and_keeps_stdin_open():
    ssh = _FakeSsh(0, '{"id":0,"result":{}}')
    cp.probe_backend_smoke(ssh, "146", "codex")
    cmd = ssh.cmds[0]
    # CODEX_BIN 优先，而不是裸 command -v codex
    assert "CODEX_BIN" in cmd
    assert '"$CODEX" app-server' in cmd
    # initialize 必须带 clientInfo（缺则 -32600）
    assert "clientInfo" in cmd
    # stdin 读完立即 EOF 会让进程提前退出，必须保持打开
    assert "sleep" in cmd


def test_claude_smoke_command_prefers_claude_bin():
    ssh = _FakeSsh(0, "2.1.322 (Claude Code)\n")
    ok, detail = cp.probe_backend_smoke(ssh, "146", "claude")
    assert ok is True, detail
    cmd = ssh.cmds[0]
    assert "CLAUDE_BIN" in cmd
    assert "/usr/local/node22/bin/claude" in cmd


def test_kimi_smoke_reports_unresolvable_bin():
    ssh = _FakeSsh(127, "__NO_KIMI_BIN__\n")
    ok, detail = cp.probe_backend_smoke(ssh, "146", "kimi")
    assert ok is False
    assert "kimi 可执行文件不可解析" in detail


def test_version_output_without_number_is_failure():
    ssh = _FakeSsh(0, "command not found\n")
    ok, detail = cp.probe_backend_smoke(ssh, "146", "claude")
    assert ok is False
    assert "版本不可解析" in detail
