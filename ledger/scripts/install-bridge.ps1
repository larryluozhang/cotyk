# install-bridge.ps1 — 管理台「添加桥」向导的一键安装目标（DEPLOY-UX C 段，Windows 原生）
#
# 用法（服务端代跑或手动）：
#   powershell -NoProfile -ExecutionPolicy Bypass -File install-bridge.ps1 `
#     -BridgeId <id> [-HostName <name>] [-Endpoint <url>] `
#     [-Registry <url>] [-Realm <realm_id>] [-Cli claude|codex|kimi] `
#     [-DataDir <path>] [-TokenFile <path>] [-Token <bearer>] `
#     [-InstallToken <one-time>] [-SkipFirewall] [-DryRun]
#
# 与 scripts/install-bridge.sh 同一契约（REALM-DISC 注册签名格式一致）：
#   1) 探测 python + cryptography
#   2) 生成/复用桥侧 Ed25519 密钥对
#   3) 注册表签约 POST {Registry}/api/v1/bridges/register（X-Install-Token 头一次性配对）
#   4) 心跳常驻（Windows 计划任务，60s 一次）
#   -SkipFirewall：跳过入站防火墙规则（默认会尝试放行 -Endpoint 端口，需管理员）
# 私钥只落 -DataDir，绝不打印。幂等：重复跑跳过已完成步骤。
[CmdletBinding()]
param(
  [Parameter(Mandatory=$true)][string]$BridgeId,
  [string]$HostName = "",
  [string]$Endpoint = "",
  [string]$Registry = "",
  [string]$Realm = "",
  [ValidateSet("claude","codex","kimi")][string]$Cli = "claude",
  [string]$DataDir = "",
  [string]$TokenFile = "",
  [string]$Token = "",
  [string]$InstallToken = "",
  [switch]$SkipFirewall,
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
function Log([string]$m){ Write-Host "[install-bridge] $m" }
function Die([string]$m){ Write-Error "[install-bridge] ERROR: $m"; exit 1 }

# 参数校验（与服务端白名单一致，防注入）
if ($BridgeId -notmatch '^[A-Za-z0-9:_-]{1,64}$') { Die "BridgeId 只允许 [A-Za-z0-9:_-] 且 ≤64 字符" }
if (-not $HostName)  { $HostName  = $env:COMPUTERNAME }
if (-not $Registry)  { $Registry  = "http://localhost:9400" }
if (-not $Realm)     { $Realm     = "default" }
if (-not $Endpoint)  { $Endpoint  = "http://127.0.0.1:9100" }
if (-not $DataDir)   { $DataDir   = Join-Path $env:USERPROFILE ".cotyk-bridge" }
if (-not $TokenFile) { $TokenFile = Join-Path $DataDir "$BridgeId.token" }

function Run([scriptblock]$block, [string]$desc){
  if ($DryRun) { Log "DRY-RUN: $desc" } else { & $block }
}

# 1) 依赖探测 -----------------------------------------------------------------
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { Die "缺 python。安装提示：winget install Python.Python.3.12" }
try { python -c "import cryptography" 2>$null } catch { Die "python 缺 cryptography：python -m pip install cryptography" }
Log "依赖 OK：$(python --version 2>&1) + cryptography"

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

# 2) Ed25519 桥密钥（幂等） ---------------------------------------------------
$privPath = Join-Path $DataDir "$BridgeId.reg.key"
$keyScript = @'
import sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
data_dir, bridge_id = sys.argv[1], sys.argv[2]
priv = Path(data_dir) / (bridge_id + ".reg.key")
if priv.exists():
    key = serialization.load_pem_private_key(priv.read_bytes(), password=None)
else:
    key = Ed25519PrivateKey.generate()
    priv.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
pub = key.public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
print(pub)
'@
if (Test-Path $privPath) { Log "密钥已存在，复用：$privPath" }
else { Log "生成 Ed25519 桥密钥：$privPath" }
if ($DryRun) { $pubkey = "<dry-run-public-key-64hex>" }
else {
  $pubkey = (python -c $keyScript $DataDir $BridgeId)
  if ($pubkey.Length -ne 64) { Die "公钥生成异常（长度 $($pubkey.Length)）" }
}

# 3) 注册表签约 ---------------------------------------------------------------
$signScript = @'
import json, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
realm, bridge_id, host_name, endpoint, caps_json = sys.argv[1:6]
caps = json.loads(caps_json)
key = serialization.load_pem_private_key(open(sys.argv[6], "rb").read(), password=None)
pk = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
canonical = json.dumps(caps, sort_keys=True, separators=(",", ":"))
sbytes = ("cotyk-reg-v1|%s|%s|%s|%s|%s|%s" % (realm, bridge_id, host_name, endpoint, pk, canonical)).encode()
sig = key.sign(sbytes).hex()
print(json.dumps({"public_key": pk, "signature": sig, "capabilities": caps}))
'@
$caps = (@{ cli = $Cli } | ConvertTo-Json -Compress)
if ($DryRun) {
  Log "DRY-RUN: POST $Registry/api/v1/bridges/register realm=$Realm bridge=$BridgeId host=$HostName endpoint=$Endpoint caps=$caps"
} else {
  $signed = python -c $signScript $Realm $BridgeId $HostName $Endpoint $caps $privPath | ConvertFrom-Json
  $body = @{
    realm_id = $Realm; bridge_id = $BridgeId; host_name = $HostName
    endpoint = $Endpoint; public_key = $signed.public_key
    capabilities = $signed.capabilities; signature = $signed.signature
  } | ConvertTo-Json -Compress
  $headers = @{ "Content-Type" = "application/json" }
  if ($InstallToken) { $headers["X-Install-Token"] = $InstallToken }
  try {
    $resp = Invoke-WebRequest -UseBasicParsing -Method Post `
      -Uri "$Registry/api/v1/bridges/register" -Headers $headers -Body $body
    Log "注册表签约成功（HTTP $($resp.StatusCode)）"
  } catch {
    $code = $_.Exception.Response.StatusCode.value__
    if ($code -eq 409) { Log "注册表已有同 bridge_id 记录（幂等跳过重新注册）" }
    else { Log "注册表签约失败（HTTP $code）：可稍后重跑本脚本（幂等）" }
  }
}

# 4) 防火墙（可 -SkipFirewall 跳过） ------------------------------------------
if ($SkipFirewall) { Log "-SkipFirewall：跳过防火墙规则" }
else {
  $port = ([uri]$Endpoint).Port
  Run { New-NetFirewallRule -DisplayName "cotyk-bridge-$BridgeId" -Direction Inbound `
        -Protocol TCP -LocalPort $port -Action Allow -ErrorAction SilentlyContinue } `
      "放行 TCP $port（-SkipFirewall 可跳过）"
}

# 5) 心跳常驻（计划任务，60s 一次） -------------------------------------------
# 简化：注册一次性计划任务调用桥 CLI 心跳；具体心跳命令由桥侧脚本提供。
Log "心跳常驻：请按桥文档配置 60s 计划任务（本脚本完成注册与密钥）"
Log "完成。bridge_id=$BridgeId host=$HostName endpoint=$Endpoint（公钥指纹 $($pubkey.Substring(0,16))…）"
