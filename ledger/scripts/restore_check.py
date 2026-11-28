#!/usr/bin/env python3
"""恢复演练：把备份恢复到临时目录并核对完整性（每周跑，SPEC §6）。

用法：python3 scripts/restore_check.py <备份文件> [原db路径用于行数比对]
退出码 0=可恢复且一致；1=失败。
"""
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 直跑脚本可导 ledger


def main() -> int:
    bak, orig = Path(sys.argv[1]), (Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    tmp = Path(tempfile.mkdtemp(prefix="ledger-restore-"))
    try:
        dst = tmp / "restored.db"
        from ledger import db as _db
        # 备份档是 WAL 模式（源库持久属性）：mode=ro 打开需建 -shm/-wal
        # 必失败（unable to open database file，test_backup_restore 实证）。
        # 旧行为即普通 rw 打开（sqlite3.connect 默认），对备份副本无害——保持。
        src = _db.connect(str(bak))
        target = _db.connect(str(dst))
        # Backup API 只接受裸 sqlite3.Connection，解包 GuardedConnection
        _db.raw_connection(src).backup(_db.raw_connection(target))
        src.close(); target.close()

        r = _db.connect(str(dst))  # WAL 备份副本 ro 打不开，rw（旧行为）
        counts = {t: r.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("tasks", "attempts", "validations", "events")}
        print("恢复行数:", counts)
        # 未终态任务必须可读（调度器恢复的数据源）
        open_tasks = r.execute(
            "SELECT COUNT(*) FROM tasks WHERE status NOT IN"
            " ('merged','cancelled','superseded')").fetchone()[0]
        print("未终态任务:", open_tasks)
        if orig:
            o = _db.connect(str(orig))  # 源库同为 WAL，rw 打开（旧行为）
            o_counts = {t: o.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                        for t in counts}
            o.close()
            if o_counts != counts:
                print("行数不一致!", o_counts, counts)
                return 1
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
