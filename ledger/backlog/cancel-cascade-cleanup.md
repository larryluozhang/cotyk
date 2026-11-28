# 任务取消级联清理 + 直修终止机制（2026-11-25 owner 直修实证）

## 背景
owner 直修直合 main 后，原任务（c0a5729f/f257edb4/8afdbefb）的自动返工
循环无任何"上游已解决"感知：reject→自动派新 attempt→产出过时 MR→再被拒，
烧额度、刷 inbox，全靠人工逐一清理（当晚实测一轮清理耗时 ~30 分钟）。

## 需求
1. 级联取消：task cancel 时自动级联——在途 attempt 停会话（桥侧 :delete）、
   该任务 open/approved 状态的 MR 全部 revoke、清理该任务的 rework_feedback
   待注入项；单事务或至少可审计的顺序执行
2. 过时 MR 防御：merge 管道 tick 时校验 MR head 的 base 与当前 main 的关系，
   若任务已 cancelled 或其修复已以其他 commit 入库（同文件同语义 diff 为空），
   自动 revoke 并写审计（可先做前者，后者影子观察）
3. inbox 投影：forced_rejection/quarantine/blocked 等卡统一走终态过滤
   （forced_rejection 已于 edefa4c 补过滤，补回归测试防再漏）
4. HTTP 层补齐 attempt 级停止端点（现仅库 API，且被 scheduler fencing 挡，
   人工应急通道断裂——当晚被迫走"停服务+重置租约"硬操作）

## 验收
- cancel 一张多 attempt 在跑的任务：attempt/MR/inbox 卡全清理，无残留
- 回归：正常二审拒因流程不受影响

## 处置记录（本案）
三僵尸任务已清（2026-11-25 深夜）；过时 MR 4 张 revoke；
forced_rejection 存量卡 5 张经投影过滤消除。

## 追加（2026-11-26 两案实证）
### 桥崩溃自愈
mac:9101 codex 桥旧进程内部状态损坏（单查 200、列表 500 持续数小时，
工人干活不受影响但 app 会话目录全挂），全靠人工发现+手动重启。
需求：桥侧 /healthz 深度自检（列表端点冒烟）+ systemd Restart=always +
周期性自检失败自杀重启；服务端管理台桥列表显示健康度。

### 分配器僵尸绑定静默卡死（本案）
会话绑定落库为 state=UNKNOWN 且 session_id=NULL（建会话失败残留），
ensure_session 每轮判 RECONCILE、_defer_session 只处理 BLOCK 分支→
任务永久 pending、零日志零事件。reconciler.reconcile_stale 识别不了
此形态。需求：reconciler 直接回收"UNKNOWN+无会话"绑定（写事件留痕）
或 ensure_session 对其自动重建；_defer_session 对 RECONCILE 也写
可见事件，杜绝静默。

### 交付 head 中心仓可达性预检（一日三案 2026-11-26）
工人连续三次只推 mac 克隆不推合同 origin（909118b7/d03516d8 前科 +
37bcb6f4/449ed72e/034d6c4d），全部靠人工发现补推。需求：G1 门禁或
contract_preflight 增加确定性检查——attempt 交付时 head 必须能被
合同 repo origin 解析（git ls-remote/cat-file 探测），不可达=预检打回
附"git push origin <head>:refs/heads/candidate/<mr_id>"指引。

### lost attempt 占住复用窗口致派单空转（2026-11-26 三案）
attempt 撞硬截止转 lost 后，任务回 pending 重派时 _dispatch 的复用窗口
（created/launching/running/suspected/lost/... 含 lost）反复复用死 attempt
且 attempt_has_turn 跳过 prompt 重发——任务永久空转零日志。
需求：lost 移出复用窗口（超时死亡的会话不可续），或复用前探测会话活性，
死会话自动转 stale 新建。本班三任务（realm/DeepTutor/cache-warm）均靠
人工 lost→stale 才复活。

### 直派包装计划合同字段错乱（2026-11-26 DeepTutor 废单实证；初判"创意箱自动立项"有误已更正——disp- 前缀=dispatch_plan_wrap 直派包装，系某对话直派时 repo 参数传错）
ideas 自动转化计划时，合同 repo/host 取自默认/当前上下文而非提示词实际
指向的项目：DeepTutor 任务（工作目录 /mnt/存储/build/deeptutor-custom）
被绑定 repo=/home/larry/kimi-mobile-app/bridge + 路由到 mac:codex——
工人拿不到目标代码，4 次 attempt 全部空交付/超时，反复堵塞重派。
需求：①ideas→plan 转化时合同三件套（repo/host/backend）必须从创意内容
显式解析并人工确认（plan_approval 卡展示三件套供 owner 核对）；
②contract_preflight 增加"prompt 中的绝对路径必须存在于合同 host"探测；
③自动立项的计划默认 run_mode=manual（owner 启动），不得 auto。
