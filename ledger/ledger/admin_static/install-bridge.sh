# SYNCED from cotyk-bridge@bd4f96c scripts/ (edit at source; this copy is for /static hosting only)
#!/usr/bin/env bash
# 同步自 cotyk-bridge@58bd1f4（真源在 cotyk-bridge 仓 scripts/），改动须回源，本副本仅供 /static 托管。
# install-bridge.sh — 管理台「添加桥」向导的一键安装目标（DEPLOY-UX B 段）
#
# 用法（向导生成）：
#   curl -sSf http://<server>/static/install-bridge.sh | bash -s -- \
#     --bridge-id <id> [--host-name <name>] [--endpoint <url>] \
#     [--registry <url>] [--realm <realm_id>] [--cli claude|codex|kimi] \
#     [--server-dir <path>] [--data-dir <path>] [--token-file <path>] \
#     [--token <bearer>] [--install-token <one-time>] [--dry-run]
#
# 做什么（幂等，重复跑跳过已完成步骤）：
#   1) 探测 python3 + cryptography（缺则给出包管理器安装提示后退出）
#   2) 生成桥侧 Ed25519 密钥对（0600，已存在则复用）
#   3) 注册表签约：POST {registry}/api/v1/bridges/register
#      signing_bytes = "cotyk-reg-v1|{realm}|{bridge_id}|{host_name}|{endpoint}|{pk}|{canonical_caps}"
#      （与 registry/security.py::register_signing_bytes 一致，REALM-DISC 格式）
#   4) 若 --server-dir 指向本机服务端 data/：runner.json 增桥条目（token_file 占位）
#   5) 心跳常驻：systemd --user（Linux）/ launchd（macOS），60s 一次 cotyk-hb-v1 签名心跳
#   6) 打印指纹 + 管理台提示；私钥只落 --data-dir，绝不打印
set -euo pipefail

BRIDGE_ID=""; HOST_NAME=""; ENDPOINT=""; REGISTRY=""; REALM=""
CLI="claude"; SERVER_DIR=""; DATA_DIR=""; TOKEN_FILE=""; TOKEN=""
INSTALL_TOKEN=""; DRY_RUN=0

log(){ printf '[install-bridge] %s\n' "$*"; }
die(){ printf '[install-bridge] ERROR: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --bridge-id) BRIDGE_ID="$2"; shift 2;;
    --host-name) HOST_NAME="$2"; shift 2;;
    --endpoint) ENDPOINT="$2"; shift 2;;
    --registry) REGISTRY="$2"; shift 2;;
    --realm) REALM="$2"; shift 2;;
    --cli) CLI="$2"; shift 2;;
    --server-dir) SERVER_DIR="$2"; shift 2;;
    --data-dir) DATA_DIR="$2"; shift 2;;
    --token-file) TOKEN_FILE="$2"; shift 2;;
    --token) TOKEN="$2"; shift 2;;
    --install-token) INSTALL_TOKEN="$2"; shift 2;;
    --dry-run) DRY_RUN=1; shift;;
    *) die "未知参数：$1";;
  esac
done

[ -n "$BRIDGE_ID" ] || die "--bridge-id 必填（向导预填，如 mac:new1）"
case "$BRIDGE_ID" in *[!A-Za-z0-9:_-]*) die "bridge_id 只允许 [A-Za-z0-9:_-]";; esac
case "$CLI" in claude|codex|kimi) ;; *) die "--cli 只能是 claude/codex/kimi";; esac
[ -n "$HOST_NAME" ] || HOST_NAME="$(hostname -s 2>/dev/null || hostname)"
[ -n "$REGISTRY" ] || REGISTRY="http://localhost:9400"
[ -n "$REALM" ] || REALM="default"
[ -n "$ENDPOINT" ] || ENDPOINT="http://127.0.0.1:9100"
[ -n "$DATA_DIR" ] || DATA_DIR="${HOME}/.cotyk-bridge"
[ -n "$TOKEN_FILE" ] || TOKEN_FILE="${DATA_DIR}/${BRIDGE_ID}.token"
[ -n "$SERVER_DIR" ] || SERVER_DIR=""

run(){ if [ "$DRY_RUN" = 1 ]; then log "DRY-RUN: $*"; else "$@"; fi }

# 1) 依赖探测 ---------------------------------------------------------------
PYBIN="$(command -v python3 || true)"
[ -n "$PYBIN" ] || die "缺 python3。安装提示：apt install python3 / pacman -S python / brew install python3"
"$PYBIN" -c 'import cryptography' 2>/dev/null \
  || die "python3 缺 cryptography 包。安装提示：$PYBIN -m pip install cryptography（或 apt install python3-cryptography）"
log "依赖 OK：$($PYBIN --version 2>&1) + cryptography"

mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR" 2>/dev/null || true

# 2) Ed25519 桥密钥（幂等） ---------------------------------------------------
KEY_SCRIPT='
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
    priv.chmod(0o600)
pub = key.public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
print(pub)
'
if [ -f "$DATA_DIR/${BRIDGE_ID}.reg.key" ]; then
  log "密钥已存在，复用：$DATA_DIR/${BRIDGE_ID}.reg.key"
else
  log "生成 Ed25519 桥密钥：$DATA_DIR/${BRIDGE_ID}.reg.key（0600）"
fi
if [ "$DRY_RUN" = 1 ]; then
  PUBKEY="<dry-run-public-key-64hex>"
else
  PUBKEY="$("$PYBIN" -c "$KEY_SCRIPT" "$DATA_DIR" "$BRIDGE_ID")"
  [ "${#PUBKEY}" = 64 ] || die "公钥生成异常（长度 ${#PUBKEY}）"
fi
FINGERPRINT="$(printf '%s' "$PUBKEY" | cut -c1-16)…$(printf '%s' "$PUBKEY" | cut -c49-64)"

# 3) 注册表签约 --------------------------------------------------------------
SIGN_SCRIPT='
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
'
CAPS="{\"cli\":\"$CLI\"}"
REG_OK=0
if [ "$DRY_RUN" = 1 ]; then
  log "DRY-RUN: POST $REGISTRY/api/v1/bridges/register realm=$REALM bridge=$BRIDGE_ID host=$HOST_NAME endpoint=$ENDPOINT caps=$CAPS"
  REG_OK=1
else
  SIGNED="$("$PYBIN" -c "$SIGN_SCRIPT" "$REALM" "$BRIDGE_ID" "$HOST_NAME" "$ENDPOINT" "$CAPS" "$DATA_DIR/${BRIDGE_ID}.reg.key")"
  REG_BODY="$(printf '%s' "$SIGNED" | "$PYBIN" -c 'import json,sys
d = json.load(sys.stdin)
print(json.dumps({"realm_id": sys.argv[1], "bridge_id": sys.argv[2], "host_name": sys.argv[3],
                  "endpoint": sys.argv[4], "public_key": d["public_key"],
                  "capabilities": d["capabilities"], "signature": d["signature"]}))' \
    "$REALM" "$BRIDGE_ID" "$HOST_NAME" "$ENDPOINT")"
  HTTP="$(curl -sS -o "$DATA_DIR/.reg-resp.json" -w '%{http_code}' -X POST \
    "$REGISTRY/api/v1/bridges/register" \
    -H 'Content-Type: application/json' ${INSTALL_TOKEN:+-H "X-Install-Token: $INSTALL_TOKEN"} \
    -d "$REG_BODY" 2>/dev/null || echo 000)"
  if [ "$HTTP" = "200" ] || [ "$HTTP" = "201" ]; then
    log "注册表签约成功（HTTP $HTTP）：$(cat "$DATA_DIR/.reg-resp.json")"
    REG_OK=1
  elif [ "$HTTP" = "409" ]; then
    log "注册表已有同 bridge_id 记录（幂等跳过重新注册）"
    REG_OK=1
  else
    log "注册表签约失败（HTTP $HTTP）：$(cat "$DATA_DIR/.reg-resp.json" 2>/dev/null || echo 不可达)"
    log "可稍后重跑本脚本（幂等）；或先 curl $REGISTRY/api/v1/realms/$REALM/bridges 实查"
  fi
  rm -f "$DATA_DIR/.reg-resp.json"
fi

# 4) 本机服务端 runner.json 增条目（仅 --server-dir 有效时） ------------------
if [ -z "$SERVER_DIR" ]; then
  log "未提供 --server-dir，跳过 runner.json 登记（在桥宿主上跑属正常）"
elif [ ! -d "$SERVER_DIR" ]; then
  log "server-dir 不存在（$SERVER_DIR）：跳过 runner.json 登记（纯远程桥模式）"
else
  RUNNER="$SERVER_DIR/runner.json"
  if [ ! -f "$RUNNER" ]; then
    log "server-dir 无 runner.json，跳过本地调度器登记（纯远程桥模式）"
  elif [ "$DRY_RUN" = 1 ]; then
    log "DRY-RUN: runner.json 增/确认桥条目 $BRIDGE_ID base=$ENDPOINT token_file=$TOKEN_FILE"
  else
    TOKEN_REL="$TOKEN_FILE"
    case "$TOKEN_REL" in "$SERVER_DIR"/*) TOKEN_REL="${TOKEN_REL#"$SERVER_DIR"/}";; *) TOKEN_REL="$TOKEN_FILE";; esac
    if [ ! -f "$TOKEN_FILE" ]; then
      umask 077; : > "$TOKEN_FILE"
      log "token 占位文件已建：$TOKEN_FILE（请把该桥的 Bearer token 写入；页面不回显）"
    fi
    "$PYBIN" - "$RUNNER" "$BRIDGE_ID" "$ENDPOINT" "$TOKEN_REL" <<'PY'
import json, sys
path, bridge_id, base, token_rel = sys.argv[1:5]
cfg = json.load(open(path))
bridges = cfg.setdefault("bridges", {})
entry = bridges.get(bridge_id)
if entry and entry.get("base") == base and entry.get("token_file") == token_rel:
    print("runner.json 已有同条目，跳过")
else:
    bridges[bridge_id] = {"base": base, "token_file": token_rel}
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    import os; os.replace(tmp, path)
    print("runner.json 已写入桥条目：%s（请重启调度器生效）" % bridge_id)
PY
  fi
fi

# 5) 心跳常驻（systemd --user / launchd） ------------------------------------
HB_SCRIPT="$DATA_DIR/bridge-heartbeat.py"
if [ "$DRY_RUN" != 1 ]; then
cat > "$HB_SCRIPT" <<EOF
#!/usr/bin/env python3
"""桥心跳：60s 一次 cotyk-hb-v1 签名心跳 → 注册表。由 systemd/launchd 常驻。"""
import json, sys, time, urllib.request
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

BRIDGE_ID = "$BRIDGE_ID"
REGISTRY = "$REGISTRY".rstrip("/")
KEY = Path("$DATA_DIR") / (BRIDGE_ID + ".reg.key")
key = serialization.load_pem_private_key(KEY.read_bytes(), password=None)

def beat():
    ts = int(time.time())
    sig = key.sign(("cotyk-hb-v1|%s|online|%d" % (BRIDGE_ID, ts)).encode()).hex()
    body = json.dumps({"bridge_id": BRIDGE_ID, "status": "online", "ts": ts, "signature": sig}).encode()
    req = urllib.request.Request(REGISTRY + "/api/v1/bridges/heartbeat", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        r = json.load(urllib.request.urlopen(req, timeout=8))
        print(time.strftime("%F %T"), BRIDGE_ID, r.get("ok"), flush=True)
    except Exception as e:
        print(time.strftime("%F %T"), BRIDGE_ID, "HB-FAIL", e, file=sys.stderr, flush=True)

if "--once" in sys.argv:
    beat(); sys.exit(0)
while True:
    beat(); time.sleep(60)
EOF
chmod 755 "$HB_SCRIPT"
fi

HB_UNIT="cotyk-bridge-${BRIDGE_ID//:/-}-heartbeat"
if [ "$(uname -s)" = "Darwin" ]; then
  PLIST="$HOME/Library/LaunchAgents/ai.cotyk.$HB_UNIT.plist"
  if [ "$DRY_RUN" = 1 ]; then
    log "DRY-RUN: launchd 常驻 $PLIST（ProgramArguments=$PYBIN $HB_SCRIPT）"
  elif [ -f "$PLIST" ]; then
    log "launchd 已配置：$PLIST（幂等跳过）"
  else
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>ai.cotyk.$HB_UNIT</string>
  <key>ProgramArguments</key><array><string>$PYBIN</string><string>$HB_SCRIPT</string></array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$DATA_DIR/$HB_UNIT.log</string>
  <key>StandardErrorPath</key><string>$DATA_DIR/$HB_UNIT.err</string>
</dict></plist>
EOF
    launchctl unload "$PLIST" 2>/dev/null || true
    launchctl load "$PLIST" && log "launchd 常驻已启动：$PLIST"
  fi
else
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  UNIT="$UNIT_DIR/$HB_UNIT.service"
  if [ "$DRY_RUN" = 1 ]; then
    log "DRY-RUN: systemd --user 常驻 $UNIT（ExecStart=$PYBIN $HB_SCRIPT）"
  elif [ -f "$UNIT" ]; then
    log "systemd 单元已配置：$UNIT（幂等跳过重建）"
  else
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT" <<EOF
[Unit]
Description=cotyk bridge heartbeat ($BRIDGE_ID)
After=network-online.target

[Service]
ExecStart=$PYBIN $HB_SCRIPT
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
    log "systemd 单元已写：$UNIT"
  fi
  if [ "$DRY_RUN" != 1 ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || log "提示：systemctl --user 不可用（无 user session），请手动：systemctl --user enable --now $HB_UNIT"
    systemctl --user enable --now "$HB_UNIT" 2>/dev/null \
      && log "心跳服务已 active：systemctl --user status $HB_UNIT" \
      || log "请手动启动：systemctl --user enable --now $HB_UNIT"
  fi
fi

# 6) 收尾 --------------------------------------------------------------------
if [ "$DRY_RUN" = 1 ]; then
  log "DRY-RUN 完成：以上为主要执行计划，未做任何修改。"
  exit 0
fi
[ "$REG_OK" = 1 ] || log "注意：注册表未确认成功，但密钥/心跳已就位；修复网络后重跑即可（幂等）。"
log "桥公钥指纹：$FINGERPRINT"
log "下一步：管理台「主机目录」等该桥心跳亮起后，去「授权管理」为 $BRIDGE_ID 签发 capability 并填 token 到 $TOKEN_FILE"
