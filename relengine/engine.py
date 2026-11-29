"""对外入口：Database（目录持有者）与 Session（事务 + 执行）。

事务语义
--------
- DDL 自动提交，不进入 undo；
- DML 在没有显式事务时按"隐式事务"执行：每条语句独立提交；
- BEGIN 开启显式事务，语句失败只回滚该语句到其保存点，
  COMMIT 才确认全部，ROLLBACK 撤销整个事务（更早成功的语句
  在语句失败时保留，只在显式 ROLLBACK 时整体撤销）。
"""

from . import ast_nodes as ast
from .catalog import Catalog
from .errors import (
    EngineError, TransactionError, TriggerRejection,
    TriggerCycleError, TriggerDepthError,
)
from .executor import Executor
from .evaluator import Evaluator
from .parser import parse_sql
from .transition import Strategy
from .trigger_engine import TriggerEngine


class Database:
    def __init__(self):
        self.catalog = Catalog()

    def new_session(self, strategy=Strategy.MATERIALIZED,
                    max_trigger_depth=32, cycle_detection=True):
        return Session(self, Strategy(strategy) if isinstance(strategy, str)
                       else strategy, max_trigger_depth, cycle_detection)


class Session:
    def __init__(self, db: Database, strategy: Strategy,
                 max_trigger_depth, cycle_detection):
        self.db = db
        self.catalog = db.catalog
        self.strategy = strategy
        self.executor = Executor(self)
        self.evaluator = Evaluator(self)
        self.engine = TriggerEngine(
            self, strategy, max_trigger_depth, cycle_detection)
        self.in_transaction = False
        self.last_result = None

    # ---------- 脚本入口 ----------

    def execute_script(self, sql):
        results = []
        for stmt in parse_sql(sql):
            results.append(self.execute_statement(stmt))
        return results

    def execute(self, sql):
        """执行单条或多条 SQL，返回最后一条的结果。"""
        stmts = parse_sql(sql)
        result = None
        for stmt in stmts:
            result = self.execute_statement(stmt)
        self.last_result = result
        return result

    def execute_statement(self, stmt):
        # DDL
        if isinstance(stmt, (ast.CreateTableStmt, ast.CreateViewStmt,
                             ast.CreateTriggerStmt, ast.DropStmt)):
            if isinstance(stmt, ast.CreateTableStmt):
                self.catalog.create_table(stmt)
            elif isinstance(stmt, ast.CreateViewStmt):
                self.catalog.create_view(stmt)
            elif isinstance(stmt, ast.CreateTriggerStmt):
                self.catalog.create_trigger(stmt)
            else:
                self.catalog.drop(stmt)
            return {"ddl": type(stmt).__name__}

        # 事务控制
        if isinstance(stmt, ast.TransactionStmt):
            return self._transaction(stmt.action)

        # 查询
        if isinstance(stmt, ast.SelectStmt):
            return self.executor.execute_select(stmt)

        # DML
        implicit = not self.in_transaction
        if implicit:
            self.in_transaction = True
            self._implicit = True
        try:
            result = self.engine.execute(stmt)
            if implicit:
                self.engine.commit()
                self.in_transaction = False
            return result
        except BaseException:
            if implicit:
                self.engine.rollback_transaction()
                self.in_transaction = False
            raise

    def _transaction(self, action):
        if action == "BEGIN":
            if self.in_transaction:
                raise TransactionError("已经在事务中，不支持嵌套事务")
            self.in_transaction = True
            self._implicit = False
            return {"transaction": "BEGIN"}
        if action == "COMMIT":
            if not self.in_transaction:
                raise TransactionError("没有正在进行的事务")
            self.engine.commit()
            self.in_transaction = False
            return {"transaction": "COMMIT"}
        if action == "ROLLBACK":
            if not self.in_transaction:
                raise TransactionError("没有正在进行的事务")
            self.engine.rollback_transaction()
            self.in_transaction = False
            return {"transaction": "ROLLBACK"}
        raise TransactionError(f"未知事务动作 {action}")

    # ---------- 观测接口 ----------

    def query(self, sql):
        """便捷查询，返回行 dict 列表。"""
        stmts = parse_sql(sql)
        if len(stmts) != 1 or not isinstance(stmts[0], ast.SelectStmt):
            raise EngineError("query() 只接受单条 SELECT")
        return self.executor.execute_select(stmts[0])

    def space_report(self):
        report = self.engine.meter.snapshot()
        report["undo_entries"] = len(self.engine.undo.entries)
        report["undo_rollback_cells"] = sum(
            len(e.old_row) for e in self.engine.undo.entries if e.old_row)
        report["strategy"] = self.strategy.name
        return report

    def firing_report(self):
        return [f.as_dict() for f in self.engine.firing_log]

    def reset_observations(self):
        self.engine.meter.reset()
        self.engine.firing_log.clear()
