"""RC-01 验收：交付协议注入派单合同尾部 + 三 CLI 提示词组装模拟。

断言：
1. 协议片段五字段齐全，注入在 prompt 尾部，标记可被正则解析（Bridge 层前提）；
2. 注入幂等（dispatch 重放/rework 注入场景不重复叠加）；
3. 模拟 codex / claude / kimi 三 CLI 的完整提示词组装
   （工作目录铁律 + 合同 prompt + rework extra + 协议尾部），三者均含协议。
运行：python3 -m unittest ledger.tests.test_delivery_protocol -q
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger.delivery_protocol import (GUARD_BEGIN, GUARD_END, REPORT_BEGIN,
                                      REPORT_END, delivery_protocol_block,
                                      inject_delivery_protocol,
                                      inject_sensitive_files_guard,
                                      is_injected, is_guard_injected,
                                      sensitive_files_guard_block)


class TestProtocolBlock(unittest.TestCase):
    def test_five_fields_machine_parseable(self):
        block = delivery_protocol_block()
        self.assertIn(REPORT_BEGIN, block)
        self.assertIn(REPORT_END, block)
        self.assertTrue(block.index(REPORT_BEGIN) < block.index(REPORT_END))
        body = block.split(REPORT_BEGIN)[1].split(REPORT_END)[0]
        for field in ("DELIVERY_STATUS:", "ROOT_CAUSE:", "CHANGES:",
                      "VALIDATION:", "UNRESOLVED:"):
            self.assertIn(field, body)
        # Bridge 层解析前提：BEGIN→END 之间可用正则逐字段抽取
        self.assertEqual(len(re.findall(
            r"^(DELIVERY_STATUS|ROOT_CAUSE|CHANGES|VALIDATION|UNRESOLVED):",
            body, re.M)), 5)

    def test_completeness_notes_present(self):
        block = delivery_protocol_block()
        self.assertIn("COMPLETE≠门禁通过", block)
        self.assertIn("每个 turn 结束", block)
        self.assertIn("UNKNOWN", block)

    def test_cli_label(self):
        self.assertIn("codex", delivery_protocol_block(cli="codex"))


class TestInjection(unittest.TestCase):
    def test_injected_at_tail(self):
        prompt = "修 bug"
        out = inject_delivery_protocol(prompt, cli="claude")
        self.assertTrue(out.startswith(prompt))
        self.assertTrue(out.endswith("只写实跑过的检查。"))
        self.assertIn(REPORT_BEGIN, out)
        self.assertTrue(is_injected(out))

    def test_idempotent(self):
        prompt = "修 bug"
        once = inject_delivery_protocol(prompt, cli="codex")
        self.assertEqual(inject_delivery_protocol(once), once)
        self.assertEqual(inject_delivery_protocol(once, cli="kimi"),
                         once)  # 已注入时不再加 cli 标注变体
        self.assertEqual(once.count(REPORT_BEGIN), 1)

    def test_empty_prompt_safe(self):
        self.assertEqual(inject_delivery_protocol(""), "")


class TestThreeCLIPromptAssembly(unittest.TestCase):
    """模拟 dispatch.py 的组装顺序：
    _workdir_guard + contract['prompt'] + rework_extra，最后注入协议。"""

    CONTRACT = {"repo": "/home/larry/task-ledger", "prompt": "修派单 bug",
                "g0_command": "true"}

    def _workdir_guard_stub(self, path, branch):
        return ("\n\n【工作目录铁律】你的唯一工作目录是 worktree：" + path
                + "（分支 " + branch + "）。所有文件修改、创建、删除必须在"
                  "该目录内完成。合同中的 repo 路径（" + self.CONTRACT["repo"]
                + "）是主克隆，绝对禁止修改——写在那里等于没交。")

    def _assemble(self, cli: str, *, rework: bool = False) -> str:
        prompt = (self._workdir_guard_stub("/tmp/wt-x", "bridge/x")
                  + self.CONTRACT["prompt"]
                  + ("\n\n上轮验收未过，请按以下意见返工：补测试" if rework
                     else ""))
        return inject_delivery_protocol(prompt, cli=cli)

    def test_all_three_cli_end_with_protocol(self):
        for cli in ("codex", "claude", "kimi"):
            with self.subTest(cli=cli):
                out = self._assemble(cli)
                self.assertIn(REPORT_BEGIN, out)
                self.assertIn(REPORT_END, out)
                self.assertGreater(out.index(REPORT_END),
                                   out.index("工作目录铁律"))
                self.assertGreater(out.index(REPORT_BEGIN),
                                   out.index("工作目录铁律"))
                # 协议必须是整条提示词的最后内容（尾部注入）
                self.assertTrue(out.rstrip().endswith("只写实跑过的检查。"))

    def test_rework_turn_still_has_protocol_once(self):
        out = self._assemble("kimi", rework=True)
        self.assertIn("返工", out)
        self.assertEqual(out.count(REPORT_BEGIN), 1)


class TestSensitiveFilesGuard(unittest.TestCase):
    """FIX-CONTRACT-IRONRULE：敏感文件入库铁律 + MR 自述要求进合同模板。"""

    def test_guard_block_contains_ironrule_and_mr_requirement(self):
        block = sensitive_files_guard_block()
        self.assertIn(GUARD_BEGIN, block)
        self.assertIn(GUARD_END, block)
        self.assertTrue(block.index(GUARD_BEGIN) < block.index(GUARD_END))
        for clause in ("git status 自查", "data/*.key", "data/*.db",
                       "*.token", ".env", "git rm --cached"):
            self.assertIn(clause, block)
        self.assertIn("MR 描述必须含 git status --porcelain 输出尾段", block)
        self.assertIn("证明工作区干净", block)

    def test_inject_idempotent_and_tail(self):
        prompt = "修 bug"
        once = inject_sensitive_files_guard(prompt)
        self.assertTrue(once.startswith(prompt))
        self.assertIn(GUARD_BEGIN, once)
        self.assertTrue(is_guard_injected(once))
        self.assertEqual(inject_sensitive_files_guard(once), once)

    def test_empty_prompt_no_injection(self):
        self.assertEqual(inject_sensitive_files_guard(""), "")

    def test_build_contract_prompt_contains_guard(self):
        from ledger.feishu_dispatch import build_contract
        title, contract = build_contract(
            {"title": "t", "backend": "codex", "repo": "/tmp/x",
             "prompt": "做点事", "g0_command": "true"},
            "做点事 账本")
        self.assertIn(GUARD_BEGIN, contract["prompt"])
        self.assertIn("敏感文件入库铁律", contract["prompt"])
        self.assertIn("git status --porcelain", contract["prompt"])

    def test_scheduler_assembly_has_both_protocol_and_guard(self):
        # 模拟 dispatch.py 派单组装顺序：prompt + 协议 → 再套敏感文件铁律
        prompt = inject_delivery_protocol("修 bug", cli="codex")
        out = inject_sensitive_files_guard(prompt)
        self.assertIn(REPORT_BEGIN, out)
        self.assertIn(GUARD_BEGIN, out)
        self.assertGreater(out.index(GUARD_BEGIN), out.index(REPORT_END))


if __name__ == "__main__":
    unittest.main()
