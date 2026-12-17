"""参赛模式：prepare 延后发布，全部语言/解析补齐后由 complete_contest 一次性盖章。"""
from __future__ import annotations

import argparse
import os
import unittest
from unittest.mock import patch

from autocode import cli


class _Report:
    ok = True
    failed_stage = None
    error = ""

    def to_dict(self):
        return {}


class _Service:
    preferred_lang = ""
    defer_publish = False

    def prepare(self, pid):
        return _Report()

    def use_problem(self, pid):
        pass


class _Db:
    def __init__(self, row):
        self.row = row
        self.executed = []

    def query_one(self, sql, args=None):
        if "problem_stage_runs" in sql:
            return None
        return dict(self.row)

    def execute(self, sql, args=None):
        self.executed.append((sql, args))

    def query_all(self, sql, args=None):
        return []


def _args():
    return argparse.Namespace(
        problem_id=7, budget=1, token_cap=0, job_id=0,
        quiet=True, force=True, lang="",
    )


class TestContestGenerateFlow(unittest.TestCase):
    def _run(self, contest):
        row = {
            "id": 7, "status": "prepared", "failed_stage": None,
            "spec_json": "{}", "lang_available": "python,cpp,c,java",
        }
        db = _Db(row)
        service = _Service()
        env = {"AUTOCODE_CONTEST_MODE": "1" if contest else "0"}
        with patch.dict(os.environ, env, clear=False), \
                patch("autocode.llm.settings.effective", return_value={"preferred_lang": "python"}), \
                patch("autocode.store.db.get_db", return_value=db), \
                patch.object(cli, "_service", return_value=service), \
                patch("autocode.app.jobs.running_job_error", return_value=None), \
                patch("autocode.app.enrich_service.add_language",
                      return_value={"ok": True}) as add_lang, \
                patch("autocode.app.enrich_service.enrich_problem", return_value={"ok": True}), \
                patch("autocode.app.enrich_service.complete_contest",
                      return_value={"ok": True, "langs": ["python", "cpp", "c", "java"]}) as complete:
            rc = cli.cmd_generate(_args())
        return rc, service, db, add_lang, complete

    def test_contest_defers_publish_and_finalizes_once(self):
        rc, service, db, add_lang, complete = self._run(contest=True)
        self.assertEqual(rc, 0)
        # prepare 阶段不对外发布：prepare 自身不写 prepared（延迟到 finalize）。
        self.assertTrue(service.defer_publish)
        # 一次性收尾：参赛模式走 complete_contest，不在此处逐语言补。
        self.assertEqual(complete.call_count, 1)
        self.assertEqual(add_lang.call_count, 0)
        # cmd_generate 自身不提前落 prepared（由 complete_contest 统一发布）。
        self.assertFalse(any("status='prepared'" in sql for sql, _ in db.executed))

    def test_normal_generate_keeps_original_two_stage_flow(self):
        rc, service, db, add_lang, complete = self._run(contest=False)
        self.assertEqual(rc, 0)
        # 完整版行为不变：不等延发布、仍走逐语言补 + 提前落 prepared。
        self.assertFalse(service.defer_publish)
        self.assertEqual(complete.call_count, 0)
        self.assertEqual([c.args[3] for c in add_lang.call_args_list], ["python"])
        self.assertTrue(any("status='prepared'" in sql for sql, _ in db.executed))


class TestCompleteContestPublish(unittest.TestCase):
    """complete_contest 只有验收通过才一次性发布 prepared + 版本号。"""

    def _run(self, issues):
        from autocode.app import enrich_service

        problem = {
            "id": 7, "spec_json": "{}", "lang_available": "python,cpp,c,java",
        }
        db = _Db(dict(problem))
        lang_calls = []

        class _Store:
            pass

        with patch.object(enrich_service, "add_language",
                          side_effect=lambda s, p, sp, l: lang_calls.append(l) or {"ok": True}), \
                patch.object(enrich_service, "enrich_problem", return_value={"ok": True}), \
                patch("autocode.app.prep_service.PrepService"), \
                patch("autocode.llm.client.LlmClient"), \
                patch("autocode.app.artifact_gate.audit", return_value=issues), \
                patch("autocode.app.prep_store.PrepStore", return_value=_Store()):
            result = enrich_service.complete_contest(db, problem, 80)
        return result, db, lang_calls

    def test_publishes_prepared_only_when_audit_passes(self):
        result, db, lang_calls = self._run(issues=[])
        self.assertTrue(result["ok"])
        self.assertEqual(result["langs"], ["python", "cpp", "c", "java"])
        self.assertEqual(lang_calls, ["python", "cpp", "c", "java"])
        prepared = [(sql, args) for sql, args in db.executed if "status='prepared'" in sql]
        self.assertEqual(len(prepared), 1)
        self.assertIn("artifact_version=?", prepared[0][0])

    def test_keeps_failed_and_never_half_publishes_when_audit_fails(self):
        result, db, _ = self._run(issues=["逐行代码解析不足"])
        self.assertFalse(result["ok"])
        self.assertFalse(any("status='prepared'" in sql for sql, _ in db.executed))
        self.assertTrue(any("status='failed'" in sql for sql, _ in db.executed))


if __name__ == "__main__":
    unittest.main()
