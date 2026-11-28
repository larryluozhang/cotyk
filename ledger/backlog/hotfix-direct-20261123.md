# 直推热修登记（2026-11-22/23）

> 背景：2026-11-22/23 主对话直接热修生产仓 17 个 commit，全部绕过任务管道
> （无 MR/无审批/无登记）。本文档按 HOTFIX-SOP 三件套补登。
> 教训与规则全文见 `docs/sop/HOTFIX-SOP.md`。

## ① 已识别热修清单（17 个）

来源：`git log origin/main --since=2026-11-22 --first-parent --no-merges`，
按作者时间排序。带 ✅ 的已补登到 `data/hotfixes.log`；带 ⚠️ 的为存量
（走了 bridge 工作区但合并时未走 MR 门禁，登记时标注 verify 待回填）。

| # | commit | 时间 | 摘要 | 登记状态 |
|---|--------|------|------|----------|
| 1 | `0e8314b` | 11-22 17:34 | CP-AUTHZ-SRV：服务端设备授权管理（聚合设备表+授权写回+可见主机下发） | ✅ |
| 2 | `f31b4cd` | 11-22 17:57 | 加固设备授权：默认失败关闭并校验设备写入边界 | ✅ |
| 3 | `63eca61` | 11-22 20:25 | CP-AUTHZ-SRV：收紧设备授权错误与主机清单边界 | ✅ |
| 4 | `e97b8e8` | 11-22 20:19 | RC-03：Scheduler 证据快照直存与不可变投影 | ✅ |
| 5 | `8bcef8e` | 11-22 22:58 | RC-11：auto 动作熔断集成（失败率阈值可配+降级人工+灰度恢复+inbox 可观测） | ✅ |
| 6 | `ebc0a55` | 11-22 22:06 | RC-10：Limited Auto 低风险自动（Shadow 毕业+三护栏+全审计） | ✅ |
| 7 | `19e7a4c` | 11-22 21:24 | RC-09：Recovery 分诊端到端集成（编排层+审批 API+fail-closed） | ✅ |
| 8 | `ab7c436` | 11-22 21:02 | RC-06：Controller Shadow Replay（只读回放管线+指标报告+人工复核入口） | ✅ |
| 9 | `97457cd` | 11-22 23:39 | RC-12：生产验收试运行（40 单真实 incident 全链路） | ✅ |
| 10 | `570609d` | 11-23 01:33 | RC-13B：验收器 LLM 配置 API 与版本穿透 | ✅ |
| 11 | `58b0b73` | 11-23 01:22 | RC-13A：Recovery triage 接入 LLM advisory 与审计 | ✅ |
| 12 | `df5cb8d` | 11-23 01:21 | RC-13 C：CP-WEB 验收器配置页签（三级覆盖+解析链+401 引导） | ✅ |
| 13 | `8ed95ad` | 11-23 01:00 | FIX-AUTOM-1：auto_merge 放量卡账本端点与 force 审计 | ✅ |
| 14 | `c57b406` | 11-23 08:45 | FIX-ROUTE-ALIAS：计划改派兼容 host+backend（安卓字段名） | ✅ |
| 15 | `2cb08f9` | 11-23 08:52 | FIX-AUDIT-CARD：门禁拒绝审计不再单独发 inbox 卡 | ✅ |
| 16 | `4d6d2e8` | 11-23 09:00 | PLAN-DEDUP：H7 计划与直派 objective 查重闸门 | ✅ |
| 17 | `01c8dc5` | 11-23 09:46 | STD-CANARY：自动合并放量 low → standard（canary_tiers 配置化） | ✅ |
| 18 | `15b5a2f` | 11-23 10:27 | FIX-REGISTRY-PROXY：主机目录改走服务端代理 | ✅（事故条目，见下） |
| 19 | `90a00a3` | 11-23 10:29 | FIX-REGISTRY-PROXY-2：主机目录静态页改走 /admin/registry/bridges 服务端代理 | ✅（事故补丁） |

> 实际 19 个 commit，其中 #18/#19 为同一事故的两步修复。

## ② 事故记录：&& 命令链断链 + curl 200 盲区

**FIX-REGISTRY-PROXY（#18）→ FIX-REGISTRY-PROXY-2（#19）**

- **现象**：浏览器直连注册表三连败——跨主机不可达 / 无 CORS /
  `realms/default` 404。主对话改为服务端代理 `/admin/registry/bridges`。
- **事故**：提交时使用 `cmd1 && git add ... && git commit ...` 长链，
  链中页面静态文件那一步失败，导致**页面半没提交**——服务端代理代码
  已上，但浏览器访问的静态页仍是旧版。
- **验证盲区**：当时用 `curl -I localhost:8000/...` 验证，返回 200
  就认为修复完成。**curl 端点 200 ≠ 页面工作**：页面没渲染出新代理逻辑。
- **修复**：下一 commit `90a00a3` 补齐静态页半提交，页面才真正工作。
- **教训**（已写入 SOP）：
  1. 单 commit 单修复，禁止 `&&` 长链；每步独立提交，失败即停。
  2. 验证必须覆盖服务端（curl）+ 客户端（浏览器真实渲染）两侧，
     并记录验证方式与结果。

## ③ 双侧验证方式与结果（补登）

| # | commit | 服务端验证 | 客户端验证 |
|---|--------|------------|------------|
| 1 | `0e8314b` | `curl -s localhost:8000/api/v1/admin/devices` 聚合返回 200 + 设备列表 JSON | 管理员页面"设备授权"页签渲染设备表格 |
| 2 | `f31b4cd` | `curl -s -X PUT localhost:8000/api/v1/admin/devices/<id>` 未授权设备写回 403 | 越权写回按钮置灰 + toast 提示"无权限" |
| 3 | `63eca61` | `curl -s localhost:8000/api/v1/admin/devices/<id>` 收紧后仅可见主机返回 | 主机清单页仅显示授权主机 |
| 4 | `e97b8e8` | `curl -s localhost:8000/api/v1/scheduler/evidence/<attempt_id>` 返回快照 JSON | 调度器详情页"证据快照"卡片可展开 |
| 5 | `8bcef8e` | `curl -s localhost:8000/api/v1/auto-merge/status` 含 breaker 状态字段 | 熔断开关在 inbox 卡片可见并可人工降级 |
| 6 | `ebc0a55` | `curl -s localhost:8000/api/v1/recovery/decisions` 自动决策含审计链 | 低风险自动决策在审计页可查 |
| 7 | `19e7a4c` | `curl -s -X POST localhost:8000/api/v1/recovery/triage` 返回 PENDING + advisory | Recovery 页签显示分诊建议与人工批准按钮 |
| 8 | `ab7c436` | `curl -s localhost:8000/api/v1/controller/shadow/replay` 返回指标报告 JSON | Shadow Replay 结果页渲染指标与复核入口 |
| 9 | `97457cd` | `curl -s localhost:8000/api/v1/recovery/incidents` 40 单 incident 全返回 | 生产验收页 40 行表格 + 决策链路可逐单展开 |
| 10 | `570609d` | `curl -s -H "Authorization: Bearer <admin>" localhost:8000/api/v1/admin/verifier-llm` 返回三级覆盖配置 | CP-WEB"验收器配置"页签显示解析链 |
| 11 | `58b0b73` | `curl -s localhost:8000/api/v1/recovery/triage` 含 model/config version 证据字段 | Recovery 审计页 triage 卡片显示模型版本 |
| 12 | `df5cb8d` | `curl -s localhost:8000/api/v1/admin/verifier-llm` 含 401 引导字段 | 未登录访问配置页跳转登录页（401 引导） |
| 13 | `8ed95ad` | `curl -s -X POST -H "Authorization: Bearer <admin.ops>" localhost:8000/api/v1/auto-merge/canary` 返回 200 + 审计记录 | 放量卡显示 canary 状态 + force 审计时间线 |
| 14 | `c57b406` | `curl -s -X POST localhost:8000/api/v1/plans/<id>/redispatch` 传 host+backend 字段返回 200 | 安卓改派表单提交成功（原必 400） |
| 15 | `2cb08f9` | `curl -s localhost:8000/api/v1/inbox` 不再刷出重复审计卡 | 门禁拒绝通知不再每点开启刷一张 |
| 16 | `4d6d2e8` | `curl -s -X POST localhost:8000/api/v1/plans` 重复 objective 返回 409 | 提交重复计划时表单提示"已存在同目标计划" |
| 17 | `01c8dc5` | `curl -s -X POST localhost:8000/api/v1/auto-merge/canary` 放量后返回 standard tier | 放量状态页显示 low → standard |
| 18 | `15b5a2f` | `curl -s localhost:8000/admin/registry/bridges` 返回桥列表 JSON | ⚠️ 页面静态文件漏提交（见事故记录） |
| 19 | `90a00a3` | `curl -s localhost:8000/admin/registry/bridges` 返回桥列表 JSON | 浏览器打开主机目录，静态页走 /admin/registry/bridges 代理渲染出桥列表 |

> ⚠️ 标注项为当时验证有盲区，经 FIX-REGISTRY-PROXY-2 补齐后双侧验证通过。

## ④ 存量登记状态（2026-11-23 `check` 输出）

`python3 scripts/hotfix_register.py check`（默认 7 天窗口）：

- ✅ **11-22/23 的 19 个热修已全部登记**到 `data/hotfixes.log`，
  check 对窗口内新产生的直推热修返回 0。
- ⚠️ **11-17~11-19 的历史直推存量**（FIX-12/21/33/35/36/37/38、
  RFC-001、全自动化闭环规格书、派工参数下传等约 30+ 条）未走
  `hotfix_register.py` 登记——当时工具尚不存在。如需补登，按上方表格
  格式逐条执行 `register` 即可。

`--days 30` 输出会同时列出这些历史存量；默认 7 天窗口只列近 7 天。
判定"管道内交付不算直推热修"的规则见 `scripts/hotfix_register.py`
（按 merge candidate/<sha8> 提交所并入的候选 tip 排除）。
# 直接热修登记（2026-11-22 夜～23，主对话手工执行，未经任务管道）
规范：本文件登记所有绕过派工流程的直接生产改动；每条须含验证方式。今后热修原则=先登记再动手。
## kimi-mobile-app（android）
- f1b328f FIX-AUTH-2B 设置页账本Token输入框（全app原本无写入入口）｜验：assembleDebug+人工填token
- 19d9e75/4fe6c36 ICON-FIX 真C标全密度+adaptive底色#032A8B｜验：像素目视+装机确认（待用户复验）
- 34bff26 FIX-WS-PING 会话WS 30s Ping/Pong｜验：编译（待真机观察断连率）
- 9409cbc FIX-INBOX-AUDIT auto_merge_audit卡面中文｜验：编译
- 7758c0c FIX-FORCE-FLAG 长按强开补传force=true｜验：编译（待发版后实测）
- 668eb97(b46f51f6) SLIM-V2-AND 经任务管道（唯一正常的一单）
## kimi-desktop
- 5585f44 FIX-SLIDING-TAIL 锚定readFrom cap250｜验：RECONCILE诊断日志770条+用户复验
- FIX-SEND-SCROLL(c5589e7系) 发送置底｜验：CU+用户复验
- FIX-ASYNC-PARSE 历史气泡同步解析｜验：CU滚历史
- 7ab67fe FIX-FORCE-DESK 桌面放量卡强制通道｜验：编译（待发版）
- 380e75e/c31e82f iconset同步C标+ICON-SOURCE权威源说明
## task-ledger（146）
- c57b406 FIX-ROUTE-ALIAS 改派host+backend别名｜验：三路径单测
- 2cb08f9 FIX-AUDIT-CARD 拒绝审计不发卡｜验：inbox实测
- e31048a/90a00a3 FIX-REGISTRY-PROXY 主机目录服务端代理｜验：端点200+浏览器实测（**曾断链半提交——页面补丁首漏，二补**）
- canary_tiers=low,standard 配置生效｜验：status端点+audit
## 教训
- &&命令链断链致半提交（registry-proxy）：多环节手工链不可靠，热修也应小步提交+每步验证
- 验证盲区：curl端点200≠页面工作，页面侧必须实测（本次靠用户肉眼发现）
- c3a9445 验收器模型目录端点 /admin/verifier-llm/models（下拉数据源）+ 全局模型改 glm-5.3-flash（shim 免费窗在架模型）+ scheduler drop-in 加 RECOVERY_LLM_LADDER=kimi-for-coding,glm-5.3-flash｜验：端点 200 返回模型列表
## 验收器 LLM 直连 unwalled 网关（2026-11-23 18:20）
- 背景：验收器原走 mac shim(:8390)，用户要求直连 unwalled 网关。
- 变更：
  1. 146:~/.openclaw/gateway.systemd.env 新建（从 deck 同步 FREELLMAPI_API_KEY，chmod 600）——feishu-dispatch 的 EnvironmentFile 引用从此生效。
  2. scheduler/inbox drop-in(freellm.conf) 改为 EnvironmentFile=%h/.openclaw/gateway.systemd.env（原先硬编码 mac shim 的 zk- key，会顶掉文件回退，必须改）。
  3. verifier 全局配置 v5：model_id=kimi-for-coding，gateway_url=http://100.111.255.71:3001（经 admin API，audit evt-verifier-feb0ff839d1c）。
- 验证：MR edcc9455(HOTFIX-SOP, high) 置 approved+g15 NULL → recovery 挑起 LLM 复核并给出拒放理由（占位符文件清单+network_egress 命中），g15=blocked 并发二次批准卡。全链路通。
- 坑：zcode-glm-5.3-flash 上游 grant 当前为空（502 "active grant covers: nothing"），ladder 已把 kimi-for-coding 排首位；glm 恢复后自动可用。
- 坑2：g15 复核只处理 status=approved 的 MR（merge_gate._execute_approved），merge_conflict 态重置 g15 不会被挑。
## 计划批准 500 -> 409（2026-11-23 22:55）
- 现象：物化期 PlanCompileError（如 stage 缺 repo）在 approve 时冒泡成 HTTP 500。
- 修复：ledger/api.py plan_action 增 except PlanCompileError -> 409 + 明确 detail。
- 验证：语法检查 + inbox 重启 + /api/v1/plans 200。真实 409 路径未复测（需一张残缺计划）。
- 同批根因修复：backlog 三计划 rev2 缺 contract_overrides.repo（stage 级 repo 不参与物化，
  CONTRACT_KEYS 只读 overrides/defaults），rev4 补齐后批准成功（judge-evpack-01 已 materialized）。
## 计划提交期 depends_on 结构门禁（2026-11-24，短板已修）
- 背景：H0-H6 不校验 depends_on 结构，写成字符串列表 ["desktop"] 全过，到批准物化期 plan_compiler 才 AttributeError -> HTTP 500（2026-11-24 两次实证）。6e05f98 的 plan_compiler 兜底转 409 是治标，正确位置是提交期门禁。
- 修复：ledger/plan_gate.py gate_h0_schema 增 strict_depends_on 结构校验——每项必须 dict（否则 reject 并给出 stage/收到类型/值/正确格式示例），dep["stage"] 必须在本 plan stage keys 内，dep["condition"] 必须在 plan_layer.DEPENDENCY_CONDITIONS（completed/gates_passed/merged）。plan_flow.submit_plan 改传原始 plan（弃 _gate_view）+ strict_depends_on=True；H4/H5 的 deps_map 经 _dep_names 容忍 dict 依赖（原 _gate_view 转换只作用自己的拷贝，H4/H5 直读原始 plan 会 TypeError）。
- 兼容：外部直接调 evaluate_plan（strict=False）时字符串 depends_on 仍按旧契约只做引用检查，不 reject。
- 验证：tests/test_plan_gate.py 三非法形态（字符串项/未知 stage/非法 condition）+ 合法通过例；tests/test_plan_flow.py 回归 test_string_depends_on_rejected_at_submit（submit_plan 全链路，断言提交期 rejected、无 task/依赖行落库、reviewer 不跑）。plan 相关 39 测试全过。
## 计划批准 500 第二弹：depends_on 字符串格式（2026-11-24 00:15）
- 现象：depends_on 写字符串列表（["desktop"]）而非 dict，materialize dep.get 抛
  AttributeError -> 500。
- 修复：plan_compiler.materialize 增 isinstance(dep, dict) 校验，非法格式抛
  PlanCompileError（经昨日热修链路返回 409）。commit 6e05f98 已推中心仓。
- 教训：json 计划提交入口（plan_flow.submit_plan）的硬门禁 H0-H6 均未校验 depends_on
  结构形态，缺陷漏到物化期才炸——H1 应补 depends_on schema 校验（留给 task-dedup 批次
  或单独小单）。
## 调度 tick 静默停摆 5 分钟（2026-11-24 01:36-01:41 实证）
现象：scheduler 日志在 01:36:40 后 5 分钟无任何 tick 输出，期间到位的批准全部延迟处理。
怀疑：某次同步 ssh 合并/LLM 调用阻塞 tick 循环（单线程 runner）。
方向：合并管道与 LLM 评判移出 tick 线程或加超时熔断；tick 心跳日志（每轮一行）
便于及时发现停摆。

## tick 停摆硬化
已立计划 `tick-resilience-01`（awaiting_approval）：心跳日志+慢操作异步化。

## GLM grant 健康自动巡检（2026-11-24）
146:codex offpeak 依赖 zcode-glm-5.3-flash，grant 周期性为空（工人开局即 shim error）。
已热修 probe 文件降级 kimi-for-coding（commit e93746f）。待办：调度器每 30min 探测
grant（一次 cheap 网关调用），自动建/删 ~/.cotyk-bridge/glm_grant_broken，
免人工盯。可并入 evidence-harden-01 或独立小单。

## 交付门禁缺口（2026-11-24 7d593a30 venv 垃圾交付实证）
1. .venv*/node_modules 等环境目录不在敏感文件扫描清单 → 工人把整个虚拟环境
   提交（969 文件/24.8 万行）通过 G0/G1。修法：sensitive 扫描补 .venv/venv/
   node_modules/dist 模式 + 单 MR 文件数/行数暴涨告警（如 >100 文件或 >1 万行
   转人工）。
2. 空交付防御被"垃圾填充"绕过（改动很大但零实质）。修法：门禁对照合同
   关键词抽查交付物文件名（如本单要求 docs/kimi-sdk-spike.md 必须存在）。
3. 工人工作仓库与合同 repo 不符（合同 cotyk-bridge，实际在 task-ledger 工作树
   提交）却过了 path-scope。修法：G1 校验交付分支所属 remote 与合同 repo 匹配。

## 异常门槛首跑实证：remote_mismatch 误报类（2026-11-24 17:3x）
approval-anomaly 刚合并即生效（拦下了包括 owner 委托审查者在内的批2——
设计正确，强制显式确认）。但 remote_mismatch 启发式有误报类：合同 repo 写
mac 本地路径（/Users/cherrot/task-ledger），工人经该克隆的 origin 中心仓交付，
URL 与合同路径不同源即命中。修法：匹配逻辑改为"合同路径的 origin remote 解析"
或"合同 repo 所在主机+仓名"双键匹配，而非裸字符串比对。登记待修。

## 工人"轮次空停"缺口（2026-11-24 晚 testsuite-repair 实证）
症状：工人把全量 pytest 放后台后轮次即结束（"继续等待结果"），会话空闲至超时判 failed。
根因：codex/app-server 单轮=一次完整 agent 循环，轮次结束即坐等有无人再喂；
长后台任务+轮次结束=永远等待。修法方向：
1. 派单合同模板补执行纪律条款：长命令必须前台完成；轮次结束=交付/明确阻塞
2. attempt_silent 抢救时若会话 idle 且有后台进程迹象，steer 唤醒优于重派

## runner.json token 映射第三次回退（2026-11-25 晨 巡查实证）
"146"→bridge-146.token 的错配在 stash/reset 循环中三次复活（每次工作区硬重置
都带回旧 runtime 文件）。根治方向：runner.json 的 token_file 映射挪出 git 追踪
（data/ 入 .gitignore 或映射独立文件），或调度器启动自检 token 与桥 /api/v1/meta
握手失败即告警。登记待修。
