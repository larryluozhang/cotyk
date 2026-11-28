import json
import sys

sys.path.insert(0, ".")
from ledger import Ledger  # noqa

L = Ledger("data/task-ledger.db")
REPO = "/Users/cherrot/kimi-mobile-app"
GATES = ["G0", "G1"]
G0 = "cd bridge && .venv/bin/python3 -m py_compile bridge/*.py bridge/*/*.py && echo COMPILE_OK"

CONTRACTS = {
  "A": {
    "title": "E2-A provider 契约定义",
    "backend": "claude", "judge": "codex",
    "prompt": (
      "在 bridge/ 下新建 provider/ 包，只建两个文件，不改任何现有文件：\n"
      "1) bridge/provider/__init__.py（空导出）\n"
      "2) bridge/provider/base.py：\n"
      "   - @dataclass ProviderCapabilities：字段 external_cwd:bool, "
      "native_worktree:bool, git_metadata_write:str, steering:bool, "
      "fork:bool, undo:bool, session_resume_requires_validation:bool, "
      "additional_workspace_roots:bool\n"
      "   - class Provider(abc.ABC)：类属性 name:str 与 capabilities:"
      "ProviderCapabilities；抽象方法 async def spawn(session_id, cwd, "
      "model, permission_mode)->None、async def send(content)->str、"
      "async def stop()->None\n"
      "   - 模块级注册表：register(provider_cls)/get(name)/all()->dict\n"
      "   - 零依赖：不得 import bridge 包内任何现有模块（防循环依赖）\n"
      "完成后运行验收命令确认编译通过。"),
  },
  "B": {
    "title": "E2-B claude provider 迁移（增量）",
    "backend": "claude", "judge": "codex",
    "prompt": (
      "新建 bridge/provider/claude.py（不改任何现有文件）：\n"
      "实现 provider.base.Provider 的子类 ClaudeProvider，把 "
      "bridge/bridge/claude_proc.py 的 ClaudeSession 包装进来：\n"
      "  capabilities=ProviderCapabilities(external_cwd=True, "
      "native_worktree=True, git_metadata_write='stdio_control', "
      "steering=True, fork=False, undo=True, "
      "session_resume_requires_validation=False, "
      "additional_workspace_roots=False)\n"
      "  spawn() 构造 ClaudeSession 并 ensure_proc；send() 调 "
      "ClaudeSession.send；stop() 调 ClaudeSession.stop。\n"
      "在文件底部 register(ClaudeProvider)。\n"
      "claude_proc.py 保持原样（纯增量，接线是后续任务）。\n"
      "完成后运行验收命令确认编译通过。"),
  },
  "C": {
    "title": "E2-C codex provider 迁移（增量）",
    "backend": "codex", "judge": "claude",
    "prompt": (
      "新建 bridge/provider/codex.py（不改任何现有文件）：\n"
      "实现 provider.base.Provider 的子类 CodexProvider，包装 "
      "bridge/bridge/codex_backend.py 的会话能力：\n"
      "  capabilities=ProviderCapabilities(external_cwd=True, "
      "native_worktree=False, git_metadata_write='dangerFullAccess', "
      "steering=False, fork=True, undo=True, "
      "session_resume_requires_validation=False, "
      "additional_workspace_roots=False)\n"
      "  spawn() 通过 codex_backend 建线程并 resume；send() 走 "
      "_start_turn；stop() 中断活跃 turn。\n"
      "在文件底部 register(CodexProvider)。\n"
      "codex_backend.py 保持原样（纯增量）。\n"
      "完成后运行验收命令确认编译通过。"),
  },
  "D": {
    "title": "E2-D api_sessions 分支收敛",
    "backend": "claude", "judge": "codex",
    "prompt": (
      "重构 bridge/bridge/api_sessions.py：把 8+ 处 "
      "`if backend.is_codex(): ... else: ...` 硬分叉收敛为 provider "
      "分发：经 provider.base 注册表按 backend.BACKEND 取 Provider 类，"
      "按其 capabilities/方法分发；两个后端的外部行为必须完全不变。\n"
      "这是行为保持型重构：不得改任何端点的外部协议；逐处迁移并保证 "
      "py_compile 通过；改动范围仅限 api_sessions.py。\n"
      "前置依赖（B/C 的 provider/claude.py、provider/codex.py）已在本分支"
      "就位，直接 import 使用。"),
  },
  "E": {
    "title": "E2-E provider 契约测试",
    "backend": "claude", "judge": "codex",
    "prompt": (
      "新建 bridge/tests/test_provider_base.py（不改现有文件）：\n"
      "用假 Provider 子类验证契约：\n"
      "1) register/get/all 注册表往返\n"
      "2) 能力声明字段完整（dataclass 全字段可实例化）\n"
      "3) Provider 抽象类不能直接实例化（缺抽象方法报 TypeError）\n"
      "4) import provider.base 不触发 bridge 其他模块导入"
      "（sys.modules 检查无 bridge.claude_proc/codex_backend）\n"
      "纯标准库 unittest/pytest 风格均可，独立可跑。"),
  },
}

DEP = {"A": [], "B": ["A"], "C": ["A"], "D": ["B", "C"], "E": ["A"]}

ids = {}
for k, c in CONTRACTS.items():
    contract = {
        "repo": REPO, "prompt": c["prompt"],
        "backend": c["backend"], "host": "mac",
        "gates": GATES, "g0_command": G0,
        "allowed_paths": ["bridge/"],
        "judge_backend": c["judge"], "judge_host": "mac",
        "target_branch": "main",
        "deadline_minutes": 60, "max_silent_minutes": 30,
        "max_reworks": 2, "max_attempts": 3,
    }
    tid = L.create_task(c["title"], json.dumps(contract, ensure_ascii=False))
    L.transition_task(tid, "pending", actor_type="planner")
    ids[k] = tid
    print("任务", k, tid[:8])
for k, deps in DEP.items():
    if deps:
        rev = L.set_dependencies(ids[k], [ids[d] for d in deps])
        print(f"依赖 {k} <- {deps} (plan_revision={rev})")
print("ready:", [r[:8] for r in L.ready_tasks()])
