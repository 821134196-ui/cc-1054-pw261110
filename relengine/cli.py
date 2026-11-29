"""命令行入口。

用法：
  python3 -m relengine.cli                 # 交互式 REPL
  python3 -m relengine.cli -f schema.sql   # 执行脚本文件
  echo "SELECT ..." | python3 -m relengine.cli

选项：
  --strategy {materialized,on_demand}  过渡记录策略，默认 materialized
  --max-depth N                        触发器级联深度上限，默认 32
  --no-cycle-check                     关闭结构环检测（仅保留深度上限）
"""

import argparse
import sys

from .engine import Database
from .transition import Strategy
from .errors import EngineError, TriggerRejection, TriggerCycleError, TriggerDepthError


def _print_rows(rows, stream):
    if not rows:
        stream.write("(0 rows)\n")
        return
    cols = list(rows[0].keys())
    widths = {c: max(len(c), *(len(str(r.get(c))) for r in rows)) for c in cols}
    header = " | ".join(c.ljust(widths[c]) for c in cols)
    stream.write(header + "\n")
    stream.write("-+-".join("-" * widths[c] for c in cols) + "\n")
    for r in rows:
        stream.write(" | ".join(str(r.get(c)).ljust(widths[c]) for c in cols) + "\n")
    stream.write(f"({len(rows)} row{'s' if len(rows) != 1 else ''})\n")


def run(sql_text, session, stream):
    from .parser import parse_sql
    from . import ast_nodes as ast
    for stmt in parse_sql(sql_text):
        if isinstance(stmt, ast.SelectStmt):
            _print_rows(session.executor.execute_select(stmt), stream)
        else:
            result = session.execute_statement(stmt)
            if isinstance(result, dict):
                stream.write(_summarize(result) + "\n")


def _summarize(result):
    if "ddl" in result:
        return f"OK: {result['ddl']}"
    if "transaction" in result:
        return f"OK: {result['transaction']}"
    if "event" in result:
        n = result.get("rows", 0)
        return f"OK: {result['event']} on {result['table']}, {n} row(s) changed"
    return f"OK: {result}"


def main(argv=None):
    ap = argparse.ArgumentParser(description="relengine 语句级触发器关系引擎")
    ap.add_argument("-f", "--file", help="要执行的 SQL 脚本")
    ap.add_argument("--strategy", default=Strategy.MATERIALIZED,
                    choices=[Strategy.MATERIALIZED, Strategy.ON_DEMAND])
    ap.add_argument("--max-depth", type=int, default=32)
    ap.add_argument("--no-cycle-check", action="store_true")
    ap.add_argument("--report", action="store_true",
                    help="脚本结束后打印触发链与空间报告")
    args = ap.parse_args(argv)

    db = Database()
    session = db.new_session(
        args.strategy, max_trigger_depth=args.max_depth,
        cycle_detection=not args.no_cycle_check)

    try:
        if args.file:
            with open(args.file, encoding="utf-8") as fh:
                run(fh.read(), session, sys.stdout)
        elif not sys.stdin.isatty():
            run(sys.stdin.read(), session, sys.stdout)
        else:
            _repl(session)
    except (TriggerRejection, TriggerCycleError, TriggerDepthError,
            EngineError) as exc:
        sys.stderr.write(f"ERROR [{type(exc).__name__}]: {exc}\n")
        return 2

    if args.report:
        import json
        sys.stdout.write("\n-- firing chain --\n")
        sys.stdout.write(json.dumps(session.firing_report(),
                                    ensure_ascii=False, indent=2) + "\n")
        sys.stdout.write("-- transition space --\n")
        sys.stdout.write(json.dumps(session.space_report(),
                                    ensure_ascii=False, indent=2) + "\n")
    return 0


def _repl(session):
    sys.stdout.write("relengine REPL，输入 .quit 退出，.report 查看观测报告\n")
    buffer = []
    while True:
        try:
            line = input("sql> " if not buffer else "  .. ")
        except (EOFError, KeyboardInterrupt):
            sys.stdout.write("\n")
            return
        if not buffer and line.strip() in (".quit", ".exit"):
            return
        if not buffer and line.strip() == ".report":
            import json
            sys.stdout.write(json.dumps(session.firing_report(),
                                        ensure_ascii=False, indent=2) + "\n")
            sys.stdout.write(json.dumps(session.space_report(),
                                        ensure_ascii=False, indent=2) + "\n")
            continue
        buffer.append(line)
        text = " ".join(buffer)
        if not text.strip().endswith(";"):
            continue
        buffer = []
        try:
            run(text, session, sys.stdout)
        except (TriggerRejection, TriggerCycleError, TriggerDepthError,
                EngineError) as exc:
            sys.stdout.write(f"ERROR [{type(exc).__name__}]: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
