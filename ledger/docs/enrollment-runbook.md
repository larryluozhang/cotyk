# FED-P0c ②：桥注册 runbook（带外登记，人工执行）

日期：2026-11-19　|　依据：docs/fed-p0-registry-gap.md（FED-P0b 定案）
注册表：`http://100.98.174.38:9400`（deck cotyk-registry，realm=`default`）
签名规范引用：`registry/security.py::register_signing_bytes`（deck `/home/deck/cotyk-registry/`）

## 一、注册协议

每座桥人工执行一次 `POST /api/v1/bridges/register`，请求体（字段与注册表
`RegisterRequest` 一致）：

```json
{
  "realm_id": "default",
  "bridge_id": "<桥 ID，与调度器 runner.json bridges 键一致>",
  "host_name": "<宿主设备名，如 mac / 146 / beelink>",
  "endpoint": "http://<tailscale-ip>:<port>",
  "public_key": "<Ed25519 公钥 hex，64 字符>",
  "capabilities": {},
  "signature": "<对 signing_bytes 的 Ed25519 签名 hex，128 字符>"
}
```

**signing_bytes**（`registry/security.py::register_signing_bytes`）：

```
"cotyk-reg-v1|{realm_id}|{bridge_id}|{host_name}|{endpoint}|{public_key}|{canonical_capabilities}"
```

其中 `canonical_capabilities = json.dumps(capabilities, sort_keys=True, separators=(",", ":"))`。

**签名方法**（每座桥生成一对 Ed25519 密钥；公钥即注册表钉扎凭据，私钥由桥侧保管用于后续心跳 `cotyk-hb-v1` 签名）：

```bash
python3 - <<'PY'
import json, secrets
from nacl.signing import SigningKey
import sys; sys.path.insert(0, "/home/deck/cotyk-registry")
from registry.security import register_signing_bytes

sk = SigningKey.generate()          # 一次性；正式执行时持久化保存 hex(seed)
pk = sk.verify_key.encode().hex()
caps = {}
sbytes = register_signing_bytes("default", BRIDGE_ID, HOST_NAME, ENDPOINT, pk, caps)
sig = sk.sign(sbytes).signature.hex()
print(json.dumps({"public_key": pk, "signature": sig,
                  "seed_hex": sk.encode().hex()}))
PY
```

> 前提：本机装有 pynacl（`pip install pynacl`）。注册端点有速率限制（30 次/60s/IP），批量注册注意节奏。

**动态端口桥（58627）固定端口映射指引**：kimi-webbridge 端口随重启漂移，
注册表按 endpoint 钉扎。两种做法（选其一，D1 执行）：
1. Tailscale 固定 IP + 本机端口转发：`sudo pfctl`/socat 把固定端口（建议 58630/58631）转发到 kimi-webbridge 实际监听口；
2. 改 kimi-webbridge 启动参数钉扎固定端口（若支持 `--port`）。
注册表 endpoint 填固定映射地址，桥重启后无需改注册。

## 二、本环境 7 座桥注册命令清单

> 地址取自 FED-P0b 附录实查数据（2026-11-19）。**不确定处执行时以实查为准**
> （`curl http://100.98.174.38:9400/api/v1/realms/default/bridges` 复核）。

### 5 座固定桥（D0，token/公钥现成，风险最低）

| bridge_id | host_name | endpoint |
|---|---|---|
| mac | mac | http://100.73.220.23:9100 |
| mac:codex | mac | http://100.73.220.23:9101 |
| mac:kimi | mac | http://100.73.220.23:9102 |
| 146 | 146 | http://100.111.255.71:9100 |
| 146:codex | 146 | http://100.111.255.71:9101 |

> 注：runner.json 当前 bridges 段为 4 键（mac / mac:codex / mac:kimi / 146），
> `146:codex`（http://100.111.255.71:9101）来自 P0b 附录台账——注册前先实查该桥是否仍在运行，若已下线则从清单剔除。

每座桥模板（四座 mac 桥示例，146 同理替换）：

```bash
# 1) 生成密钥并签名（在能 import registry.security 的机器上，或用上面的内嵌实现）
python3 gen_reg.py mac mac http://100.73.220.23:9100   # 输出 public_key/signature/seed_hex

# 2) 注册（签名无 Bearer 要求，注册端点不校验 owner/member token）
curl -s -X POST http://100.98.174.38:9400/api/v1/bridges/register \
  -H 'Content-Type: application/json' -d '{
    "realm_id":"default","bridge_id":"mac","host_name":"mac",
    "endpoint":"http://100.73.220.23:9100",
    "public_key":"<上一步 public_key>",
    "capabilities":{},
    "signature":"<上一步 signature>"}'
# 预期：{"ok":true,"registration_seq":N}

# 3) 首次心跳（bridge 上线即打点；ts 为当前 unix 秒）
python3 - <<'PY'
import json, time, urllib.request
from nacl.signing import SigningKey
sk = SigningKey(bytes.fromhex(SEED_HEX))
ts = int(time.time()); status = "online"
sig = sk.sign(f"cotyk-hb-v1|{BRIDGE_ID}|{status}|{ts}".encode()).signature.hex()
body = {"bridge_id": BRIDGE_ID, "status": status, "ts": ts, "signature": sig}
req = urllib.request.Request("http://100.98.174.38:9400/api/v1/bridges/heartbeat",
                             data=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json"})
print(urllib.request.urlopen(req).read().decode())
PY
```

后续心跳建议由各桥侧 watchdog/常驻进程接管（60s 一次），否则 reconcile
会在 90s 后将其标 offline 告警——这是预期行为，属正常语义。

### 2 座 58627 ad-hoc 桥（D1，先固定端口映射再注册）

| bridge_id | host_name | endpoint（按 P0b 实查，执行时以实查为准） |
|---|---|---|
| mac:kimi-native | mac | http://100.73.220.23:58627（原生 kimi-webbridge，动态端口） |
| beelink:kimi-native | beelink | http://100.93.61.49:58627（P0b 盘点新发现，游离资产） |

流程：
1. 先按「动态端口桥固定端口映射指引」给两台机器做端口钉扎；endpoint 填钉扎后的固定地址；
2. bridge_id 命名沿用上表（首次引入，登记进 `data/app-bridges.json` 脱敏清单，
   供 reconciliation 巡逻纳入期望集合）；
3. 注册 + 首次心跳同模板；capabilities 可标 `{"backend":"kimi-code","adhoc":true}`。
   ⚠️ capabilities 一旦变更，signing_bytes 随之变化，需用同 capabilities 重新计算签名。

### 验证（注册完成后）

```bash
curl -s http://100.98.174.38:9400/api/v1/realms/default/bridges | python3 -m json.tool
# 预期：7 座桥全部在列，status=online（有心跳）/offline（未打点）

python3 scripts/registry_reconcile.py --dry-run   # 未注册集合应为空
```

## 三、灰度衔接

- D2：启用 reconcile timer（`deploy/cotyk-registry-reconcile.{service,timer}`，
  15min 一轮；启用是主控动作，先 `--dry-run` 观察一轮无误报再开飞书告警）。
- D7：注册表心跳全绿、无幽灵注册后，把"注册在表"接入 `ledger/contract_preflight.py`。
- 二期：① app 首连自动注册（签名注册链路）替代本 runbook 的人工步骤；
  届时本文件保留为 ad-hoc 桥应急登记手册。
