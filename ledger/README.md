# Task Ledger

agent 工作群的任务账本（控制平面）。设计经四轮 ChatGPT 评审冻结，见 SPEC.md。
E2.1 = 账本核心（schema/CAS 状态机/事务性事件/幂等/启动对账/备份），通过 16 项故障注入测试后方可进入 E2.2（派单）。

## 铁律
任何外部动作，只要不能证明已经成功，就必须被视为结果未知；结果未知时，禁止执行不可逆的重复动作。

## 测试
python3 tests/test_ledger_e2_1.py

## CP-AUTHZ-SRV：设备授权管理（桥侧契约）

账本侧（本仓）提供三个 admin 端点（require_caps `admin.ops`）：

- `GET /api/v1/admin/devices`：跨桥聚合各桥 `GET /devices` 为全 fleet
  设备表（device_id/名称/角色/主机清单/桥/最后活动）；
- `PUT /api/v1/admin/devices/{device_id}`：改 role/allowed_hosts，
  写回对应桥；每次变更落 events（aggregate_type=`device_auth`，
  payload 含 actor/before/after）；
- `GET /api/v1/admin/devices/{device_id}/visible-hosts`：设备可见主机
  清单（App 启动拉取渲染主机选择器的数据源）。

设备 `allowed_hosts` 非空直接下发；为空按角色默认矩阵解析：
`viewer`=只读车道清单（默认空、可配）、`operator`=全部工作车道、
`owner`=全量。默认表可用 runner.json 顶层 `device_role_matrix` 覆盖
（值为主机 route 清单、`*`，或保留字 `work_lanes` / `read_only_lanes`）。
未配置的 `read_only_lanes` 为空；未知角色或非法矩阵值同样返回空清单，避免
隐式扩大权限。例如：

```json
{
  "bridges": {"146": {"base": "http://127.0.0.1:9100", "token_file": "data/bridge.token"}},
  "device_role_matrix": {
    "viewer": ["146:claude"],
    "operator": "work_lanes",
    "owner": "*"
  }
}
```

route 采用 `host:backend`；裸主机配置键按默认 backend `claude` 展开。
设备显式 `allowed_hosts` 也使用同样的 route 清单，非空时优先于角色默认。

### 桥侧契约（不改桥代码，桥侧 REALM-P2 已就绪）

**GET /api/v1/devices**——响应 `{code: 0, data: {items: [...]}}`，每项：

| 字段 | 类型 | 说明 |
|---|---|---|
| `device_id`（或 `bridge_id`/`id`） | string | 设备唯一标识 |
| `name` / `display_name` | string | 设备名称（可选） |
| `role` | string | `viewer` / `operator` / `owner`（REALM-P2） |
| `allowed_hosts` | string[] | 可见主机 route 清单（REALM-P2） |
| `paired` / `pairing_status` | bool/string | 配对状态（可选） |
| `last_activity`（或 `last_activity_at`/`last_seen`） | string | 最后活动时间（可选） |

**PUT /api/v1/devices/{device_id}**——请求体 `{role?, allowed_hosts?}`，
响应 `{code: 0, data: {device_id, role, allowed_hosts, ...}}`。桥未实现
该端点时应回 HTTP 404/405/501——账本侧将其翻译为 501
`bridge_not_upgraded`（"桥未升级"提示），不视为设备不存在。
