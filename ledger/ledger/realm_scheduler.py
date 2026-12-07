"""ADR-REALM §7-6：realm 调度器实例生命周期（provision 自动化段）。

背景（2026-11-30 owner 定性：机制问题）：provision_realm 只建库/注册/token，
调度器不拉起——family realm 长期无调度器（任务派了永远 pending），靠人手补
实例（systemd 独立单元 + python -c 覆盖 RUNNER_CFG 的临时形态）。本模块把
「建 realm 必有调度器」机制化：

1. runner.json 骨架：data/realms/<realm>/runner.json，bridges 子集 =
   bridge_registry 归属本 realm ∪ bridge_realm_grants 共享桥（复用
   bridge_registry.bridges_for_realm 同口径）。
2. systemd 拉起：Linux + systemctl --user 可用 → enable --now
   task-ledger-scheduler@<realm>（模板单元 deploy/task-ledger-scheduler@.service）；
   不可用（mac 开发机）→ warn + 写【手工启动指引】到 realm 目录 README。
3. 健康验证：30s 内 realm 库 realm_control_plane_lease 出现 holder 行 →
   events 记 realm.scheduler_provisioned；超时记告警事件（不阻断 provision）。
4. 幂等纳管：实例已在跑（含 family 的 task-ledger-scheduler-<realm> 旧
   形态）→ 只检测只报告，绝不 start 第二个实例——控制面租约会拦双写，
   但纳管报告必须明示旧形态待迁移。

铁律：本模块任何失败不阻断 provision（调度器可事后补拉），失败细节进报告。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ledger.realm_db import DEFAULT_REALM, RealmDatabaseRouter, validate_realm_id

TEMPLATE_UNIT = "task-ledger-scheduler@.service"
INSTANCE_UNIT_PREFIX = "task-ledger-scheduler@"
# family 现状形态：独立单元 task-ledger-scheduler-<realm>.service
LEGACY_UNIT_PREFIX = "task-ledger-scheduler-"
HEALTH_TIMEOUT_S = 30
HEALTH_POLL_INTERVAL_S = 2
MANUAL_GUIDE_TEMPLATE = """# realm 调度器手工启动指引（{realm}）

本机无 systemd（或 systemctl --user 不可用），provision 未自动拉起调度器。
手工启动（前台验证形态）：

    cd <task-ledger 仓根>
    python3 -m ledger.runner --config data/realms/{realm}/runner.json

Linux hub 常驻形态（146 等）：

    cp deploy/task-ledger-scheduler@.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now task-ledger-scheduler@{realm}

健康判据：30s 内本目录 task-ledger.db 的 realm_control_plane_lease
出现 holder 行（runner:<pid>）。
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_cmd(cmd: list[str], timeout: int = 10) -> tuple[int, str]:
    """默认 systemctl 执行器：返回 (rc, 合并输出)。测试可注入。"""
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr)


def detect_systemd(runner=_run_cmd) -> bool:
    """systemctl --user 可用判定（Linux 且 user 实例活着）。"""
    if sys.platform != "linux":
        return False
    try:
        rc, out = runner(["systemctl", "--user", "is-system-running"])
        return rc == 0 or (rc == 1 and "degraded" in out)
    except (OSError, subprocess.SubprocessError):
        return False


def find_running_instance(runner=_run_cmd, realm_id: str | None = None) -> dict | None:
    """探测已在跑的本族调度器实例（幂等纳管入口）。

    返回 {"unit", "form"}：form="template"（task-ledger-scheduler@<realm>）
    或 "legacy"（task-ledger-scheduler-<realm> 独立单元，family 现状）；
    无实例 → None。realm_id 给定时只认本 realm 的实例。
    """
    try:
        rc, out = runner(["systemctl", "--user", "list-units", "--plain",
                          "--no-legend", "--no-pager",
                          "task-ledger-scheduler*"])
    except (OSError, subprocess.SubprocessError):
        return None
    if rc != 0:
        return None
    for line in out.splitlines():
        unit = line.strip().split(None, 1)
        if not unit:
            continue
        name = unit[0]
        form = None
        if name.startswith(INSTANCE_UNIT_PREFIX):
            form = "template"
        elif name.startswith(LEGACY_UNIT_PREFIX) and name.endswith(".service"):
            form = "legacy"
        if form is None:
            continue
        unit_realm = name[len(INSTANCE_UNIT_PREFIX if form == "template"
                              else LEGACY_UNIT_PREFIX):-len(".service")]
        if realm_id is not None and unit_realm != realm_id:
            continue
        return {"unit": name, "form": form}
    return None


def write_realm_runner_skeleton(router: RealmDatabaseRouter, realm_id: str, *,
                                conn=None) -> dict:
    """生成 data/realms/<realm>/runner.json 骨架（幂等：已存在不覆盖）。

    bridges 子集与派单路由同口径：bridge_registry.realm_id=本 realm
    ∪ bridge_realm_grants 共享桥（bridge_registry.bridges_for_realm）；
    base/token_file 缺失的桥跳过（进 warnings，桥登记后补跑 provision
    幂等重开或手填）。
    """
    validate_realm_id(realm_id)
    cfg_path = router.data_root / "realms" / realm_id / "runner.json"
    warnings: list[str] = []
    if cfg_path.exists():
        return {"cfg_path": str(cfg_path), "created": False,
                "bridges": [], "warnings": []}
    bridges: dict = {}
    own_conn = False
    if conn is None:
        from ledger import db as _db
        default_db = router.realm_db_path(DEFAULT_REALM)
        if default_db.exists():
            conn = _db.connect(default_db)
            conn.row_factory = sqlite3.Row
            own_conn = True
    if conn is not None:
        from ledger import bridge_registry as _br
        try:
            for row in _br.bridges_for_realm(conn, realm_id):
                if not row.get("base_url") or not row.get("token_file"):
                    warnings.append(
                        f"桥 {row['bridge_id']} 缺 base_url/token_file，未入骨架")
                    continue
                bridges[row["bridge_id"]] = {
                    "base": row["base_url"],
                    "token_file": row["token_file"],
                    "default_model": row.get("default_model") or "",
                }
        finally:
            if own_conn:
                conn.close()
    cfg = {
        "ledger_db": f"data/realms/{realm_id}/task-ledger.db",
        "tick_seconds": 20,
        "bridges": bridges,
    }
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    return {"cfg_path": str(cfg_path), "created": True,
            "bridges": sorted(bridges), "warnings": warnings}


def _write_manual_guide(router: RealmDatabaseRouter, realm_id: str) -> Path:
    readme = router.data_root / "realms" / realm_id / "README"
    readme.parent.mkdir(parents=True, exist_ok=True)
    readme.write_text(MANUAL_GUIDE_TEMPLATE.format(realm=realm_id),
                      encoding="utf-8")
    return readme


def poll_lease_holder(db_path: Path, *, deadline_s: int = HEALTH_TIMEOUT_S,
                      interval_s: float = HEALTH_POLL_INTERVAL_S,
                      sleep=time.sleep) -> bool:
    """健康验证：deadline 内 realm 库 realm_control_plane_lease 出现
    holder 行（调度器首 tick 持租约）→ True；超时 → False。"""
    deadline = time.monotonic() + deadline_s
    while True:
        try:
            from ledger import db as _db
            # WAL 库 read_only（mode=ro 无 -shm 写权）读不到最新帧，这里
            # 用普通连接只 SELECT
            conn = _db.connect(db_path)
            conn.row_factory = sqlite3.Row
            try:
                row = conn.execute(
                    "SELECT holder FROM realm_control_plane_lease LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
            if row and row["holder"]:
                return True
        except Exception:
            pass  # 库暂不可读/表未建——按未就绪继续轮询
        if time.monotonic() >= deadline:
            return False
        sleep(interval_s)


def _record_event(db_path: Path, event_type: str, payload: dict) -> None:
    """realm 库 events 落调度器开通/告警事件（失败不外抛）。"""
    try:
        from ledger import db as _db
        from ledger import event_writer
        conn = _db.connect(db_path)
        try:
            event_writer.insert_event(
                conn, "realm", "scheduler", event_type,
                actor_type="system", occurred_at=_now(), recorded_at=_now(),
                payload=payload)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def ensure_realm_scheduler(router: RealmDatabaseRouter, realm_id: str, *,
                           runner=_run_cmd) -> dict:
    """provision 后调度器实例保障（幂等；失败不阻断 provision）。

    报告 action 取值：
    - started：模板实例已 enable --now，附 health（ok/timeout）；
    - already_running：模板实例已在跑（纳管，不动）；
    - adopted_legacy：旧形态独立单元在跑（family 现状）——绝不 start
      模板实例防双开；报告明示待迁移 scripts/migrate-realm-scheduler.sh；
    - degraded_no_systemd：无 systemd，README 手工指引已写；
    - error：探测/启动异常（细节在 error）。
    """
    validate_realm_id(realm_id)
    report: dict = {"realm_id": realm_id, "action": "error", "warnings": []}
    db_path = router.realm_db_path(realm_id)
    try:
        sk = write_realm_runner_skeleton(router, realm_id)
        report["runner_cfg"] = sk["cfg_path"]
        report["skeleton_created"] = sk["created"]
        report["warnings"].extend(sk["warnings"])

        existing = find_running_instance(runner, realm_id)
        if existing:
            report["action"] = ("already_running" if existing["form"] == "template"
                                else "adopted_legacy")
            report["unit"] = existing["unit"]
            report["health"] = "skipped"
            if existing["form"] == "legacy":
                report["warnings"].append(
                    f"检测到旧形态实例 {existing['unit']} 在跑——已纳管不双开；"
                    "请择机 scripts/migrate-realm-scheduler.sh "
                    f"{realm_id} 迁移到模板形态")
            return report

        if not detect_systemd(runner):
            readme = _write_manual_guide(router, realm_id)
            report["action"] = "degraded_no_systemd"
            report["manual_guide"] = str(readme)
            report["health"] = "skipped"
            return report

        rc, out = runner(["systemctl", "--user", "enable", "--now",
                          f"{INSTANCE_UNIT_PREFIX}{realm_id}.service"])
        if rc != 0:
            report["action"] = "error"
            report["error"] = f"enable --now 失败 rc={rc}: {out[-500:]}"
            return report
        report["action"] = "started"
        report["unit"] = f"{INSTANCE_UNIT_PREFIX}{realm_id}.service"
        ok = poll_lease_holder(db_path)
        report["health"] = "ok" if ok else "timeout"
        _record_event(db_path, "realm.scheduler_provisioned" if ok
                      else "realm.scheduler_health_timeout",
                      {"realm_id": realm_id, "unit": report["unit"],
                       "runner_cfg": sk["cfg_path"]})
        if not ok:
            report["warnings"].append(
                f"{HEALTH_TIMEOUT_S}s 内 realm 库未见控制面租约 holder 行——"
                f"检查 journalctl --user -u {report['unit']}")
        return report
    except Exception as exc:  # 调度器保障失败绝不阻断 provision
        report["action"] = "error"
        report["error"] = f"{type(exc).__name__}: {exc}"
        return report


# TODO(retire-symmetry)：realm 退役/删除路径尚未实现（provision 无对应
# retire API，admin_api 亦无 DELETE /realms）。实现时必须对称：
#   1) systemctl --user disable --now task-ledger-scheduler@<realm>
#   2) 复用 find_running_instance 清理 legacy 形态实例
# 并同步迁移/归档 data/realms/<realm>/（含 runner.json，勿删 token 文件前
# 先确认无绑定）。见 deploy/README.md「realm 调度器」一节纪律段。
