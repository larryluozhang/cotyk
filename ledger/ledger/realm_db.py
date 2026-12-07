"""ADR-REALM-v1 §7-3：Realm Database Router（账本每 Realm 独立 SQLite）。

铁律（ADR-REALM-v1 §1-D4 / §7-3）：
- 一 Realm 一 SQLite 文件：data/realms/<realm>/task-ledger.db；
- 库选择来自验证后的 Realm Context，绝不来自客户端传参；
- 禁动态拼接路径（realm_id 白名单校验后仍在 data_root 之下复核）；
- 禁 ATTACH 跨库事务（每 realm 独立连接、独立迁移版本）；
- SQLite WAL 不放网络文件系统（部署侧责任，见 ADR §1-D4）。

无缝迁移：现有 default 库（data/task-ledger.db）首次路由时原子 rename 到
data/realms/default/task-ledger.db，旧路径留符号链接，所有既有入口
（LEDGER_DB / ROOT/data/task-ledger.db）零改动继续可用。

Realm 注册表：data/realms/realms.json（M0：realm_id 固定、epoch 递增）。
未注册 realm 一律拒绝——桥/客户端传入的 realm_id 在这里到不了磁盘。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

DEFAULT_REALM = "default"
REALM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DB_FILENAME = "task-ledger.db"
REGISTRY_FILENAME = "realms.json"
SIDECARS = ("", "-wal", "-shm")


class RealmContextError(Exception):
    """Realm Context 验证失败 / realm 未注册 / realm_id 非法。"""


def validate_realm_id(realm_id: str) -> str:
    if not isinstance(realm_id, str) or not REALM_ID_RE.match(realm_id):
        raise RealmContextError(f"非法 realm_id: {realm_id!r}")
    return realm_id


def realm_id_from_context(context) -> str:
    """从验证后的 Realm Context 提取 realm_id（ADR-REALM-002）。

    context 可为 dict 或带 realm_id 属性的对象；缺 realm_id 视为
    上下文未经验证，拒绝——Router 不猜默认值。
    """
    if context is None:
        raise RealmContextError("Realm Context 缺失：拒绝选库")
    if isinstance(context, dict):
        realm_id = context.get("realm_id")
    else:
        realm_id = getattr(context, "realm_id", None)
    if not realm_id:
        raise RealmContextError("Realm Context 未含已验证的 realm_id：拒绝选库")
    return validate_realm_id(realm_id)


class RealmDatabaseRouter:
    def __init__(self, data_root: str | Path):
        self.data_root = Path(data_root).resolve()
        self.realms_root = self.data_root / "realms"
        self.registry_path = self.realms_root / REGISTRY_FILENAME

    # ---------- 注册表 ----------
    def _load_registry(self) -> dict:
        if not self.registry_path.exists():
            return {"realms": {}}
        return json.loads(self.registry_path.read_text())

    def _save_registry(self, registry: dict) -> None:
        self.realms_root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.realms_root, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(registry, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.registry_path)

    def register_realm(self, realm_id: str, *, realm_epoch: int = 1) -> None:
        validate_realm_id(realm_id)
        registry = self._load_registry()
        entry = registry["realms"].get(realm_id)
        if entry:
            if entry.get("realm_epoch", 1) != realm_epoch:
                entry["realm_epoch"] = realm_epoch
                self._save_registry(registry)
            return
        registry["realms"][realm_id] = {"realm_epoch": realm_epoch}
        self._save_registry(registry)

    def is_registered(self, realm_id: str) -> bool:
        return realm_id in self._load_registry().get("realms", {})

    # ---------- 无缝迁移 ----------
    def ensure_default_migration(self) -> Path:
        """把既有 default 库迁为第一个 realm 库（幂等，目录锁防并发）。

        返回 default realm 的库路径；迁移后旧路径为符号链接。
        """
        legacy = self.data_root / DB_FILENAME
        target = self.realm_db_path(DEFAULT_REALM)
        if target.exists() or (legacy.is_symlink() and legacy.resolve() == target):
            self.register_realm(DEFAULT_REALM)
            return target
        lock_dir = self.realms_root / ".migrate.lock"
        self.realms_root.mkdir(parents=True, exist_ok=True)
        try:
            lock_dir.mkdir()  # 原子：并发迁移只有一个成功
        except FileExistsError:
            # 别的进程在迁：等它完成后重查
            while lock_dir.exists() and not target.exists():
                import time
                time.sleep(0.05)
            self.register_realm(DEFAULT_REALM)
            return target
        try:
            if target.exists():
                return target
            target.parent.mkdir(parents=True, exist_ok=True)
            if legacy.exists() and not legacy.is_symlink():
                for suffix in SIDECARS:
                    src = Path(str(legacy) + suffix)
                    if src.exists():
                        os.rename(src, Path(str(target) + suffix))
                # 原子换入符号链接：旧入口继续按原路径打开同一库
                fd, tmp = tempfile.mkstemp(dir=self.data_root, suffix=".lnk")
                os.close(fd)
                os.unlink(tmp)
                os.symlink(target, tmp)
                os.replace(tmp, legacy)
            if not target.exists():
                # 全新部署（无 legacy 库）：建库并跑全量迁移栈——auth/
                # manifest 在 REL 闸门后均为独立迁移，缺跑则新库无
                # capability_grants 等表（realm 隔离测试 17 红实证）
                target.parent.mkdir(parents=True, exist_ok=True)
                from ledger.core import Ledger as _L
                from ledger import auth as _auth_m
                from ledger import change_risk as _cr_m
                from ledger import manifest_disc as _md_m
                from ledger import realm as _realm_m
                from ledger import model_pool as _mp_m
                from ledger import llm_credentials as _lc_m
                _led = _L(str(target))
                try:
                    _auth_m.migrate_up(_led.conn)
                    _realm_m.migrate_up(_led.conn)
                    _mp_m.migrate_up(_led.conn)
                    _lc_m.migrate_up(_led.conn)
                    _md_m.ensure_manifest_schema(_led.conn)
                    _cr_m.ensure_pipeline_schema(_led.conn)
                    # app 审批明文 token 列（api._ensure_approval_token_column
                    # 只对 default 库跑；新 realm 库必须自带，否则 inbox
                    # 审批卡查询即炸）
                    for _col in ("approval_token", "g15_token"):
                        try:
                            _led.conn.execute(
                                f"ALTER TABLE merge_requests"
                                f" ADD COLUMN {_col} TEXT")
                        except Exception:
                            pass
                finally:
                    _led.close()
            self.register_realm(DEFAULT_REALM)
            return target
        finally:
            lock_dir.rmdir()

    # ---------- 选库 ----------
    def realm_db_path(self, realm_id: str) -> Path:
        validate_realm_id(realm_id)
        path = (self.realms_root / realm_id / DB_FILENAME).resolve()
        # 复核：白名单已挡注入，这里再保证解析结果不出 realms_root
        if self.realms_root not in path.parents:
            raise RealmContextError(f"realm 路径越界: {realm_id}")
        return path

    def resolve(self, context) -> Path:
        """按验证后的 Realm Context 选库（唯一授权入口）。

        未注册 realm 拒绝——不落盘、不自动建库，第二 Realm 的开闸
        由注册表显式控制（ADR §5-M5）。
        """
        realm_id = realm_id_from_context(context)
        if not self.is_registered(realm_id):
            raise RealmContextError(f"realm 未注册: {realm_id}")
        return self.realm_db_path(realm_id)

    def open_ledger(self, context):
        """按 Realm Context 打开独立 Ledger 实例（迁移按 realm 独立执行）。"""
        from ledger.core import Ledger
        path = self.resolve(context)
        path.parent.mkdir(parents=True, exist_ok=True)
        return Ledger(path)


def from_env() -> RealmDatabaseRouter:
    """服务端装配：data 根目录可被 LEDGER_DATA_ROOT 覆盖（测试用）。"""
    default_root = Path(__file__).resolve().parent.parent / "data"
    return RealmDatabaseRouter(os.environ.get("LEDGER_DATA_ROOT") or default_root)
