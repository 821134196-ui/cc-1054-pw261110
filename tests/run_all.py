"""运行全部用例（纯标准库，无需 pytest）。"""

import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_case1_swap as c1
import test_case2_reject as c2
import test_case3_recursion as c3

MODULES = [c1, c2, c3]


def main():
    passed = failed = 0
    failures = []
    for mod in MODULES:
        tests = [(n, getattr(mod, n)) for n in dir(mod)
                 if n.startswith("test_") and callable(getattr(mod, n))]
        for name, fn in tests:
            try:
                fn()
                passed += 1
                print(f"PASS  {mod.__name__}.{name}")
            except Exception:  # noqa: BLE001
                failed += 1
                failures.append((mod.__name__, name))
                print(f"FAIL  {mod.__name__}.{name}")
                traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
