"""用例二：审计写入后被拒绝（audit-then-reject）。

场景：同一语句按目录顺序触发两个 AFTER 触发器——先写审计表，
再做业务校验并 RAISE 拒绝。要求：
1. 拒绝回滚整条语句，包括前一个触发器已经写入的审计行；
2. 事务中更早成功的语句保留；
3. 两种过渡策略下，被拒绝瞬间触发器能看到的 OLD/NEW 可见范围一致，
   且回滚后空间被正确释放。
"""

from _helpers import fresh_db, assert_eq, expect_raises
from relengine import Strategy
from relengine.errors import TriggerRejection

SCHEMA = """
CREATE TABLE account (
  id INT PRIMARY KEY, owner TEXT, balance INT
);
CREATE TABLE account_audit (
  acct INT, old_bal INT, new_bal INT
);
CREATE VIEW branch_acct AS
  SELECT id, owner, balance FROM account WHERE owner <> 'FROZEN';
INSERT INTO account VALUES (1, 'ann', 100);
INSERT INTO account VALUES (2, 'ben', 100);
INSERT INTO account VALUES (3, 'frozen_guy', 50);
UPDATE account SET owner = 'FROZEN' WHERE id = 3;

-- 触发器 1：无条件审计（先执行）
CREATE TRIGGER trg_balance_audit AFTER UPDATE ON account
  REFERENCING OLD TABLE AS old_t NEW TABLE AS new_t
BEGIN
  INSERT INTO account_audit
  SELECT o.id AS acct, o.balance AS old_bal, n.balance AS new_bal
  FROM old_t o INNER JOIN new_t n ON o.id = n.id
  WHERE o.balance <> n.balance;
END;

-- 触发器 2：业务规则——不允许负余额（后执行，负责拒绝）
CREATE TRIGGER trg_no_negative AFTER UPDATE ON account
  REFERENCING NEW TABLE AS new_t
BEGIN
  RAISE 'negative balance prohibited' IF EXISTS (
    SELECT 1 FROM new_t WHERE balance < 0
  );
END;
"""


def run_case(strategy):
    db, s = fresh_db(strategy)
    s.execute_script(SCHEMA)
    s.execute("BEGIN")
    # 更早的成功语句：先做一笔合法转账并提交到当前事务
    s.execute("UPDATE branch_acct SET balance = balance + 10 WHERE id = 2")
    earlier_audit = s.query(
        "SELECT acct, old_bal, new_bal FROM account_audit ORDER BY acct")
    # 被拒绝的语句：把 1 号账户改成负数
    exc = expect_raises(
        TriggerRejection,
        lambda: s.execute(
            "UPDATE branch_acct SET balance = -5 WHERE id = 1"),
        "负余额更新")
    state = {
        "accounts": s.query("SELECT id, owner, balance FROM account ORDER BY id"),
        "audit": s.query(
            "SELECT acct, old_bal, new_bal FROM account_audit ORDER BY acct"),
        "firing": s.firing_report(),
        "space": s.space_report(),
        "message": str(exc),
        "earlier_audit": earlier_audit,
    }
    s.execute("COMMIT")
    state["after_commit"] = s.query(
        "SELECT id, balance FROM account ORDER BY id")
    return state


def test_reject_rolls_back_statement_but_keeps_earlier():
    for strategy in (Strategy.MATERIALIZED, Strategy.ON_DEMAND):
        st = run_case(strategy)
        # 拒绝消息
        assert_eq(st["message"], "negative balance prohibited",
                  f"{strategy}-拒绝消息")
        # 1 号账户恢复原值；2 号保留更早语句的 +10；3 号不受影响
        assert_eq(st["accounts"], [
            {"id": 1, "owner": "ann", "balance": 100},
            {"id": 2, "owner": "ben", "balance": 110},
            {"id": 3, "owner": "FROZEN", "balance": 50},
        ], f"{strategy}-账户终态")
        # 审计表只保留更早语句写入的那一行，被拒绝语句的审计行回滚
        assert_eq(st["audit"],
                  [{"acct": 2, "old_bal": 100, "new_bal": 110}],
                  f"{strategy}-审计表（被拒语句的审计写入一并撤销）")
        assert_eq(st["after_commit"], [
            {"id": 1, "balance": 100},
            {"id": 2, "balance": 110},
            {"id": 3, "balance": 50},
        ], f"{strategy}-提交后状态")
        # 回滚后过渡记录占用全部释放
        assert_eq(st["space"]["live_cells"], 0, f"{strategy}-无存活过渡占用")
        assert_eq(st["space"]["live_bytes"], 0, f"{strategy}-无存活过渡字节")


def test_visibility_at_reject_moment():
    """两个策略的触发链相同：审计触发器与校验触发器都看到 1 行 NEW。"""
    mat = run_case(Strategy.MATERIALIZED)
    ond = run_case(Strategy.ON_DEMAND)
    # 两次语句（成功 + 被拒），每次两个触发器；被拒语句的 NEW 含 1 行
    assert_eq(mat["firing"], ond["firing"], "触发链与可见行数一致")
    rejected_firings = [f for f in mat["firing"] if f["depth"] == 1][-2:]
    assert_eq([f["new_rows"] for f in rejected_firings], [1, 1],
              "拒绝瞬间两个触发器看到的 NEW 行数")
    # 峰值对比：本场景每行 3 列、单行变更，物化持整行，按需只持有变更列
    assert ond["space"]["peak_cells"] <= mat["space"]["peak_cells"]


if __name__ == "__main__":
    test_reject_rolls_back_statement_but_keeps_earlier()
    test_visibility_at_reject_moment()
    print("用例二（审计后拒绝）通过")
    m = run_case(Strategy.MATERIALIZED)["space"]
    o = run_case(Strategy.ON_DEMAND)["space"]
    print("  物化峰值:", m["peak_cells"], "cells /", m["peak_bytes"], "bytes")
    print("  按需峰值:", o["peak_cells"], "cells /", o["peak_bytes"], "bytes")
