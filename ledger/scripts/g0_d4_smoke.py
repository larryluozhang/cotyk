#!/usr/bin/env python3
"""G0/D4 准入实证：env 配 OpenAI 兼容端点，真跑一次 G2 评审（judge_mode=llm）。

用法：
  export OPENAI_COMPAT_BASE_URL=http://<host>:<port>   # OpenAI 兼容端点
  export OPENAI_COMPAT_MODEL=auto                      # 模型名
  export OPENAI_COMPAT_API_KEY=...                     # 如需鉴权
  python3 scripts/g0_d4_smoke.py [diff 文件，缺省用内置样例]

输出：评审 verdict + 全文 + 验收留痕 meta（provider/resolved_model/
model_request_id/policy_version）。exit 0 = PASS，1 = FAIL，2 = 调用失败。
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.gates import GateRunner
from ledger.model_provider import load_routes

SAMPLE_DIFF = """--- a/api.py
+++ b/api.py
@@ -1,3 +1,6 @@
+def auth(token):
+    if not token:
+        raise ValueError("missing token")
+    return True
"""


class LocalSsh:
    """替身 ssh_runner：直接返回本地 diff，不依赖远端主机。"""

    def __call__(self, host, cmd):
        diff_path = sys.argv[1] if len(sys.argv) > 1 else None
        if diff_path:
            with open(diff_path, "r", encoding="utf-8") as f:
                return 0, f.read()
        return 0, SAMPLE_DIFF


def main():
    routes = load_routes()
    print("== 路由 config ==")
    print(json.dumps(routes, ensure_ascii=False, indent=2))
    runner = GateRunner.__new__(GateRunner)
    runner.bridges = {}
    runner.ssh = LocalSsh()
    contract = {
        "judge_mode": "llm",          # 走 ModelProvider delivery_review 路由
        "host": "local", "repo": ".",
        "prompt": "为 api.py 增加了 auth() 入参校验，缺失 token 抛 ValueError",
        "allowed_paths": ["./api.py"],
    }
    rc, out = runner._g2({"task_id": "g0-smoke"}, "", contract)
    meta = getattr(runner, "_last_g2_model_meta", None)
    print("== G2 评审结果 ==")
    print(out)
    print("== 验收留痕 meta ==")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    if not meta or not meta.get("provider") or not meta.get("model_request_id"):
        print("❌ meta 留痕不完整")
        return 2
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
