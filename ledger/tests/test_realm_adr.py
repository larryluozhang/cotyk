"""ADR-REALM-v1 §6 反向测试 T2/T3 + §7-2 迁移验证。

T2：Realm A 用户提交 Realm B API 请求 → 拒绝
T3：Realm A token 调 Realm B 账本 → 拒绝
迁移：capability_grants 幂等补 realm_id/audience/authz_epoch，存量行落 default realm；
     静态 token 映射 legacy_bridge principal 绑定 default realm。

运行：cd task-ledger && python3 tests/test_realm_adr.py
"""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ledger import auth  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


REALM_B = "realm-aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def fresh_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    auth.migrate_up(conn)
    return conn


def old_schema_conn() -> sqlite3.Connection:
    """模拟老库：没有 realm 三列的 capability_grants。"""
    old_ddl = auth.DDL_GRANTS.split("  realm_id")[0].rstrip().rstrip(",") + "\n)"
    conn = fresh_conn()
    conn.execute("DROP TABLE capability_grants")
    conn.execute(old_ddl)
    return conn


def test_migration_idempotent():
    print("[1] capability_grants 幂等迁移")
    conn = old_schema_conn()
    auth.migrate_up(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(capability_grants)")}
    assert {"realm_id", "audience", "authz_epoch"} <= cols, cols
    ok("老库 ALTER 补列成功")

    auth.migrate_up(conn)
    ok("重复 migrate_up 幂等不炸")

    conn.execute(
        "INSERT INTO capability_grants (grant_id, principal_id, principal_type,"
        " issuer_principal_id, capability, resource_scope_json, constraints_json,"
        " valid_from, created_at) VALUES ('g-old','p','dispatcher','owner','[]','{}','{}','x','y')")
    row = conn.execute("SELECT * FROM capability_grants WHERE grant_id='g-old'").fetchone()
    assert row["realm_id"] == auth.DEFAULT_REALM_ID
    assert row["audience"] == auth.TOKEN_AUDIENCE
    assert row["authz_epoch"] == auth.DEFAULT_REALM_EPOCH
    ok("存量行自动落 default realm（不重建表）")


def test_static_token_explicit_capability_mapping():
    print("[2] 静态 token → 显式 capability 映射（M5：legacy_bridge 全权映射退役）")
    conn = fresh_conn()
    token = "dtk_test_static_token"
    auth.create_grant(conn, principal_id="dispatcher:app-main",
                      principal_type="dispatcher",
                      capability=["task.dispatch"], token=token)
    info = auth.verify_dispatcher_token(conn, token)
    ctx = auth.map_static_token_context(info)
    # M5：principal_id 保留 grant 真实身份，不再坍缩为 legacy_bridge
    assert ctx["principal_id"] == "dispatcher:app-main"
    assert ctx["origin_principal"] == "dispatcher:app-main"
    # capabilities 取 grant 显式授权（无隐含全权）
    assert ctx["capabilities"] == ["task.dispatch"]
    assert ctx["realm_id"] == auth.DEFAULT_REALM_ID
    assert ctx["realm_epoch"] == auth.DEFAULT_REALM_EPOCH
    assert ctx["token_kind"] == "dispatcher"
    ok("显式 capability 映射 + 真实 principal + default realm")

    # family realm Owner 能力包（M5 迁移补齐目标）：记账派单/审批/建码
    fam_token = "rtk_family_admin"
    auth.create_grant(
        conn, principal_id="dispatcher:family-admin",
        principal_type="dispatcher",
        capability=list(auth.FAMILY_OWNER_CAPABILITIES),
        token=fam_token, realm_id="family")
    info = auth.verify_dispatcher_token(conn, fam_token,
                                        expected_realm_id="family")
    ctx = auth.map_static_token_context(info)
    assert ctx["realm_id"] == "family"
    for cap in ("task.dispatch", "task.read", "write",
                "approval.read", "approval.decide", "pairing.create"):
        assert cap in ctx["capabilities"], cap
    assert "admin.ops" not in ctx["capabilities"]  # 全局管理面不进 realm 包
    ok("family Owner 能力包：task.dispatch/read/write/approval.*/pairing.create，无 admin.ops")


def test_t3_cross_realm_token():
    print("[T3] Realm A token 调 Realm B 账本 → 拒绝")
    conn = fresh_conn()

    # dispatcher token：grant 签在 Realm B，账本期望 default realm
    token = "dtk_realm_b_token"
    auth.create_grant(conn, principal_id="dispatcher:b",
                      principal_type="dispatcher",
                      capability=["task.dispatch"], token=token,
                      realm_id=REALM_B)
    try:
        auth.verify_dispatcher_token(conn, token)
        raise AssertionError("跨 realm dispatcher token 未被拒绝")
    except auth.AuthError as e:
        assert "realm" in str(e), e
    ok("跨 realm 长期 token 被拒绝（grant realm 不符）")

    # 短期 capability token：Realm B grant 签发 → default realm 校验拒绝
    grant_b = auth.create_grant(conn, principal_id="worker:b",
                                principal_type="worker",
                                capability=["task.dispatch"],
                                realm_id=REALM_B)
    cap_token = auth.issue_capability_token(conn, grant_b["grant_id"])
    try:
        auth.verify_capability_token(conn, cap_token, mark_used=False)
        raise AssertionError("跨 realm capability token 未被拒绝")
    except auth.AuthError as e:
        assert "realm" in str(e), e
    ok("跨 realm 短期 token 被拒绝（payload realm_id 不符）")


def test_t2_cross_realm_api_context():
    print("[T2] Realm A 用户提交 Realm B API 请求 → 拒绝")
    # _authenticate 从服务端验证后的上下文取 realm，绝不采信客户端 realm_id：
    # 验证函数只认 expected_realm_id（服务端 default realm），payload/请求体
    # 里带的 realm 字段不参与判定。这里直接验证该判定面。
    conn = fresh_conn()
    token = "dtk_t2_token"
    auth.create_grant(conn, principal_id="dispatcher:t2",
                      principal_type="dispatcher",
                      capability=["task.dispatch"], token=token,
                      realm_id=REALM_B)
    # 即使请求方自报 Realm A/default，grant 仍签在 Realm B → 服务端拒绝
    try:
        auth.verify_dispatcher_token(conn, token,
                                     expected_realm_id=auth.DEFAULT_REALM_ID)
        raise AssertionError("Realm B grant 未被 default realm 账本拒绝")
    except auth.AuthError:
        ok("服务端以自身 realm 判定，拒绝跨 realm 提交")

    # 正向：default realm grant 在 default 账本通过
    token_ok = "dtk_t2_ok"
    auth.create_grant(conn, principal_id="dispatcher:t2-ok",
                      principal_type="dispatcher",
                      capability=["task.dispatch"], token=token_ok)
    info = auth.verify_dispatcher_token(conn, token_ok,
                                        expected_realm_id=auth.DEFAULT_REALM_ID)
    assert info["realm_id"] == auth.DEFAULT_REALM_ID
    ok("default realm 正常 token 放行")


def test_realm_b_grant_untouched():
    print("[附] 不推倒重建 capability_grants：Realm B grant 原样保留")
    conn = fresh_conn()
    token = "dtk_keep"
    grant = auth.create_grant(conn, principal_id="dispatcher:keep",
                              principal_type="dispatcher",
                              capability=["task.dispatch"], token=token,
                              realm_id=REALM_B)
    auth.migrate_up(conn)  # 迁移不改动已有 realm 绑定
    row = conn.execute("SELECT * FROM capability_grants WHERE grant_id=?",
                       (grant["grant_id"],)).fetchone()
    assert row["realm_id"] == REALM_B, row["realm_id"]
    ok("迁移保留既有 realm_id，不覆盖不重建")


if __name__ == "__main__":
    test_migration_idempotent()
    test_static_token_explicit_capability_mapping()
    test_t3_cross_realm_token()
    test_t2_cross_realm_api_context()
    test_realm_b_grant_untouched()
    print(f"\n全部通过：{len(PASS)} 项")
    json.dump(PASS, open("/tmp/realm_adr_pass.json", "w"))
