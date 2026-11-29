"""SQL 子集递归下降解析器。

支持语句：
  CREATE TABLE t (c TYPE, ..., PRIMARY KEY(...))
  CREATE VIEW v AS SELECT ...
  CREATE TRIGGER name AFTER {INSERT|UPDATE|DELETE} ON t
      [REFERENCING OLD TABLE AS a] [REFERENCING NEW TABLE AS b]
      BEGIN <dml/raise 列表> END
  DROP {TABLE|VIEW|TRIGGER} name
  SELECT ... FROM ... [WHERE] [GROUP BY] [HAVING] [DISTINCT]
  INSERT INTO t[(cols)] VALUES(...) | SELECT ...
  UPDATE t SET c=expr,... [WHERE]
  DELETE FROM t [WHERE]
  RAISE 'msg' [IF EXISTS (SELECT ...)]
  BEGIN [TRANSACTION] | COMMIT | ROLLBACK
"""

from .lexer import tokenize
from . import ast_nodes as ast
from .errors import EngineError


class Parser:
    def __init__(self, sql):
        self.tokens = tokenize(sql)
        self.i = 0

    # ---------- 基础工具 ----------
    def peek(self, k=0):
        return self.tokens[min(self.i + k, len(self.tokens) - 1)]

    def next(self):
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def at_kw(self, *kws):
        t = self.peek()
        return t.kind == "KEYWORD" and t.value in kws

    def at_punct(self, *puncts):
        t = self.peek()
        return t.kind == "PUNCT" and t.value in puncts

    def eat_kw(self, kw):
        if not self.at_kw(kw):
            t = self.peek()
            raise EngineError(f"语法错误：期望关键字 {kw}，实际 {t.value!r}")
        return self.next()

    def eat_punct(self, p):
        if not self.at_punct(p):
            t = self.peek()
            raise EngineError(f"语法错误：期望 {p!r}，实际 {t.value!r}")
        return self.next()

    def eat_ident(self):
        t = self.peek()
        if t.kind != "IDENT":
            raise EngineError(f"语法错误：期望标识符，实际 {t.value!r}")
        self.next()
        return t.value

    def match_kw(self, kw):
        if self.at_kw(kw):
            self.next()
            return True
        return False

    def match_punct(self, p):
        if self.at_punct(p):
            self.next()
            return True
        return False

    # ---------- 入口 ----------
    def parse_script(self):
        stmts = []
        while self.peek().kind != "EOF":
            stmts.append(self.parse_statement())
            self.match_punct(";")
        return stmts

    def parse_statement(self):
        if self.at_kw("CREATE"):
            return self.parse_create()
        if self.at_kw("DROP"):
            return self.parse_drop()
        if self.at_kw("SELECT"):
            return self.parse_select()
        if self.at_kw("INSERT"):
            return self.parse_insert()
        if self.at_kw("UPDATE"):
            return self.parse_update()
        if self.at_kw("DELETE"):
            return self.parse_delete()
        if self.at_kw("RAISE"):
            return self.parse_raise()
        if self.at_kw("BEGIN", "COMMIT", "ROLLBACK"):
            return self.parse_transaction()
        t = self.peek()
        raise EngineError(f"语法错误：无法在 {t.value!r} 处开始一条语句")

    # ---------- DDL ----------
    def parse_create(self):
        self.eat_kw("CREATE")
        if self.match_kw("TABLE"):
            return self.parse_create_table()
        if self.match_kw("VIEW"):
            name = self.eat_ident()
            self.eat_kw("AS")
            sel = self.parse_select()
            return ast.CreateViewStmt(name, sel)
        if self.match_kw("TRIGGER"):
            return self.parse_create_trigger()
        raise EngineError("语法错误：CREATE 后应为 TABLE/VIEW/TRIGGER")

    def parse_create_table(self):
        name = self.eat_ident()
        self.eat_punct("(")
        columns, pk = [], None
        while True:
            if self.at_kw("PRIMARY"):
                self.eat_kw("PRIMARY")
                self.eat_kw("KEY")
                self.eat_punct("(")
                pk = [self.eat_ident()]
                while self.match_punct(","):
                    pk.append(self.eat_ident())
                self.eat_punct(")")
            else:
                col = self.eat_ident()
                type_tok = self.next()
                if type_tok.kind not in ("KEYWORD", "IDENT"):
                    raise EngineError(f"列 {col} 缺少类型")
                columns.append((col, type_tok.value.upper()))
                # 允许内联 PRIMARY KEY（单列）
                if self.match_kw("PRIMARY"):
                    self.eat_kw("KEY")
                    pk = [col]
            if not self.match_punct(","):
                break
        self.eat_punct(")")
        return ast.CreateTableStmt(name, columns, pk)

    def parse_create_trigger(self):
        name = self.eat_ident()
        self.eat_kw("AFTER")
        if not self.at_kw("INSERT", "UPDATE", "DELETE"):
            raise EngineError("触发器仅支持 AFTER INSERT/UPDATE/DELETE")
        event = self.next().value
        self.eat_kw("ON")
        table = self.eat_ident()
        old_alias = new_alias = None
        if self.match_kw("REFERENCING"):
            while self.at_kw("OLD", "NEW"):
                if self.match_kw("OLD"):
                    self.eat_kw("TABLE")
                    self.eat_kw("AS")
                    old_alias = self.eat_ident()
                else:
                    self.next()  # NEW
                    self.eat_kw("TABLE")
                    self.eat_kw("AS")
                    new_alias = self.eat_ident()
        self.eat_kw("BEGIN")
        body = []
        while not self.at_kw("END"):
            if self.peek().kind == "EOF":
                raise EngineError("触发器体缺少 END")
            body.append(self.parse_statement())
            self.match_punct(";")
        self.eat_kw("END")
        return ast.CreateTriggerStmt(name, event, table, old_alias, new_alias, body)

    def parse_drop(self):
        self.eat_kw("DROP")
        if not self.at_kw("TABLE", "VIEW", "TRIGGER"):
            raise EngineError("DROP 后应为 TABLE/VIEW/TRIGGER")
        kind = self.next().value
        name = self.eat_ident()
        return ast.DropStmt(kind, name)

    def parse_transaction(self):
        action = self.next().value  # BEGIN / COMMIT / ROLLBACK
        self.match_kw("TRANSACTION")
        return ast.TransactionStmt(action)

    def parse_raise(self):
        self.eat_kw("RAISE")
        msg_tok = self.next()
        if msg_tok.kind != "STRING":
            raise EngineError("RAISE 后必须是字符串消息")
        cond = None
        if self.match_kw("IF"):
            self.eat_kw("EXISTS")
            self.eat_punct("(")
            cond = self.parse_select()
            self.eat_punct(")")
        return ast.RaiseStmt(msg_tok.value, cond)

    # ---------- SELECT / DML ----------
    def parse_select(self):
        self.eat_kw("SELECT")
        distinct = self.match_kw("DISTINCT")
        targets = self.parse_select_targets()
        from_ = None
        if self.match_kw("FROM"):
            from_ = self.parse_from()
        where = None
        if self.match_kw("WHERE"):
            where = self.parse_expr()
        group_by = []
        if self.match_kw("GROUP"):
            self.eat_kw("BY")
            group_by.append(self.parse_expr())
            while self.match_punct(","):
                group_by.append(self.parse_expr())
        having = None
        if self.match_kw("HAVING"):
            having = self.parse_expr()
        order_by = []
        if self.match_kw("ORDER"):
            self.eat_kw("BY")
            while True:
                expr = self.parse_expr()
                direction = "ASC"
                if self.match_kw("ASC"):
                    direction = "ASC"
                elif self.match_kw("DESC"):
                    direction = "DESC"
                order_by.append((expr, direction))
                if not self.match_punct(","):
                    break
        limit = None
        if self.match_kw("LIMIT"):
            tok = self.next()
            if tok.kind != "NUMBER" or not isinstance(tok.value, int):
                raise EngineError("LIMIT 后必须是整数")
            limit = tok.value
        return ast.SelectStmt(targets, from_, where, group_by, having,
                              distinct, order_by, limit)

    def parse_select_targets(self):
        if self.at_punct("*"):
            self.next()
            return [ast.Star(None)]
        targets = []
        while True:
            if self.at_punct("*"):
                self.next()
                targets.append((ast.Star(None), None))
            else:
                expr = self.parse_expr()
                alias = None
                if self.match_kw("AS"):
                    alias = self.eat_ident()
                elif self.peek().kind == "IDENT":
                    alias = self.eat_ident()
                targets.append((expr, alias))
            if not self.match_punct(","):
                break
        return targets

    def parse_from(self):
        node = self.parse_table_ref()
        while self.at_kw("INNER", "LEFT") or self.match_punct(","):
            if self.at_kw("INNER", "LEFT"):
                kind = self.next().value
                self.eat_kw("JOIN")
                right = self.parse_table_ref()
                self.eat_kw("ON")
                on = self.parse_expr()
            else:
                kind, right, on = "INNER", self.parse_table_ref(), ast.Literal(True)
            node = ast.JoinClause(node, right, kind, on)
        return node

    def parse_table_ref(self):
        name = self.eat_ident()
        alias = None
        if self.match_kw("AS"):
            alias = self.eat_ident()
        elif self.peek().kind == "IDENT":
            alias = self.eat_ident()
        return ast.TableRef(name, alias)

    def parse_insert(self):
        self.eat_kw("INSERT")
        self.eat_kw("INTO")
        table = self.eat_ident()
        columns = None
        if self.match_punct("("):
            columns = [self.eat_ident()]
            while self.match_punct(","):
                columns.append(self.eat_ident())
            self.eat_punct(")")
        if self.match_kw("VALUES"):
            value_rows = []
            while True:
                self.eat_punct("(")
                values = [self.parse_expr()]
                while self.match_punct(","):
                    values.append(self.parse_expr())
                self.eat_punct(")")
                value_rows.append(values)
                if not self.match_punct(","):
                    break
            return ast.InsertStmt(table, columns, values=value_rows)
        sel = self.parse_select()
        return ast.InsertStmt(table, columns, select=sel)

    def parse_update(self):
        self.eat_kw("UPDATE")
        table = self.eat_ident()
        self.eat_kw("SET")
        assignments = []
        while True:
            col = self.eat_ident()
            self.eat_punct("=")
            assignments.append((col, self.parse_expr()))
            if not self.match_punct(","):
                break
        where = None
        if self.match_kw("WHERE"):
            where = self.parse_expr()
        return ast.UpdateStmt(table, assignments, where)

    def parse_delete(self):
        self.eat_kw("DELETE")
        self.eat_kw("FROM")
        table = self.eat_ident()
        where = None
        if self.match_kw("WHERE"):
            where = self.parse_expr()
        return ast.DeleteStmt(table, where)

    # ---------- 表达式（优先级爬升） ----------
    def parse_expr(self):
        return self.parse_or()

    def parse_or(self):
        node = self.parse_and()
        while self.match_kw("OR"):
            node = ast.BinaryOp("OR", node, self.parse_and())
        return node

    def parse_and(self):
        node = self.parse_not()
        while self.match_kw("AND"):
            node = ast.BinaryOp("AND", node, self.parse_not())
        return node

    def parse_not(self):
        if self.match_kw("NOT"):
            return ast.UnaryOp("NOT", self.parse_not())
        return self.parse_comparison()

    def parse_comparison(self):
        node = self.parse_additive()
        while True:
            if self.at_kw("IS"):
                self.next()
                neg = self.match_kw("NOT")
                self.eat_kw("NULL")
                node = ast.IsNull(node, neg)
            elif self.at_kw("NOT", "IN"):
                neg = self.match_kw("NOT")
                self.eat_kw("IN")
                node = self._parse_in_rhs(node, neg)
            elif self.at_punct("=", "<>", "!=", "<", "<=", ">", ">="):
                op = self.next().value
                if op == "!=":
                    op = "<>"
                node = ast.BinaryOp(op, node, self.parse_additive())
            elif self.match_kw("LIKE"):
                node = ast.BinaryOp("LIKE", node, self.parse_additive())
            elif self.match_kw("BETWEEN"):
                low = self.parse_additive()
                self.eat_kw("AND")
                high = self.parse_additive()
                node = ast.BinaryOp("BETWEEN", node, (low, high))
            else:
                return node

    def _parse_in_rhs(self, node, neg):
        self.eat_punct("(")
        if self.at_kw("SELECT"):
            sub = self.parse_select()
            self.eat_punct(")")
            return ast.InSubquery(node, sub, neg)
        vals = [self.parse_expr()]
        while self.match_punct(","):
            vals.append(self.parse_expr())
        self.eat_punct(")")
        return ast.InList(node, vals, neg)

    def parse_additive(self):
        node = self.parse_multiplicative()
        while self.at_punct("+", "-"):
            op = self.next().value
            node = ast.BinaryOp(op, node, self.parse_multiplicative())
        return node

    def parse_multiplicative(self):
        node = self.parse_unary()
        while self.at_punct("*", "/"):
            op = self.next().value
            node = ast.BinaryOp(op, node, self.parse_unary())
        return node

    def parse_unary(self):
        if self.at_punct("-"):
            self.next()
            return ast.UnaryOp("-", self.parse_unary())
        if self.at_punct("+"):
            self.next()
            return self.parse_unary()
        return self.parse_primary()

    def parse_primary(self):
        t = self.peek()
        if t.kind == "NUMBER" or t.kind == "STRING":
            self.next()
            return ast.Literal(t.value)
        if self.match_kw("NULL"):
            return ast.Literal(None)
        if self.match_kw("CASE"):
            return self.parse_case()
        if self.match_kw("EXISTS"):
            self.eat_punct("(")
            sub = self.parse_select()
            self.eat_punct(")")
            return ast.Exists(sub)
        if self.at_punct("("):
            self.next()
            if self.at_kw("SELECT"):
                sub = self.parse_select()
                self.eat_punct(")")
                return ast.ScalarSubquery(sub)
            node = self.parse_expr()
            self.eat_punct(")")
            return node
        if t.kind == "IDENT" or (t.kind == "KEYWORD" and t.value
                                 in ("COUNT", "SUM", "MIN", "MAX", "AVG")):
            name = self.eat_ident() if t.kind == "IDENT" else self.next().value
            # 聚合 / 普通函数
            if self.at_punct("(") and name.upper() in ("COUNT", "SUM", "MIN", "MAX", "AVG"):
                func = name.upper()
                self.next()
                distinct = self.match_kw("DISTINCT")
                if self.at_punct("*"):
                    self.next()
                    arg = ast.Star(None)
                else:
                    arg = self.parse_expr()
                self.eat_punct(")")
                return ast.Aggregate(func, arg, distinct)
            if self.at_punct("("):  # 非聚合函数不支持
                raise EngineError(f"不支持的函数 {name}")
            table = None
            if self.match_punct("."):
                if self.at_punct("*"):
                    self.next()
                    return ast.Star(name)
                col = self.eat_ident()
                table, name = name, col
            return ast.ColumnRef(name, table)
        raise EngineError(f"语法错误：意外的 token {t.value!r}")

    def parse_case(self):
        operand = None
        if not self.at_kw("WHEN"):
            operand = self.parse_expr()
        whens = []
        while self.match_kw("WHEN"):
            first = self.parse_expr()
            self.eat_kw("THEN")
            result = self.parse_expr()
            whens.append((first, result))
        else_expr = None
        if self.match_kw("ELSE"):
            else_expr = self.parse_expr()
        self.eat_kw("END")
        return ast.CaseExpr(operand, whens, else_expr)


def parse_sql(sql):
    return Parser(sql).parse_script()
