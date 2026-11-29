"""随机化等价性测试：物化 vs 按需两种过渡策略。

随机生成表数据与一批 UPDATE/INSERT/DELETE 语句（含审计触发器），
在两个独立会话上以不同策略执行相同脚本，断言：
- 业务表终态逐行一致；
- 审计表内容逐行一致；
- 触发链（深度/表/事件/OLD/NEW 行数）一致；
- 按需策略的过渡峰值占用不大于物化。
"""

import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relengine import Database, Strategy
from relengine.errors import TriggerRejection

SCHEMA_TMPL = """
CREATE TABLE item (id INT PRIMARY KEY, grp TEXT, a INT, b INT, c INT);
CREATE TABLE item_audit (id INT, kind TEXT, old_a INT, new_a INT);
CREATE VIEW grp_x AS SELECT id, grp, a, b, c FROM item WHERE grp = 'X';
INSERT INTO item VALUES {init};
CREATE TRIGGER ta_upd AFTER UPDATE ON item
  REFERENCING OLD TABLE AS ot NEW TABLE AS nt
BEGIN
  INSERT INTO item_audit
  SELECT o.id AS id, 'UPD' AS kind, o.a AS old_a, n.a AS new_a
  FROM ot o INNER JOIN nt n ON o.id = n.id WHERE o.a <> n.a;
END;
CREATE TRIGGER ta_ins AFTER INSERT ON item REFERENCING NEW TABLE AS nt
BEGIN
  INSERT INTO item_audit
  SELECT n.id AS id, 'INS' AS kind, 0 AS old_a, n.a AS new_a FROM nt n;
END;
"""


def random_script(seed):
    rng = random.Random(seed)
    n = rng.randint(4, 12)
    init = ", ".join(
        f"({i}, '{rng.choice(['X', 'Y'])}', "
        f"{rng.randint(0, 50)}, {rng.randint(0, 50)}, {rng.randint(0, 50)})"
        for i in range(n))
    sql = [SCHEMA_TMPL.format(init=init)]
    for _ in range(rng.randint(5, 12)):
        kind = rng.choice(["upd_view", "upd_base", "upd_swap",
                           "ins", "del", "upd_noop"])
        if kind == "upd_view":
            col = rng.choice(["a", "b", "c"])
            sql.append(f"UPDATE grp_x SET {col} = {col} + {rng.randint(-5, 20)}")
        elif kind == "upd_base":
            col = rng.choice(["a", "b", "c"])
            sql.append(f"UPDATE item SET {col} = {col} + {rng.randint(-5, 20)} "
                       f"WHERE id >= {rng.randint(0, n // 2)}")
        elif kind == "upd_swap":
            i, j = rng.sample(range(n), 2)
            sql.append(
                f"UPDATE item SET a = CASE id WHEN {i} THEN "
                f"(SELECT x.a FROM item x WHERE x.id = {j}) ELSE a END "
                f"WHERE id IN ({i}, {j})")
        elif kind == "ins":
            nid = n + rng.randint(0, 1000)
            sql.append(f"INSERT INTO item VALUES "
                       f"({nid}, '{rng.choice(['X', 'Y'])}', "
                       f"{rng.randint(0, 50)}, {rng.randint(0, 50)}, 0)")
        elif kind == "del":
            sql.append(f"DELETE FROM item WHERE grp = 'Y' AND id = "
                       f"{rng.randint(0, n + 50)}")
        else:
            sql.append("UPDATE item SET a = a")  # 全空变更
    return "\n".join(sql)


def run(script, strategy):
    from relengine.parser import parse_sql
    db = Database()
    s = db.new_session(strategy)
    rejected = 0
    # 用引擎自己的解析器切分语句，避免破坏触发器体内的分号
    for stmt_ast in parse_sql(script):
        try:
            s.execute_statement(stmt_ast)
        except TriggerRejection:
            rejected += 1
    return {
        "item": s.query("SELECT * FROM item ORDER BY id"),
        "audit": s.query("SELECT * FROM item_audit ORDER BY id, kind, old_a"),
        "firing": s.firing_report(),
        "space": s.space_report(),
        "rejected": rejected,
    }


def main():
    failures = 0
    for seed in range(60):
        script = random_script(seed)
        m = run(script, Strategy.MATERIALIZED)
        o = run(script, Strategy.ON_DEMAND)
        if m["item"] != o["item"]:
            failures += 1
            print(f"seed {seed}: item 终态不一致")
        if m["audit"] != o["audit"]:
            failures += 1
            print(f"seed {seed}: 审计内容不一致")
        if m["firing"] != o["firing"]:
            failures += 1
            print(f"seed {seed}: 触发链不一致")
        if o["space"]["peak_cells"] > m["space"]["peak_cells"]:
            failures += 1
            print(f"seed {seed}: 按需峰值超过物化")
    if failures:
        print(f"模糊测试发现 {failures} 个不一致")
        return 1
    print("模糊测试通过：60 个随机脚本下两策略终态/审计/触发链完全一致，"
          "且按需峰值占用始终 ≤ 物化")
    return 0


if __name__ == "__main__":
    sys.exit(main())
