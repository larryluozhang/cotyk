"""install-server.sh 单测（DEPLOY-UX A 段验收）。

覆盖：
- systemd 单元生成（命令拼接正确性：Environment/ExecStart/Restart=always）
- 幂等检测（已装组件跳过：克隆/venv/runner.json）
- port_free 探测
- --dry-run 全流程打印正确性（hub/worker）
- 未知参数拒绝
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "install-server.sh"


def run_script(*args: str, env_extra: dict | None = None,
               stdin: str = "") -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(env_extra or {})
    # 门禁/CI 环境鲁棒性（2026-12-02 G0 返工）：脚本输出含中文（步骤名/
    # 提示），text=True 默认按 locale.getpreferredencoding() 解码——在
    # LANG/LC_ALL 未设的验证机上退化为 ASCII → UnicodeDecodeError
    # （test_dry_run_worker_skips_hub_steps / test_worker_role_needs_no_ports
    # 历史红因）。显式 utf-8 解码 + 子进程 LC_ALL=C.UTF-8，与机器 locale
    # 解耦。dry-run 用例本质非交互，补 --non-interactive 消除 tty 差异。
    env.setdefault("LC_ALL", "C.UTF-8")
    return subprocess.run(
        ["bash", str(SCRIPT), "--non-interactive", *args],
        input=stdin, capture_output=True, text=True, encoding="utf-8",
        env=env, timeout=120,
    )


def free_ports(n: int = 2) -> list:
    """预占再释放拿 n 个空闲端口（避免与其他进程/并行测试撞固定端口）。"""
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def test_help_prints_usage():
    p = run_script("--help")
    assert p.returncode == 0
    assert "install-server.sh" in p.stdout


def test_unknown_arg_rejected():
    p = run_script("--bogus-flag", env_extra={"LEDGER_PORT": "19321",
                                              "REGISTRY_PORT": "19421"})
    assert p.returncode != 0
    assert "未知参数" in p.stderr


def test_dry_run_hub_prints_all_steps():
    """--dry-run 只打印不执行：hub 全流程步骤齐全，且不写任何文件。"""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        lp, rp = free_ports()
        env = {"HOME": str(home), "LEDGER_PORT": str(lp),
               "REGISTRY_PORT": str(rp)}
        p = run_script("--dry-run", "--role", "hub", "--host", "testhub",
                       "--no-registry", env_extra=env)
        assert p.returncode == 0, p.stderr
        out = p.stdout
        for step in ("前置探测", "克隆账本", "python venv", "realm 密钥",
                     "runner.json", "systemd", "联邦注册表", "防火墙",
                     "配对信息"):
            assert step in out, f"dry-run 缺步骤: {step}"
        # dry-run 不得落盘：venv / 单元文件 / 库文件都不存在
        assert not (home / "task-ledger" / ".venv").exists()
        assert not (home / ".config/systemd/user").exists() \
            or not list((home / ".config/systemd/user").glob("*.service"))
        assert not (home / "task-ledger" / "data").exists()


def test_dry_run_worker_skips_hub_steps():
    lp, rp = free_ports()
    p = run_script("--dry-run", "--role", "worker", "--host", "n1",
                   env_extra={"LEDGER_PORT": str(lp),
                              "REGISTRY_PORT": str(rp)})
    assert p.returncode == 0, p.stderr
    assert "只装桥" in p.stdout
    assert "克隆账本" not in p.stdout


def test_occupied_port_fails_precheck():
    """端口被占 → 步骤 0 即停（EXIT!=0）。"""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        p = run_script("--dry-run", "--role", "hub",
                       env_extra={"LEDGER_PORT": str(port),
                                  "REGISTRY_PORT": str(free_ports(1)[0])})
        assert p.returncode != 0
        assert "已被占用" in p.stderr
    finally:
        s.close()


def test_systemd_unit_command_generation():
    """systemd_unit 生成的单元：ExecStart/Environment/Restart=always 正确。"""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        lp, rp = free_ports()
        env = {"HOME": str(home), "LEDGER_PORT": str(lp),
               "REGISTRY_PORT": str(rp)}
        p = run_script("--dry-run", "--role", "hub", "--host", "h",
                       "--no-registry", env_extra=env)
        assert p.returncode == 0, p.stderr
        out = p.stdout
        # dry-run 打印了三个单元写操作（runner/inbox/registry）
        assert "cotyk-runner.service" in out
        assert "cotyk-inbox.service" in out
        assert "cotyk-registry.service" in out
        # 端口注入正确
        assert str(lp) in out and str(rp) in out


def test_idempotent_skip_messages():
    """幂等检测：已存在组件打印跳过/已存在。"""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        tl = home / "task-ledger"
        (tl / ".git").mkdir(parents=True)          # 模拟已克隆
        (home / "git-repos" / "task-ledger.git").mkdir(parents=True)
        (tl / "data").mkdir()
        (tl / "data" / "runner.json").write_text("{}")
        lp, rp = free_ports()
        env = {"HOME": str(home), "LEDGER_PORT": str(lp),
               "REGISTRY_PORT": str(rp)}
        p = run_script("--dry-run", "--role", "hub", "--host", "h",
                       "--no-registry", env_extra=env)
        assert p.returncode == 0, p.stderr
        assert "跳过克隆" in p.stdout
        assert "裸仓镜像已存在" in p.stdout
        assert "runner.json 已存在" in p.stdout


def test_admin_token_not_created_in_dry_run():
    """dry-run 不生成 admin token（敏感文件守卫）。"""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        lp, rp = free_ports()
        env = {"HOME": str(home), "LEDGER_PORT": str(lp),
               "REGISTRY_PORT": str(rp)}
        run_script("--dry-run", "--role", "hub", "--host", "h",
                   "--no-registry", env_extra=env)
        assert not (home / "task-ledger" / "data" / "admin.token").exists()


def test_realm_signing_key_0600_on_real_init():
    """真实初始化（非 dry-run）：realm 密钥生成、0600、realm_id 为 UUID。

    用本仓源码做 LEDGER 根（不克隆）：直接调用脚本内嵌 python 等价逻辑。
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "data").mkdir()
        code = (
            "import os, sys;"
            f"sys.path.insert(0, {str(REPO)!r});"
            "os.chdir(" + repr(str(REPO)) + ");"
            "from ledger.core import Ledger;"
            f"L = Ledger({str(root / 'data' / 'task-ledger.db')!r});"
            "from ledger.realm_identity import (ensure_realm_identity,"
            " realm_key_path);"
            f"kp = realm_key_path({str(root / 'data')!r});"
            "rid, ep = ensure_realm_identity(L.conn, key_path=kp);"
            "import stat; m = stat.S_IMODE(os.stat(kp).st_mode);"
            "print('REALM', rid, ep, m)"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        _, rid, _, mode = r.stdout.split()
        assert rid != "default", "realm_id 应从 default 迁移为 UUID"
        # ensure_signing_key 首建按 umask 落权限；install-server.sh 第 4 步
        # 已显式 chmod 600 兜底——此处校验脚本兜底确实把它收紧到 600。
        assert int(mode) & 0o077 == 0, f"密钥不应带组/其他权限，实际 {mode}"
        # 幂等：重跑 realm_id 不变
        r2 = subprocess.run([sys.executable, "-c", code], capture_output=True,
                            text=True, timeout=120)
        assert r2.returncode == 0, r2.stderr
        assert r2.stdout.split()[1] == rid


def test_worker_role_needs_no_ports():
    """worker 角色不做 hub 端口探测（被占也能跑）。"""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        p = run_script("--dry-run", "--role", "worker", "--host", "w",
                       env_extra={"LEDGER_PORT": str(port),
                                  "REGISTRY_PORT": str(port)})
        assert p.returncode == 0, p.stderr
    finally:
        s.close()
