"""SQL 子集的 AST 节点（全部用轻量类，字段即语义）。"""

from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------- 表达式 ----------------

@dataclass
class Literal:
    value: Any  # int / float / str / None


@dataclass
class ColumnRef:
    name: str
    table: Optional[str] = None  # 限定名 a.col 的 a，未限定为 None


@dataclass
class Star:
    table: Optional[str] = None


@dataclass
class UnaryOp:
    op: str
    expr: Any


@dataclass
class BinaryOp:
    op: str
    left: Any
    right: Any


@dataclass
class InList:
    expr: Any
    values: list
    negated: bool = False


@dataclass
class InSubquery:
    expr: Any
    subquery: Any
    negated: bool = False


@dataclass
class Exists:
    subquery: Any
    negated: bool = False


@dataclass
class ScalarSubquery:
    subquery: Any


@dataclass
class IsNull:
    expr: Any
    negated: bool = False


@dataclass
class CaseExpr:
    operand: Optional[Any]          # 简单 CASE 的比较值，搜索式为 None
    whens: list                     # [(条件/值, 结果), ...]
    else_expr: Optional[Any] = None


@dataclass
class Aggregate:
    func: str                       # COUNT/SUM/MIN/MAX/AVG
    arg: Any                        # 表达式或 Star
    distinct: bool = False


# ---------------- 查询与 DML ----------------

@dataclass
class TableRef:
    name: str
    alias: Optional[str] = None


@dataclass
class JoinClause:
    left: Any
    right: TableRef
    kind: str                       # INNER / LEFT
    on: Any


@dataclass
class SelectStmt:
    targets: list                   # [(表达式, 别名或None), ...] 或 [Star(...)]
    from_: Any                      # TableRef / JoinClause / None
    where: Any = None
    group_by: list = field(default_factory=list)
    having: Any = None
    distinct: bool = False
    order_by: list = field(default_factory=list)  # [(表达式, ASC/DESC), ...]
    limit: Optional[int] = None


@dataclass
class InsertStmt:
    table: str
    columns: Optional[list]         # 列名清单，None 表示全列
    values: Optional[list] = None   # VALUES 形式：[[表达式,...], ...] 多行
    select: Any = None              # INSERT ... SELECT


@dataclass
class UpdateStmt:
    table: str
    assignments: list               # [(列名, 表达式), ...]
    where: Any = None


@dataclass
class DeleteStmt:
    table: str
    where: Any = None


# ---------------- DDL / 触发器 / 事务 ----------------

@dataclass
class CreateTableStmt:
    name: str
    columns: list                   # [(列名, 类型), ...]
    primary_key: Optional[list] = None


@dataclass
class CreateViewStmt:
    name: str
    select: SelectStmt


@dataclass
class CreateTriggerStmt:
    name: str
    event: str                      # INSERT / UPDATE / DELETE
    table: str
    old_alias: Optional[str]        # REFERENCING OLD TABLE AS x
    new_alias: Optional[str]        # REFERENCING NEW TABLE AS x
    body: list                      # 触发器体内的语句列表


@dataclass
class RaiseStmt:
    message: str
    condition: Any = None           # IF EXISTS (子查询)，None 表示无条件拒绝


@dataclass
class DropStmt:
    kind: str                       # TABLE / VIEW / TRIGGER
    name: str


@dataclass
class TransactionStmt:
    action: str                     # BEGIN / COMMIT / ROLLBACK
