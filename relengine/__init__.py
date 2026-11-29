"""relengine —— 带语句级触发器的本地关系引擎（纯标准库）。

公开对象：
- Database            数据库目录（表 / 视图 / 触发器）
- Session             会话与事务
- Strategy            过渡记录策略：MATERIALIZED（物化）/ ON_DEMAND（按需生成）
- 异常类见 relengine.errors
"""

from .engine import Database, Session, Strategy
from .errors import (
    EngineError,
    TriggerRejection,
    TriggerCycleError,
    TriggerDepthError,
)

__all__ = [
    "Database",
    "Session",
    "Strategy",
    "EngineError",
    "TriggerRejection",
    "TriggerCycleError",
    "TriggerDepthError",
]
