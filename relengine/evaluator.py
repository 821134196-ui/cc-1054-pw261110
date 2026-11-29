"""表达式求值器。

求值上下文 EvalContext 提供：
- resolve(alias)：把 FROM 中的表名/别名解析成只读关系
  （基表、视图展开、过渡表 OLD/NEW 别名都走这一个入口）
- 当前行环境 row_envs（JOIN 后每一层一行 dict）
- 子查询求值回调 exec_select（由执行器注入，避免循环导入）

NULL 语义：算术/比较遇 NULL 得 NULL；AND/OR/NOT 按 SQL 三值逻辑；
WHERE/HAVING/ON 只接受真值 True。
"""

from . import ast_nodes as ast

_MISSING = object()


class EvalContext:
    def __init__(self, session, row_envs=None, scope=None, outer_envs=None):
        self.session = session
        self.row_envs = row_envs or []      # [dict, ...]，从左到右对应 JOIN 层
        self.scope = scope or {}            # 过渡表/命名关系 alias -> TransitionRelation/迭代源
        self.outer_envs = outer_envs or []  # 相关子查询的外层行环境栈（近的在前）
        self.exec_select = None             # 函数 (SelectStmt, ctx) -> list[dict]

    def fork(self, row_envs=None, scope_extra=None):
        ctx = EvalContext(
            self.session,
            row_envs if row_envs is not None else self.row_envs,
            dict(self.scope),
            list(self.outer_envs))
        if scope_extra:
            ctx.scope.update(scope_extra)
        ctx.exec_select = self.exec_select
        return ctx

    def subquery_ctx(self):
        """子查询上下文：当前行环境压入外层栈，内部行环境清空。"""
        return EvalContext(
            self.session, [], dict(self.scope),
            list(self.row_envs) + list(self.outer_envs))


class Evaluator:

    def __init__(self, session):
        self.session = session

    # ---------- 入口 ----------
    def eval(self, node, ctx):
        m = getattr(self, type(node).__name__, None)
        if m is None or not callable(m):
            raise RuntimeError(f"不支持的表达式节点 {type(node).__name__}")
        return m(node, ctx)

    def truth(self, value):
        return value is True

    # ---------- 字面量与列 ----------
    def Literal(self, node, ctx):
        return node.value

    def ColumnRef(self, node, ctx):
        # 先查当前行环境（单层 dict 或带 __layers__ 的 JOIN 产物），
        # 再沿相关子查询的外层环境栈向外找
        candidates = list(ctx.row_envs) + list(ctx.outer_envs)
        for env in reversed(candidates):
            layers = env.get("__layers__") if isinstance(env, dict) else None
            if layers is not None:
                for layer in reversed(layers):
                    found = self._lookup_layer(layer, node)
                    if found is not _MISSING:
                        return found
                continue
            found = self._lookup_layer(env, node)
            if found is not _MISSING:
                return found
        if node.table is not None:
            raise RuntimeError(f"未知列 {node.table}.{node.name}")
        raise RuntimeError(f"未知列 {node.name}")

    @staticmethod
    def _lookup_layer(layer, node):
        if not isinstance(layer, dict):
            return _MISSING
        if node.table is not None:
            if layer.get("__alias__") == node.table and node.name in layer:
                return layer[node.name]
            return _MISSING
        if node.name in layer:
            return layer[node.name]
        return _MISSING

    # ---------- 运算 ----------
    def UnaryOp(self, node, ctx):
        v = self.eval(node.expr, ctx)
        if node.op == "-":
            return None if v is None else -v
        if node.op == "NOT":
            if v is None:
                return None
            return not v
        raise RuntimeError(f"未知一元运算符 {node.op}")

    def BinaryOp(self, node, ctx):
        op = node.op
        if op == "AND":
            l = self.eval(node.left, ctx)
            if l is False:
                return False
            r = self.eval(node.right, ctx)
            if r is False:
                return False
            if l is None or r is None:
                return None
            return True
        if op == "OR":
            l = self.eval(node.left, ctx)
            if l is True:
                return True
            r = self.eval(node.right, ctx)
            if r is True:
                return True
            if l is None or r is None:
                return None
            return False

        l = self.eval(node.left, ctx)
        if op == "BETWEEN":
            low, high = node.right
            lv, hv = self.eval(low, ctx), self.eval(high, ctx)
            if l is None or lv is None or hv is None:
                return None
            return lv <= l <= hv
        r = self.eval(node.right, ctx)
        if l is None or r is None:
            return None
        if op in ("=", "<>", "<", "<=", ">", ">="):
            eq = (l == r)
            return {
                "=": eq, "<>": not eq,
                "<": l < r, "<=": l <= r, ">": l > r, ">=": l >= r,
            }[op]
        if op == "+":
            return l + r
        if op == "-":
            return l - r
        if op == "*":
            return l * r
        if op == "/":
            return l / r
        if op == "||":
            return str(l) + str(r)
        if op == "LIKE":
            return _like_match(str(l), str(r))
        raise RuntimeError(f"未知运算符 {op}")

    def IsNull(self, node, ctx):
        v = self.eval(node.expr, ctx)
        is_null = v is None
        return (not is_null) if node.negated else is_null

    def InList(self, node, ctx):
        v = self.eval(node.expr, ctx)
        if v is None:
            return None
        saw_null = False
        for val_node in node.values:
            cand = self.eval(val_node, ctx)
            if cand is None:
                saw_null = True
            elif cand == v:
                return not node.negated
        return None if saw_null else node.negated

    def InSubquery(self, node, ctx):
        v = self.eval(node.expr, ctx)
        sub_ctx = self._subquery_ctx(node.subquery, ctx)
        rows = ctx.exec_select(node.subquery, sub_ctx)
        col = next(iter(rows[0])) if rows else None
        saw_null = False
        for r in rows:
            cand = r[col]
            if cand is None:
                saw_null = True
            elif v is not None and cand == v:
                return not node.negated
        if v is None:
            return None
        return None if saw_null else node.negated

    def Exists(self, node, ctx):
        sub_ctx = self._subquery_ctx(node.subquery, ctx)
        rows = ctx.exec_select(node.subquery, sub_ctx)
        has = len(rows) > 0
        return (not has) if node.negated else has

    def ScalarSubquery(self, node, ctx):
        sub_ctx = self._subquery_ctx(node.subquery, ctx)
        rows = ctx.exec_select(node.subquery, sub_ctx)
        if not rows:
            return None
        if len(rows) > 1:
            raise RuntimeError("标量子查询返回了多行")
        return next(iter(rows[0].values()))

    def _subquery_ctx(self, subquery, ctx):
        """构造子查询上下文：仅当子查询含限定列引用（相关列）时，
        才把当前行环境压入外层栈；非相关子查询严格隔离，
        避免外层未限定列遮蔽子查询自身 FROM 中的同名列。"""
        inner_aliases = self._from_aliases(subquery)
        correlated = self._has_outer_ref(subquery, inner_aliases)
        if correlated:
            return ctx.subquery_ctx()
        return EvalContext(ctx.session, scope=dict(ctx.scope),
                           outer_envs=list(ctx.outer_envs))

    @staticmethod
    def _from_aliases(sel):
        aliases = set()

        def walk(node):
            if isinstance(node, ast.TableRef):
                aliases.add(node.alias or node.name)
                return
            if isinstance(node, ast.JoinClause):
                walk(node.left)
                walk(node.right)
        if sel.from_ is not None:
            walk(sel.from_)
        return aliases

    def _has_outer_ref(self, node, inner_aliases):
        """节点树中是否存在限定名指向内层 FROM 之外的表。"""
        if isinstance(node, ast.ColumnRef):
            return node.table is not None and node.table not in inner_aliases
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                child = getattr(node, f)
                if self._has_outer_ref(child, inner_aliases):
                    return True
        elif isinstance(node, (list, tuple)):
            return any(self._has_outer_ref(c, inner_aliases) for c in node)
        return False

    def CaseExpr(self, node, ctx):
        if node.operand is not None:
            probe = self.eval(node.operand, ctx)
            for when_val, result in node.whens:
                wv = self.eval(when_val, ctx)
                if probe is not None and wv == probe:
                    return self.eval(result, ctx)
        else:
            for cond, result in node.whens:
                if self.eval(cond, ctx) is True:
                    return self.eval(result, ctx)
        if node.else_expr is not None:
            return self.eval(node.else_expr, ctx)
        return None

    def Aggregate(self, node, ctx):
        # 聚合在执行器分组阶段预先算好，放在 __agg__ 环境里
        env = ctx.row_envs[-1] if ctx.row_envs else {}
        agg_map = env.get("__agg__")
        if agg_map is None:
            raise RuntimeError("聚合函数只能出现在分组查询中")
        key = id(node)
        if key not in agg_map:
            raise RuntimeError("聚合未被分组阶段计算")
        return agg_map[key]

    def Star(self, node, ctx):
        raise RuntimeError("* 只能出现在 SELECT 目标列中")


def _like_match(text, pattern):
    """把 SQL LIKE（% 与 _）转成正则语义的匹配。"""
    out = ["^"]
    for ch in pattern:
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(_escape_re(ch))
    out.append("$")
    import re
    return re.match("".join(out), text, re.DOTALL) is not None


def _escape_re(ch):
    import re
    return re.escape(ch)
