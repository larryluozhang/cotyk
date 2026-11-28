#!/usr/bin/env python3
"""CP-AUTH-01 授权运维入口（owner 专用）。

用法：
    ensure-dispatcher-token        # owner 签发长期 dispatcher token → 600 文件
    grant <principal_id> <type> <caps,逗号分隔> [--ttl-days N] \
        [--scope '{"projects":["x"]}'] [--constraints '{"cash_budget_usd":5}']
    issue <grant_id> [--ttl-seconds 600]   # 由 grant 签发短期 capability token
    revoke <grant_id>
    list                           # 列 grants

DB 路径：env LEDGER_DB，缺省 data/task-ledger.db。
签名私钥：env LEDGER_SIGNING_KEY，缺省 data/ledger_signing.key（600，首次生成）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger import auth as ledger_auth  # noqa: E402


def db_path() -> Path:
    env = os.environ.get("LEDGER_DB")
    return Path(env) if env else REPO_ROOT / "data" / "task-ledger.db"


def connect() -> sqlite3.Connection:
    from ledger import db as _db
    conn = _db.connect(str(db_path()))
    conn.row_factory = sqlite3.Row
    ledger_auth.migrate_up(conn)
    return conn


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    conn = connect()
    try:
        if cmd == "ensure-dispatcher-token":
            r = ledger_auth.ensure_dispatcher_token(db_path().parent, conn)
            print(json.dumps(r, ensure_ascii=False, indent=2))
            if r.get("created"):
                print(f"token 已写入 {r['token_file']}（600）——"
                      "请勿入 git/memos/system prompt")
        elif cmd == "grant":
            if len(sys.argv) < 5:
                sys.exit("用法: grant <principal_id> <type> <caps,...> "
                         "[--ttl-days N] [--scope JSON] [--constraints JSON]")
            scope = {}
            constraints = {}
            ttl = None
            i = 5
            while i < len(sys.argv):
                if sys.argv[i] == "--ttl-days":
                    ttl = float(sys.argv[i + 1]); i += 2
                elif sys.argv[i] == "--scope":
                    scope = json.loads(sys.argv[i + 1]); i += 2
                elif sys.argv[i] == "--constraints":
                    constraints = json.loads(sys.argv[i + 1]); i += 2
                else:
                    i += 1
            g = ledger_auth.create_grant(
                conn, principal_id=sys.argv[2], principal_type=sys.argv[3],
                capability=sys.argv[4].split(","), ttl_days=ttl,
                resource_scope=scope, constraints=constraints)
            print(json.dumps({k: g[k] for k in
                              ("grant_id", "principal_id", "capability")},
                             ensure_ascii=False))
        elif cmd == "issue":
            if len(sys.argv) < 3:
                sys.exit("用法: issue <grant_id> [--ttl-seconds 600]")
            ttl = 600
            if "--ttl-seconds" in sys.argv:
                ttl = int(sys.argv[sys.argv.index("--ttl-seconds") + 1])
            tok = ledger_auth.issue_capability_token(conn, sys.argv[2],
                                                     ttl_seconds=ttl)
            print(tok)
        elif cmd == "revoke":
            if len(sys.argv) < 3:
                sys.exit("用法: revoke <grant_id>")
            print("revoked" if ledger_auth.revoke_grant(conn, sys.argv[2])
                  else "grant 不存在或已撤销")
        elif cmd == "list":
            for r in conn.execute("SELECT grant_id, principal_id,"
                                  " principal_type, capability, revoked_at,"
                                  " expires_at FROM capability_grants"
                                  " ORDER BY created_at DESC"):
                print(dict(r))
        else:
            sys.exit(__doc__)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
