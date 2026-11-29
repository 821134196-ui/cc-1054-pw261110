"""用例一：多行交换（multi-row swap）。

场景：视图入口的一条 UPDATE 用 CASE + 标量子查询对多行工资做轮换，
语句级触发器必须拿到该语句实际变更的全部前后行（含交换后的正确终值），
并验证两种过渡记录策略给出完全一致的可见范围与结果。
"""

from _helpers import fresh_db, assert_eq
from relengine import Strategy

SCHEMA = """
CREATE TABLE emp (
  id INT PRIMARY KEY, name TEXT, dept TEXT,
  salary INT, grade INT
);
CREATE TABLE salary_audit (
  emp_id INT, old_sal INT, new_sal INT, grade INT
);
CREATE VIEW eng_emp AS
  SELECT id, name, salary, grade FROM emp WHERE dept = 'ENG';
INSERT INTO emp VALUES (1, 'ann', 'ENG', 100, 1);
INSERT INTO emp VALUES (2, 'ben', 'ENG', 200, 2);
INSERT INTO emp VALUES (3, 'cy',  'ENG', 300, 3);
INSERT INTO emp VALUES (4, 'dan', 'SALES', 400, 2);
-- 无实际变化的行（salary 设成自身），用于验证"实际变更"过滤
INSERT INTO emp VALUES (5, 'eva', 'ENG', 500, 4);

CREATE TRIGGER trg_emp_sal_audit AFTER UPDATE ON emp
  REFERENCING OLD TABLE AS old_t NEW TABLE AS new_t
BEGIN
  INSERT INTO salary_audit
  SELECT o.id AS emp_id, o.salary AS old_sal,
         n.salary AS new_sal, n.grade AS grade
  FROM old_t o INNER JOIN new_t n ON o.id = n.id
  WHERE o.salary <> n.salary;
END;
"""

# 三行工资轮换：1<-200, 2<-300, 3<-100；第 5 行保持 500
SWAP_SQL = """
UPDATE eng_emp SET salary = CASE id
  WHEN 1 THEN (SELECT e2.salary FROM emp e2 WHERE e2.id = 2)
  WHEN 2 THEN (SELECT e3.salary FROM emp e3 WHERE e3.id = 3)
  WHEN 3 THEN (SELECT e1.salary FROM emp e1 WHERE e1.id = 1)
  ELSE salary END
WHERE id IN (1, 2, 3, 5)
"""


def run_case(strategy):
    db, s = fresh_db(strategy)
    s.execute_script(SCHEMA)
    s.execute(SWAP_SQL)
    return {
        "emp": s.query("SELECT id, dept, salary FROM emp ORDER BY id"),
        "audit": s.query(
            "SELECT emp_id, old_sal, new_sal, grade FROM salary_audit "
            "ORDER BY emp_id"),
        "firing": s.firing_report(),
        "space": s.space_report(),
    }


def test_swap_correctness_both_strategies():
    mat = run_case(Strategy.MATERIALIZED)
    ond = run_case(Strategy.ON_DEMAND)

    expected_emp = [
        {"id": 1, "dept": "ENG", "salary": 200},
        {"id": 2, "dept": "ENG", "salary": 300},
        {"id": 3, "dept": "ENG", "salary": 100},
        {"id": 4, "dept": "SALES", "salary": 400},  # 视图谓词挡掉
        {"id": 5, "dept": "ENG", "salary": 500},   # 命中 WHERE 但无实际变化
    ]
    assert_eq(mat["emp"], expected_emp, "物化策略-终态")
    assert_eq(ond["emp"], expected_emp, "按需策略-终态")

    expected_audit = [
        {"emp_id": 1, "old_sal": 100, "new_sal": 200, "grade": 1},
        {"emp_id": 2, "old_sal": 200, "new_sal": 300, "grade": 2},
        {"emp_id": 3, "old_sal": 300, "new_sal": 100, "grade": 3},
    ]
    assert_eq(mat["audit"], expected_audit, "物化策略-审计（仅实际变更行）")
    assert_eq(ond["audit"], expected_audit, "按需策略-审计（仅实际变更行）")

    # 两策略可见范围（触发链上的 OLD/NEW 行数）完全一致
    assert_eq(mat["firing"], ond["firing"], "两策略触发链一致性")
    f = mat["firing"][0]
    assert_eq((f["old_rows"], f["new_rows"]), (3, 3),
              "过渡表只含 3 行实际变更（第 5 行无变化、第 4 行被视图过滤）")


def test_swap_space_comparison():
    mat = run_case(Strategy.MATERIALIZED)["space"]
    ond = run_case(Strategy.ON_DEMAND)["space"]
    # 物化：OLD+NEW 各存整行（5 列 × 3 行 × 2 端 = 30 单元格）
    assert_eq(mat["peak_cells"], 30, "物化峰值单元格")
    # 按需：只持久化主键 id + 被改列 salary（2 列 × 3 行 × 2 端 = 12）
    assert_eq(ond["peak_cells"], 12, "按需峰值单元格")
    assert ond["peak_bytes"] < mat["peak_bytes"], "按需峰值字节应更小"
    assert ond["total_cells_allocated"] < mat["total_cells_allocated"], \
        "按需累计分配应更小"
    return mat, ond


if __name__ == "__main__":
    test_swap_correctness_both_strategies()
    mat, ond = test_swap_space_comparison()
    print("用例一（多行交换）通过")
    print("  物化峰值:", mat["peak_cells"], "cells /", mat["peak_bytes"], "bytes")
    print("  按需峰值:", ond["peak_cells"], "cells /", ond["peak_bytes"], "bytes")
