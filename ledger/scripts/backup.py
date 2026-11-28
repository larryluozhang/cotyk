#!/usr/bin/env python3
"""一致性热备份：SQLite Backup API（禁止直拷 .db/.wal——WAL 未 checkpoint 会截断）。

用法：python3 scripts/backup.py <db路径> <备份目录>
目标建议：/mnt/存储/task-ledger-backup/（deck 本地路径按实际挂载调整）
"""
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 直跑脚本可导 ledger


def backup(db: str, dest_dir: str) -> Path:
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = dest / f"task-ledger-{stamp}.db"
    from ledger import db as _db
    src = _db.connect(db, read_only=True)
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".db")
    import os
    os.close(tmp_fd)
    try:
        dst = _db.connect(tmp_name)
        # Backup API 只接受裸 sqlite3.Connection，解包 GuardedConnection
        _db.raw_connection(src).backup(_db.raw_connection(dst))
        dst.close()
        shutil.move(tmp_name, target)
    finally:
        src.close()
    return target


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        raise SystemExit(2)
    print(backup(sys.argv[1], sys.argv[2]))
