# claude-bridge 交接单（2026-10-16 版）

> 本单是**当前运行态**的交接，原始设计见 `claude-bridge-design.md`（2026-09-10，M1-M4 实施记录）。本单只写"现在是什么、怎么运维、有哪些坑已修、怎么验证、接下来做什么"。

## 1. 这是什么

给 kimi-mobile 三端 app（Android/iOS/macOS/Windows）提供 kimi-web 协议子集，让它们直接驱动本机的 **Claude Code** 和 **Codex CLI**：

| 服务 | 端口 | 后端 | 实现 |
|---|---|---|---|
| claude-bridge | 9100 | Claude CLI（VS Code 扩展内嵌二进制，按目录取最新） | Python 3.11 + FastAPI + uvicorn，每活跃会话一个 claude 长驻进程（stream-json 双向） |
| codex-bridge | 9101 | `codex app-server` JSON-RPC | 纯协议翻译层（约 claude-bridge 的 1/3 厚度） |

- 代码：`~/kimi-mobile-app/bridge/`（Python 包 `bridge/` + `tests/`）
- 私有仓：`ssh://larry@100.111.255.71/~/git-repos/kimi-mobile-android.git`（bridge 目录随 Android 仓走，**不进 OSS 开源仓**）
- 启动：`cd ~/kimi-mobile-app/bridge && nohup .venv/bin/uvicorn bridge.main:app --host 0.0.0.0 --port 9100 > /tmp/bridge-9100.log 2>&1 &`（9101 同理）
- 凭证：Bearer token 在 `~/.claude-bridge/token`（两个服务共用）；调试用法 `TOKEN=$(cat ~/.claude-bridge/token); curl -H "Authorization: Bearer $TOKEN" ...`（token 不进对话/文档/公仓）

## 2. 运维

- **进程识别**：`lsof -ti :9100` 取 PID 再 kill（ps 里多个 uvicorn 别杀错）。重启同 1 节命令。bridge **无自启动**（Mac 重启后需手动拉起，见 §7 待办）
- **日志**：`/tmp/bridge-9100.log`、`/tmp/bridge-9101.log`（nohup 重定向）。CLI stderr 自 2026-10-14 起也落这里（`[claude-stderr <sid前8位>]`）
- **会话元数据**：`~/.claude-bridge/sessions/<session_id>.json`（title/model/plan_mode/permission_mode/cwd/workspace_id/archived）
- **Claude 会话本体**：`~/.claude/projects/<cwd slug>/<session_id>.jsonl`（user/assistant 行带 cwd 字段，cwd 缺失时用它补全，**不要用 slug 反解**——带 `-` 的路径会解错）
- **codex 会话本体**：`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`

## 3. 关键语义映射（当前生效）

权限模式（app 统一用 kimi 词表 manual/yolo/auto，bridge 翻译）：

| app 值 | Claude CLI（≥2.1.111） | Claude CLI（更老） | Codex approvalPolicy |
|---|---|---|---|
| manual | default（manual 别名） | default | on-request |
| yolo | **auto**（分类器审核常规操作） | acceptEdits | on-failure |
| auto | bypassPermissions | bypassPermissions | never |

- **plan_mode 优先级高于 permission_mode**（用户 2026-10-15 拍板维持"计划优先"）：`plan_mode=true` 时 spawn 用 `--permission-mode plan`，完全放权被压住属预期；app 侧会加联动提示（0.7.7 候选①）
- **热切换**：`ensure_proc` 记录 `_proc_config=(model, permission_mode, plan_mode)`，配置不同则 stop + 以新配置重建（`--resume` 接历史）——切换模式下一条消息即生效，不用重开会话
- codex 侧无需重建：approvalPolicy 随 TurnStart 逐轮下发
- **历史 REST 是最新在前**（`items[0]` 为最新，不是 `items[-1]`）
- CLI 二进制：默认取 `~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude` 最新目录，可被 `CLAUDE_BIN` 环境变量覆盖。**VS Code 扩展会自己起 claude 进程**（参数带 `--max-thinking-tokens`/`--no-chrome`/`--replay-user-messages`），别和 bridge 的混淆；bridge 进程签名是 `-p` + `--session-id`/`--resume`

## 4. 已修复的坑（时间倒序）

| 时间 | 问题 | 根因与修法 | 验证 |
|---|---|---|---|
| 2026-10-14 | 老会话（磁盘建档）发消息消失 | meta cwd 为空 → 兜底家目录 → CLI --resume 只在当前项目目录找会话 → 进程秒退且 stderr 被 DEVNULL 吞掉。修：jsonl 记录读真实 cwd 并持久化；stderr 接管落日志；busy 时进程退出广播 failed 帧 | 用户真实会话 PONG4 落地（`154f059`） |
| 2026-10-08 | 选"完全放权"仍每步确认 | 进程存活时 `ensure_proc` 直接 return，模式切换被吞。修：配置变化即重建进程（热切换） | yolo spawn 出 auto、切 auto 后重建为 bypassPermissions（`8410f35`） |
| 2026-10-08 | auto/yolo 映射方向反了（9/17 修复版） | auto=Never Ask 最放权却映到 acceptEdits/on-failure。修：auto→bypassPermissions/never，yolo→acceptEdits/on-failure（后续 10/16 起 yolo 升级映原生 auto） | import 断言+代码路径（`09e76af` 起） |
| 2026-09-10 前后 | 会话 id 对不上、审批不出 control_request、undo/fork 失败 | `--session-id` 钉 id、`--permission-prompt-tool stdio`、undo/fork 前先停进程 | bridge/tests/m2-m4 e2e |

## 5. 已知边界（别再踩）

- CLI 由 VS Code 扩展**自动升级**（当前 2.1.195），行为可能变：--resume 的搜索范围收紧过（"No conversation found"）、auto 分类器是 2.1.111 新增（老版本没有，需回退映射）
- bridge 的 REST 会话列表有 `pending_interaction` 字段（2026-10-14 加，支撑客户端角标）；kimi 原生服务端列表也带同名字段
- codex 的**沙箱轴**（read-only/workspace-write/danger-full-access）bridge 未暴露，app 端也未做控件（0.7.x 已声明缺口）
- bridge 没有幂等自启动，Mac 重启后 9100/9101 不会自己回来

## 6. 怎么验证（改完必做）

```bash
TOKEN=$(cat ~/.claude-bridge/token)
curl -sS http://127.0.0.1:9100/api/v1/healthz                       # 200
SID=$(curl -sS -X POST http://127.0.0.1:9100/api/v1/sessions \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"title":"smoke","metadata":{"cwd":"/tmp"},"agent_config":{"permission_mode":"yolo"}}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["id"])')
curl -sS -X POST http://127.0.0.1:9100/api/v1/sessions/$SID/prompts \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"content":[{"type":"text","text":"只回复 PONG"}],"permission_mode":"yolo"}'
ps aux | grep $SID | grep -v grep | grep -o '\-\-permission-mode [a-zA-Z]*'   # 期望 auto
# 切 auto 后再发一条，进程应重建且参数为 bypassPermissions
# 测试会话记得 :abort + :archive 清理
```

- 历史落地检查：`GET /sessions/$SID/messages` 看 `items[0]`（最新在前）
- 崩溃/异常检查：`tail -50 /tmp/bridge-9100.log`（含 claude-stderr）

## 7. 待办与建议

1. bridge 自启动（launchd plist，两服务两个 label，参照 com.cherrot.kimi-web 的 plist 写法）
2. bridge 开源化的准备（脱敏、去掉内部路径与 IP、文档英文化）
3. codex 沙箱轴暴露 + app 端专属控件
4. 权限/计划模式联动提示（0.7.7 候选①）：选"完全放权"时若计划模式开着，提示是否一起关
5. 会话级"失败帧"文案统一（进程异常退出 vs abort 取消，app 端展示区分）

---

*交接人备注：本单内容均已实测验证过（日期见各条）。接手请先跑 §6 的 smoke，再动代码。*
