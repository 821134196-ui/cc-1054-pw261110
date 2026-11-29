-- 拒绝与回滚演示：预期 CLI 以错误码 2 退出。
-- 运行：python3 -I -m relengine.cli -f examples/reject_demo.sql
-- 配合 reject_demo_check.py 验证回滚后的表内容。

CREATE TABLE acct (id INT PRIMARY KEY, bal INT);
CREATE TABLE acct_audit (acct INT, old_bal INT, new_bal INT);

INSERT INTO acct VALUES (1, 100), (2, 100);

CREATE TRIGGER trg_audit AFTER UPDATE ON acct
  REFERENCING OLD TABLE AS old_t NEW TABLE AS new_t
BEGIN
  INSERT INTO acct_audit
  SELECT o.id AS acct, o.bal AS old_bal, n.bal AS new_bal
  FROM old_t o INNER JOIN new_t n ON o.id = n.id
  WHERE o.bal <> n.bal;
END;

CREATE TRIGGER trg_guard AFTER UPDATE ON acct
  REFERENCING NEW TABLE AS new_t
BEGIN
  RAISE 'negative balance prohibited' IF EXISTS (
    SELECT 1 FROM new_t WHERE bal < 0
  );
END;

BEGIN;
-- 更早的合法语句：成功并保留
UPDATE acct SET bal = bal + 10 WHERE id = 2;
-- 被拒绝的语句：审计写入与本行更新一起回滚
UPDATE acct SET bal = -5 WHERE id = 1;
