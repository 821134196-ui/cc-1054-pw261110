# relengine —— 带语句级触发器的本地关系引擎

纯 Python 标准库实现（无第三方依赖），演示在一个本地关系引擎中如何实现
**语句级触发器（SQL 标准 `AFTER ... REFERENCING OLD/NEW TABLE AS`）**，
并对比过渡记录（transition table）的两种物理实现：
**物化（materialized）** 与 **按需生成（on-demand）**。

## 1. 能力总览

| 能力 | 说明 |
| --- | --- |
| 表 / 视图 | 有主键表（哈希组织）与无主键堆表；单表可更新视图 |
| 语句级触发器 | `AFTER INSERT/UPDATE/DELETE`，`OLD TABLE` / `NEW TABLE` 过渡别名 |
| 视图入口更新 | 视图 `WHERE` 谓词与列投影自动下推/改写到底表，再触发底表规则 |
| 实际变更语义 | 值未变化的行、被视图谓词过滤的行不进入过渡表 |
| 审计与拒绝 | 触发器体内可写审计表；`RAISE ... IF EXISTS` 拒绝整条语句 |
| 级联与递归 | 触发器引出的 DML 再次触发规则；空变更自然终止 + 结构环检测 + 深度上限 |
| 事务与回滚 | 语句保存点：失败只回滚本语句（含其级联），事务中更早成功的语句保留 |
| 两种过渡策略 | 物化整行镜像 vs 只存增量、按需回放重建，逻辑等价、空间不同 |

SQL 子集：`CREATE TABLE/VIEW/TRIGGER`、`DROP`、`SELECT`（JOIN、
GROUP BY、聚合、标量/IN/EXISTS 子查询、CASE、ORDER BY、LIMIT、DISTINCT）、
`INSERT ... VALUES/SELECT`、`UPDATE`、`DELETE`、`BEGIN/COMMIT/ROLLBACK`、
`RAISE`。

## 2. 目录结构

```
relengine/
  lexer.py            词法分析
  parser.py           递归下降解析（触发器 BEGIN...END 体内分号）
  ast_nodes.py        AST 定义
  evaluator.py        表达式求值（三值逻辑、相关子查询作用域）
  executor.py         SELECT/JOIN/分组聚合 + DML 物理算子
  catalog.py          表/视图/触发器目录
  undo.py             UndoLog 保存点回滚 + SpaceMeter 空间计量
  transition.py       物化 / 按需两种过渡关系实现
  trigger_engine.py   语句执行、视图改写、级联触发、环检测、终止条件
  engine.py           Database / Session 对外入口与事务边界
  cli.py              命令行
tests/                三个用例的断言测试（run_all.py 一键运行）
experiments/          三用例 × 两策略对比报告生成器
examples/             可直接运行的 SQL 脚本
```

## 3. 触发器执行模型

每条 DML 语句（直接作用于基表，或经视图改写而来）：

1. 在 `UndoLog` 上建立**语句保存点** `sp`；
2. 计算受影响行，过滤出**实际发生变更**的行，构造 `Delta(key, old_row,
   new_row, changed_columns, kind)` 列表；
3. `Delta` 非空时按目录顺序执行该表该事件的 `AFTER` 触发器：
   - 用配置的策略构建 `OLD`/`NEW` 过渡关系并绑定到触发器作用域别名；
   - 逐条执行触发器体；`RAISE` 抛 `TriggerRejection`；
   - 体内 DML 递归进入同一引擎（级联），过渡别名按触发点作用域隔离；
   - 触发器结束即释放该次过渡关系（影响峰值占用）；
4. 成功则保留写入；任何异常都 `rollback_to(sp)`——本语句及其全部
   级联效果撤销，事务中更早语句的 undo 条目位于 `sp` 之前，不受影响。

### 递归的三个明确终止条件

| 条件 | 触发情形 | 结果 |
| --- | --- | --- |
| (a) 空变更自然终止 | 回写值等于现值，`Delta` 为空 | 不再触发任何规则，正常结束 |
| (b) 结构环检测 | 级联栈上同一触发器对同一主键集、同一批变更列重复作用 | `TriggerCycleError`，语句回滚 |
| (c) 深度硬上限 | 级联深度超过 `max_trigger_depth`（默认 32） | `TriggerDepthError`，语句回滚 |

环签名**刻意不含具体值**：值是否收敛交给条件 (a)，环检测只识别
"同一规则反复作用于同一组行的同一批列"这一结构特征。

## 4. 两种过渡记录策略

| 维度 | 物化 `MaterializedTransition` | 按需 `OnDemandTransition` |
| --- | --- | --- |
| 触发时持久化 | 每个受影响行的完整旧行 + 完整新行 | 主键 + 被改列的前后值（增量） |
| 未改列 | 一并复制，占用空间 | 不持久化，引用时经 undo 回放到语句保存点重建 |
| 单条语句成本 | 行数 × 全表列数 × 两端 | 行数 ×（主键 + 实际变更列）× 两端 |
| 读取成本 | 直接迭代，无重建 | 首次引用整行时回放，有 CPU 开销 |
| INSERT/DELETE | 全列变更，与按需持平 | 全列变更，与物化持平 |
| UPDATE 少列宽表 | 浪费最大 | 优势最大（实测 6 倍差距） |
| 语句结束后 | 占用归零 | 占用归零 |
| 逻辑可见范围 | **两者逐行一致** | **两者逐行一致** |

undo 日志是回滚基础设施，两种策略共享，单独计量、不重复计入过渡子系统。

## 5. 三个用例的对比结论

运行 `python3 -I experiments/compare_strategies.py`（见仓库根的启动方式）
可复现下表。

### 用例一：多行交换

视图入口一条 `UPDATE ... CASE` 把 3 行工资轮换，另有 1 行命中 `WHERE`
但值无变化、1 行被视图谓词挡掉。过渡表只含 3 行实际变更。

| 指标 | 物化 | 按需 |
| --- | --- | --- |
| 峰值单元格 | 30（3 行 × 5 列 × 2 端） | 12（3 行 ×（主键+工资）× 2 端） |
| 业务终态 / 审计行 | 完全一致 | 完全一致 |

### 用例二：审计写入后被拒绝

同一语句先触发审计触发器写表，再触发校验触发器 `RAISE`。
语句回滚把**已写入的审计行一并撤销**，而事务里更早成功的语句保留；
两策略回滚后存活占用都为 0，拒绝瞬间两个触发器看到的 `NEW` 行数一致。

### 用例三：触发器递归

- 收敛插入：盒子载荷逐代折半 `4→2→1→0`，到 0 时空变更自然终止，
  共 4 代、15 个盒子，两策略触发链与终态一致；
- 结构环：`emp`/`mirror` 互触发无限增长，环检测在深度上限前精确终止，
  整条递归语句回滚，更早语句保留；
- INSERT 主导的递归中全列皆变更，按需与物化空间**持平**——
  按需的优势只在 UPDATE 部分列场景体现。

## 6. 用法

```bash
# 一键测试
python3 -I tests/run_all.py

# 三用例对比报告
python3 -I experiments/compare_strategies.py

# SQL 脚本（带触发链与空间报告）
python3 -I run_relengine.py -f examples/demo.sql --report
python3 -I run_relengine.py -f examples/demo.sql --strategy on_demand --report
```

编程接口：

```python
from relengine import Database, Strategy, TriggerRejection

db = Database()
s = db.new_session(Strategy.ON_DEMAND, max_trigger_depth=32)
s.execute_script(open("examples/demo.sql").read())
s.query("SELECT * FROM emp ORDER BY id")
s.firing_report()      # 触发链：深度、表、事件、OLD/NEW 行数
s.space_report()       # 过渡子系统峰值/累计单元格与字节
```

## 7. 设计取舍与边界

- 触发器仅支持基表上的 `AFTER` 语句级；视图更新先改写为基表更新再触发，
  因此不需要 `INSTEAD OF`；
- 可更新视图限定单表、纯列投影、无 JOIN/GROUP BY/DISTINCT；
- 相关子查询的外层引用必须使用限定名（与 SQL 标准一致），
  非相关子查询严格隔离外层未限定列，避免同名列遮蔽；
- 空间计量是逻辑口径（单元格数 + 值的估算字节），不是进程内存采样；
- 目录与数据为内存态，未做持久化（本项目聚焦触发器与过渡记录语义）。
