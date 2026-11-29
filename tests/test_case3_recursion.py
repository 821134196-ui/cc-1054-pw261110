"""用例三：触发器递归（trigger recursion）。

覆盖三种终止路径：
(a) 空变更自然终止——回写值与现值相同，Delta 为空，规则不再被触发；
(b) 收敛递归——INSERT 级联生成子行，载荷逐代折半到 0 后自然停止；
(c) 结构环——同触发器对同一组行的同一批列反复作用，环检测明确报错，
    深度上限作为最后防线；失败整条语句回滚，更早语句保留。
并对比两种过渡策略在递归深度上的峰值占用。
"""

from _helpers import fresh_db, assert_eq, expect_raises
from relengine import Strategy
from relengine.errors import TriggerCycleError, TriggerDepthError


# ---------- (a) 空变更自然终止 ----------

CONVERGENT_SQL = """
CREATE TABLE emp (id INT PRIMARY KEY, v INT);
CREATE TABLE mirror (id INT PRIMARY KEY, v INT);
INSERT INTO emp VALUES (1, 10);
INSERT INTO mirror VALUES (1, 10);
CREATE TRIGGER t_emp AFTER UPDATE ON emp REFERENCING NEW TABLE AS nt
BEGIN
  UPDATE mirror SET v = (SELECT n.v FROM nt n WHERE n.id = mirror.id);
END;
CREATE TRIGGER t_mirror AFTER UPDATE ON mirror REFERENCING NEW TABLE AS nt
BEGIN
  UPDATE emp SET v = (SELECT n.v FROM nt n WHERE n.id = emp.id);
END;
"""


def test_empty_delta_natural_termination():
    for strategy in (Strategy.MATERIALIZED, Strategy.ON_DEMAND):
        db, s = fresh_db(strategy)
        s.execute_script(CONVERGENT_SQL)
        s.execute("UPDATE emp SET v = 20 WHERE id = 1")
        # t_emp 触发 mirror 更新；t_mirror 回写 emp 时 v 已是 20 => 空 Delta
        assert_eq(s.query("SELECT * FROM emp"), [{"id": 1, "v": 20}],
                  f"{strategy}-emp 终值")
        assert_eq(s.query("SELECT * FROM mirror"), [{"id": 1, "v": 20}],
                  f"{strategy}-mirror 终值")
        names = [f["trigger"] for f in s.firing_report()]
        assert_eq(names, ["t_emp", "t_mirror"], f"{strategy}-自然终止链")


# ---------- (b) 收敛的插入递归：载荷折半到 0 ----------

HALVING_SQL = """
CREATE TABLE box (id INT PRIMARY KEY, parent INT, size INT);
CREATE TABLE box_log (gen INT, n INT);
CREATE TRIGGER t_box AFTER INSERT ON box REFERENCING NEW TABLE AS nt
BEGIN
  -- 为每个新盒子生成两个子盒子，载荷折半；size 为 0 时不产生行 => 收敛
  INSERT INTO box
  SELECT n.id * 10 + 1 AS id, n.id AS parent, n.size / 2 AS size
  FROM nt n WHERE n.size > 0;
  INSERT INTO box
  SELECT n.id * 10 + 2 AS id, n.id AS parent, n.size / 2 AS size
  FROM nt n WHERE n.size > 0;
  INSERT INTO box_log
  SELECT (SELECT COUNT(*) FROM box) AS gen, COUNT(*) AS n FROM nt;
END;
INSERT INTO box VALUES (0, -1, 4);
"""


def test_convergent_insert_recursion():
    for strategy in (Strategy.MATERIALIZED, Strategy.ON_DEMAND):
        db, s = fresh_db(strategy, max_trigger_depth=64)
        s.execute_script(HALVING_SQL)
        # size 序列 8 -> 4 -> 2 -> 1 -> 0，共 4 代子节点（1+2+4+8=15 个盒子）
        boxes = s.query("SELECT id, size FROM box ORDER BY id")
        assert_eq(len(boxes), 15, f"{strategy}-收敛后盒子总数")
        leaves = s.query("SELECT COUNT(*) AS c FROM box WHERE size = 0")
        assert_eq(leaves[0]["c"], 8, f"{strategy}-叶子（size=0）数量")
        depths = sorted({f["depth"] for f in s.firing_report()})
        assert_eq(depths, [1, 2, 3, 4], f"{strategy}-递归深度为 4 代")


# ---------- (c) 结构环：互触发无限增长 ----------

CYCLIC_SQL = """
CREATE TABLE emp (id INT PRIMARY KEY, v INT);
CREATE TABLE mirror (id INT PRIMARY KEY, v INT);
INSERT INTO emp VALUES (1, 10);
INSERT INTO mirror VALUES (1, 10);
CREATE TRIGGER t_emp AFTER UPDATE ON emp REFERENCING NEW TABLE AS nt
BEGIN
  UPDATE mirror SET v = mirror.v + 1
  WHERE id IN (SELECT n.id FROM nt n);
END;
CREATE TRIGGER t_mirror AFTER UPDATE ON mirror REFERENCING NEW TABLE AS nt
BEGIN
  UPDATE emp SET v = emp.v + 1
  WHERE id IN (SELECT n.id FROM nt n);
END;
"""


def test_structural_cycle_detected_and_rolled_back():
    for strategy in (Strategy.MATERIALIZED, Strategy.ON_DEMAND):
        db, s = fresh_db(strategy, max_trigger_depth=32)
        s.execute_script(CYCLIC_SQL)
        s.execute("BEGIN")
        s.execute("INSERT INTO emp VALUES (2, 99)")  # 更早的成功语句
        expect_raises(TriggerCycleError,
                      lambda: s.execute("UPDATE emp SET v = 11 WHERE id = 1"),
                      f"{strategy}-环检测")
        # 整条递归语句回滚到初始值
        assert_eq(s.query("SELECT * FROM emp ORDER BY id"),
                  [{"id": 1, "v": 10}, {"id": 2, "v": 99}],
                  f"{strategy}-回滚后 emp（更早语句保留）")
        assert_eq(s.query("SELECT * FROM mirror"),
                  [{"id": 1, "v": 10}], f"{strategy}-回滚后 mirror")
        s.execute("ROLLBACK")


def test_depth_cap_is_final_guard():
    db, s = fresh_db(Strategy.MATERIALIZED,
                     max_trigger_depth=5, cycle_detection=False)
    s.execute_script(CYCLIC_SQL)
    expect_raises(TriggerDepthError,
                  lambda: s.execute("UPDATE emp SET v = 11 WHERE id = 1"),
                  "深度上限")
    assert_eq(s.query("SELECT * FROM emp"), [{"id": 1, "v": 10}],
              "深度上限触发后同样回滚")


def test_recursion_space_comparison():
    def run(strategy):
        db, s = fresh_db(strategy, max_trigger_depth=64)
        s.execute_script(HALVING_SQL)
        return s.space_report(), s.firing_report()
    mat, mf = run(Strategy.MATERIALIZED)
    ond, of = run(Strategy.ON_DEMAND)
    assert_eq(mf, of, "两策略递归触发链一致")
    # 本递归全部是 INSERT：每列都属于"变更列"，按需无未改列可省，
    # 反而因主键重复持久化而略大——这是按需策略的已知边界。
    # 关键结论是两策略逻辑等价、峰值同量级；UPDATE 主导的场景（用例一）
    # 才体现按需的空间优势。
    assert abs(ond["peak_cells"] - mat["peak_cells"]) <= max(
        mat["peak_cells"], 1), "INSERT 递归下两策略峰值同量级"
    return mat, ond


if __name__ == "__main__":
    test_empty_delta_natural_termination()
    test_convergent_insert_recursion()
    test_structural_cycle_detected_and_rolled_back()
    test_depth_cap_is_final_guard()
    mat, ond = test_recursion_space_comparison()
    print("用例三（触发器递归）通过")
    print("  物化峰值:", mat["peak_cells"], "cells /", mat["peak_bytes"], "bytes")
    print("  按需峰值:", ond["peak_cells"], "cells /", ond["peak_bytes"], "bytes")
