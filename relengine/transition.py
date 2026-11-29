"""语句级过渡记录（transition tables）的两种实现策略。

SQL 标准里 AFTER 触发器通过 REFERENCING OLD/NEW TABLE AS 别名看到
"该语句实际变更的前后行"。本模块给出两种物理实现：

1. MaterializedTransition（物化过渡记录）
   触发时把每个受影响行的完整旧行、完整新行各复制一份，
   触发器体内直接迭代，语句结束即释放。

2. OnDemandTransition（按需生成过渡记录）
   触发时只持久化"增量"：主键 + 被改列的前后值；
   未改列不存，触发器引用到某列时才通过 UndoLog 回放重建
   语句开始时刻的整行，再叠加增量得到新行。

两者给出的逻辑可见范围完全一致（同一组行、同样的值），
差别只在占用空间与重建时机，由 SpaceMeter 统一计量。
"""

from .undo import UndoLog


# ---------- 增量描述（两种策略共用的输入） ----------

class Delta:
    """一条实际发生的行变更。

    changed: {列名: (旧值, 新值)}；INSERT 时旧值为 None，DELETE 时新值为 None。
    """
    __slots__ = ("key", "old_row", "new_row", "changed", "kind")

    def __init__(self, key, old_row, new_row, changed, kind):
        self.key = key
        self.old_row = old_row      # 变更前整行（INSERT 为 None）
        self.new_row = new_row      # 变更后整行（DELETE 为 None）
        self.changed = changed
        self.kind = kind            # INSERT / UPDATE / DELETE


# ---------- 基类 ----------

class TransitionRelation:
    """过渡表别名在触发器作用域中的只读关系。"""

    def __init__(self, alias, deltas, which, table, meter):
        self.alias = alias
        self.deltas = deltas
        self.which = which          # "OLD" 或 "NEW"
        self.table = table          # 所属基表（拿列定义）
        self.meter = meter
        self._cells = 0
        self._bytes = 0

    def rows(self):
        raise NotImplementedError

    def columns(self):
        return self.table.col_names

    def close(self):
        if self._cells:
            self.meter.release(self._cells, self._bytes)
            self._cells = self._bytes = 0


# ---------- 策略一：物化 ----------

class MaterializedTransition(TransitionRelation):
    """立即物化完整行镜像，存活期内一直占着空间。"""

    def __init__(self, alias, deltas, which, table, meter):
        super().__init__(alias, deltas, which, table, meter)
        self._materialized = []
        ncols = len(table.col_names)
        for d in deltas:
            src = d.old_row if which == "OLD" else d.new_row
            if src is None:
                continue
            row = dict(src)
            self._materialized.append(row)
            self._cells += ncols
            self._bytes += sum(meter.cell_size(v) for v in row.values())
        meter.register(self._cells, self._bytes)

    def rows(self):
        return [dict(r) for r in self._materialized]


# ---------- 策略二：按需生成 ----------

class OnDemandTransition(TransitionRelation):
    """只持有增量；整行在迭代时按需重建。

    重建依据：
    - 增量里被改列的前后值；
    - 未改列通过 UndoLog 回放到语句保存点（语句开始时的行版本）取得。
    空间计量只统计过渡子系统自己持久化的内容（增量单元格），
    回放属于共享的 undo 基础设施，其占用单独在报告中列出，不重复计入。
    """

    def __init__(self, alias, deltas, which, table, meter, undo, stmt_savepoint):
        super().__init__(alias, deltas, which, table, meter)
        self.undo = undo
        self.stmt_savepoint = stmt_savepoint
        # 持久化的只是增量：被改列的一端值；外加用于回放定位的主键。
        # INSERT/DELETE 时全部列都在 changed 中（主键也在内），不重复计主键；
        # UPDATE 部分列时主键未被修改，需要额外持久化主键作为回放定位键。
        pk_cols = table.primary_key or []
        for d in deltas:
            changed_cols = set(d.changed)
            extra_pk = [c for c in pk_cols if c not in changed_cols]
            kept = list(changed_cols) + extra_pk
            self._cells += len(kept)
            for col in d.changed:
                old_v, new_v = d.changed[col]
                v = old_v if which == "OLD" else new_v
                self._bytes += meter.cell_size(v)
            base = d.old_row or d.new_row
            for col in extra_pk:
                self._bytes += meter.cell_size(base[col])
        meter.register(self._cells, self._bytes)

    def _reconstruct_statement_start_row(self, delta):
        """把 undo 回放到语句保存点，得到该行在语句开始时的版本。"""
        current = dict(delta.old_row) if delta.old_row is not None else None
        if current is None:
            return None  # INSERT 的 OLD 端不存在
        key = delta.key
        # undo 中该 key 在本语句内的条目，逆序回放即得到语句开始版本
        for entry in reversed(self.undo.entries_since(self.stmt_savepoint)):
            if entry.table is not self.table or entry.key != key:
                continue
            if entry.existed:
                current = dict(entry.old_row)
            else:
                return None
        return current

    def rows(self):
        out = []
        for d in self.deltas:
            if self.which == "OLD":
                if d.kind == "INSERT":
                    continue
                base = self._reconstruct_statement_start_row(d)
                if base is None:
                    continue
                row = dict(base)
                for col, (old_v, _) in d.changed.items():
                    row[col] = old_v
            else:
                if d.kind == "DELETE":
                    continue
                if d.kind == "INSERT":
                    row = dict(d.new_row)
                else:
                    base = self._reconstruct_statement_start_row(d)
                    row = dict(base)
                    for col, (_, new_v) in d.changed.items():
                        row[col] = new_v
            out.append(row)
        return out


# ---------- 工厂 ----------

class Strategy:
    MATERIALIZED = "materialized"
    ON_DEMAND = "on_demand"

    def __init__(self, name):
        if name not in (self.MATERIALIZED, self.ON_DEMAND):
            raise ValueError(f"未知过渡策略 {name}")
        self.name = name

    def build(self, alias, deltas, which, table, meter, undo, stmt_savepoint):
        if self.name == self.MATERIALIZED:
            return MaterializedTransition(alias, deltas, which, table, meter)
        return OnDemandTransition(
            alias, deltas, which, table, meter, undo, stmt_savepoint)

    def __repr__(self):
        return f"Strategy({self.name!r})"
