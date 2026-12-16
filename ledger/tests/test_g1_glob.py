"""G1 路径判定：allowed_paths 同时支持目录前缀与 glob。

2026-12-11 实证（TASK 2729fbcb「P2 统一 Recovery Controller」）：合同写的
`allowed_paths` 是 `ledger/recovery*.py`，工人产出 `ledger/recovery_controller.py`，
G1 判「改动越界」→ 任务 blocked。原实现是裸 `p.startswith(a)`，把 `*` 当成
文件名字符，glob 形同虚设；重派多少次都以同样方式失败。

全库只有 4 条 allowed_paths 用过 glob（`requirements*.txt`、`ledger/g15_*.py`
等），其余都是目录前缀——两种语义必须同时支持，且不能互相污染：

1. 目录前缀：`tests/` 覆盖子文件；`ledger/dispatch.py` 精确覆盖自身；
2. glob：`ledger/recovery*.py` 只按 fnmatch 整段匹配，不退化成前缀；
3. `./` = 仓库根，放行一切；
4. glob 不能因为 `*` 跨目录就放行到别的子目录（`ledger/*.py` 不含
   `ledger/tests/x.py` —— fnmatch 的 `*` 会匹配 `/`，这条要显式挡住）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.gates import path_allowed


def test_glob_matches_basename():
    """实证场景：recovery*.py 要能放行 recovery_controller.py。"""
    assert path_allowed("ledger/recovery_controller.py", "ledger/recovery*.py")
    assert path_allowed("ledger/recovery.py", "ledger/recovery*.py")


def test_glob_does_not_cross_directory():
    """`ledger/*.py` 不得放行 `ledger/tests/x.py`——fnmatch 的 * 会吃掉 /。"""
    assert not path_allowed("ledger/tests/test_x.py", "ledger/*.py")
    assert path_allowed("ledger/tests/test_x.py", "ledger/tests/*.py")


def test_plain_prefix_unchanged():
    """目录前缀语义不能回归：既有合同全是这种写法。"""
    assert path_allowed("tests/test_a.py", "tests/")
    assert path_allowed("ledger/dispatch.py", "ledger/dispatch.py")
    assert not path_allowed("docs/x.md", "tests/")


def test_root_marker_allows_everything():
    assert path_allowed("anything/at/all.txt", "./")
    assert path_allowed("CHANGELOG.md", ".")


def test_glob_with_question_and_class():
    assert path_allowed("requirements.txt", "requirements*.txt")
    assert path_allowed("ledger/g15_jobs.py", "ledger/g15_*.py")
    assert not path_allowed("ledger/g15x_jobs.py", "ledger/g15_?.py")


def test_empty_allowed_rejects():
    assert not path_allowed("a.py", "")
    assert not path_allowed("a.py", None)
