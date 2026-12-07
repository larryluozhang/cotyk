#!/usr/bin/env bash
# migrate-realm-scheduler.sh — realm 调度器旧形态 → 模板形态迁移（幂等）
#
# 背景（2026-11-30）：family realm 以临时形态在跑（独立单元
# task-ledger-scheduler-<realm>.service + python -c 覆盖 RUNNER_CFG）。
# 本脚本把它切到模板单元 task-ledger-scheduler@<realm>.service
# （provision 自动化终态，见 deploy/README.md「realm 调度器」）。
#
# 用法：scripts/migrate-realm-scheduler.sh [realm]   # 缺省 family
# 前提：repo 根含 deploy/task-ledger-scheduler@.service；Linux + systemd user。
# 安全：控制面租约保证不双写——新实例接管（epoch+1）后旧实例复活即被栅栏；
#       脚本先 stop+disable 旧单元再起新单元，绝不双开。
set -euo pipefail

REALM="${1:-family}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR="${SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}"
LEGACY_UNIT="task-ledger-scheduler-${REALM}.service"
TEMPLATE_UNIT="task-ledger-scheduler@${REALM}.service"
DB="$REPO_DIR/data/realms/${REALM}/task-ledger.db"

log()  { printf '[migrate] %s\n' "$*"; }
warn() { printf '[migrate][warn] %s\n' "$*" >&2; }

command -v systemctl >/dev/null || { warn "无 systemctl（macOS?）——本脚本仅适用 Linux hub"; exit 1; }
[ -f "$REPO_DIR/deploy/task-ledger-scheduler@.service" ] || { warn "模板单元缺失：deploy/task-ledger-scheduler@.service"; exit 1; }
[ -f "$DB" ] || warn "realm 库不存在（$DB）——继续（首次迁移时库可能尚未建）"
[ -f "$REPO_DIR/data/realms/${REALM}/runner.json" ] || \
    warn "data/realms/${REALM}/runner.json 缺失——请先重跑 provision 幂等重开生成骨架，或手填后再迁移"

# 1) 停旧单元（存在才停；幂等）
if systemctl --user list-unit-files "$LEGACY_UNIT" --no-legend 2>/dev/null | grep -q .; then
    log "停旧形态单元 $LEGACY_UNIT"
    systemctl --user stop "$LEGACY_UNIT" || true
    systemctl --user disable "$LEGACY_UNIT" || true
else
    log "无旧形态单元 $LEGACY_UNIT（幂等跳过）"
fi

# 2) 装模板单元（repo 内文件为准，幂等覆盖）
mkdir -p "$UNIT_DIR"
cp "$REPO_DIR/deploy/task-ledger-scheduler@.service" "$UNIT_DIR/"
systemctl --user daemon-reload

# 3) 起新单元
log "enable --now $TEMPLATE_UNIT"
systemctl --user enable --now "$TEMPLATE_UNIT"

# 4) 健康验证：30s 内 realm 库租约出现 holder 行
log "等待控制面租约 holder（≤30s）..."
ok=""
for _ in $(seq 1 15); do
    if [ -f "$DB" ] && python3 -c "
import sqlite3,sys
c=sqlite3.connect('$DB')
r=c.execute('SELECT holder FROM realm_control_plane_lease LIMIT 1').fetchone()
sys.exit(0 if r and r[0] else 1)" 2>/dev/null; then
        ok=1; break
    fi
    sleep 2
done
if [ -n "$ok" ]; then
    log "迁移完成：$TEMPLATE_UNIT 已持 realm 控制面租约"
else
    warn "30s 内未见租约 holder——检查 journalctl --user -u $TEMPLATE_UNIT"
    exit 2
fi
log "收尾提示：旧单元文件如确认不再用，可 rm $UNIT_DIR/$LEGACY_UNIT 后 daemon-reload"
