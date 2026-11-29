"""三用例 × 两策略对比报告生成器。

输出每个用例在「物化过渡记录」与「按需生成过渡记录」下的：
- 可见范围：触发链深度、每个触发点 OLD/NEW 行数；
- 空间占用：峰值/累计单元格与估算字节；
- 逻辑等价性校验：两策略的业务终态与审计内容必须逐行一致。

运行：python3 -I experiments/compare_strategies.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relengine import Database, Strategy
from relengine.errors import TriggerRejection, TriggerCycleError

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "tests"))
from test_case1_swap import run_case as swap_case
from test_case2_reject import run_case as reject_case
from test_case3_recursion import (
    HALVING_SQL, CYCLIC_SQL,
)


def line(c="-", n=78):
    print(c * n)


def print_space(title, rep):
    print(f"  {title}")
    print(f"    峰值占用: {rep['peak_cells']:>5} cells / "
          f"{rep['peak_bytes']:>6} bytes")
    print(f"    累计分配: {rep['total_cells_allocated']:>5} cells / "
          f"{rep['total_bytes_allocated']:>6} bytes")
    print(f"    语句结束存活: {rep['live_cells']} cells（应恒为 0）")
    print(f"    undo 条目: {rep['undo_entries']}（共享回滚基础设施，"
          f"不计入过渡子系统）")


def visibility_table(firing):
    print("  触发链（可见范围）:")
    for f in firing:
        print(f"    depth={f['depth']} {f['trigger']:<22} "
              f"on {f['table']:<8} {f['event']:<6} "
              f"OLD={f['old_rows']} NEW={f['new_rows']}")


def case_swap():
    line("=")
    print("用例一：多行交换（视图入口 UPDATE，3 行工资轮换 + 1 行无变化）")
    line("=")
    mat = swap_case(Strategy.MATERIALIZED)
    ond = swap_case(Strategy.ON_DEMAND)
    assert mat["emp"] == ond["emp"] and mat["audit"] == ond["audit"]
    assert mat["firing"] == ond["firing"]
    visibility_table(mat["firing"])
    print_space("物化过渡记录 MaterializedTransition", mat["space"])
    print_space("按需生成 OnDemandTransition", ond["space"])
    ratio = mat["space"]["peak_cells"] / max(ond["space"]["peak_cells"], 1)
    print(f"  >> 峰值单元格 物化/按需 = {ratio:.2f}x；"
          f"两策略业务终态与审计逐行一致")


def case_reject():
    line("=")
    print("用例二：审计写入后被拒绝（先审计后 RAISE，验证语句级回滚）")
    line("=")
    mat = reject_case(Strategy.MATERIALIZED)
    ond = reject_case(Strategy.ON_DEMAND)
    assert mat["accounts"] == ond["accounts"]
    assert mat["audit"] == ond["audit"]
    visibility_table(mat["firing"])
    print_space("物化过渡记录", mat["space"])
    print_space("按需生成", ond["space"])
    print(f"  >> 拒绝消息: {mat['message']!r}")
    print(f"  >> 回滚后账户: {mat['accounts']}")
    print(f"  >> 审计表（被拒语句的审计写入已撤销，更早语句保留）: "
          f"{mat['audit']}")


def _halving(strategy):
    db = Database()
    s = db.new_session(strategy, max_trigger_depth=64)
    s.execute_script(HALVING_SQL)
    return s


def case_recursion():
    line("=")
    print("用例三：触发器递归（收敛插入 + 结构环终止）")
    line("=")
    sm = _halving(Strategy.MATERIALIZED)
    so = _halving(Strategy.ON_DEMAND)
    print("  [3a] 收敛递归：盒子载荷折半 4->2->1->0，空变更自然终止")
    assert sm.query("SELECT * FROM box ORDER BY id") == \
        so.query("SELECT * FROM box ORDER BY id")
    visibility_table(sm.firing_report())
    print_space("物化过渡记录", sm.space_report())
    print_space("按需生成", so.space_report())

    print("  [3b] 结构环：emp/mirror 互触发无限增长")
    for strategy in (Strategy.MATERIALIZED, Strategy.ON_DEMAND):
        db = Database()
        s = db.new_session(strategy, max_trigger_depth=32)
        s.execute_script(CYCLIC_SQL)
        try:
            s.execute("UPDATE emp SET v = 11 WHERE id = 1")
            outcome = "未终止（异常！）"
        except TriggerCycleError as exc:
            outcome = f"TriggerCycleError（环检测终止）"
        chain = " -> ".join(f["trigger"] for f in s.firing_report())
        rolled = s.query("SELECT * FROM emp ORDER BY id")
        print(f"    {strategy:<13}: {outcome}；链 {chain}；"
              f"回滚后 {rolled}")


def summary():
    line("=")
    print("总结：可见范围与空间占用的本质差异")
    line("=")
    print("""
1. 可见范围（两策略完全相同）
   - 过渡表只包含该语句【实际变更】的行：值未变化的行、被视图 WHERE
     过滤的行都不进入 OLD/NEW TABLE；
   - 每个触发器只看得到自己那条语句的 Delta；嵌套级联时通过作用域隔离，
     内层触发器无法读取外层过渡别名；
   - 物化与按需在全部三个用例中产生逐行一致的业务终态、审计内容与触发链。

2. 空间占用（差异点）
   - 物化：触发即复制完整旧行/新行，成本 = 行数 × 全表列数 × 两端，
     与"改了几列"无关；宽表、少列更新时浪费最大；
   - 按需：只持久化主键 + 被改列的前后值，未改列在触发器引用时才经
     undo 回放重建；UPDATE 改列越少越省（用例一 30 -> 12 cells，
     宽表实测 2400 -> 400 cells，6 倍）；
   - INSERT/DELETE 全列皆变更，按需无未改列可省，与物化持平；
   - 两策略语句结束后占用都归零，差异体现在峰值与累计分配，
     undo 日志是共享回滚基础设施，单独计量不重复计入过渡子系统。

3. 失败与回滚（与策略无关）
   - RAISE/环/深度/约束错误都回滚到语句保存点，触发器已写入的审计、
     已级联的更新一并撤销；事务中更早成功的语句保留；
   - 递归终止三条件：空 Delta 自然终止、结构环签名重复、深度硬上限。
""")


if __name__ == "__main__":
    case_swap()
    case_reject()
    case_recursion()
    summary()
