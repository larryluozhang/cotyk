# kimi-bridge-unify 插队增补（2026-11-25 凌晨实证）
现象：unify 段一（列表扫描）装载后，9102 列表提前出现 native 会话，但打开空壳/
prompts 超时——"能列不能聊"中间态。三因叠加：
1. client-retire 段（打开通道）未做
2. mac 9102 桥 venv=py3.11，SDK 要求>=3.12 → import 失败自动回落 ACP
   （复原机制当时设计为兜底，此处成为主因）
3. 活跃 native 会话（:58627 占用中）在 9102 侧无锁检测，点开即造空壳
修法（并入 client-retire 段或独立小单）：
a. mac 桥装 py3.12 venv + 官方 SDK（钉 ed4be6b），SDK 适配器真正激活
b. native 会话 prompts 走 SDK resume 接通；活跃锁检测：会话被 :58627 占用时
   9102 侧明确提示"会话在 Native 活跃中"而非建空壳
c. app 打开通道改造照原计划
