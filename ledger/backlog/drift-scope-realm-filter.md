# DRIFT-SCOPE-01：config_drift 检测对非 default realm 应按可见桥集过滤

登记：2026-12-06（owner 拍板立项）｜优先级：中｜类型：bug（噪音卡）
依赖：无｜建议后端：任意（task-ledger 服务端）

## 现象

family realm 的待处理区反复出现 config_drift 卡（2026-12-06 实测 7 张）：

- `bridge_missing_in_runner` ×5：146:claude / 146:codex / beelink:kimi /
  mac:claude / mac:kimi「在 resource_registry valid_pairs 但不在
  runner.json bridges」
- `derived_not_managed` / `derived_registry_stale` ×2

这些桥**本就不归 family realm 管**（family 可见桥 = x1:claude / x1:kimi /
mac:codex，经 bridge_registry + bridge_realm_grants 共享），对 family 是
纯噪音。owner 在 mi-9 上看到「待处理(6)」误以为 realm 串扰复发。
当日已手工 SQL resolve，一个调度周期后未复发（检测器疑似只在状态变化
时开卡），但根因未除：default realm 侧新增/摘除桥时 family 还会被误伤。

## 根因

`ledger/config_reconcile.py` 的 `bridge_missing_in_runner` 检查
（reconcile()，:307 起）拿**全局** `resource_registry.json` 的
valid_pairs 直接对比**本 realm** runner.json 的 bridges，没有按
「本 realm 可见桥集」过滤。该检查在 default realm 语义正确（全局
注册表就该全在 runner 里），套到非 default realm 必然批量误报。

同理 `derived_registry_stale`（resource_registry.json 与 Registry
不一致）对非 default realm 也应只比对本 realm 可见子集。

## 方案

reconcile() 增加 realm 可见桥集过滤：

1. 从本 realm 库 `bridge_registry`（+ `bridge_realm_grants` 共享行）
   取可见 bridge_id 集合（复用 `bridge_registry.bridges_for_realm`，
   与 bridge-proxy 可见性同一事实源）；
2. `bridge_missing_in_runner` / `derived_registry_stale` 的 valid_pairs
   先按可见集过滤再对比；default realm 可见集=全量，行为不变；
3. realm 库无 bridge_registry 行（未接桥的新 realm）→ 跳过这两项检查
   （无可比对象，不报）。

## 验证

- 单测：构造 family 库（可见 3 桥）+ 全局 registry 含 10 桥 →
  只对可见集内的缺失开卡，可见集外零卡；
- 实测：146 family 调度器跑一轮，config_drift_cards 无新增
  bridge_missing_in_runner（146:claude 等不在 family 可见集）；
- 回归：default realm 的漂移检测行为不变（现有
  tests/test_config_reconcile*.py 全绿）。
