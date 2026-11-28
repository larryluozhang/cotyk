#!/usr/bin/env bash
# ============================================================================
# install-server.sh — task-ledger 服务端一键安装（DEPLOY-UX A 段）
#
# 用法（新主机）：
#   curl -fsSL <中心仓raw或本机路径>/scripts/install-server.sh | bash -s -- [选项]
# 或下载后：
#   ./install-server.sh [--dry-run] [--yes] [--dir PATH] [--repo URL]
#                       [--role hub|worker] [--non-interactive]
#
# 两种角色：
#   hub    独立 realm 中心：账本 + API + 调度器 + 注册表 + 飞书监听（全装）
#   worker 加入现有 realm 的从节点：只装桥（引导走 B 段 install-bridge.sh）
#
# 铁律：
#   - 私钥/凭证只落 $INSTALL_DIR/data/（0600），永不入库、永不出日志
#   - 每步失败即停（set -e），报错带步骤名
#   - 幂等：已装组件检测后跳过
#   - --dry-run 只打印不执行
# ============================================================================
set -euo pipefail

# ---------- 常量（可被环境变量覆盖） ----------
DEFAULT_REPO="ssh://larry@100.111.255.71/~/git-repos/task-ledger.git"
DEFAULT_REGISTRY_REPO="ssh://larry@100.111.255.71/~/git-repos/cotyk-registry.git"
LEDGER_PORT="${LEDGER_PORT:-9300}"        # 账本 API + 管理台
REGISTRY_PORT="${REGISTRY_PORT:-9400}"    # 联邦注册表
ADMIN_TOKEN_FILE="admin.token"            # data/ 下管理台/API 凭证文件名

# ---------- 全局状态（测试钩子：source 后覆写） ----------
DRY_RUN=0
ASSUME_YES=0
NON_INTERACTIVE=0
INSTALL_DIR=""
REPO_URL=""
REGISTRY_REPO_URL=""
ROLE=""
TAILSCALE_HOST=""
REGISTER_SERVICE=1
FEISHU_APP_ID=""
FEISHU_APP_SECRET=""
FEISHU_CHAT_ID=""
STEP_LOG=()          # 执行过的步骤名（幂等检测用）
RUN_LOG_FILE=""      # 全程日志文件

log()  { printf '[install-server] %s\n' "$*"; }
warn() { printf '[install-server][WARN] %s\n' "$*" >&2; }
die()  { printf '[install-server][ERROR] %s\n' "$*" >&2; exit 1; }

# 执行封装：dry-run 只打印；每步记入 STEP_LOG
run() {
    if [ "$DRY_RUN" = "1" ]; then
        printf '[dry-run] %s\n' "$*"
        return 0
    fi
    log "RUN: $*"
    "$@"
}

# 只读探测：不受 dry-run 影响（本机状态查询必须真跑）
probe() { "$@"; }

# 交互提问（非交互/yes 模式用默认值）
ask() {
    # $1=提示  $2=默认值
    local prompt="$1" default="$2" reply
    if [ "$NON_INTERACTIVE" = "1" ] || [ "$ASSUME_YES" = "1" ]; then
        printf '%s\n' "$default"
        return 0
    fi
    read -r -p "$prompt [$default]: " reply
    printf '%s\n' "${reply:-$default}"
}

have() { command -v "$1" >/dev/null 2>&1; }

STATE_FILE() { printf '%s' "${INSTALL_DIR}/.install-state"; }

# 访谈结果落盘：ssh 重入时（--phase hub-install）从这里恢复，不再提问。
# $1 可选：目标文件路径（默认 INSTALL_DIR/.install-state）
write_state() {
    [ "$DRY_RUN" = "1" ] && return 0
    local f="${1:-$(STATE_FILE)}"
    mkdir -p "$(dirname "$f")"
    umask 077
    cat > "$f" <<EOF
ROLE=$ROLE
REPO_URL=$REPO_URL
REGISTRY_REPO_URL=$REGISTRY_REPO_URL
TAILSCALE_HOST=$TAILSCALE_HOST
REGISTER_SERVICE=$REGISTER_SERVICE
FEISHU_APP_ID=$FEISHU_APP_ID
FEISHU_APP_SECRET=$FEISHU_APP_SECRET
FEISHU_CHAT_ID=$FEISHU_CHAT_ID
LEDGER_PORT=$LEDGER_PORT
REGISTRY_PORT=$REGISTRY_PORT
EOF
    chmod 600 "$f"
}

load_state() {
    local f
    f="${1:-$(STATE_FILE)}"
    [ -f "$f" ] || die "状态文件不存在: $f（先跑访谈阶段）"
    # shellcheck disable=SC1090
    . "$f"
    export LEDGER_PORT REGISTRY_PORT
}

step_done() {
    # 幂等检测：步骤名已在日志中
    local name="$1"
    local s
    for s in "${STEP_LOG[@]:-}"; do
        [ "$s" = "$name" ] && return 0
    done
    return 1
}

mark_step() { STEP_LOG+=("$1"); }

# ---------- 参数解析 ----------
usage() {
    sed -n '2,14p' "$0"
    exit "${1:-0}"
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --dry-run)       DRY_RUN=1 ;;
            --yes|-y)        ASSUME_YES=1 ;;
            --non-interactive) NON_INTERACTIVE=1 ;;
            --dir)           INSTALL_DIR="${2:?--dir 需要参数}"; shift ;;
            --repo)          REPO_URL="${2:?--repo 需要参数}"; shift ;;
            --registry-repo) REGISTRY_REPO_URL="${2:?--registry-repo 需要参数}"; shift ;;
            --role)          ROLE="${2:?--role 需要 hub|worker}"; shift ;;
            --host)          TAILSCALE_HOST="${2:?--host 需要参数}"; shift ;;
            --no-registry)   REGISTER_SERVICE=0 ;;
            --help|-h)       usage 0 ;;
            *) die "未知参数: $1（--help 查看用法）" ;;
        esac
        shift
    done
    REPO_URL="${REPO_URL:-$DEFAULT_REPO}"
    REGISTRY_REPO_URL="${REGISTRY_REPO_URL:-$DEFAULT_REGISTRY_REPO}"
    [ -n "$INSTALL_DIR" ] || INSTALL_DIR="${INSTALL_DIR:-$HOME/task-ledger}"
}

# ---------- 前置探测（step 0） ----------
pkg_hint() {
    # 按发行版给安装提示
    if have apt-get; then
        echo "sudo apt-get install -y $1"
    elif have pacman; then
        echo "sudo pacman -S --noconfirm $1"
    elif have brew; then
        echo "brew install $1"
    elif have dnf; then
        echo "sudo dnf install -y $1"
    else
        echo "<你的包管理器> install $1"
    fi
}

detect_py() {
    # python3.11+ 优先序：python3.13/3.12/3.11/3
    local c
    for c in python3.13 python3.12 python3.11 python3; do
        if have "$c"; then
            "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
                && { echo "$c"; return 0; }
        fi
    done
    return 1
}

port_free() {
    # $1=端口；本机占用探测（ss 或 python 兜底）
    local port="$1"
    if have ss; then
        ! ss -tlnH "sport = :$port" 2>/dev/null | grep -q .
    else
        ! python3 -c "import socket,sys;s=socket.socket();
sys.exit(0 if s.connect_ex(('127.0.0.1',$port))!=0 else 1)" 2>/dev/null
    fi
}

precheck() {
    log "== 步骤 0：前置探测 =="
    local missing=0

    if PYBIN="$(detect_py)"; then
        log "python: $($PYBIN -V 2>&1) ($PYBIN)"
    else
        warn "缺少 python3.11+。"
        warn "  安装提示: $(pkg_hint python3.12)  (或 python3.11/python3.13)"
        missing=1
    fi

    if have git; then
        log "git: $(git --version)"
    else
        warn "缺少 git。安装提示: $(pkg_hint git)"
        missing=1
    fi

    # 端口探测：hub 需要 9300/9400；22(ssh) 仅提示
    if [ "$ROLE" = "hub" ]; then
        local p
        for p in "$LEDGER_PORT" "$REGISTRY_PORT"; do
            if port_free "$p"; then
                log "端口 $p: 可用"
            else
                warn "端口 $p 已被占用（需释放或改 LEDGER_PORT/REGISTRY_PORT 环境变量后重跑）"
                missing=1
            fi
        done
    fi
    if ! port_free 22 && ! have ssh; then
        warn "未检测到 ssh/sshd——克隆 ssh:// 中心仓可能失败（可改用 https 或本地路径 --repo）"
    fi

    if [ "$missing" = "1" ]; then
        die "前置依赖不满足，按上方提示安装后重跑（--dry-run 可先看全流程）"
    fi
    mark_step precheck
}

# ---------- 交互式最少提问（step 1） ----------
interview() {
    log "== 步骤 1：交互确认 =="
    if [ -z "$ROLE" ]; then
        ROLE="$(ask "本机角色：hub=独立 realm 中心（全装）/ worker=从节点（只装桥，走 B 段）" "hub")"
    fi
    case "$ROLE" in
        hub|worker) ;;
        *) die "--role 只能是 hub 或 worker（收到: $ROLE）" ;;
    esac
    log "角色: $ROLE"

    TAILSCALE_HOST="$(ask "tailscale 主机名（注册表 host_name 用；ts-hostname 失败则手填）" "${TAILSCALE_HOST:-$(hostname -s 2>/dev/null || echo host)}")"

    if [ "$ROLE" = "hub" ]; then
        log "中心仓: $REPO_URL"
        log "注册表仓: $REGISTRY_REPO_URL"
        if [ "$NON_INTERACTIVE" != "1" ] && [ "$ASSUME_YES" != "1" ] \
           && [ "$DRY_RUN" != "1" ]; then
            local yn
            read -r -p "使用以上仓库地址？[Y/n]: " yn
            case "$yn" in
                n*|N*) REPO_URL="$(ask "中心仓地址" "$REPO_URL")"
                       REGISTRY_REPO_URL="$(ask "注册表仓地址" "$REGISTRY_REPO_URL")" ;;
            esac
        fi
        # 把本次确认写进状态文件，供 --phase interview（ssh 重入）恢复
        if [ "$DRY_RUN" != "1" ]; then
            write_state
        fi
        if [ "$REGISTER_SERVICE" = "1" ]; then
            FEISHU_APP_ID="$(ask "飞书 app_id（无则回车，跳过 feishu 服务）" "")"
            if [ -n "$FEISHU_APP_ID" ]; then
                FEISHU_APP_SECRET="$(ask "飞书 app_secret" "")"
                FEISHU_CHAT_ID="$(ask "飞书 chat_id" "")"
            else
                REGISTER_SERVICE=0
                warn "未提供飞书凭证：跳过 cotyk-feishu 服务（后续可补 data/runner.json 再装）"
            fi
            if [ "$DRY_RUN" != "1" ]; then
                write_state   # feishu 选择也入库
            fi
        fi
    fi
    mark_step interview
}

# ---------- hub：克隆账本 + 裸仓镜像（step 2） ----------
setup_repos() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 2：克隆账本 + 建裸仓镜像 =="
    if [ -d "$INSTALL_DIR/.git" ]; then
        log "已存在 $INSTALL_DIR（git 仓库）——跳过克隆"
    else
        # 清掉上次中断留下的状态文件，保证克隆目标是空目录
        rm -f "$(STATE_FILE)"
        rmdir "$INSTALL_DIR" 2>/dev/null || true
        run git clone "$REPO_URL" "$INSTALL_DIR"
    fi
    # 裸仓镜像：供从节点/工作机以 file:// 或 ssh 引用
    local bare
    bare="$HOME/git-repos/task-ledger.git"
    if [ -d "$bare" ]; then
        log "裸仓镜像已存在: $bare ——跳过"
    else
        run mkdir -p "$HOME/git-repos"
        run git clone --bare "$INSTALL_DIR" "$bare"
        log "裸仓镜像: $bare"
    fi
    mark_step setup_repos
}

# ---------- hub：python venv + 依赖（step 3） ----------
setup_venv() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 3：python venv + 依赖 =="
    if [ -x "$INSTALL_DIR/.venv/bin/python" ]; then
        log "venv 已存在 ——跳过"
    else
        run "$PYBIN" -m venv "$INSTALL_DIR/.venv"
    fi
    # 依赖：按包名幂等安装（已装自动跳过）
    run "$INSTALL_DIR/.venv/bin/pip" install -q --upgrade pip
    run "$INSTALL_DIR/.venv/bin/pip" install -q fastapi 'uvicorn[standard]' \
        pydantic cryptography
    mark_step setup_venv
}

# ---------- hub：初始化 SQLite + realm 密钥（step 4） ----------
init_db_and_realm() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 4：初始化 SQLite + realm 密钥对（Ed25519，0600） =="
    run mkdir -p "$INSTALL_DIR/data"
    run "$INSTALL_DIR/.venv/bin/python" - "$INSTALL_DIR" <<'PY'
import os, sys
root = sys.argv[1]
sys.path.insert(0, root)
os.chdir(root)
from ledger.core import Ledger                     # 打开即建库 + migrate_up
L = Ledger(os.path.join(root, "data", "task-ledger.db"))
from ledger.realm_identity import ensure_realm_identity, realm_key_path
key_path = realm_key_path(os.path.join(root, "data"))
realm_id, epoch = ensure_realm_identity(L.conn, key_path=key_path)
os.chmod(key_path, 0o600)
print(f"REALM realm_id={realm_id} epoch={epoch} key={key_path}")
L.conn.close()
PY
    [ "$DRY_RUN" = "1" ] || chmod 600 "$INSTALL_DIR/data/realm_signing.key" 2>/dev/null || true
    [ "$DRY_RUN" = "1" ] || chmod 700 "$INSTALL_DIR/data" 2>/dev/null || true
    mark_step init_db_and_realm
}

# ---------- hub：管理员 token + runner.json（step 5） ----------
write_config() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 5：管理员 token + runner.json =="
    local token_file="$INSTALL_DIR/data/$ADMIN_TOKEN_FILE"
    if [ "$DRY_RUN" != "1" ] && [ ! -s "$token_file" ]; then
        ( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' \
            > "$token_file" ) || die "生成 admin token 失败"
        chmod 600 "$token_file"
        log "admin token 已生成: data/$ADMIN_TOKEN_FILE（0600，勿入库/勿外发）"
    else
        log "admin token: ${token_file}（已存在或 dry-run，跳过生成）"
    fi

    if [ -f "$INSTALL_DIR/data/runner.json" ]; then
        log "runner.json 已存在 ——跳过（幂等）"
    else
        local feishu_json='{}'
        if [ -n "$FEISHU_APP_ID" ]; then
            feishu_json=$(python3 -c 'import json,sys; print(json.dumps({
                "app_id": sys.argv[1], "app_secret": sys.argv[2],
                "chat_id": sys.argv[3]}))' \
                "$FEISHU_APP_ID" "$FEISHU_APP_SECRET" "$FEISHU_CHAT_ID")
        fi
        # runner 需要 feishu 段；无凭证时填占位（runner 启动读不到会 tick 报错但不退出）
        [ -n "$FEISHU_APP_ID" ] || feishu_json='{"app_id":"","app_secret":"","chat_id":""}'
        [ "$DRY_RUN" = "1" ] && { log "[dry-run] 写 $INSTALL_DIR/data/runner.json"; mark_step write_config; return 0; }
        mkdir -p "$INSTALL_DIR/data"
        cat > "$INSTALL_DIR/data/runner.json.tmp" <<EOF
{
  "ledger_db": "data/task-ledger.db",
  "tick_seconds": 20,
  "bridges": {},
  "feishu": $feishu_json
}
EOF
        run mv "$INSTALL_DIR/data/runner.json.tmp" "$INSTALL_DIR/data/runner.json"
        chmod 600 "$INSTALL_DIR/data/runner.json"
        log "runner.json 已写入（0600；bridges 空表，桥由 B 段向导装完后再登记）"
    fi
    mark_step write_config
}

# ---------- hub：systemd 三服务模板（step 6） ----------
systemd_unit() {
    # $1=单元名  $2=Description  $3=ExecStart  $4=Environment 或 '-'
    local name="$1" desc="$2" exec_start="$3" env_line="$4"
    # SYSTEMD_USER_DIR：测试钩子（沙箱写覆盖 HOME 时单元落这里）；
    # 生产默认 ~/.config/systemd/user
    local dir="${SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}"
    local unit="$dir/$name.service"
    if [ "$DRY_RUN" = "1" ]; then
        printf '[dry-run] 写 %s\n' "$unit"
        return 0
    fi
    mkdir -p "$dir"
    {
        echo "[Unit]"
        echo "Description=$desc"
        echo "After=network-online.target"
        echo
        echo "[Service]"
        echo "Type=simple"
        echo "WorkingDirectory=$INSTALL_DIR"
        if [ "$env_line" != "-" ]; then
            echo "Environment=$env_line"
        fi
        echo "ExecStart=$exec_start"
        echo "Restart=always"
        echo "RestartSec=10"
        echo
        echo "[Install]"
        echo "WantedBy=default.target"
    } > "$unit"
    log "单元已写: $unit"
}

install_services() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 6：systemd user 服务（runner / inbox / feishu）=="
    local py="$INSTALL_DIR/.venv/bin/python"
    systemd_unit cotyk-runner "task-ledger scheduler runner (调度器)" \
        "$py -m ledger.runner" \
        "LEDGER_DATA_DIR=$INSTALL_DIR/data"
    systemd_unit cotyk-inbox "task-ledger API + admin (inbox/API/管理台 :$LEDGER_PORT)" \
        "$py ledger/api.py" \
        "LEDGER_API_HOST=0.0.0.0 LEDGER_API_PORT=$LEDGER_PORT LEDGER_DATA_DIR=$INSTALL_DIR/data LEDGER_REGISTRY_URL=http://127.0.0.1:$REGISTRY_PORT"
    if [ "$REGISTER_SERVICE" = "1" ] && [ -n "$FEISHU_APP_ID" ]; then
        systemd_unit cotyk-feishu "task-ledger Feishu dispatch listener (飞书派工)" \
            "$py -m ledger.feishu_dispatch" \
            "LEDGER_DATA_DIR=$INSTALL_DIR/data"
    else
        log "feishu 凭证未提供 ——跳过 cotyk-feishu 单元"
    fi
    mark_step install_services
}

enable_services() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 6b：enable + start 服务（幂等）=="
    if [ -n "${SYSTEMD_USER_DIR:-}" ]; then
        warn "SYSTEMD_USER_DIR 已设（测试钩子）：跳过 systemctl enable/start，单元仅落盘"
        return 0
    fi
    if ! have systemctl; then
        warn "无 systemctl（macOS?）：单元已写到 ~/.config/systemd/user 但无法启用。"
        warn "  macOS 请用 launchd 或手动跑：$INSTALL_DIR/.venv/bin/python ledger/api.py"
        return 0
    fi
    local units=(cotyk-runner.service cotyk-inbox.service)
    if [ "$REGISTER_SERVICE" = "1" ] && [ -n "$FEISHU_APP_ID" ]; then
        units+=(cotyk-feishu.service)
    fi
    local u
    for u in "${units[@]}"; do
        run systemctl --user daemon-reload
        run systemctl --user enable --now "$u"
    done
    # linger：用户会话外常驻（重启自启）
    if have loginctl && [ "$DRY_RUN" != "1" ]; then
        if ! loginctl show-user "$USER" -p Linger --value 2>/dev/null | grep -q yes; then
            warn "未开 linger：重启后 user 服务不自启。"
            warn "  修复: sudo loginctl enable-linger $USER"
        else
            log "linger: 已开启"
        fi
    fi
    mark_step enable_services
}

# ---------- hub：registry venv + 服务（step 7） ----------
install_registry() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 7：联邦注册表（cotyk-registry :$REGISTRY_PORT）=="
    local rdir="$HOME/cotyk-registry"
    if [ -d "$rdir/.git" ]; then
        log "注册表目录已存在: $rdir ——跳过克隆"
    else
        [ -e "$rdir" ] && die "$rdir 已存在且不是 git 仓库"
        run git clone "$REGISTRY_REPO_URL" "$rdir"
    fi
    if [ -x "$rdir/.venv/bin/python" ]; then
        log "registry venv 已存在 ——跳过"
    else
        run "$PYBIN" -m venv "$rdir/.venv"
    fi
    run "$rdir/.venv/bin/pip" install -q --upgrade pip
    run "$rdir/.venv/bin/pip" install -q fastapi 'uvicorn[standard]' pynacl pydantic
    systemd_unit cotyk-registry "cotyk federation registry (:$REGISTRY_PORT)" \
        "$rdir/.venv/bin/python -m registry --port $REGISTRY_PORT" \
        "REGISTRY_DB=$rdir/registry.db"
    mark_step install_registry
}

# ---------- 收尾：防火墙提示 + 配对信息（step 8） ----------
firewall_hint() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 8：防火墙提示 =="
    if have ufw; then
        warn "ufw 检测：可能需要放行 tailscale 内访问："
        warn "  sudo ufw allow in on tailscale0 to any port $LEDGER_PORT"
        warn "  sudo ufw allow in on tailscale0 to any port $REGISTRY_PORT"
    elif have firewall-cmd; then
        warn "firewalld 检测：可能需要放行："
        warn "  sudo firewall-cmd --permanent --add-port=$LEDGER_PORT/tcp --add-port=$REGISTRY_PORT/tcp && sudo firewall-cmd --reload"
    elif have iptables; then
        warn "iptables 主机：确认 $LEDGER_PORT/$REGISTRY_PORT 在 tailscale 网段可达"
    else
        log "未识别防火墙工具（macOS/无防火墙）：默认仅本机回环，tailscale 内可达性请自查"
    fi
}

# 终端"二维码"（无 qrencode 时退化为链接文本；契约只承诺 ASCII 码/指纹）
qr_hint() {
    [ "$ROLE" = "hub" ] || return 0
    log "== 步骤 9：配对信息 =="
    if [ "$DRY_RUN" = "1" ]; then
        log "（dry-run）此处将打印管理台地址 + realm 公钥指纹 + 配对引导"
        return 0
    fi
    local fp admin_addr registry_addr realm_id
    fp="$("$INSTALL_DIR/.venv/bin/python" - "$INSTALL_DIR" <<'PY'
import os, sys, hashlib
root = sys.argv[1]
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
seed = bytes.fromhex(open(os.path.join(root, "data", "realm_signing.key")).read().strip())
pk = Ed25519PrivateKey.from_private_bytes(seed)
print(hashlib.sha256(pk.public_key().public_bytes_raw()).hexdigest()[:16])
PY
)"
    realm_id="$("$INSTALL_DIR/.venv/bin/python" - "$INSTALL_DIR" <<'PY'
import os, sqlite3, sys
root = sys.argv[1]
c = sqlite3.connect(os.path.join(root, "data", "task-ledger.db"))
c.row_factory = sqlite3.Row
r = c.execute("SELECT realm_id FROM realm_state LIMIT 1").fetchone()
print(r["realm_id"] if r else "?")
PY
)"
    admin_addr="http://$TAILSCALE_HOST:$LEDGER_PORT/admin"
    registry_addr="http://$TAILSCALE_HOST:$REGISTRY_PORT"
    cat <<EOF

================ 安装完成（hub） ================
管理台:        $admin_addr
API:           http://$TAILSCALE_HOST:$LEDGER_PORT/api/v1/health
注册表:        $registry_addr
realm_id:      $realm_id
realm 指纹:    sha256:${fp}…  （完整公钥见库里 realm_identity 表）

【配对引导】新主机装桥（B 段向导）：
  1. 打开管理台 $admin_addr → 主机目录 →「+ 添加桥」
  2. 向导生成一键命令（预填 bridge_id/token/中心地址）
  3. 粘贴到新主机跑完，主机目录该桥亮起"新"→ 去授权 capability

私钥文件（0600，勿入库/勿外发）：
  $INSTALL_DIR/data/realm_signing.key
  $INSTALL_DIR/data/$ADMIN_TOKEN_FILE
=================================================

EOF
}

# ---------- worker：引导走 B 段 ----------
worker_guidance() {
    [ "$ROLE" = "worker" ] || return 0
    log "== worker 角色：只装桥，引导走 B 段 =="
    cat <<EOF

================ worker（从节点）================
本机不装账本/注册表。装桥请用管理台向导生成一键命令：
  1. 打开中心管理台 http://<hub主机>:$LEDGER_PORT/admin
  2. 主机目录 →「+ 添加桥」→ 选 OS/CLI → 复制命令
  3. 本机粘贴执行（scripts/install-bridge.sh，B 段交付）

=================================================

EOF
    mark_step worker_guidance
}

# ---------- 主流程 ----------
# ssh 重入的 hub 安装体（INSTALL_DIR/ROLE/端口均已就绪）
ssh_non_interactive_install() {
    case "$ROLE" in
        hub)
            setup_repos
            setup_venv
            init_db_and_realm
            write_config
            install_services
            install_registry
            enable_services
            firewall_hint
            qr_hint
            ;;
        worker)
            worker_guidance
            ;;
    esac
    log "全部步骤完成（角色=$ROLE）。"
}

main() {
    # --phase hub-install：ssh 非交互重入（INSTALL_DIR 经 env 传入）
    if [ "${1:-}" = "--phase" ]; then
        INSTALL_DIR="${INSTALL_DIR:?--phase 需要 INSTALL_DIR 环境变量}"
        # 状态文件统一在本机固定路径（INSTALL_DIR 可能指向远端）
        load_state "$HOME/.cotyk-install-server.state"
        mkdir -p "${INSTALL_DIR}"
        log "（重入 hub-install，状态来自 $HOME/.cotyk-install-server.state）"
        ssh_non_interactive_install
        return $?
    fi
    parse_args "$@"
    RUN_LOG_FILE="${TMPDIR:-/tmp}/install-server.$$.log"
    log "日志: $RUN_LOG_FILE"
    exec 9>>"$RUN_LOG_FILE"
    # 只记录步骤名，不记录敏感输出
    STEP_LOG=()

    precheck
    interview

    if [ "$ROLE" = "hub" ]; then
        # 交互式本体只负责访谈（装在哪台主机由 INSTALL_DIR 决定）；
        # hub 实体安装经 ssh 重入非交互阶段（INSTALL_DIR 指向本机时 ssh 到 127.0.0.1）。
        if [ -n "${SSH_CONNECTION:-}" ] || [ -n "${SSH_TTY:-}" ]; then
            die "检测到已在 ssh 会话内，拒绝再次 ssh（请在目标主机直接跑本脚本）"
        fi
        local host self
        host="$(printf '%s' "$INSTALL_DIR" | cut -d/ -f1-3)"
        self="$(printf '%s' "$HOME" | cut -d/ -f1-3)"
        if [ "$host" = "$self" ]; then
            host="127.0.0.1"
        fi
        log "hub 安装经 ssh 重入: INSTALL_DIR=$INSTALL_DIR (host=$host)"
        # 状态文件写本机（INSTALL_DIR 指向远端时其目录尚不存在），
        # 重入阶段用绝对路径 source
        write_state "$HOME/.cotyk-install-server.state"
        if [ "$DRY_RUN" = "1" ]; then
            # dry-run：本地展开重入段，打印全部步骤（不落盘）
            printf '[dry-run] ssh %s INSTALL_DIR=%s bash -s -- --phase hub-install\n' \
                "$host" "$INSTALL_DIR"
            ssh_non_interactive_install
        elif [ "$host" = "127.0.0.1" ]; then
            # INSTALL_DIR 在本机：免 ssh，直接本进程执行重入段
            # （ssh 到 127.0.0.1 会起非交互 shell 丢掉 HOME 覆盖，装错位置）
            log "INSTALL_DIR 在本机 —— 免 ssh 直接执行"
            ssh_non_interactive_install
        else
            ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$host" \
                "INSTALL_DIR='$INSTALL_DIR' bash -s -- --phase hub-install" \
                < "$0" || die "ssh 重入安装失败（见上方日志）"
        fi
        return 0
    fi

    ssh_non_interactive_install
}

# 直接执行（非 source）时进主流程
if [ "${0##*/}" = "install-server.sh" ] || [[ "$0" == *install-server.sh ]]; then
    main "$@"
fi
