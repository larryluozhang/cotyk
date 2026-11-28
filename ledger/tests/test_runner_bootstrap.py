"""runner.json 不入库 + 自举自 .example 的回归测试。

病灶（2026-11-25 三连复活）：data/runner.json 存各车道 token_file 映射与
飞书凭证，属运行时敏感状态，被 git 追踪后经 stash/pull 循环反复回退。
根因修复：runner.json 移出版本库（gitignore），新 clone 由
ledger.runner.load_runner_cfg 从 data/runner.json.example 自举生成。
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.runner import load_runner_cfg  # noqa: E402


def test_load_runner_cfg_bootstraps_from_example(tmp_path):
    """主文件缺失时自动从 .example 复制生成并返回占位配置。"""
    example = tmp_path / "runner.json.example"
    example.write_text(json.dumps(
        {"bridges": {}, "feishu": {"app_id": "PLACEHOLDER"}},
        ensure_ascii=False))
    cfg_path = tmp_path / "runner.json"

    cfg = load_runner_cfg(cfg_path)

    assert cfg_path.exists(), "自举后主文件应存在"
    assert json.loads(cfg_path.read_text()) == json.loads(example.read_text())
    assert cfg["feishu"]["app_id"] == "PLACEHOLDER"


def test_load_runner_cfg_existing_not_overwritten(tmp_path):
    """已有主文件按原样读取，不得被模板覆盖（存量三台副本文件保留）。"""
    cfg_path = tmp_path / "runner.json"
    custom = json.dumps({"bridges": {"146": {"base": "http://x", "token_file": "t.token"}}})
    cfg_path.write_text(custom)
    (tmp_path / "runner.json.example").write_text("{}")

    assert load_runner_cfg(cfg_path) == json.loads(custom)
    assert cfg_path.read_text() == custom


def test_runner_json_untracked_and_example_tracked():
    """git ls-files：runner.json 不在追踪列表，example 在。"""
    tracked = subprocess.run(
        ["git", "ls-files", "data/runner.json", "data/runner.json.example"],
        capture_output=True, text=True, cwd=ROOT).stdout.split()
    assert "data/runner.json.example" in tracked, "模板必须入库"
    assert "data/runner.json" not in tracked, "运行时 runner.json 不得入库"
