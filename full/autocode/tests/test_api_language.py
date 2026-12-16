"""网页端补语言入口：白名单、错题、记账绑定与结果口径（离线桩，不调模型）。"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from autocode.web import api_language


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows

    def query_all(self, sql, params=()):
        return self.rows


class TestAddProblemLanguage(unittest.TestCase):
    def test_rejects_unsupported_lang_before_db(self) -> None:
        with patch.object(api_language, "get_db") as gdb:
            r = api_language.add_problem_language(1, {"lang": "rust"})
        self.assertIn("error", r)
        gdb.assert_not_called()

    def test_rejects_missing_problem(self) -> None:
        with patch.object(api_language, "get_db", return_value=_FakeDb([])):
            r = api_language.add_problem_language(999, {"lang": "cpp"})
        self.assertEqual(r, {"error": "题目不存在"})

    def test_binds_problem_for_accounting_and_returns_ok(self) -> None:
        # 一行伪题；spec_json 坏掉也应退化成空 spec，不该抛栈到前端。
        problem = {"id": 7, "spec_json": "{not json"}
        service = MagicMock()
        with patch.object(api_language, "get_db", return_value=_FakeDb([problem])), \
             patch.object(api_language, "PrepService", return_value=service) as svc_cls, \
             patch.object(api_language, "LlmClient", return_value=object()), \
             patch.object(api_language, "add_language", return_value={"ok": True, "chars": 123}) as add:
            r = api_language.add_problem_language(7, {"lang": "cpp", "budget": 999})
        service.use_problem.assert_called_once_with(7)
        self.assertEqual(r, {"ok": True, "lang": "cpp", "chars": 123})
        # budget 被夹到 [4,40]，且传给 add_language 的 spec 是空 dict
        self.assertEqual(svc_cls.call_args.kwargs["max_calls"], 40)
        self.assertEqual(add.call_args.args[2], {})

    def test_lang_normalized_lowercase(self) -> None:
        problem = {"id": 8, "spec_json": "{}"}
        with patch.object(api_language, "get_db", return_value=_FakeDb([problem])), \
             patch.object(api_language, "PrepService", return_value=MagicMock()), \
             patch.object(api_language, "LlmClient", return_value=object()), \
             patch.object(api_language, "add_language", return_value={"ok": True, "chars": 10}):
            r = api_language.add_problem_language(8, {"lang": "CPP"})
        self.assertTrue(r.get("ok"))
        self.assertEqual(r["lang"], "cpp")

    def test_failure_reason_returned_not_raised(self) -> None:
        problem = {"id": 9, "spec_json": "{}"}
        with patch.object(api_language, "get_db", return_value=_FakeDb([problem])), \
             patch.object(api_language, "PrepService", return_value=MagicMock()), \
             patch.object(api_language, "LlmClient", return_value=object()), \
             patch.object(api_language, "add_language", return_value={"ok": False, "reason": "没过样例"}):
            r = api_language.add_problem_language(9, {"lang": "c"})
        self.assertEqual(r, {"error": "没过样例"})

    def test_exception_is_swallowed_into_error(self) -> None:
        with patch.object(api_language, "get_db", return_value=_FakeDb([{"id": 10, "spec_json": "{}"}])), \
             patch.object(api_language, "PrepService", side_effect=RuntimeError("boom")):
            r = api_language.add_problem_language(10, {"lang": "python"})
        self.assertIn("error", r)
        self.assertIn("boom", r["error"])


if __name__ == "__main__":
    unittest.main()
