"""AUTO-3 G1.5 变更风险分析测试：七项确定性检查 + tier 建议。

运行：cd task-ledger && PYTHONPATH=. python3 ledger/tests/test_change_risk.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from ledger.change_risk import analyze  # noqa

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def test_clean_docs_low():
    r = analyze([("A", "docs/guide.md"), ("M", "README.md")],
                "+hello\n+world\n")
    assert r["tier"] == "low" and not r["blocking"]
    assert all(c in r["passed"] for c in ("dependencies(doc-exempt)",
                                          "secrets(doc-exempt)",
                                          "test_deletion")), r["passed"]
    ok("1 纯文档零命中 → low 非阻断")


def test_dependency_high():
    r = analyze([("M", "requirements.txt"), ("M", "app.py")], "+flask==3.0\n")
    assert r["tier"] == "high" and r["blocking"]
    assert any(h["check"] == "dependencies" for h in r["hits"])
    ok("2 依赖文件变更 → high 阻断")


def test_secret_critical():
    diff = "+API_KEY = 'sk-1234567890abcdef'\n"
    r = analyze([("M", "app.py")], diff)
    assert r["tier"] == "critical" and r["blocking"]
    assert any(h["check"] == "secrets" for h in r["hits"])
    ok("3 密钥模式 → critical 阻断")


def test_network_egress_high():
    r = analyze([("M", "a.py")], "+import requests\n"
                                "+resp = requests.get('https://evil.example')\n")
    assert r["blocking"] and any(h["check"] == "network_egress"
                                 for h in r["hits"])
    ok("4 网络出口(URL+client) → high 阻断")


def test_test_deletion_high():
    r = analyze([("D", "tests/test_core.py")], "")
    assert r["blocking"] and any(h["check"] == "test_deletion"
                                 for h in r["hits"])
    ok("5 删除测试 → high 阻断")


def test_binary_large_high():
    r = analyze([("A", "model.bin")], "", binary_sizes={"model.bin": 5 << 20})
    assert r["blocking"] and any(h["check"] == "binary_large"
                                 for h in r["hits"])
    r2 = analyze([("A", "icon.png")], "", binary_sizes={"icon.png": 1024})
    assert not any(h["check"] == "binary_large" for h in r2["hits"])
    ok("6 二进制大文件>1MB → 阻断；小图不误杀")


def test_submodule_symlink_critical():
    r = analyze([("M", "vendor/lib")],
                ":160000 160000 abc def M\tvendor/lib\n")
    assert r["tier"] == "critical" and r["blocking"]
    r2 = analyze([("A", "link")], ":100644 120000 abc def A\tlink\n")
    assert r2["tier"] == "critical"
    ok("7 submodule/symlink → critical 阻断")


def test_path_scope():
    r = analyze([("M", "src/app.py")], "", allowed_paths=["docs/"])
    assert r["blocking"] and any(h["check"] == "path_scope"
                                 for h in r["hits"])
    r2 = analyze([("M", "docs/x.md")], "", allowed_paths=["docs/"])
    assert not any(h["check"] == "path_scope" for h in r2["hits"])
    r3 = analyze([("A", "../evil.py")], "", allowed_paths=["docs/"])
    assert any("逃逸" in h["detail"] for h in r3["hits"])
    ok("8 路径越界/相对路径逃逸 → 命中；白名单内通过")


def test_path_scope_root_allow():
    """E2E-APPR-1 回归：allowed_paths=["./"] 表示仓库根，顶层文件不得误判越界
    （2026-11-19 实证："./" rstrip 后为 "."，任何顶层文件都匹配不上 → G1.5 必阻断）。"""
    r = analyze([("A", "final.txt")], "+done\n", allowed_paths=["./"])
    assert not any(h["check"] == "path_scope" for h in r["hits"])
    r2 = analyze([("A", "sub/dir/file.txt")], "+x\n", allowed_paths=["./"])
    assert not any(h["check"] == "path_scope" for h in r2["hits"])
    r3 = analyze([("A", "outside.txt")], "+x\n", allowed_paths=["src/"])
    assert r3["blocking"] and any(h["check"] == "path_scope"
                                  for h in r3["hits"])
    ok("8b 根路径 './' 放行一切；子目录白名单仍拦截越界")


def test_critical_path_ledger():
    r = analyze([("M", "ledger/merge_gate.py")], "+pass\n")
    assert r["tier"] == "critical" and r["blocking"]
    ok("9 账本路径（ledger/）→ critical 永远人工")


def test_standard_default():
    r = analyze([("M", "src/util.py")], "+def f():\n+    return 1\n")
    assert r["tier"] == "standard" and not r["blocking"]
    ok("10 普通代码零命中 → standard 自动放行")


def test_doc_exempt_executability():
    # FIX-28：纯文档 diff 含 curl 示例/密钥样式字符串，三类可执行性
    # 检查豁免不命中（SPLIT-3 实证场景）
    diff = ("+curl -H 'X-Token: abcdef123456' https://api.example.com/v1\n"
            "+API_KEY = 'sk-1234567890abcdef'\n")
    r = analyze([("A", "docs/migration-runbook.md")], diff)
    assert not any(h["check"] in ("network_egress", "secrets", "dependencies")
                   for h in r["hits"]), r["hits"]
    assert "network_egress(doc-exempt)" in r["passed"]
    assert "secrets(doc-exempt)" in r["passed"]
    assert "dependencies(doc-exempt)" in r["passed"]
    assert r["tier"] == "low" and not r["blocking"]
    ok("11 纯文档含 curl/密钥样式 → 三项豁免不命中 (FIX-28)")


def test_mixed_diff_no_exempt():
    # FIX-28：混合 diff（代码+文档）不豁免，照常命中
    diff = ("+curl -s https://api.example.com/v1\n"
            "+resp = requests.get('https://x.example')\n")
    r = analyze([("M", "app.py"), ("M", "docs/runbook.md")], diff)
    assert any(h["check"] == "network_egress" for h in r["hits"])
    assert not any(c.startswith("network_egress(doc-exempt)")
                   for c in r["passed"])
    # 越界文档仍由 path_scope 拦截，豁免不影响
    r2 = analyze([("A", "../escape.md")], "+x\n", allowed_paths=["docs/"])
    assert any(h["check"] == "path_scope" for h in r2["hits"])
    ok("12 混合 diff 不豁免；越界文档仍被 path_scope 拦截 (FIX-28)")


def main():
    names = sorted(name for name, g in globals().items()
               if name.startswith("test_") and callable(g))
    for name in names:
        fn = globals()[name]
        fn()
    print(f"G1.5 change_risk 全部通过：{len(PASS)} 项")


if __name__ == "__main__":
    main()
