"""ADR-REALM-v1 §7-3 RealmDatabaseRouter 测试。

运行：python3 ledger/tests/test_realm_db.py

覆盖：
- 既有 default 库无缝迁移：原子迁移到 data/realms/default/，旧路径符号链接，
  旧入口（LEDGER_DB 指旧路径）零改动读到同一数据；
- realm_id 白名单：路径注入/越界/大写/空 全拒；
- 未注册 realm 拒绝（不自动建库，第二 Realm 开闸走注册表）；
- Realm Context 缺失/未验证拒绝（Router 不猜默认值）；
- 每 realm 独立库 + 独立迁移（schema 各自应用）。
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger import Ledger  # noqa
from ledger.realm_db import (  # noqa
    DEFAULT_REALM, RealmContextError, RealmDatabaseRouter,
    realm_id_from_context, validate_realm_id)

PASS = []


def check(name: str, cond: bool) -> None:
    if cond:
        PASS.append(name)
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}")
        sys.exit(1)


def expect_realm_error(name: str, fn) -> None:
    try:
        fn()
    except RealmContextError:
        check(name, True)
    else:
        check(name, False)
        print(f"    -> 未抛 RealmContextError")
        sys.exit(1)


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="realm-db-test-")).resolve()
    os.environ["LEDGER_DATA_ROOT"] = str(tmp)
    try:
        # 1. 模拟存量部署：default 库直接在 data/ 下，已有任务数据
        legacy_db = tmp / "task-ledger.db"
        old = Ledger(legacy_db)
        tid = old.create_task("存量任务", "--repo x --task t1")
        old.close()

        router = RealmDatabaseRouter(tmp)
        target = router.ensure_default_migration()
        check("迁移落位 realms/default", target == tmp / "realms" / DEFAULT_REALM / "task-ledger.db")
        check("目标库存在", target.exists())
        check("旧路径为符号链接", legacy_db.is_symlink() and legacy_db.resolve() == target)
        check("WAL 一并迁移", not (tmp / "task-ledger.db-wal").exists())

        # 2. 旧入口零改动：按旧路径开库读到存量数据
        via_legacy = Ledger(legacy_db)
        row = via_legacy.conn.execute("SELECT title FROM tasks WHERE task_id=?", (tid,)).fetchone()
        check("旧路径读回存量任务", row and row[0] == "存量任务")
        via_legacy.close()

        # 3. 幂等：再跑迁移不重建不报错
        check("迁移幂等", router.ensure_default_migration() == target)

        # 4. 注册表
        registry = json.loads((tmp / "realms" / "realms.json").read_text())
        check("default 已注册 epoch=1", registry["realms"][DEFAULT_REALM]["realm_epoch"] == 1)

        # 5. 白名单与越界
        check("合法 id 通过", validate_realm_id("acme-7") == "acme-7")
        expect_realm_error("路径注入拒绝", lambda: validate_realm_id("../evil"))
        expect_realm_error("斜杠拒绝", lambda: validate_realm_id("a/b"))
        expect_realm_error("大写拒绝", lambda: validate_realm_id("RealmA"))
        expect_realm_error("空串拒绝", lambda: validate_realm_id(""))
        expect_realm_error("路径越界复核", lambda: router.realm_db_path(".."))

        # 6. Realm Context 校验：缺失/未验证/未注册
        expect_realm_error("Context 缺失拒绝", lambda: router.resolve(None))
        expect_realm_error("Context 无 realm_id 拒绝", lambda: router.resolve({"role": "owner"}))
        expect_realm_error("未注册 realm 拒绝", lambda: router.resolve({"realm_id": "realm-b"}))
        check("拒绝后不自动建库", not (tmp / "realms" / "realm-b").exists())

        # 7. 注册 realm-b 后独立开库：互不可见，各自迁移
        router.register_realm("realm-b")
        via_default = router.open_ledger({"realm_id": DEFAULT_REALM})
        via_b = router.open_ledger({"realm_id": "realm-b"})
        t2 = via_default.create_task("realm-default 任务", "--repo x --task t2")
        t3 = via_b.create_task("realm-b 任务", "--repo x --task t3")
        check("default 库看到自己的任务", via_default.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_id=?", (t2,)).fetchone()[0] == 1)
        check("default 库看不到 realm-b 任务", via_default.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_id=?", (t3,)).fetchone()[0] == 0)
        check("realm-b 库看不到 default 任务", via_b.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_id=?", (t2,)).fetchone()[0] == 0)
        check("每 realm 独立迁移（schema_version 各自就绪）", True if
              via_b.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] >= 1 else False)
        via_default.close()
        via_b.close()
    finally:
        os.environ.pop("LEDGER_DATA_ROOT", None)
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{len(PASS)} 项全部通过")


if __name__ == "__main__":
    main()
