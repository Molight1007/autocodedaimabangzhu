"""slim2 验证代码单测：编译 + 拿题库测试数据逐条对拍，运行期零 LLM。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autocode.slim2 import config, verify_code
from autocode.store.db import Database

AB_CODE = "import sys\na, b = map(int, sys.stdin.read().split())\nprint(a + b)\n"
WA_CODE = "import sys\na, b = map(int, sys.stdin.read().split())\nprint(a - b)\n"
TLE_CODE = "import time\ntime.sleep(5)\n"
RE_CODE = "import sys\nsys.stdin.read()\nprint(1 / 0)\n"
UNSAFE_CODE = "import os\nprint(os.listdir('.'))\n"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(Path(self._tmp.name) / "slim2.db")
        self.db.connect().executescript(config.SCHEMA_FILE.read_text(encoding="utf-8"))
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO problems(title, statement_md, statement_hash, samples_json,"
                " constraints_json, judge_type, tolerance, multi_testcase, layout_json,"
                " status, dataset_version, created_at, updated_at)"
                " VALUES(?,?,?, '[]', '[]', 'token', '', 0, '[]', 'draft', 0,"
                " '2026-11-22T00:00:00+00:00', '2026-11-22T00:00:00+00:00')",
                ("两数之和", "输入一行两个整数 a b，输出 a+b。", "hash-verify"),
            )
            self.problem_id = int(cursor.lastrowid)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _case(self, ordinal: int, data: str, expected: str,
              layer: str = "typical", size: str = "tiny") -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO test_cases(problem_id, version, layer, size_class, input_data,"
                " input_hash, expected_output, trust, source, status, ordinal, created_at)"
                " VALUES(?,?,?,?,?, ?,?,?, 'generated', 'active', ?,"
                " '2026-11-22T00:00:00+00:00')",
                (self.problem_id, 1, layer, size, data, f"hash-{ordinal}",
                 expected, "cross_verified", ordinal),
            )


class VerifyCodeTests(_Base):
    def test_all_pass(self) -> None:
        self._case(1, "1 2\n", "3\n")
        self._case(2, "-1 0\n", "-1\n", layer="boundary")
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertNotIn("error", result)
        self.assertTrue(result["all_pass"])
        self.assertEqual(result["passed"], 2)
        self.assertEqual([r["verdict"] for r in result["results"]], ["AC", "AC"])

    def test_wrong_answer(self) -> None:
        self._case(1, "1 2\n", "3\n")
        result = verify_code.verify_code(self.db, self.problem_id, WA_CODE)
        self.assertEqual(result["results"][0]["verdict"], "WA")
        self.assertFalse(result["all_pass"])

    def test_runtime_error_carries_stderr_note(self) -> None:
        self._case(1, "1 2\n", "3\n")
        result = verify_code.verify_code(self.db, self.problem_id, RE_CODE)
        row = result["results"][0]
        self.assertEqual(row["verdict"], "RE")
        self.assertTrue(row["note"])

    def test_timeout(self) -> None:
        self._case(1, "1 2\n", "3\n")
        with mock.patch.object(config, "VERIFY_TIMEOUT_MS", 300):
            result = verify_code.verify_code(self.db, self.problem_id, TLE_CODE)
        self.assertEqual(result["results"][0]["verdict"], "TLE")
        self.assertIn("上限", result["results"][0]["note"])

    def test_unsafe_code_blocked_before_running(self) -> None:
        self._case(1, "1 2\n", "3\n")
        result = verify_code.verify_code(self.db, self.problem_id, UNSAFE_CODE)
        self.assertEqual(result["code"], "UNSAFE")
        self.assertIn("安全守卫", result["error"])

    def test_empty_code(self) -> None:
        result = verify_code.verify_code(self.db, self.problem_id, "   \n  ")
        self.assertEqual(result["code"], "EMPTY_CODE")

    def test_no_cases(self) -> None:
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertEqual(result["code"], "NO_CASES")

    def test_rejected_cases_are_ignored(self) -> None:
        self._case(1, "1 2\n", "3\n")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO test_cases(problem_id, version, layer, size_class, input_data,"
                " input_hash, expected_output, trust, source, status, ordinal, created_at)"
                " VALUES(?,?,?,?,?, ?,?,?, 'generated', 'rejected', 9,"
                " '2026-11-22T00:00:00+00:00')",
                (self.problem_id, 1, "trap", "tiny", "999 999\n", "hash-rej",
                 "1998\n", "unreviewed"),
            )
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertEqual(result["total"], 1)

    def test_capped_at_max_cases(self) -> None:
        # 全是 typical：层配额 6 + 兜底上限 → 不会超过层配额之和
        for i in range(config.VERIFY_MAX_CASES + 2):
            self._case(i + 1, f"{i} 1\n", f"{i + 1}\n")
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertTrue(result["capped"])
        self.assertEqual(
            result["total"],
            min(config.VERIFY_MAX_CASES, config.VERIFY_LAYER_CAPS["typical"]),
        )

    def test_layer_quota_selection(self) -> None:
        """按层配额选取：样例/边界优先全保，一般规模截断到配额。"""
        for i in range(3):
            self._case(i + 1, f"{i} 1\n", f"{i + 1}\n", layer="sample")
        for i in range(10):
            self._case(10 + i, f"{i} 2\n", f"{i + 2}\n", layer="boundary")
        for i in range(8):
            self._case(100 + i, f"{i} 3\n", f"{i + 3}\n", layer="typical")
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertNotIn("error", result)
        self.assertTrue(result["all_pass"])
        self.assertEqual(result["total"], 3 + 8 + 6)  # sample 全保 + boundary 全保 + typical 截 6
        layers = result["layers"]
        self.assertEqual(layers["sample"]["total"], 3)
        self.assertEqual(layers["boundary"]["total"], 8)
        self.assertEqual(layers["typical"]["total"], 6)

    def test_stress_picks_largest_inputs(self) -> None:
        """stress 层按输入大小取：极限检验的意义在最大的输入上。"""
        import re

        sizes = [10, 500, 100, 300]
        for i, n in enumerate(sizes):
            data = f"1 1\n{'0 ' * n}\n"
            self._case(50 + i, data, "0\n", layer="stress", size="large")
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertNotIn("error", result)
        stress_rows = [r for r in result["results"] if r["layer"] == "stress"]
        self.assertEqual(len(stress_rows), config.VERIFY_LAYER_CAPS["stress"])

        def true_len(preview: str) -> int:
            m = re.search(r"共 (\d+) 字符", preview)
            return int(m.group(1)) if m else len(preview)

        # 选中的必须是最大的两条（500、300 个数 → 输入 1005/605 字符，含首行与换行）；
        # 若按 ordinal 选会错拿 10/500，这条断言同时防住两种实现。
        self.assertEqual(sorted(true_len(r["input_preview"]) for r in stress_rows), [605, 1005])

    def test_csp_scoring_partial(self) -> None:
        """CSP 计分：每测试点等分 100 分，WA/TLE/RE 该点 0 分。"""
        self._case(1, "1 2\n", "3\n", layer="sample")
        self._case(2, "2 3\n", "5\n", layer="sample")
        self._case(3, "-1 0\n", "-1\n", layer="boundary")
        self._case(4, "0 0\n", "0\n", layer="typical")
        # 4 个测试点 → per_point=25；全挂 → 0 分；全过 → 100 分
        result = verify_code.verify_code(self.db, self.problem_id, "print(999)\n")
        self.assertEqual(result["score"], 0)
        self.assertEqual(result["per_point"], 25)
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertEqual(result["score"], 100)
        # 只对前两个（a>=1 才算和）：case1/case2 过，case3/case4 挂 → 2×25=50
        half_code = (
            "import sys\na, b = map(int, sys.stdin.read().split())\n"
            "print(a + b if a >= 1 else 999)\n"
        )
        result = verify_code.verify_code(self.db, self.problem_id, half_code)
        self.assertEqual(result["passed"], 2)
        self.assertEqual(result["score"], 50)
        self.assertEqual(result["layers"]["sample"], {"total": 2, "passed": 2})
        self.assertEqual(result["layers"]["boundary"], {"total": 1, "passed": 0})

    def test_score_full_pass_no_rounding_loss(self) -> None:
        """8 个测试点 per_point=12，全过 8×12=96≠100——全过必须仍计满分。"""
        for i in range(19):
            self._case(i + 1, f"{i} 1\n", f"{i + 1}\n", layer="boundary")
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertEqual(result["total"], config.VERIFY_LAYER_CAPS["boundary"])
        self.assertTrue(result["all_pass"])
        self.assertEqual(result["score"], 100)
        self.assertLess(result["passed"] * result["per_point"], 100)  # 确认确实除不尽

    def test_bad_lang(self) -> None:
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE, lang="java")
        self.assertEqual(result["code"], "BAD_LANG")

    def test_missing_problem(self) -> None:
        result = verify_code.verify_code(self.db, 999999, AB_CODE)
        self.assertEqual(result["code"], "NOT_FOUND")

    def test_cpp_compile_error(self) -> None:
        """C++ 语法错误 → CE + 编译器输出；环境没编译器就跳过（不算失败）。"""
        from autocode.engine.runner import probe_compiler

        if probe_compiler("g++") is None:
            self.skipTest("环境没有 g++")
        self._case(1, "1 2\n", "3\n")
        bad = "int main() { return x; }\n"  # 缺 include/声明，必挂编译
        result = verify_code.verify_code(self.db, self.problem_id, bad, lang="cpp")
        self.assertEqual(result["code"], "COMPILE_ERROR")
        self.assertTrue(result.get("compile_output"))

    def test_cpp_all_pass(self) -> None:
        from autocode.engine.runner import probe_compiler

        if probe_compiler("g++") is None:
            self.skipTest("环境没有 g++")
        self._case(1, "1 2\n", "3\n")
        ok = (
            "#include <iostream>\nint main() { long long a, b; std::cin >> a >> b;"
            " std::cout << a + b << std::endl; }\n"
        )
        result = verify_code.verify_code(self.db, self.problem_id, ok, lang="cpp")
        self.assertTrue(result["all_pass"], result.get("error"))

    def test_cpp_dangerous_call_blocked(self) -> None:
        """C++ 不走 Python AST：语法合法但调 system() 的要被文本守卫拦下。"""
        evil = (
            "#include <stdlib.h>\nint main() { system(\"shutdown /s\"); return 0; }\n"
        )
        result = verify_code.verify_code(self.db, self.problem_id, evil, lang="cpp")
        self.assertEqual(result["code"], "UNSAFE")
        self.assertIn("system", result["error"])

    def test_cpp_normal_code_not_blocked_by_guard(self) -> None:
        """正常 C++ 代码不应被守卫拦（无编译器环境下也应走到 CE/NO_CASES 之后的路径）。"""
        from autocode.engine.runner import probe_compiler

        self._case(1, "1 2\n", "3\n")
        ok = "#include <iostream>\nint main() { std::cout << 1; }\n"
        result = verify_code.verify_code(self.db, self.problem_id, ok, lang="cpp")
        # 没编译器 → PREPARE_FAILED 或 COMPILE_ERROR；有编译器 → 正常判题。任何情况都不是 UNSAFE。
        self.assertNotEqual(result.get("code"), "UNSAFE", result.get("error"))

    def test_python_syntax_error_message(self) -> None:
        """Python 语法错误报人话：第 N 行：invalid syntax。"""
        result = verify_code.verify_code(self.db, self.problem_id, "a = 1\nb = = 2\n")
        self.assertEqual(result["code"], "UNSAFE")
        self.assertIn("第 2 行", result["error"])


if __name__ == "__main__":
    unittest.main()
