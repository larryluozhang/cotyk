"""RC-01 worker-delivery-protocol-v1：COTYK_DELIVERY_REPORT_V1 交付协议注入。

ADR-RECOVERY-v1 §3 三层机制的第一层（合同注入，输出规范）：
调度器把协议片段注入派单 prompt 尾部 → Bridge turn 提取（RC-02 扫描整 turn）→
Scheduler 证据归并（RC-03/06）。协议为机器解析设计：固定 BEGIN/END 标记 +
五字段；ROOT_CAUSE 可 UNKNOWN（不得编造），VALIDATION 只写真实执行过的检查。

约定（ADR §3）：
- COMPLETE≠门禁通过：COMPLETE 只是工人自报，仍须过 G0/G1 门禁与人工验收；
- 每 turn 结束都应有报告（含 BLOCKED / 无改动）；
- 注入幂等：prompt 可能被重放（dispatch 重放/rework 注入），重复注入不再叠加。
"""

REPORT_BEGIN = "=== COTYK_DELIVERY_REPORT_V1 ==="
REPORT_END = "=== END_COTYK_DELIVERY_REPORT ==="

# FIX-CONTRACT-IRONRULE（2026-11-21）：敏感文件入库铁律。
# 背景：FIX-HEADFINGER / RC-07a 两次工人把 data/ledger_signing.key + ledger.db
# 提交入库；.gitignore 挡不住基于旧 base 的分支或 git add -A，需在合同层兜底。
GUARD_BEGIN = "=== SENSITIVE_FILES_GUARD_V1 ==="
GUARD_END = "=== END_SENSITIVE_FILES_GUARD ==="

# FIX-SILENT-DISCIPLINE（2026-11-24）：turn 即完整工作循环。
# 背景：testsuite-repair 实证工人把全量 pytest 丢后台后轮次结束，会话空转
# 30 分钟被判 silent 失败、上下文全丢。核心原则：Agent 可以提前结束一个
# Turn，但不能通过提前结束 Turn，单方面结束一个尚未完成的 Attempt。
DISCIPLINE_BEGIN = "=== TURN_DISCIPLINE_V1 ==="
DISCIPLINE_END = "=== END_TURN_DISCIPLINE ==="


def sensitive_files_guard_block() -> str:
    """敏感文件入库铁律片段（幂等注入用，固定 BEGIN/END 标记）。"""
    return (
        "\n\n" + GUARD_BEGIN + "\n"
        "【敏感文件入库铁律】提交前必须 git status 自查：data/*.key、data/*.db、"
        "*.token、.env 及任何含密钥/凭证/本地数据库的文件不得入库；"
        "发现误加必须 git rm --cached 后重提。\n"
        "【MR 自述要求】MR 描述必须含 git status --porcelain 输出尾段"
        "（证明工作区干净）。\n"
        + GUARD_END + "\n"
    )


def delivery_protocol_block(cli: str = "") -> str:
    """返回协议片段；cli 仅用于首行提示（如 'codex'/'claude'/'kimi'），可空。"""
    who = f"（{cli}）" if cli else ""
    return (
        "\n\n【交付协议" + who + "】每个 turn 结束都必须在回复中输出以下报告"
        "（即使 BLOCKED 或无改动）：\n"
        + REPORT_BEGIN + "\n"
        "DELIVERY_STATUS: COMPLETE|PARTIAL|BLOCKED\n"
        "ROOT_CAUSE:（可 UNKNOWN，不得编造）\n"
        "CHANGES:（文件/commit/产物）\n"
        "VALIDATION:（只写真实执行过的检查，未跑的标 NOT_RUN）\n"
        "UNRESOLVED:\n"
        + REPORT_END + "\n"
        "注：COMPLETE≠门禁通过，门禁以调度器侧 G0/G1 与人工验收为准；"
        "VALIDATION 只写实跑过的检查。"
    )


# FIX-DELIVERY-FOUR（2026-11-29）：交付四件套硬约束。
# 背景（四夜实证）：协议报告字段齐全但工人照样不 commit——「建议」措辞
# 被当可选。交付验证统一定义为：分支领先基线 ≥1 commit 且 worktree
# git status --porcelain 为空。从「建议」升级为「未完成将被自动打回」的
# 硬约束措辞，注入派单 prompt（幂等，固定 BEGIN/END 标记）。
DELIVERY_FOUR_BEGIN = "=== DELIVERY_FOUR_DISCIPLINE_V1 ==="
DELIVERY_FOUR_END = "=== END_DELIVERY_FOUR_DISCIPLINE ==="


def delivery_four_block() -> str:
    """交付四件套硬约束片段（幂等注入用，固定 BEGIN/END 标记）。"""
    return (
        "\n\n" + DELIVERY_FOUR_BEGIN + "\n"
        "【交付四件套·硬约束】交付成立只有唯一标准，缺一不可：\n"
        "1. git add -A（合同 allowed_paths 范围内）把所有改动纳入暂存；\n"
        "2. git commit 提交到当前 worktree 分支（分支领先基线 ≥1 commit）；\n"
        "3. git status --porcelain 输出为空（无未提交/未跟踪残留，含新文件）；\n"
        "4. 输出 COTYK_DELIVERY_REPORT_V1 交付报告。\n"
        "未完成以上四件套的交付将被调度器自动打回（空交付/半提交态一律返工"
        "重派），不会进入门禁；只输出分析、计划或文字说明不算交付。\n"
        + DELIVERY_FOUR_END + "\n"
    )


def is_delivery_four_injected(prompt: str) -> bool:
    return DELIVERY_FOUR_BEGIN in prompt


def inject_delivery_four(prompt: str) -> str:
    """把交付四件套硬约束注入 prompt 尾部（幂等：已注入则原样返回）。"""
    if not prompt or is_delivery_four_injected(prompt):
        return prompt
    return prompt + delivery_four_block()


def is_injected(prompt: str) -> bool:
    return REPORT_BEGIN in prompt


def is_guard_injected(prompt: str) -> bool:
    return GUARD_BEGIN in prompt


def turn_discipline_block() -> str:
    """turn 执行纪律条款片段（幂等注入用，固定 BEGIN/END 标记）。"""
    return (
        "\n\n" + DISCIPLINE_BEGIN + "\n"
        "【turn 执行纪律】轮次即完整工作循环：禁止以 &/nohup/后台方式悬挂长任务后"
        "结束轮次；长命令前台等待完成；轮次结束=交付（附交付报告）或明确阻塞说明。"
        "Agent 可以提前结束一个 Turn，但不能通过提前结束 Turn，单方面结束一个"
        "尚未完成的 Attempt。\n"
        + DISCIPLINE_END + "\n"
    )


def is_discipline_injected(prompt: str) -> bool:
    return DISCIPLINE_BEGIN in prompt


def inject_turn_discipline(prompt: str) -> str:
    """把 turn 执行纪律片段注入 prompt 尾部（幂等：已注入则原样返回）。"""
    if not prompt or is_discipline_injected(prompt):
        return prompt
    return prompt + turn_discipline_block()


def inject_sensitive_files_guard(prompt: str) -> str:
    """把敏感文件铁律片段注入 prompt 尾部（幂等：已注入则原样返回）。"""
    if not prompt or is_guard_injected(prompt):
        return prompt
    return prompt + sensitive_files_guard_block()


def inject_delivery_protocol(prompt: str, cli: str = "") -> str:
    """把协议片段注入 prompt 尾部（幂等：已注入则原样返回）。"""
    if not prompt or is_injected(prompt):
        return prompt
    return prompt + delivery_protocol_block(cli)
