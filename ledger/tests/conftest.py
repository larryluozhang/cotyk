"""测试套件级环境纪律（2026-12-01 基线红治理一期）。

病灶：tests/test_model_pool.py 在模块 import 期
`os.environ.setdefault("LEDGER_API_AUTH", "0")`——pytest 收集阶段 import
全部测试模块后该环境变量永久残留，同进程后续所有鉴权类断言
（无 token 应 401/403）全变 200，全量跑与单跑结果不一致。

修复（双管齐下）：
1. 污染源根治：test_model_pool.py 的 import 期 setdefault 改为各
   TestCase setUp 内 _auth_off(self)（addCleanup 恢复，不外溢）；
2. conftest 兜底：会话级+用例级 autouse fixture 恢复 LEDGER_API_AUTH，
   防其他模块残留同类污染。
"""
import os

import pytest

_AUTH_ENV = "LEDGER_API_AUTH"


@pytest.fixture(scope="session", autouse=True)
def _session_env_restore():
    old = os.environ.get(_AUTH_ENV)
    yield
    if old is None:
        os.environ.pop(_AUTH_ENV, None)
    else:
        os.environ[_AUTH_ENV] = old


@pytest.fixture(autouse=True)
def _case_env_restore():
    old = os.environ.get(_AUTH_ENV)
    yield
    if old is None:
        os.environ.pop(_AUTH_ENV, None)
    else:
        os.environ[_AUTH_ENV] = old
