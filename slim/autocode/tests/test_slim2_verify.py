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
        for i in range(config.VERIFY_MAX_CASES + 2):
            self._case(i + 1, f"{i} 1\n", f"{i + 1}\n")
        result = verify_code.verify_code(self.db, self.problem_id, AB_CODE)
        self.assertTrue(result["capped"])
        self.assertEqual(result["total"], config.VERIFY_MAX_CASES)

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


if __name__ == "__main__":
    unittest.main()
