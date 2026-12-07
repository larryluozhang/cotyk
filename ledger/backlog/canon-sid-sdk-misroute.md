# CANON-SID-01：桥重启后裸 id SDK 会话被误判 native——转发原生 50202

登记：2026-12-07（agent-288 排查 LLM-not-set 时发现，owner 会话 85363469 实证）｜优先级：高｜类型：bug
依赖：无｜建议后端：codex/mac（cotyk-bridge 仓）

## 现象
桥重启后内存 registry 清空，`_canon_sid`（api_sessions.py:63-80）把裸 id
的 SDK 会话（bridge_owned，如 85363469-…）转成 session_ 前缀，随后
`_route_native_prompt` 的 `_origin_of` 兜底误判为 native → 转发原生服务
→ 原生回「session does not exist」（50202）。重启后到 registry 重新学到
该 id 之前的窗口内，SDK 会话发消息必败。

## 根因
_canon_sid 的 id 归一化假设「裸 id = 待补前缀的 native 会话」，未区分
bridge_owned SDK 会话（其正典 id 就是裸 id）。origin 判定在 registry
缺失时兜底 native，方向性错误：宁可判 bridge（走 SDK）失败可重试，
不可判 native 转发必败。

## 方案
1. _canon_sid 转换前先查 session_meta（~/.kimi-bridge/sessions/<id>.json
   落盘存在且 origin=bridge_owned → 保持裸 id 不转换）；
2. _origin_of 兜底顺序：registry → session_meta 落盘 → 才允许 native 兜底；
3. 单测：重启后（空 registry）对 bridge_owned 裸 id 会话发 prompt 走
   SDK 路径不转 native；native 会话（session_ 前缀/落盘 native）行为不变。

## 验证
- 新增单测 + 重启 9102 后实测 85363469 发消息走 SDK 正常；
- 既有 native 路由测试（test_kimi_native_proxy 等）全绿。
