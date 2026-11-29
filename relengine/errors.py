"""引擎统一异常体系。"""


class EngineError(Exception):
    """所有引擎侧错误的基类（语法、目录、约束、触发器问题）。"""


class TriggerError(EngineError):
    """触发器执行相关错误的基类。"""


class TriggerRejection(TriggerError):
    """触发器用 RAISE 主动拒绝整条语句。

    引擎捕获后把语句回滚到其保存点，事务保持存活，
    事务中更早成功的语句不受影响。
    """


class TriggerCycleError(TriggerError):
    """级联链路上出现重复（触发器, 变更签名），判定为环。"""


class TriggerDepthError(TriggerError):
    """级联深度超过 max_trigger_depth 硬上限。"""


class TransactionError(EngineError):
    """事务控制错误，例如未开启事务时 COMMIT。"""
