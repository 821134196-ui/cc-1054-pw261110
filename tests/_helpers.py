"""测试公共工具：建库、断言辅助。"""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relengine import Database, Strategy  # noqa: E402
from relengine.errors import (  # noqa: E402
    TriggerRejection, TriggerCycleError, TriggerDepthError, EngineError,
)


def fresh_db(strategy=Strategy.MATERIALIZED, **kw):
    db = Database()
    return db, db.new_session(strategy, **kw)


def assert_eq(actual, expected, label=""):
    if actual != expected:
        raise AssertionError(
            f"{label} 断言失败\n  期望: {expected}\n  实际: {actual}")


def expect_raises(exc_type, fn, label=""):
    try:
        fn()
    except exc_type as exc:
        return exc
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(
            f"{label} 期望抛出 {exc_type.__name__}，实际抛出 "
            f"{type(exc).__name__}: {exc}")
    raise AssertionError(f"{label} 期望抛出 {exc_type.__name__}，但未抛出")
