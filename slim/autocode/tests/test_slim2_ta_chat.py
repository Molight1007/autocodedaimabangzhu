"""slim2 助教问答单测：上下文拼装、留痕、清空——模型侧用离线桩，不发网络。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from autocode.llm.client import LlmConfig
from autocode.slim2 import config, ta_chat
from autocode.slim2.llm_stage import StageRunner
from autocode.store.db import Database

QUESTION = "第二行的两个数分别是什么？"
ANSWER = "分别是 n 和 m，表示两篇文章的词数。"


def _stub_responder(stage, user_content, system_text):
    """离线桩：记下收到的内容供断言，回固定答案。"""
    _stub_responder.seen = {"stage": stage, "content": user_content, "system": system_text}
    return ANSWER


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
                " '2026-12-08T00:00:00+00:00', '2026-12-08T00:00:00+00:00')",
                ("相似度计算", "输入一行两个整数 n m，接着两行各 n/m 个词。", "hash-ta"),
            )
            self.problem_id = int(cursor.lastrowid)
        cfg = LlmConfig(base_url="http://stub", api_key="stub", model="stub")
        self.runner = StageRunner(self.db, problem_id=self.problem_id, budget=1,
                                  llm_config=cfg, user="stu1", responder=_stub_responder)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()


class TaChatTests(_Base):
    def test_ask_persists_and_returns_answer(self) -> None:
        result = ta_chat.ta_ask(self.db, self.runner, self.problem_id, "stu1",
                                {"question": QUESTION})
        self.assertEqual(result["answer"], ANSWER)
        rows = self.db.query_all(
            "SELECT role, content FROM ta_messages WHERE problem_id=? AND user=? ORDER BY id",
            (self.problem_id, "stu1"),
        )
        self.assertEqual([(r["role"], r["content"]) for r in rows],
                         [("user", QUESTION), ("ta", ANSWER)])

    def test_context_includes_statement_history_and_question(self) -> None:
        ta_chat.ta_ask(self.db, self.runner, self.problem_id, "stu1", {"question": "第一问"})
        # 第二问换新 runner（预算又有一格），桩里截获内容做断言
        cfg = LlmConfig(base_url="http://stub", api_key="stub", model="stub")
        runner2 = StageRunner(self.db, problem_id=self.problem_id, budget=1,
                              llm_config=cfg, user="stu1", responder=_stub_responder)
        ta_chat.ta_ask(self.db, runner2, self.problem_id, "stu1", {"question": "第二问"})
        content = _stub_responder.seen["content"]
        self.assertIn("相似度计算", content)          # 题目标题
        self.assertIn("输入一行两个整数 n m", content)  # 题面
        self.assertIn("第一问", content)               # 历史
        self.assertIn("第二问", content)               # 本次提问
        self.assertEqual(_stub_responder.seen["stage"], "slim_ta_chat")

    def test_history_is_per_user(self) -> None:
        ta_chat.ta_ask(self.db, self.runner, self.problem_id, "stu1", {"question": QUESTION})
        rows = self.db.query_all(
            "SELECT id FROM ta_messages WHERE problem_id=? AND user='stu2'",
            (self.problem_id,),
        )
        self.assertEqual(list(rows), [])   # 别人看不到这条对话

    def test_empty_question_rejected(self) -> None:
        with self.assertRaises(ta_chat.TaError) as ctx:
            ta_chat.ta_ask(self.db, self.runner, self.problem_id, "stu1", {"question": "  "})
        self.assertEqual(ctx.exception.code, "EMPTY_QUESTION")

    def test_missing_problem_rejected(self) -> None:
        with self.assertRaises(ta_chat.TaError) as ctx:
            ta_chat.ta_ask(self.db, self.runner, 99999, "stu1", {"question": QUESTION})
        self.assertEqual(ctx.exception.code, "NOT_FOUND")

    def test_history_endpoint_orders_and_scopes(self) -> None:
        ta_chat.ta_ask(self.db, self.runner, self.problem_id, "stu1", {"question": QUESTION})
        result = ta_chat.ta_history(self.db, self.problem_id, "stu1")
        self.assertEqual(len(result["messages"]), 2)
        self.assertEqual(result["messages"][0]["role"], "user")
        self.assertEqual(result["messages"][1]["role"], "ta")

    def test_clear_removes_only_that_users_messages(self) -> None:
        cfg = LlmConfig(base_url="http://stub", api_key="stub", model="stub")
        runner2 = StageRunner(self.db, problem_id=self.problem_id, budget=1,
                              llm_config=cfg, user="stu2", responder=_stub_responder)
        ta_chat.ta_ask(self.db, self.runner, self.problem_id, "stu1", {"question": QUESTION})
        ta_chat.ta_ask(self.db, runner2, self.problem_id, "stu2", {"question": QUESTION})
        ta_chat.ta_clear(self.db, self.problem_id, "stu1")
        left = self.db.query_all("SELECT user FROM ta_messages WHERE problem_id=?", (self.problem_id,))
        self.assertTrue(left)                                  # stu2 的还在
        self.assertEqual({r["user"] for r in left}, {"stu2"})   # 只剩 stu2 的两条

    def test_runner_budget_is_one_per_ask(self) -> None:
        cfg = LlmConfig(base_url="http://stub", api_key="stub", model="stub")
        runner = StageRunner(self.db, problem_id=self.problem_id, budget=1,
                             llm_config=cfg, user="stu1", responder=_stub_responder)
        ta_chat.ta_ask(self.db, runner, self.problem_id, "stu1", {"question": QUESTION})
        from autocode.slim2.llm_stage import BudgetExhausted
        with self.assertRaises(BudgetExhausted):
            runner.call_text(ta_chat.TA_CHAT, "再问一次")   # 预算 1 已用掉


if __name__ == "__main__":
    unittest.main()
