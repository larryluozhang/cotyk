ChatGPT 说：
COTYK Bridge 独立化：Q1–Q3 架构评审与 RFC 定稿建议

先给出总裁决：支持提前拆桥，而且我建议最终独立成仓库 cotyk-bridge。但必须把代码仓库拆分与运行中的桥迁移严格分开。

你们现在的桥已经不是 App 的配套后端了。

从实际职责看，它已经拥有一套相对独立的服务端产品边界：

多 CLI 执行节点及 ACP 会话管理。

多主机服务发现和联邦注册。

设备配对、Ed25519 身份认证和 ACL。

grants 与 Host-Origin 安全控制。

Session Lifecycle、Reconciler。

合同 Preflight、Worktree 生命周期。

Turn Watchdog、审计和安全控制。

更重要的是，它已经承载了执行节点的本地身份、运行状态和安全边界。

因此，继续把它放在 Android App 仓库里，不只是代码组织不理想，而是产品边界、发布边界、构建边界和运行时所有权四者不一致。

我建议本轮冻结以下决策：

最终仓库策略

推荐

kimi-mobile-app 中的 bridge 经过 git-filter-repo 提取历史，正式建立独立 cotyk-bridge 仓库。

版本策略

Android / iOS / Desktop / Web 保持客户端统一 release train；Bridge 独立 SemVer。

契约策略

Bridge OpenAPI v1 成为服务端 API 的规范契约，客户端分别声明兼容范围。

迁移策略

独立构建 → 新目录并行安装 → 非关键桥逐台迁移 → mac 9102 最后迁移。

运行状态

session meta、token、设备配对身份和现有 worktree 均原地保留，不做数据迁移。

但 Q2 有一个特殊约束，必须凌驾于普通发布流程之上：

9102 不只是一个执行节点，它还是当前系统的运行中思维载体。不能为了完成技术迁移而杀死它。

本轮 RFC 的核心就是在不丢失这颗运行中“大脑”的前提下完成拆仓和逐台切换。

Q1. 时机与拆法：现在拆，还是再等一轮？
1.1 三种方案的比较

方案

	

优点

	

缺点

	

我的判断




一次性全拆

	

仓库边界马上清晰

	

构建、部署、接口、运行状态同时变化

	

不采用




渐进拆分

	

能独立验证每一层，风险可控

	

需要一个短暂的双仓库过渡期

	

采用




永久 Monorepo + 强边界

	

共用依赖、契约测试方便

	

继续承担当前发版耦合，权限与发布责任不清

	

不作为最终形态

我对渐进方案的理解，不是先拆一部分代码，再继续混合开发。

而是分离四个维度：

先冻结 Bridge API 和运行时责任。

让 Bridge 独立构建、独立测试、独立生成制品。

抽出历史并建立独立仓库。

最后按机器迁移部署，不碰运行中的状态目录。

这样有一个重要好处：

仓库分离的工作可以在桥仍然使用旧代码运行时完成。

也就是说，代码仓库拆分本身不要求重启任何 Bridge。

1.2 为什么不建议永久 Monorepo？

你们现在已经出现四个可验证的问题：

Bridge 热修复必须走 App 仓库。

Android、iOS、Desktop 的版本纪律反过来约束 Bridge。

构建基线事故，说明仓库历史与服务端发布基线缺乏独立治理。

分发时整个 App 仓被当成 Bridge 的安装来源。

这些问题并非加强目录边界就能根治。

例如，假设仍然保持：

纯文本
kimi-mobile-app/
  android/
  shared/
  bridge/

即使设置 CODEOWNERS、目录独立 CI、独立 Tag，依然需要处理：

共享根目录依赖。

应用级构建脚本。

混合版本标签。

桥修复被客户端 release train 约束。

独立制品如何脱离 App 仓库分发。

Monorepo 的强边界适合代码之间仍然存在紧密协同开发和统一发布生命周期的情况。

但你们的 Bridge 已经是独立部署、独立配置、独立运行、独立治理的执行节点。

所以 Monorepo 可以作为拆分期间的过渡工作区，不应该成为最终产品结构。

1.3 独立仓库命名

我建议：

cotyk-bridge

COTYK Host Execution Service

多主机、多 CLI 的 Agent 执行与会话控制服务。

建议仓库边界

所有 FastAPI 服务端代码

CLI adapters / ACP

联邦注册、认证、授权和审计

Session Lifecycle / Reconciler

Contract Preflight

Worktree 管理

Watchdog

Host-side installer / service definitions

Bridge API 契约和测试

不应放进去：

Android UI。

iOS UI。

Desktop UI。

客户端设备交互界面。

App 的产品级业务展示逻辑。

Task Ledger 的调度和任务状态机。

尤其是 Task Ledger：

它在 deck 上负责系统级任务编排；Bridge 在各主机负责执行和会话管理。

两者应该是通过稳定 API 协作的两个独立服务，而不是因为拆仓就进一步合并或互相嵌入。

1.4 是否使用 git-filter-repo 保留历史？

赞成，应该保留历史，不要直接新建空仓复制当前目录。

这样能保留：

Bridge 安全机制演进。

FIX-10、FIX-12、FIX-17、FIX-19、FIX-20b 的实现历史。

Bridge 的故障修复记录。

对关键历史版本的追溯能力。

不过要注意：git-filter-repo 是历史重写工具，提取后的 commit SHA 通常会发生变化。不要假设旧仓库中的 SHA 能直接作为新仓库中的 SHA 使用。官方文档还建议在新鲜克隆中操作，并说明了 commit map、ref map 的用途。
GitHub
+2

推荐提取方法

先不要执行过滤。

先在原仓库做一次依赖闭包检查：

Bash
cd kimi-mobile-app

git ls-files bridge/

然后扫描 Bridge 对根目录文件的依赖：

纯文本
pyproject.toml
requirements*.txt
config/
scripts/
shared/
proto/

确认哪些真正属于服务端构建依赖。

我的建议是：

先把独立构建配置整理进 bridge 子目录，再抽历史。

理想情况下：

纯文本
kimi-mobile-app/
  bridge/
    pyproject.toml
    requirements.lock
    src/
    tests/
    config/
    scripts/
    api/

然后在新鲜克隆中提取：

Bash
git clone --no-local \
  /path/to/kimi-mobile-app \
  /tmp/cotyk-bridge-extraction

cd /tmp/cotyk-bridge-extraction

git filter-repo \
  --path bridge/ \
  --path-rename bridge/:

如果构建依赖还有其他必要目录，则把这些路径一并纳入过滤，并在提取后检查它们是否应继续保持独立，避免把整个 App 仓库的根目录一起抽进去。

在正式提取前，先运行：

Bash
git filter-repo --analyze

提取后检查：

Bash
git log --all --oneline --decorate

git ls-tree HEAD

git fsck --full

同时核对：

FIX-10、FIX-12、FIX-17、FIX-19、FIX-20b 对应提交是否保留。

各历史版本的 Bridge 代码是否完整。

旧有文件重命名是否正确。

新仓库是否包含所有运行时依赖。

各 branch / tag 是否符合保留策略。

还必须保存：

纯文本
.git/filter-repo/commit-map
.git/filter-repo/ref-map

以及新旧 SHA 对照表。

一条重要纪律

新仓库建立后：

不修改原 App 仓库的历史。

不对现有仓库 force-push 重写。

不要求现有 App 开发者重新克隆。

原仓库中的 bridge 目录进入冻结状态。

以后 Bridge 的唯一开发来源是 cotyk-bridge。

这是两个不同仓库之间的代码所有权转移，不是对原 monorepo 做破坏性重写。

1.5 版本策略：你的折中方案，我基本赞成

你的方案：

客户端矩阵继续统一跳版本。

Bridge 独立 SemVer，从 1.0.0 开始。

latest.json 增加 bridge 段。

独立更新通道。

远期实现 Bridge 自更新。

我赞成这个方向，但建议明确三个不同的版本维度。

维度

	

作用

	

示例




Client Release Train

	

客户端矩阵统一代际

	

1.1.5




Bridge Service Version

	

桥自身的代码与制品版本

	

1.0.0




Bridge API Contract Version

	

HTTP API 兼容性版本

	

v1

这三者绝不能强行统一。

SemVer 的核心就是让每个有明确公共 API 的独立产品按照兼容性变化决定 major / minor / patch。
GitHub
+1

因此：

纯文本
Android 1.1.5
iOS     1.1.5
Desktop 1.1.5
Bridge  2.0.0

并不混乱。

只要客户端的 Bridge 兼容范围明确，它们就是两个独立的产品发布节奏。

真正会造成混乱的是：

纯文本
App 1.1.5
Bridge 2.0.0
但不知道彼此是否兼容
我建议的 latest.json

不要只把一个 bridge.version 字段塞进去。

应该把客户端发行矩阵和 Bridge 更新轨道明确分开：

JSON
{
  "schema_version": 2,

  "client_release": {
    "train": "1.1.5",
    "android": "1.1.5",
    "ios": "1.1.5",
    "desktop": "1.1.5",
    "web": "1.1.5"
  },

  "bridge": {
    "stable": {
      "version": "1.0.0",
      "api_compat": ["v1"],
      "minimum_client": "1.1.0",
      "release_manifest": "...",
      "artifact": "..."
    },

    "canary": {
      "version": "1.1.0-rc.1",
      "api_compat": ["v1"],
      "artifact": "..."
    }
  }
}

这里的 minimum_client 只适用于确实由客户端启动或配合管理的 Bridge。纯宿主机执行节点不应仅因客户端版本变化就被强制升级。

另外建议加上：

纯文本
bridge_channel:
    stable
    canary
    pinned

生产节点默认 stable；deck 的注册表和关键控制节点可以先 pinned，避免未经验证地自动升级。

Bridge 是否从 1.0.0 开始？

我认可，但有前提：

v1 API 契约已经冻结。

Bridge 能独立构建。

制品能独立安装。

有最小可用的 host-side upgrade / rollback 机制。

有版本兼容测试。

满足这些条件，独立仓库的 1.0.0 就是一个合理的产品基线。

不要因为原来 App 是 1.1.4，就让 Bridge 从 1.1.5 开始。

Bridge 自更新

建议远期做，但 v1.0 不把它列为迁移必需。

原因是 Bridge 本身管理 CLI worker、会话、授权和网络入口。自更新器如果直接由运行中的 Bridge 覆盖自身代码，故障时可能失去管理和恢复能力。

远期设计应该是：

纯文本
Bridge Control API
      ↓
Signed Update Manifest
      ↓
External Host Updater
      ↓
Verify Artifact
      ↓
Stage New Release
      ↓
Drain / Maintenance Window
      ↓
Switch + Restart
      ↓
Health Check
      ↓
Rollback if needed

更新器应独立于被更新的 Bridge 进程。

1.6 API 契约治理：OpenAPI 是唯一的公共接口规范

这一项我认为应该作为抽仓的前置任务，而不是拆仓完成后再补。

你提到：

openapi.yaml 单一事实源。

我赞成，但要明确一个问题：FastAPI 本身可以根据路由和类型定义自动生成 OpenAPI。若同时手工维护 YAML，却没有同步检查，就会形成两个事实源。FastAPI 的 .openapi() 和 /openapi.json 正是默认生成机制。
GitHub
+1

因此我推荐：

OpenAPI YAML 是规范契约；FastAPI 实现必须通过 CI 证明符合契约。

目录：

纯文本
cotyk-bridge/
  api/
    openapi/
      v1/
        openapi.yaml
        CHANGELOG.md
        compatibility.yaml

  src/
    cotyk_bridge/
      api/
      adapters/
      federation/
      sessions/
      worktree/
      security/

  tests/
    contract/
      test_openapi_conformance.py
      test_backward_compatibility.py
      test_client_compatibility.py
A. 版本要分开
YAML
openapi: 3.1.0

info:
  title: COTYK Bridge API
  version: 1.0.0

x-cotyk-api-major: v1

这里：

openapi 是 OpenAPI 规范版本。

info.version 是该 API 契约发布版本。

x-cotyk-api-major 是接口兼容主版本。

不要把这三个版本与 Bridge Service SemVer 混为一谈。

当前 OpenAPI 规范已发展到 3.2.1，但是否采用 3.2.x，应以 Android、Swift、桌面客户端及 CI 所使用的工具链支持情况为准。初始可以锁定 3.1.x，避免因为规范升级给拆仓增加额外工作。
OpenAPI Initiative Publications
+1

B. 明确 API 兼容规则

我建议冻结以下规则：

变更

	

v1 内允许？

	

处理




新增 endpoint

	

是

	

Minor




新增可选 request 字段

	

是

	

Minor




新增可选 response 字段

	

是，客户端须忽略未知字段

	

Minor




修复错误响应或实现 bug

	

是

	

Patch




删除 endpoint

	

否

	

v2




改 endpoint 路径或 HTTP method

	

否

	

v2




改字段类型或含义

	

否

	

v2




新增必填 request 字段

	

否

	

v2




修改鉴权、ACL 语义

	

原则上否

	

v2 或显式迁移




改变 Session Lifecycle 状态语义

	

否

	

v2




修改错误码语义

	

否

	

v2

一个容易忽视的问题：枚举值新增也可能破坏客户端的穷举 switch。因此不应默认认为新增 enum 成员永远向后兼容。

客户端应遵循：

忽略未知 response 字段。

对未知状态值采取安全的 unknown 处理。

对无法理解的权限或安全状态 fail closed。

不把未知错误码当作成功。

C. CI 必须实现四项门禁
纯文本
1. OpenAPI Schema Lint
   YAML 规范和结构验证

2. Runtime Schema Drift
   FastAPI 当前实现与规范 YAML 对比

3. Breaking Change Detection
   与上一个 stable API 版本对比

4. Consumer Contract Tests
   task-ledger / Android / Desktop / iOS 客户端兼容测试

其中第 2 项尤其关键。

每次代码修改后，CI 导出运行时 OpenAPI：

Bash
python scripts/export_openapi.py \
  > /tmp/runtime-openapi.json

再进行语义归一化比较：

Bash
python scripts/compare_openapi.py \
  api/openapi/v1/openapi.yaml \
  /tmp/runtime-openapi.json

不一致失败。

另外，latest.json 不是 API 契约，也不是 API 文档，不能代替 OpenAPI。

D. 不要把所有通信协议都塞入 OpenAPI

桥内部还有其他契约：

契约

	

管理方式




FastAPI HTTP API

	

OpenAPI




ACP 交互协议

	

ACP adapter + conformance tests




CLI rollout/session 数据

	

Adapter schema + fixture tests




runner.json

	

JSON Schema + config_version




session meta

	

schema_version + migration tests




Bridge registry 消息

	

独立事件/消息 Schema

这些协议未来也可能独立演进。

尤其是 session meta：拆仓不能因为目录移动而顺手改变它的 schema。

Q1 最终冻结：渐进拆仓，使用 git-filter-repo 保留历史；Bridge 独立 SemVer 1.0.0；客户端统一 release train 保持不变；OpenAPI v1 是公共 HTTP 契约的唯一规范。

Q2. 迁移期编排连续性：不打断正在运行的 9102

这是本轮真正的手术难点。

先把你列出的四项约束逐项作出裁决。

现状 / 约束

	

我的决定




不能中断 mac 9102 主控对话

	

完全接受，9102 最后迁移




桥重启会杀掉该桥工人会话

	

按确定事实处理，不依赖乐观假设




BridgeClient / 合同 / runner.json 使用 host:backend 路由

	

路由契约不改变，原则上无须修改




session meta / token / 配对数据在主机文件系统

	

原地保留，禁止迁移数据或重建身份

首先要明确一个重要区别：

拆仓不等于迁移运行中的 Bridge 进程。

这是本次手术可以安全进行的基础。

2.1 把操作拆成两个完全不同的工程

手术 A：代码仓库独立化

旧 Bridge 进程继续运行。

在另一个目录完成 cotyk-bridge 克隆、构建、测试、制品准备。

不需要重启服务

完成独立构建验收后

手术 B：逐台运行时切换

旧服务排空 → 停止 → 新制品启动 → 健康检查 → 恢复接流量。

需要逐节点受控重启

这两项工程之间不要求紧密同步。

因此：

你可以今天完成 Bridge 仓库独立化。

可以完成独立 CI。

可以打出 Bridge 1.0.0。

可以让 146 的部分执行节点切换到新制品。

同时保持 9102 完全不动。

这不是迁移失败，而是有意识地保留一个仍然正常工作的旧版本执行节点。

2.2 抽仓以后，BridgeClient / runner.json 要不要改？

我的判断：

逻辑上不改，部署引用上可能要改。

具体区分：

项目

	

是否修改

	

原因




BridgeClient host:backend 路由

	

不改

	

服务地址与仓库来源无关




task-ledger 合同

	

不改

	

repo、prompt、allowed_paths 等合同语义不变




现有路由别名

	

不改

	

不引入路由迁移变量




runner.json 的 host/port/backend

	

不改

	

物理执行地址不变




runner.json 的 source path / launcher path

	

必要时改

	

旧目录变为新 release 目录




BridgeClient API payload

	

不改

	

维持 API v1




Bridge 服务进程启动路径

	

改

	

改为独立仓库制品




服务的数据目录和身份路径

	

不改

	

保留历史绑定和身份

我建议对 runner.json 做一个简单分类：

JSON
{
  "host_id": "mac",
  "backend": "kimi",
  "endpoint": "http://127.0.0.1:9102",
  "protocol": "http",
  "bridge_service": "cotyk-bridge"
}

实际字段名称以你们现有 schema 为准。

如果只是 host、backend、端口、路由，不碰。

如果里面有：

纯文本
/Users/.../kimi-mobile-app/bridge/main.py

这种代码位置，则只改启动器或服务部署配置，不改 host:backend 身份。

建议未来把：

纯文本
runner.json

中的运行时路由配置与：

纯文本
bridge-deployment.json

中的安装路径、版本和 release 目录分开。

但不要为这次拆仓立刻全面重构 runner.json。先维持 schema v1，通过安装脚本适配新路径。

2.3 session meta / token / pairing 数据怎么办？

你的判断正确：全部原地不动。

明确列出：

Session meta。

Task Session Binding。

CLI 原始 session / rollout。

Device pairing 数据。

Ed25519 私钥、公钥及身份指纹。

One-time QR / 配对状态。

ACL / grants 持久化状态。

Host identity。

registry identity。

tokens。

worktree 目录及 .git 指针。

本机配置和服务端审计状态。

这里还有一个经常在拆仓时被忽略的风险：

Bridge 新版本可能因为默认 HOME、WorkingDirectory 或相对路径变化，自动创建一套新的 session store，造成旧 Session 看似全部消失。

所以：

新旧版本必须共用完全相同的绝对数据目录和服务身份，但不得同时以生产模式写入这些目录。

准备时可以读取、校验、只读备份；切换时只有一个生产 Bridge 进程拥有写权限。

建议给每个实例记录：

JSON
{
  "host_id": "mac",
  "instance_id": "mac-kimi-9102",
  "service_version": "1.0.0",
  "code_root": "/opt/cotyk-bridge/current",

  "data_root": "/existing/bridge/data",
  "identity_root": "/existing/bridge/identity",
  "session_store": "/existing/cli/session-store",

  "port": 9102
}

注意：这只是部署 manifest 的设计示例。不要为了匹配它而改变你们已经运行的实际数据目录。

2.4 迁移拓扑：一台机器、一个进程、一个写入者

我建议采用：

纯文本
旧 app repo checkout
       │
       │ 继续服务
       ▼
旧 Bridge Process
       │
       │ 逐台进入维护窗口
       ▼
停止旧 Bridge + 全部子进程
       │
       ▼
新 cotyk-bridge release
       │
       │ 使用原身份、原配置、原数据目录
       ▼
新 Bridge Process
       │
       ▼
同样的 host:backend endpoint

不建议生产环境同时启动：

纯文本
old bridge :9102
new bridge :19102

并让它们共同读取和写入真实的 session meta、token、配对数据库。

因为这样容易造成：

Reconciler 双重处理。

Turn Watchdog 双重监视。

Token 状态竞争。

Session Lifecycle 双重控制。

Pairing / grant 状态写冲突。

可以用独立测试 HOME 和测试身份在不同端口做 Canary，但不能将其当作生产双主。

迁移顺序

我建议采用以下顺序：

推荐逐节点迁移顺序

146：低流量 Bridge A

先迁移最容易排空、生产依赖最少的那个实例。

这是第一轮真正的生产 Canary。

146：Bridge B

在 A 稳定后，再迁移第二个实例。

验证同一主机双座位、独立端口、配对和数据目录互不干扰。

mac：9100

确认没有正在运行的工人会话后迁移。

mac：9101

同样进行独立排空和切换。

deck：注册表 9400

迁移联邦注册服务，核验原有节点身份、注册关系和发现能力。

在这之前，让原注册表继续提供服务。

mac：9102

最后迁移主控会话所在的 Bridge。

必须额外通过 ACP Session Checkpoint / Resume 演练。

上述顺序是建议顺序，不是机械规则。

如果 146 某座位承担了更重要的生产任务，应该按照“当前活跃会话少、可验证恢复、故障影响面小”的原则排序。

有一个要求不变：

9102 永远最后，除非它本身没有运行中的主控对话，并且已通过会话恢复测试。

2.5 单个节点的标准迁移 Runbook

每台 Bridge 都使用同一个 Runbook。

Phase A：Preflight

记录：

纯文本
host_id
instance_id
port
old_service_version
old_code_sha
new_release_sha
active_session_count
active_turn_count
active_worker_count
pending_recovery_count
registered_device_count

检查：

原服务健康。

当前进程对应正确的代码版本。

无未完成的 Bridge 内部任务。

无未处理的 session create request。

无异常 Session Reconciler。

配对 / token / grants 状态已备份。

新制品独立启动测试通过。

新旧 API 契约兼容。

如果此时有正在运行的 worker，直接停止本次迁移，不强行杀掉它们。

Phase B：准备新 release

新版本解压到：

纯文本
/opt/cotyk-bridge/releases/1.0.0+<git-sha>/

旧版本继续留在：

纯文本
/旧/app/repo/bridge/

新版本暂时不启动生产服务。

先在隔离环境验证：

Bash
cotyk-bridge --version

cotyk-bridge check-config

cotyk-bridge check-api-contract

cotyk-bridge check-dependencies

这些命令应在独立仓库开工时纳入 CLI，否则用你们等价的部署检查脚本实现。

Phase C：Drain

例如：

纯文本
accept_new_sessions = false
accept_new_turns = false

但保留：

纯文本
health
session_probe
session_status
admin_drain

等待：

纯文本
active_turn_count == 0
active_worker_count == 0
pending_tool_call_count == 0

所有活动 session 必须处于已持久化、可恢复或者明确完成的状态。

不要使用：

Bash
kill -9

作为正常停机步骤。

但也不能因为进程没有立即结束，就无限等待；超过约定排空时间应取消本次迁移并恢复接流。

Phase D：切换
纯文本
1. 停止旧服务
2. 确认旧进程及其子进程已退出
3. 原子切换 current symlink
4. 使用原配置和原身份启动新服务
5. 检查端口和 Host-Origin
6. 检查 pairing / grants
7. 检查 CLI 注册
8. 检查 session meta
9. 检查 task-ledger BridgeClient
10. 恢复新请求

对于 macOS 的服务管理，使用对应的 LaunchAgent / launchctl 管理方式；不能把 Linux systemd 命令直接套用到 macOS。

Phase E：业务验证

至少检查：

纯文本
health = OK
registry = registered
host_id = unchanged
bridge_id = unchanged
public_key_fingerprint = unchanged
active_session_count = expected
task-ledger routing = success
worktree create = success
contract preflight = success
session resume = success

确认一条真实、低风险任务通过派单和验收以后，该节点才标记为迁移完成。

2.6 特别处理 9102：在两轮思考之间切换

这里我必须把一个风险说清楚：

“对话已经结束一个 turn”不等于“Kimi CLI 进程可以无损重启”。

Bridge 重启会杀死 worker sessions，这已经是你们的实证。因此，不能假定只要等待 ACP 会话进入 idle，就能自动恢复原来的对话。

要分两种情形。

情形 A：已证明 Kimi ACP Session 可以持久化恢复

这是理想方案。

在迁移前，先进行一次专用 Canary 演练。

9102 Resume Canary

在隔离 HOME、隔离 session store 中，启动 Kimi ACP Session。

发送一个唯一标记，例如 COTYK_RESUME_TEST_20261119_A7F2。

完成一轮对话，记录外部 session_id、binding_id 和最后一条消息。
正常停止 Canary Bridge，确认 Kimi 子进程已经退出。
从独立 cotyk-bridge release 启动新进程，使用相同的测试 session store。
使用原 session_id 重新建立 ACP 会话。
发送第二轮问题，验证它能够识别第一轮的唯一标记和对话内容。
七项通过才允许考虑生产迁移

不仅要检查 session_id 一致，还要检查：

transcript 连续。

历史工具调用结果没有丢失或重复。

当前 model / backend 没有意外改变。

session_meta 原有归属仍然有效。

没有重建另一个 generation。

Reconciler 没有把原会话判断为僵尸。

实际 9102 切换步骤

迁移当天必须使用独立于 9102 的外部管理入口，例如 SSH。不能让被迁移的 9102 自己负责执行自己的迁移。

T-1：准备

将新版本提前安装，不启动生产服务。

记录：

纯文本
old_version
new_version
session_id
binding_id
generation
host_id
bridge_id
session_store
last_message_id

准备好旧版本启动命令及其配置。

T0：当前主控完成一轮工作

让当前主控在正常响应结束后写入一份持久化 handoff artifact：

JSON
{
  "handoff_version": 1,
  "host_id": "mac",
  "instance_id": "mac-kimi-9102",

  "session_id": "...",
  "binding_id": "...",
  "generation": 1,

  "last_completed_turn_id": "...",
  "last_message_id": "...",

  "pending_tool_calls": 0,
  "pending_child_sessions": 0,

  "conversation_checkpoint": "...",
  "session_store_path": "..."
}

这个 handoff 不是替代原 transcript，而是给迁移过程提供明确的恢复锚点。

T1：冻结 9102

纯文本
accept_new_turns = false

确认：

纯文本
active_turn = 0
pending_tool_calls = 0
active_child_workers = 0

完成 session store flush。

T2：切换

停止旧 Bridge。

确认旧 Bridge 的所有 worker 进程退出。

原子切换代码版本。

启动新 Bridge。

使用同一个 session ID、binding ID 和 session store 恢复 ACP 会话。

T3：恢复验证

第一条恢复指令不是新任务，而是校验：

读取原对话历史。

识别上一轮的 checkpoint。

确认当前合同和调度状态。

确认 host / backend 路由。

确认 session ID 没有变化。

验证成功后再恢复用户输入。

情形 B：Canary 证明无法无损恢复

这是必须提前接受的另一种可能性。

如果 Kimi ACP 的对话连续性依赖 Bridge 内存或无法从已有 session store 重新建立，则：

不要迁移 9102。

完成：

仓库独立化。

Bridge 1.0.0 发布。

146 两座迁移。

mac 9100、9101 迁移。

deck registry 迁移。

9102 保持旧版本服务，直到当前主控对话自然结束，或者找到经过验证的完整状态转移机制。

必要时将它标记为：

纯文本
instance_id = mac-kimi-9102
deployment_channel = pinned-legacy
migration_status = deferred

这不是永久技术债，只是为正在运行的任务保留一个明确的生命周期边界。

不能为了让所有节点版本一致，而牺牲主控会话连续性。

9102 迁移失败时怎样回滚？

先区分代码回滚和会话回滚：

代码可以恢复到旧 release。

进程内存无法通过重新启动旧 release 恢复。

如果原 Kimi Session 已有持久化 checkpoint，才有机会恢复对话。

如果没有可恢复状态，必须保留 handoff artifact，明确建立新 Session，而不是假装原 Session 仍然存在。

所以 9102 的 Go / No-Go 必须以前面的 Resume Canary 为先决条件。

2.7 每台机器的回滚方案

统一采用双 release 目录：

纯文本
/opt/cotyk-bridge/
  releases/
    legacy-<old-sha>/
    1.0.0-<new-sha>/

  current -> releases/legacy-<old-sha>

生产迁移时：

纯文本
current = legacy
      ↓
drain
      ↓
stop legacy
      ↓
current = 1.0.0
      ↓
start new
      ↓
health check

失败时：

纯文本
new health failed
      ↓
stop new
      ↓
confirm all new child processes exited
      ↓
current = legacy
      ↓
start legacy
      ↓
verify old API and identity

这里有三个回滚规则：

同一时刻只允许一个生产 Bridge 写入持久化数据。

旧 release 永远保留，直到新 release 运行稳定并完成验收。

不允许把配置回滚、身份重建和数据回滚混成一次操作。

如果新 Bridge 修改了持久化数据格式，导致旧版本不能启动，就会破坏快速回滚能力。

所以这次拆仓明确不做数据格式升级。

2.8 Q2 的五项禁令

这五项建议直接写入 RFC 的硬性约束。

禁令 1：禁止同时重构 API

这次只抽仓、独立构建、独立部署。API path、request/response 语义、认证逻辑不主动改变。

禁令 2：禁止同时迁移数据

Session meta、配对数据库、tokens、grants、worktree、CLI session store 全部原地保留。

禁令 3：禁止改变运行身份

Host ID、Bridge ID、端口、Ed25519 指纹、配对关系、registry identity 保持不变。

禁令 4：禁止生产双主写入

旧、新版本不得同时管理同一实例的 Reconciler、Watchdog、Session Lifecycle 或持久化数据。

禁令 5：禁止大爆炸式迁移

一次只切换一个实例。9102 最后，经过独立会话恢复认证才允许切换。

此外，我建议冻结 Python 运行时、关键依赖版本和 CLI adapter 行为。拆仓时不要顺手升级 FastAPI、ACP、Kimi CLI 或 Claude/Codex 适配器。

Q3. RFC v1.0 定稿骨架

下面这份建议直接作为 RFC-001: Bridge Repository Independence，进入 COTYK 架构决策记录。

我把已经达成的设计写成规范要求，把仍需通过实测才能确定的内容写成验收门槛，避免实施时把假设当成事实。

写作
RFC-001：COTYK Bridge 服务端独立化

状态： Proposed — 待 Owner 批准
目标版本： cotyk-bridge 1.0.0
目标 API： v1
迁移策略： Gradual Extraction + Per-Instance Migration
风险等级： 中高（9102 主控会话为特殊保护对象）

1. 背景与问题

Bridge 最初作为 kimi-mobile-app 的配套服务端，与 Android 客户端同仓、同版本纪律。

目前 Bridge 已演变为独立的多主机 Agent Execution Service，承载：

Claude / Codex / Kimi CLI 执行与 ACP。

Host-Origin、P0 安全、P1a CLI 配置 API。

P1b 设备配对、Ed25519 身份、ACL。

P2 联邦注册、P3 grants、P4 mDNS。

FIX-10 Turn Watchdog。

FIX-12 Session Lifecycle / task_sessions 三不变量。

FIX-17 Session Reconciler。

FIX-19 Contract Preflight。

FIX-20b Worktree 基线管理。

现有同仓架构已产生：

服务端热修复与客户端发版耦合。

HTTP API 契约缺乏独立治理。

构建基线与历史分支事故。

Bridge 分发必须携带整个 App 仓库。

Bridge 作为独立执行节点的产品边界不清晰。

因此决定将 Bridge 提取为独立仓库。

2. 目标

Bridge 拥有独立 Git 仓库、CI、制品、版本和发布通道。

客户端矩阵统一版本纪律不受影响。

建立正式的 API v1 契约。

Bridge 可以独立构建、安装、升级和回滚。

所有现有 Host ID、Bridge ID、Session ID、配对身份及数据保持不变。

迁移过程中 task-ledger 派单、worktree、门禁和执行能力连续。

保证 mac:9102 当前主控会话不因仓库迁移而丢失。

3. 非目标

本 RFC 不包括：

重构 Bridge HTTP API。

重构 ACP 或 CLI Adapter。

修改 BridgeClient 路由机制。

修改 task-ledger 调度器及合同语义。

迁移 session meta、token、pairing、grants 等持久化数据。

修改 Ed25519 身份或重新配对设备。

修改 worktree 目录与 Git 仓库结构。

升级 Python / FastAPI / ACP / CLI 依赖版本。

引入新的控制平面服务。

实现 Bridge 自动自更新。

4. 目标仓库

正式仓库：

cotyk-bridge

建议目录：

cotyk-bridge/
  api/
    openapi/
      v1/
        openapi.yaml
        CHANGELOG.md
        compatibility.yaml

  src/
    cotyk_bridge/
      api/
      adapters/
        claude/
        codex/
        kimi/
      acp/
      federation/
      security/
      pairing/
      grants/
      sessions/
      reconciler/
      watchdog/
      preflight/
      worktree/
      registry/

  tests/
    unit/
    integration/
    contract/
    compatibility/
    migration/

  schemas/
    runner/
    session_meta/
    registry/

  deployment/
    systemd/
    launchd/
    install/
    upgrade/
    rollback/

  scripts/
  docs/
  pyproject.toml
  requirements.lock
  README.md

Task Ledger 不纳入本仓库。

Android、iOS、Desktop、Web 客户端保持各自仓库。

5. 仓库提取策略

使用 git-filter-repo 保留 Bridge 历史。

步骤：

分析 bridge/ 的文件历史及外部依赖。

将独立构建配置、测试配置和运行脚本收敛至 bridge 范围。

创建原仓库新鲜克隆。

使用 git-filter-repo 提取 bridge/，去除路径前缀。

保留 relevant branches / tags。

保存 commit-map 和 ref-map。

验证 FIX-10、FIX-12、FIX-17、FIX-19、FIX-20b 历史。

创建 cotyk-bridge 新远程仓库。

建立独立 CI 与制品发布。

原 App 仓库冻结 bridge/，不再作为开发来源。

不得重写或 force-push 原 App 仓库历史。

6. 仓库及版本治理
6.1 三个独立版本维度
项目	版本体系
Android / iOS / Desktop / Web	Unified Client Release Train
Bridge Service	Independent SemVer
Bridge HTTP API	API Compatibility Major

Bridge 首个正式版本：

1.0.0

API：

v1

6.2 客户端统一版本纪律

客户端继续统一代际跳转。

Bridge 版本不受客户端版本约束。

允许：

Client Matrix: 1.1.5
Bridge:        2.0.0
API:           v1

客户端必须声明支持的 Bridge 兼容范围。

6.3 latest.json

增加独立 bridge 发布区：

{
  "schema_version": 2,
  "client_release": {
    "train": "1.1.5"
  },
  "bridge": {
    "stable": {
      "version": "1.0.0",
      "api_compat": ["v1"],
      "artifact": "...",
      "checksum": "..."
    },
    "canary": {
      "version": "1.1.0-rc.1",
      "api_compat": ["v1"],
      "artifact": "..."
    }
  }
}

stable / canary / pinned 三种通道。

生产节点默认 stable；关键控制节点可固定 pinned。

远期 Bridge 自更新由独立 Host Updater 承担，本 RFC 不实施。

7. API 契约治理
7.1 单一规范

api/openapi/v1/openapi.yaml

是公共 HTTP API 的规范契约。

FastAPI 实现必须通过 CI 验证与规范一致。

7.2 兼容性规则

兼容新增使用 v1 Minor；修复使用 Patch；破坏性变化使用 v2。

v1 不允许：

删除或改名已有 endpoint。

改变参数和响应字段的既有含义。

改变鉴权与 ACL 语义。

改变 Session Lifecycle 状态语义。

改变错误码含义。

未知 response 字段客户端应忽略；未知权限和安全状态必须 fail closed。

7.3 CI 门禁

OpenAPI Lint。

Runtime Schema Drift Check。

Breaking Change Detection。

BridgeClient Compatibility Tests。

Android / Desktop / iOS Consumer Contract Tests。

ACP、session_meta、runner.json、registry 消息分别使用各自 schema 和兼容测试，不纳入 HTTP OpenAPI。

8. 部署及运行时数据所有权
8.1 代码与状态分离

代码：

/opt/cotyk-bridge/releases/<version>/

持久化数据：

继续使用现有主机上的绝对路径。

采用：

/opt/cotyk-bridge/
  releases/
    legacy/
    1.0.0-<sha>/
  current
8.2 迁移期间不改变的数据

Host ID / Bridge ID。

Ed25519 identity。

Pairing / grants / ACL。

Tokens。

Session meta。

task_sessions bindings。

CLI 原始 Session / rollout 数据。

Worktree 和 Git 元数据。

Registry 持久化身份。

部署版本切换时只更改代码 release，不更改身份及数据目录。

8.3 单写入者规则

同一 Bridge 实例同一时间只允许一个生产服务进程管理：

Session Lifecycle。

Watchdog。

Reconciler。

配对和授权状态。

本机持久化状态。

旧、新版本不得同时作为生产服务写入相同状态目录。

9. 迁移 Runbook
阶段 A：独立化准备

冻结当前 Bridge commit SHA。

核对独立依赖闭包。

完成历史提取。

建立独立 CI。

构建 Bridge 1.0.0。

在隔离目录测试安装和运行。

验证 API v1 契约。

备份部署配置和身份文件。

此阶段不重启现有生产 Bridge。

阶段 B：逐节点迁移

建议顺序：

146 Bridge A。

146 Bridge B。

mac 9100。

mac 9101。

deck registry 9400。

mac 9102。

每台机器独立执行：

确认旧服务健康。

检查 active session / active turn / worker 状态。

排空新请求。

等待正在执行的任务完成。

确认 Session 状态持久化。

停止旧服务及所有子进程。

原子切换 current release。

原路径、原配置、原身份启动新服务。

检查 API、Host-Origin、ACL、pairing、registry。

检查 BridgeClient 路由。

检查 Session Resume。

完成一项低风险真实任务。

每个节点通过验收后才开始下一节点。

阶段 C：9102 特殊迁移

9102 是当前主控对话所在 Bridge，优先级高于版本统一。

迁移前必须：

使用隔离环境完成 Kimi ACP Session Resume Canary。

验证停服后可利用原 session_id 恢复完整历史。

生成持久化 handoff artifact。

确认当前 turn 完成且无待处理工具调用。

暂停接收新 turn。

flush session store。

停止旧 Bridge 及 worker。

使用原 binding_id / session_id 恢复。

检查对话连续性。

恢复用户输入。

若 ACP Session 无法无损恢复，9102 必须保持旧版本运行，延迟迁移，不得强制切换。

10. 验收标准
10.1 仓库

独立仓库构建不依赖 kimi-mobile-app。

历史提取验证通过。

关键 FIX 历史可追溯。

CI 独立运行。

1.0.0 制品可独立安装。

10.2 API

OpenAPI v1 完整。

Runtime Schema Drift 为零。

BridgeClient 兼容性通过。

不存在未登记的公共接口破坏性变化。

10.3 运行连续性

mac 9102 主控会话连续性得到证明或迁移被安全延迟。

现有 Session Binding 不丢失。

三类 CLI 均可正常启动和 resume。

所有现有 task-ledger host:backend 路由不变。

G0 / G1 / G1.5 / G2 / S0 门禁不受影响。

Worktree 基线仍正确指向 origin/main。

Reconciler / Watchdog 正常。

Federation、Pairing、ACL、Grants 正常。

10.4 身份与数据

Host ID 不变。

Bridge ID 不变。

Ed25519 fingerprint 不变。

配对状态不变。

token / grants 不丢失。

数据文件位置不变。

10.5 发布

Bridge 可独立发布 patch。

客户端统一 release train 不被 Bridge 发布强制触发。

latest.json 可以分别描述客户端和 Bridge 版本。

11. 回滚策略

每个实例保留 legacy release 和原服务配置。

失败后：

停止新 Bridge。

确认所有新 worker 子进程退出。

恢复 current 到旧 release。

使用旧配置、原身份、原数据目录启动。

检查原 API 与执行状态。

记录 migration.rollback 事件。

暂停后续节点迁移。

回滚只恢复代码和服务进程，不承诺恢复已经丢失的进程内存。

9102 额外要求：只有经过 ACP Resume Canary，才可以进入生产切换阶段。

12. 五项迁移禁令

禁止同时重构 API。

禁止同时迁移持久化数据。

禁止改变 Host / Bridge / Pairing 身份。

禁止生产双主写入。

禁止大爆炸式全主机迁移。

同时冻结 Python、FastAPI、ACP 及 CLI Adapter 关键依赖，避免混合变量。

13. 交付物

cotyk-bridge 独立仓库。

git-filter-repo 提取记录及 commit-map。

Bridge 1.0.0 制品。

OpenAPI v1 契约。

Bridge 独立 CI。

Host Installer / Upgrade / Rollback。

六类实例迁移记录。

9102 ACP Resume Canary 报告。

最终迁移验收报告。

最终决议：

COTYK Bridge 从 kimi-mobile-app 的附属服务端正式独立为 cotyk-bridge。

先完成仓库、构建、版本、契约独立化，再执行逐节点运行时迁移。迁移期间不改变任何既有任务编排、路由和身份语义。

mac 9102 主控会话优先保护；无法证明会话无损恢复时，允许延迟该节点迁移。

验收原则：独立化成功不以所有机器版本统一为标准，而以服务端独立交付能力成立、既有编排连续性得到保持为标准。

最终裁决与开工建议

我认为 RFC 的方向可以冻结。正式实施前，我只要求把三个 Go / No-Go 门槛写入任务分解，防止团队在实现中模糊处理。

门槛

	

Go 条件

	

No-Go 条件




G1：独立构建

	

不依赖 App 仓库，独立制品可运行

	

构建仍隐式依赖 App 根目录




G2：运行兼容

	

API、身份、数据路径、会话语义不变

	

需要改 pairing、Session 或路由才能启动




G3：9102

	

ACP Resume Canary 通过

	

对话连续性未经证明

推荐的首批实施任务

我会把工作拆成四个相互独立的工程任务：

任务

	

范围

	

可否先于运行时迁移




BR-01

	

Bridge 依赖闭包、构建独立化

	

是




BR-02

	

filter-repo、cotyk-bridge 建仓、历史验证

	

是




BR-03

	

OpenAPI v1、独立 CI、1.0.0 制品

	

是




BR-04

	

Host Installer、逐节点迁移、9102 Resume

	

在前三项通过后

这四项不要合并为一个跨仓库大任务。

一个额外的产品判断

这次独立化还有一个容易低估的收益：

你们实际上是在把 COTYK 的服务端产品边界正式确立下来。

未来 COTYK 可以形成这样的产品关系：

COTYK Clients

Android · iOS · Desktop · Web

统一客户端 release train

OpenAPI v1 / 联邦协议

COTYK Bridge

多主机执行节点 · 多 CLI · ACP · 权限与会话控制

独立 SemVer / 独立升级

BridgeClient / Execution Contract

COTYK Control Plane

Task Ledger · Scheduler · Gates · Recovery · Plan Compiler

这也意味着个人和小团队用户以后可以只安装 Bridge，不必安装整个移动端 App；企业版可以独立部署和治理执行节点，而客户端与控制平面不必跟着 Bridge 同步更新。

我最终支持现在拆仓，不支持现在大规模重启服务。先把产品边界和交付边界拆开，再逐台迁移运行实例。对于 9102，宁可保持旧版本多运行一段时间，也不能拿正在进行的主控会话为一次仓库整理冒险。

这就是本次 RFC 应当坚持的核心决策。

你正在使用 ChatGPT 免费版。升级即可使用高级模型、更强的记忆功能，并生成更高质量的图像。
升级至 Plus
ChatGPT 可能会出错。请核查重要信息。
最新一条回复




思考
回答已完成
⋮⋮
⋮⋮