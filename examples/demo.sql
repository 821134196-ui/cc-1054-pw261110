-- relengine 演示：视图入口更新 + 语句级触发器（审计 + 拒绝 + 级联）
-- 运行：python3 -I -m relengine.cli -f examples/demo.sql --report
--   （在 /workspace 下执行；按需策略加 --strategy on_demand）

CREATE TABLE emp (
  id INT PRIMARY KEY,
  name TEXT,
  dept TEXT,
  salary INT
);

CREATE TABLE salary_audit (
  emp_id INT,
  old_sal INT,
  new_sal INT,
  reason TEXT
);

-- 可更新视图：只暴露工程部，视图谓词会在更新时自动下推到底表
CREATE VIEW eng_emp AS
  SELECT id, name, salary FROM emp WHERE dept = 'ENG';

INSERT INTO emp VALUES (1, 'ann',  'ENG',   100);
INSERT INTO emp VALUES (2, 'ben',  'ENG',   200);
INSERT INTO emp VALUES (3, 'cy',   'ENG',   300);
INSERT INTO emp VALUES (4, 'dan',  'SALES', 400);

-- 触发器 1：把该语句实际变更的前后行写入审计表
CREATE TRIGGER trg_salary_audit AFTER UPDATE ON emp
  REFERENCING OLD TABLE AS old_t NEW TABLE AS new_t
BEGIN
  INSERT INTO salary_audit
  SELECT o.id AS emp_id,
         o.salary AS old_sal,
         n.salary AS new_sal,
         'stmt-level audit' AS reason
  FROM old_t o
  INNER JOIN new_t n ON o.id = n.id
  WHERE o.salary <> n.salary;
END;

-- 触发器 2：业务规则，拒绝负工资（整条语句回滚，含上面已写的审计行）
CREATE TRIGGER trg_no_negative AFTER UPDATE ON emp
  REFERENCING NEW TABLE AS new_t
BEGIN
  RAISE 'negative salary is not allowed' IF EXISTS (
    SELECT 1 FROM new_t WHERE salary < 0
  );
END;

-- 从视图入口作用到底表：SALES 的第 4 行被视图谓词挡掉
UPDATE eng_emp SET salary = salary + 50;

SELECT id, dept, salary FROM emp ORDER BY id;
SELECT emp_id, old_sal, new_sal FROM salary_audit ORDER BY emp_id;

-- 校验型拒绝的效果见 examples/reject_demo.sql（预期返回错误码 2，
-- 但审计表与 emp 都会回到语句执行前，事务中更早的语句保留）。
