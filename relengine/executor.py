"""查询执行器与 DML 物理算子。

关系来源统一为"产生带 __alias__ 标记的行 dict 的迭代器"：
- 基表：直接读 Table.rows；
- 视图：把视图的 SELECT 内联展开（行再打上视图别名）；
- 过渡表别名：触发器作用域里的 TransitionRelation。
"""

from . import ast_nodes as ast
from .errors import EngineError
from .evaluator import EvalContext, Evaluator


class Executor:
    def __init__(self, session):
        self.session = session
        self.ev = Evaluator(session)

    # ================= 查询 =================

    def execute_select(self, sel: ast.SelectStmt, parent_ctx=None):
        ctx = self._new_ctx(parent_ctx)
        rows = self._eval_from(sel.from_, ctx)
        if sel.where is not None:
            rows = (r for r in rows
                    if self.ev.truth(self.ev.eval(sel.where, ctx.fork([r]))))
        rows = list(rows)

        is_grouped = bool(sel.group_by) or self._has_aggregate(sel.targets)
        if not is_grouped and sel.order_by:
            # 投影前排序：限定名 ORDER BY 仍能解析 JOIN 分层别名
            rows = self._order_source_rows(rows, sel.order_by, ctx)

        if sel.group_by:
            groups = self._group_rows(rows, sel.group_by, ctx)
            result = self._project_groups(groups, sel, ctx)
        elif is_grouped:
            groups = [("__all__", rows)]
            result = self._project_groups(groups, sel, ctx)
        else:
            result = self._project_rows(rows, sel, ctx)

        if sel.having is not None:
            result = [r for r in result
                      if self.ev.truth(self.ev.eval(
                          sel.having, ctx.fork([r])))]
        if is_grouped and sel.order_by:
            result = self._apply_order(result, sel.order_by, ctx)
        if sel.distinct:
            seen, uniq = set(), []
            for r in result:
                sig = tuple((k, v) for k, v in r.items()
                            if k not in ("__alias__", "__layers__", "__agg__"))
                if sig not in seen:
                    seen.add(sig)
                    uniq.append(r)
            result = uniq
        if sel.limit is not None:
            result = result[:sel.limit]
        # 剥离所有内部键后返回
        return [{k: v for k, v in r.items()
                 if k not in ("__alias__", "__layers__", "__agg__")}
                for r in result]

    def _order_source_rows(self, rows, order_by, ctx):
        import functools

        def cmp(a, b):
            for expr, direction in order_by:
                va = self.ev.eval(expr, ctx.fork([a]))
                vb = self.ev.eval(expr, ctx.fork([b]))
                ra, rb = self._null_rank(va), self._null_rank(vb)
                if ra != rb:
                    return -1 if ra < rb else 1
                if va != vb:
                    c = -1 if va < vb else 1
                    return -c if direction == "DESC" else c
            return 0
        return sorted(rows, key=functools.cmp_to_key(cmp))

    def _apply_order(self, rows, order_by, ctx):
        # 多键排序：逐键稳定排序，NULL 视为最小值
        import functools

        def cmp(a, b):
            for expr, direction in order_by:
                va = self._order_value(expr, a, ctx)
                vb = self._order_value(expr, b, ctx)
                ra = self._null_rank(va)
                rb = self._null_rank(vb)
                if ra != rb:
                    return -1 if ra < rb else 1
                if va != vb:
                    c = -1 if va < vb else 1
                    return -c if direction == "DESC" else c
            return 0
        return sorted(rows, key=functools.cmp_to_key(cmp))

    @staticmethod
    def _null_rank(v):
        return 1 if v is None else 0

    def _order_value(self, expr, row, ctx):
        # 允许直接用输出列别名排序
        if isinstance(expr, ast.ColumnRef) and expr.table is None \
                and expr.name in row:
            return row[expr.name]
        return self.ev.eval(expr, ctx.fork([row]))

    def _new_ctx(self, parent_ctx):
        ctx = EvalContext(self.session,
                          outer_envs=list(parent_ctx.outer_envs) if parent_ctx else None)
        if parent_ctx is not None:
            ctx.scope = dict(parent_ctx.scope)
        ctx.exec_select = lambda node, pctx=None: self.execute_select(
            node, pctx if pctx is not None else ctx)
        return ctx

    # ---------- FROM / JOIN ----------

    def _eval_from(self, from_, ctx):
        if from_ is None:
            return [{"__alias__": None}]
        if isinstance(from_, ast.TableRef):
            return self._scan_ref(from_, ctx)
        if isinstance(from_, ast.JoinClause):
            left_rows = list(self._eval_from(from_.left, ctx))
            right_rows = list(self._scan_ref(from_.right, ctx))
            out = []
            for lr in left_rows:
                matched = False
                for rr in right_rows:
                    env = self._join_env(lr, rr)
                    if self.ev.truth(self.ev.eval(
                            from_.on, ctx.fork([env]))):
                        out.append(env)
                        matched = True
                if not matched and from_.kind == "LEFT":
                    padded = dict(rr)
                    for k in list(padded):
                        if k != "__alias__":
                            padded[k] = None
                    out.append(self._join_env(lr, padded))
            return [self._flatten_env(e) for e in out]
        raise EngineError("无法识别的 FROM 子句")

    def _scan_ref(self, ref: ast.TableRef, ctx: EvalContext):
        # 1) 触发器过渡表别名优先
        if ref.name in ctx.scope:
            rel = ctx.scope[ref.name]
            alias = ref.alias or ref.name
            return [self._with_alias(dict(r), alias) for r in rel.rows()]
        kind, rel = self.session.catalog.resolve_relation(ref.name)
        alias = ref.alias or ref.name
        if kind == "table":
            return [self._with_alias(rel.visible_row(k), alias)
                    for k in list(rel.rows)]
        # 视图：内联展开
        sub_rows = self.execute_select(rel.select, ctx)
        return [self._with_alias(dict(r), alias) for r in sub_rows]

    @staticmethod
    def _with_alias(row, alias):
        row["__alias__"] = alias
        return row

    @staticmethod
    def _join_env(left, right):
        """JOIN 后保留分层行环境：左输入可能本身已是多层。"""
        layers = left.get("__layers__")
        if layers is None:
            layers = [left]
        return {"__layers__": layers + [right]}

    @staticmethod
    def _flatten_env(env):
        """投影用的扁平 dict（未限定名从右往左解析），并携带分层信息。"""
        layers = env["__layers__"]
        flat = {}
        for layer in layers:
            for k, v in layer.items():
                if k == "__alias__":
                    continue
                flat[k] = v
        flat["__layers__"] = layers
        return flat

    # ---------- 投影 / 分组 ----------

    def _project_rows(self, rows, sel: ast.SelectStmt, ctx):
        out = []
        for row in rows:
            item = {}
            for target in sel.targets:
                if isinstance(target, ast.Star):
                    expr, alias = target, None
                else:
                    expr, alias = target
                if isinstance(expr, ast.Star):
                    for k, v in row.items():
                        if k not in ("__alias__", "__layers__"):
                            item[k] = v
                else:
                    name = alias or self._default_name(expr)
                    item[name] = self.ev.eval(expr, ctx.fork([row]))
            out.append(item)
        return out

    def _group_rows(self, rows, group_by, ctx):
        groups = {}
        order = []
        for row in rows:
            key = tuple(self.ev.eval(g, ctx.fork([row])) for g in group_by)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(row)
        return [(k, groups[k]) for k in order]

    def _project_groups(self, groups, sel, ctx):
        out = []
        # HAVING 中的聚合节点可能不在 SELECT 目标列里，一并预计算
        extra = [sel.having] if sel.having is not None else []
        for key, grow in groups:
            agg_map = self._compute_aggregates(
                sel.targets, grow, ctx, extra_exprs=extra)
            representative = dict(grow[0]) if grow else {
                k: None for k in self._group_column_names(sel)
            }
            representative["__agg__"] = agg_map
            item = {"__agg__": agg_map}
            for target in sel.targets:
                if isinstance(target, ast.Star):
                    raise EngineError("分组查询中不允许裸 *")
                expr, alias = target
                name = alias or self._default_name(expr)
                item[name] = self.ev.eval(expr, ctx.fork([representative]))
            out.append(item)
        return out

    def _compute_aggregates(self, targets, group_rows, ctx, extra_exprs=()):
        agg_map = {}
        exprs = [t[0] if isinstance(t, tuple) else t for t in targets]
        exprs.extend(extra_exprs)
        for expr in exprs:
            for node in self._walk_aggregates(expr):
                if id(node) in agg_map:
                    continue
                vals = []
                for row in group_rows:
                    if isinstance(node.arg, ast.Star):
                        vals.append(1)
                    else:
                        v = self.ev.eval(node.arg, ctx.fork([row]))
                        if v is not None:
                            vals.append(v)
                agg_map[id(node)] = self._apply_aggregate(node, vals)
        return agg_map

    @staticmethod
    def _apply_aggregate(node, vals):
        f = node.func
        if f == "COUNT":
            if node.distinct:
                vals = list(dict.fromkeys(vals))
            return len(vals)
        if not vals:
            return None
        if f == "SUM":
            return sum(vals)
        if f == "AVG":
            return sum(vals) / len(vals)
        if f == "MIN":
            return min(vals)
        if f == "MAX":
            return max(vals)
        raise EngineError(f"不支持的聚合 {f}")

    @staticmethod
    def _walk_aggregates(expr):
        found = []

        def walk(n):
            if isinstance(n, ast.Aggregate):
                found.append(n)
                return
            for attr in vars(n).values() if hasattr(n, "__dict__") else []:
                if isinstance(attr, list):
                    for child in attr:
                        if hasattr(child, "__dict__"):
                            walk(child)
                elif hasattr(attr, "__dict__"):
                    walk(attr)
        walk(expr)
        return found

    @staticmethod
    def _has_aggregate(targets):
        for target in targets:
            expr = target[0] if isinstance(target, tuple) else target
            if isinstance(expr, ast.Aggregate):
                return True
        return False

    @staticmethod
    def _default_name(expr):
        if isinstance(expr, ast.ColumnRef):
            return expr.name
        if isinstance(expr, ast.Aggregate):
            arg = "*" if isinstance(expr.arg, ast.Star) else Executor._default_name(expr.arg)
            return f"{expr.func.lower()}({arg})"
        return "expr"

    def _group_column_names(self, sel):
        names = []
        for expr, _ in sel.targets:
            if isinstance(expr, ast.ColumnRef):
                names.append(expr.name)
        return names

    # ================= DML 物理算子（供执行器/触发器引擎调用） =================

    def physical_insert(self, table_name, rows, undo):
        table = self.session.catalog.get_table(table_name)
        inserted = []
        for raw in rows:
            row = self._coerce_row(table, raw)
            key = table.key_of(row) if table.primary_key else table.new_heap_key()
            if table.primary_key and key in table.rows:
                raise EngineError(
                    f"主键冲突：{table_name} {dict(zip(table.primary_key, key))}")
            undo.log_insert(table, key)
            table.rows[key] = row
            inserted.append((key, row))
        return inserted

    def physical_delete_keys(self, table_name, keys, undo):
        """按已确定的键集删除（WHERE 匹配在 DML 规划阶段完成）。"""
        table = self.session.catalog.get_table(table_name)
        removed = []
        for key in keys:
            if key not in table.rows:
                continue
            row = table.visible_row(key)
            undo.log_write(table, key, row)
            del table.rows[key]
            removed.append((key, row))
        return removed

    def physical_update_keys(self, table_name, updates, undo):
        """updates: [(key, 新行dict)]，只做物理写入并写 undo。"""
        table = self.session.catalog.get_table(table_name)
        written = []
        for key, new_row in updates:
            old_row = table.visible_row(key)
            undo.log_write(table, key, old_row)
            table.rows[key] = self._coerce_row(table, new_row)
            written.append((key, table.rows[key]))
        return written

    @staticmethod
    def _coerce_row(table, raw):
        row = {}
        for col, typ in table.columns:
            if col not in raw:
                row[col] = None
                continue
            v = raw[col]
            if v is None:
                row[col] = None
            elif typ in ("INT", "INTEGER"):
                row[col] = int(v)
            elif typ == "REAL":
                row[col] = float(v)
            else:
                row[col] = str(v)
        extra = set(raw) - set(table.col_names)
        if extra:
            raise EngineError(f"表 {table.name} 不存在列 {sorted(extra)}")
        return row
