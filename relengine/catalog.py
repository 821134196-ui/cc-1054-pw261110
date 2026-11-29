"""数据库目录：表、视图、触发器的内存结构。

表的物理组织：
- 有主键：rows 以主键元组为键（dict），O(1) 定位
- 无主键：rows 以自增 _heap_id 为键，对外不暴露该内部键
所有变更必须经过 apply_* 接口并写 undo，保证可以回滚到任意保存点。
"""

import itertools


class Table:
    def __init__(self, name, columns, primary_key=None):
        self.name = name
        self.columns = list(columns)            # [(列名, 类型)]
        self.col_names = [c for c, _ in self.columns]
        self.primary_key = list(primary_key) if primary_key else None
        self.rows = {}                          # key -> dict(列名->值)
        self._heap = itertools.count()

    def new_heap_key(self):
        return ("_heap", next(self._heap))

    def key_of(self, row):
        if self.primary_key is None:
            return None
        return tuple(row[c] for c in self.primary_key)

    def visible_row(self, key):
        """对外行视图：隐藏无主键表的内部堆键。"""
        row = self.rows[key]
        return dict(row)


class View:
    def __init__(self, name, select_ast):
        self.name = name
        self.select = select_ast


class Trigger:
    def __init__(self, name, event, table, old_alias, new_alias, body):
        self.name = name
        self.event = event                      # INSERT/UPDATE/DELETE
        self.table = table
        self.old_alias = old_alias
        self.new_alias = new_alias
        self.body = body                        # AST 语句列表


class Catalog:
    def __init__(self):
        self.tables = {}
        self.views = {}
        self.triggers = []                      # 保持创建顺序，同表同事件按序触发

    # ---- 查找 ----
    def get_table(self, name):
        if name not in self.tables:
            raise EngineError(f"表 {name} 不存在")
        return self.tables[name]

    def has_relation(self, name):
        return name in self.tables or name in self.views

    def resolve_relation(self, name):
        """返回 ('table', Table) 或 ('view', View)。"""
        if name in self.tables:
            return "table", self.tables[name]
        if name in self.views:
            return "view", self.views[name]
        raise EngineError(f"关系 {name} 不存在")

    def triggers_for(self, table_name, event):
        return [t for t in self.triggers
                if t.table == table_name and t.event == event]

    # ---- DDL ----
    def create_table(self, ast):
        if self.has_relation(ast.name):
            raise EngineError(f"关系 {ast.name} 已存在")
        pk = ast.primary_key
        if pk:
            missing = [c for c in pk if c not in [n for n, _ in ast.columns]]
            if missing:
                raise EngineError(f"主键列不存在：{missing}")
        self.tables[ast.name] = Table(ast.name, ast.columns, pk)

    def create_view(self, ast):
        if self.has_relation(ast.name):
            raise EngineError(f"关系 {ast.name} 已存在")
        self.views[ast.name] = View(ast.name, ast.select)

    def create_trigger(self, ast):
        if any(t.name == ast.name for t in self.triggers):
            raise EngineError(f"触发器 {ast.name} 已存在")
        if ast.table not in self.tables:
            raise EngineError(
                f"触发器只能建在基表上：{ast.table} 不是基表"
                "（视图上的更新会先改写为基表更新再触发）")
        if ast.event == "INSERT" and ast.old_alias is not None:
            raise EngineError("INSERT 触发器没有 OLD 过渡表")
        if ast.event == "DELETE" and ast.new_alias is not None:
            raise EngineError("DELETE 触发器没有 NEW 过渡表")
        if ast.old_alias is None and ast.new_alias is None:
            raise EngineError(
                "语句级触发器至少需要一个 REFERENCING OLD/NEW TABLE AS 别名")
        self.triggers.append(
            Trigger(ast.name, ast.event, ast.table,
                    ast.old_alias, ast.new_alias, ast.body))

    def drop(self, ast):
        if ast.kind == "TABLE":
            if ast.name not in self.tables:
                raise EngineError(f"表 {ast.name} 不存在")
            if any(t.table == ast.name for t in self.triggers):
                raise EngineError(f"表 {ast.name} 上仍有触发器，需先删除")
            del self.tables[ast.name]
        elif ast.kind == "VIEW":
            if ast.name not in self.views:
                raise EngineError(f"视图 {ast.name} 不存在")
            del self.views[ast.name]
        else:
            before = len(self.triggers)
            self.triggers = [t for t in self.triggers if t.name != ast.name]
            if len(self.triggers) == before:
                raise EngineError(f"触发器 {ast.name} 不存在")


# 放这里避免 catalog 与 errors 循环导入的麻烦
from .errors import EngineError  # noqa: E402
