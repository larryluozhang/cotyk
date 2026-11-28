"""服务端版本元数据（开源版本化 2026-11-26）：GET /api/v1/meta 数据源。

- server_version：仓库根 VERSION 文件（发版脚本写入，如 "v0.1.0"）；
- min_client_version：仓库根 MIN_CLIENT_VERSION（缺省 0.1.0）；
- git_commit：仓库根 COMMIT 文件（发版脚本在部署前生成，运行时不必
  exec git——生产位无 .git 也能报告版本来源）；缺失回退 "unknown"；
- deployed_at：服务进程启动时刻（模块 import 时取一次，UTC ISO）。

所有文件均按"仓库根"解析（本模块上一级目录），也可用 LEDGER_VERSION /
LEDGER_MIN_CLIENT_VERSION / LEDGER_COMMIT 环境变量覆盖（部署位无源码树
时的注入通道）。文件内容读一次后缓存，进程生命周期内不变。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STARTED_AT = datetime.now(timezone.utc)
DEFAULT_MIN_CLIENT_VERSION = "0.1.0"


def _read_file(name: str) -> str | None:
    p = REPO_ROOT / name
    try:
        text = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


@lru_cache(maxsize=1)
def server_version() -> str:
    return os.environ.get("LEDGER_VERSION") or _read_file("VERSION") \
        or "0.0.0-dev"


@lru_cache(maxsize=1)
def min_client_version() -> str:
    return os.environ.get("LEDGER_MIN_CLIENT_VERSION") \
        or _read_file("MIN_CLIENT_VERSION") or DEFAULT_MIN_CLIENT_VERSION


@lru_cache(maxsize=1)
def git_commit() -> str:
    return os.environ.get("LEDGER_COMMIT") or _read_file("COMMIT") \
        or "unknown"


def deployed_at() -> str:
    """服务启动时刻（UTC ISO，秒级）。"""
    return STARTED_AT.replace(microsecond=0).isoformat()


def meta() -> dict:
    """GET /api/v1/meta 响应体（无需鉴权，弱信息）。"""
    return {
        "server_version": server_version(),
        "git_commit": git_commit(),
        "deployed_at": deployed_at(),
        "min_client_version": min_client_version(),
    }


def reset_cache_for_tests() -> None:
    server_version.cache_clear()
    min_client_version.cache_clear()
    git_commit.cache_clear()


__all__ = [
    "REPO_ROOT", "STARTED_AT", "DEFAULT_MIN_CLIENT_VERSION",
    "server_version", "min_client_version", "git_commit",
    "deployed_at", "meta", "reset_cache_for_tests",
]
