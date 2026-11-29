"""语句级触发器引擎。

执行模型
--------
每条 DML 语句（无论直接作用于基表，还是经视图改写而来）：

  1. 建立语句保存点 sp（UndoLog 下标）；
  2. 计算受影响行，过滤出"实际发生变更"的行，构造 Delta 列表；
  3. 若 Delta 非空，按目录顺序执行该表该事件的 AFTER 触发器：
       - 用配置的策略构造 OLD/NEW 过渡关系，绑定到触发器作用域别名；
       - 逐条执行触发器体；RAISE 触发 TriggerRejection；
       - 触发器体内的 DML 递归进入本引擎（级联）；
       - 过渡关系在触发器结束后释放（影响峰值占用计量）；
  4. 成功：保留写入，返回 Delta 统计；
  5. 任何异常：undo.rollback_to(sp)，语句的全部效果（含它引出的
     审计写入和级联更新）被撤销；异常向上抛，事务保持存活。

环的终止条件（三重，全部明确可配）
----------------------------------
(a) 空变更自然终止：Delta 为空则不再触发任何规则；
(b) 环检测：级联栈上出现同一触发器且变更签名（表+事件+主键集+
    变更列的前后值指纹）重复，抛 TriggerCycleError；
(c) 硬深度上限 max_trigger_depth：超过即抛 TriggerDepthError。
"""

import hashlib

from . import ast_nodes as ast
from .errors import (
    EngineError, TriggerRejection, TriggerCycleError, TriggerDepthError,
)
from .evaluator import EvalContext
from .transition import Delta, Strategy
from .undo import UndoLog, SpaceMeter


class FiringRecord:
    def __init__(self, depth, trigger, table, event, n_old, n_new):
        self.depth = depth
        self.trigger = trigger
        self.table = table
        self.event = event
        self.n_old = n_old
        self.n_new = n_new

    def as_dict(self):
        return {
            "depth": self.depth, "trigger": self.trigger,
            "table": self.table, "event": self.event,
            "old_rows": self.n_old, "new_rows": self.n_new,
        }


class TriggerEngine:
    def __init__(self, session, strategy: Strategy,
                 max_trigger_depth=32, cycle_detection=True):
        self.session = session
        self.strategy = strategy
        self.max_trigger_depth = max_trigger_depth
        self.cycle_detection = cycle_detection
        self.undo = UndoLog()
        self.meter = SpaceMeter()
        self.firing_log = []
        self._stack = []          # 级联栈：[(trigger_name, 变更签名)]

    # ================= 语句入口 =================

    def execute(self, stmt, parent_ctx=None):
        sp = self.undo.savepoint()
        try:
            if isinstance(stmt, ast.InsertStmt):
                return self._execute_insert(stmt, parent_ctx, sp)
            if isinstance(stmt, ast.UpdateStmt):
                return self._execute_update(stmt, parent_ctx, sp)
            if isinstance(stmt, ast.DeleteStmt):
                return self._execute_delete(stmt, parent_ctx, sp)
            raise EngineError(f"触发器引擎不接受该语句类型 {type(stmt).__name__}")
        except BaseException:
            # 任何失败（含 RAISE 拒绝、环、深度上限、约束错误）：
            # 统一回滚到语句保存点，本语句及其全部级联效果撤销，
            # 事务中更早语句的 undo 条目在 sp 之前，不受影响。
            self.undo.rollback_to(sp)
            raise

    # ---------- 视图更新改写 ----------

    def _resolve_target(self, name):
        """返回 (基表名, 列映射或None, 视图谓词或None)。

        可更新视图判定：单表、无 DISTINCT/GROUP BY/JOIN/聚合，
        目标列全部是基表列的简单投影。更新/删除条件与视图自身的
        WHERE 谓词合取后下推，列名按投影映射改写。
        """
        kind, rel = self.session.catalog.resolve_relation(name)
        if kind == "table":
            return name, None, None
        sel = rel.select
        if sel.distinct or sel.group_by or sel.having or isinstance(sel.from_, ast.JoinClause):
            raise EngineError(f"视图 {name} 不可更新：含连接/分组/DISTINCT")
        if not isinstance(sel.from_, ast.TableRef):
            raise EngineError(f"视图 {name} 不可更新：FROM 不是单表")
        base = sel.from_.name
        if base not in self.session.catalog.tables:
            raise EngineError(f"视图 {name} 不可更新：基底不是基表")
        # 建立 视图列名 -> 基表列名
        mapping = {}
        for expr, alias in sel.targets:
            if isinstance(expr, ast.Star):
                base_tbl = self.session.catalog.get_table(base)
                for c in base_tbl.col_names:
                    mapping[c] = c
            elif isinstance(expr, ast.ColumnRef) and expr.table is None:
                mapping[alias or expr.name] = expr.name
            else:
                raise EngineError(f"视图 {name} 不可更新：投影含非纯列表达式")
        return base, mapping, sel.where

    def _remap_expr(self, expr, mapping):
        if expr is None:
            return None
        if isinstance(expr, ast.ColumnRef) and expr.table is None and expr.name in mapping:
            return ast.ColumnRef(mapping[expr.name], None)
        # 递归复制
        if hasattr(expr, "__dataclass_fields__"):
            new = object.__new__(type(expr))
            for f in expr.__dataclass_fields__:
                v = getattr(expr, f)
                setattr(new, f, self._remap_expr(v, mapping))
            return new
        if isinstance(expr, list):
            return [self._remap_expr(v, mapping) for v in expr]
        if isinstance(expr, tuple):
            return tuple(self._remap_expr(v, mapping) for v in expr)
        return expr

    # ---------- INSERT ----------

    def _execute_insert(self, stmt, parent_ctx, sp):
        base, mapping, view_where = self._resolve_target(stmt.table)
        table = self.session.catalog.get_table(base)
        rows = self._collect_insert_rows(stmt, parent_ctx)
        if mapping:
            mapped = []
            for r in rows:
                nr = {}
                for k, v in r.items():
                    if k not in mapping:
                        raise EngineError(f"视图列 {k} 无法映射到基表")
                    nr[mapping[k]] = v
                mapped.append(nr)
            rows = mapped
        inserted = self.session.executor.physical_insert(base, rows, self.undo)
        deltas = [
            Delta(key, None, row,
                  {c: (None, row[c]) for c in table.col_names}, "INSERT")
            for key, row in inserted
        ]
        self._fire(base, "INSERT", deltas, sp, parent_ctx)
        return {"event": "INSERT", "table": base, "rows": len(deltas)}

    def _collect_insert_rows(self, stmt, parent_ctx):
        if stmt.values is not None:
            ctx = self._ctx(parent_ctx)
            target = self.session.catalog.get_table(
                self._resolve_target(stmt.table)[0])
            out = []
            for value_row in stmt.values:
                raw = [self.session.evaluator.eval(e, ctx) for e in value_row]
                if stmt.columns is None:
                    out.append(dict(zip(target.col_names, raw)))
                else:
                    out.append(dict(zip(stmt.columns, raw)))
            return out
        # INSERT ... SELECT
        return self.session.executor.execute_select(stmt.select, parent_ctx)

    # ---------- UPDATE ----------

    def _execute_update(self, stmt, parent_ctx, sp):
        base, mapping, view_where = self._resolve_target(stmt.table)
        table = self.session.catalog.get_table(base)
        assignments = [(mapping.get(c, c) if mapping else c,
                        self._remap_expr(e, mapping) if mapping else e)
                       for c, e in stmt.assignments]
        where = self._remap_expr(stmt.where, mapping) if mapping else stmt.where
        if view_where is not None:
            vw = self._remap_expr(view_where, mapping)
            where = vw if where is None else ast.BinaryOp("AND", vw, where)
        unknown = [c for c, _ in assignments if c not in table.col_names]
        if unknown:
            raise EngineError(f"表 {base} 不存在列 {unknown}")

        ctx = self._ctx(parent_ctx)
        deltas = []
        for key in list(table.rows):
            old_row = table.visible_row(key)
            env = self.session.executor._with_alias(dict(old_row), base)
            if where is not None and not self.session.evaluator.truth(
                    self.session.evaluator.eval(where, ctx.fork([env]))):
                continue
            new_row = dict(old_row)
            for col, expr in assignments:
                new_row[col] = self.session.evaluator.eval(expr, ctx.fork([env]))
            new_row = self.session.executor._coerce_row(table, new_row)
            changed = {c: (old_row[c], new_row[c])
                       for c in table.col_names if old_row[c] != new_row[c]}
            if not changed:
                continue  # 实际未变更的行不进入过渡表
            deltas.append(Delta(key, old_row, new_row, changed, "UPDATE"))

        if deltas:
            self.session.executor.physical_update_keys(
                base, [(d.key, d.new_row) for d in deltas], self.undo)
            self._fire(base, "UPDATE", deltas, sp, parent_ctx)
        return {"event": "UPDATE", "table": base,
                "matched": len(deltas), "rows": len(deltas)}

    # ---------- DELETE ----------

    def _execute_delete(self, stmt, parent_ctx, sp):
        base, mapping, view_where = self._resolve_target(stmt.table)
        table = self.session.catalog.get_table(base)
        where = self._remap_expr(stmt.where, mapping) if mapping else stmt.where
        if view_where is not None:
            vw = self._remap_expr(view_where, mapping)
            where = vw if where is None else ast.BinaryOp("AND", vw, where)
        ctx = self._ctx(parent_ctx)
        deltas = []
        hit_keys = []
        for key in list(table.rows):
            old_row = table.visible_row(key)
            env = self.session.executor._with_alias(dict(old_row), base)
            if where is not None and not self.session.evaluator.truth(
                    self.session.evaluator.eval(where, ctx.fork([env]))):
                continue
            hit_keys.append(key)
            deltas.append(Delta(
                key, old_row, None,
                {c: (old_row[c], None) for c in table.col_names}, "DELETE"))
        if deltas:
            self.session.executor.physical_delete_keys(base, hit_keys, self.undo)
            self._fire(base, "DELETE", deltas, sp, parent_ctx)
        return {"event": "DELETE", "table": base, "rows": len(deltas)}

    # ================= 触发器触发 =================

    def _fire(self, table_name, event, deltas, stmt_savepoint, parent_ctx):
        if not deltas:
            return  # 终止条件 (a)：空变更不触发
        triggers = self.session.catalog.triggers_for(table_name, event)
        for trig in triggers:
            depth = len(self._stack) + 1
            if depth > self.max_trigger_depth:
                raise TriggerDepthError(
                    f"触发器级联深度超过上限 {self.max_trigger_depth}"
                    f"（最近触发器 {trig.name}），判定为不收敛递归")
            signature = self._signature(table_name, event, deltas)
            frame = (trig.name, signature)
            # 终止条件 (b)：同一触发器带着同一变更签名再次入栈 => 环
            if self.cycle_detection and frame in self._stack:
                raise TriggerCycleError(
                    f"检测到触发器环：{trig.name} 在级联链上以相同变更重复触发"
                    f"（表 {table_name}，{len(deltas)} 行）")
            self._stack.append(frame)
            self._fire_one(trig, table_name, event, deltas,
                           stmt_savepoint, parent_ctx, depth)
            self._stack.pop()

    def _fire_one(self, trig, table_name, event, deltas,
                  stmt_savepoint, parent_ctx, depth):
        table = self.session.catalog.get_table(table_name)
        scope = {}
        relations = []
        if trig.old_alias:
            rel = self.strategy.build(
                trig.old_alias, deltas, "OLD", table, self.meter,
                self.undo, stmt_savepoint)
            scope[trig.old_alias] = rel
            relations.append(rel)
        if trig.new_alias:
            rel = self.strategy.build(
                trig.new_alias, deltas, "NEW", table, self.meter,
                self.undo, stmt_savepoint)
            scope[trig.new_alias] = rel
            relations.append(rel)

        n_old = len([d for d in deltas if d.kind != "INSERT"])
        n_new = len([d for d in deltas if d.kind != "DELETE"])
        self.firing_log.append(
            FiringRecord(depth, trig.name, table_name, event, n_old, n_new))

        trig_ctx = self._ctx(parent_ctx, scope_extra=scope)
        try:
            for body_stmt in trig.body:
                if isinstance(body_stmt, ast.RaiseStmt):
                    self._check_raise(body_stmt, trig_ctx)
                else:
                    self.execute(body_stmt, trig_ctx)
        finally:
            for rel in relations:
                rel.close()

    def _check_raise(self, node, ctx):
        if node.condition is None:
            raise TriggerRejection(node.message)
        rows = self.session.executor.execute_select(node.condition, ctx)
        if rows:
            raise TriggerRejection(node.message)

    # ================= 辅助 =================

    def _ctx(self, parent_ctx, scope_extra=None):
        base = dict(parent_ctx.scope) if parent_ctx else {}
        if scope_extra:
            base.update(scope_extra)
        outer = list(parent_ctx.outer_envs) if parent_ctx else []
        ctx = EvalContext(self.session, scope=base, outer_envs=outer)
        ctx.exec_select = lambda node, pctx=None: \
            self.session.executor.execute_select(
                node, pctx if pctx is not None else ctx)
        return ctx

    @staticmethod
    def _signature(table_name, event, deltas):
        """结构环签名：同一触发器反复作用于同一组行的同一批列。

        刻意不含具体值——值是否收敛由"空变更自然终止"条件判断；
        这里只识别结构性环：规则、表、事件、主键集、被改列集合重复出现。
        """
        h = hashlib.sha1()
        h.update(table_name.encode())
        h.update(event.encode())
        keys = sorted(repr(d.key) for d in deltas)
        h.update("|".join(keys).encode())
        cols = sorted({c for d in deltas for c in d.changed})
        h.update(",".join(cols).encode())
        return h.hexdigest()[:16]

    # ---------- 事务边界 ----------

    def commit(self):
        self.undo.clear()
        self._stack.clear()

    def rollback_transaction(self):
        sp0 = 0
        self.undo.rollback_to(sp0)
        self._stack.clear()
