"""难题写不出解的系统性修复：最优解失败后必须真的换退路。

回归点：solution_plan v4 要求留退路，但旧版主解把「不要换成别的算法」写死，
导致数论类难题（C 形阵）10 次调用全磨在同一条写不出来的最优解上。
本测试用假 service 捕获每轮 prompt，不碰生产库、不调模型。
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from autocode.app.prep_models import StageFailure
from autocode.app.prep_service import SolutionStageMixin
from autocode.app.solutions import build_core


class _Result:
    def __init__(self, content: str = "", json_obj: Any = None) -> None:
        self.content = content
        self.json_obj = json_obj


class _Mixin(SolutionStageMixin):
    core_ref_attempts = 2  # 与真实 service 一致：flash 1 次 + pro 1 次

    def __init__(self) -> None:
        self.client = object()
        self.prompts: List[str] = []
        self.notes: List[str] = []
        self.store = type("S", (), {"load_tags": staticmethod(lambda _pid: {})})()

    def _note(self, msg: str) -> None:
        self.notes.append(msg)

    def _chat(self, template: str, user: str, **kwargs: Any) -> _Result:
        self.prompts.append(user)
        # 第 1 次走"最优解"（越界的枚举），第 2 次若按退路写就给正确代码。
        if len(self.prompts) == 1:
            return _Result("```python\nsolve()  # 最优解写错\n```")
        return _Result("```python\nprint(25)  # 退路写对\n```")


class _Store:
    def load_references(self, _pid: int) -> Dict[str, Any]:
        return {}

    def save_references(self, _pid: int, refs: Dict[str, Any]) -> None:
        self.saved = refs


class TestApproachFallback(unittest.TestCase):
    def _service(self) -> _Mixin:
        return _Mixin()

    def test_盲写阶段提供退路但不强制(self) -> None:
        svc = self._service()
        problem = {"id": 1, "statement_md": "题面"}
        spec: Dict[str, Any] = {"checker_type": "exact"}
        samples = [{"input": "0 2\n", "output": "25\n"}]
        cases = [{"id": "sample1", "input": "0 2\n", "expected": "25\n"}]
        # run_solution 对第 1 次代码判错、第 2 次判对（按 prompt 序号区分）
        svc_refs = None
        with patch("autocode.app.judge.extract_code", side_effect=lambda c, _l: c), \
             patch("autocode.app.judge.code_integrity_issue", return_value=None), \
             patch("autocode.app.judge.run_solution") as run:
            run.side_effect = [
                type("B", (), {"compile_error": "", "all_accepted": False,
                               "runs": [], "failures": [], "max_elapsed_ms": 1})(),
                type("B", (), {"compile_error": "", "all_accepted": True,
                               "runs": [type("R", (), {"accepted": True})()],
                               "max_elapsed_ms": 1})(),
            ]
            with patch.object(svc, "client", object()):
                svc_refs = build_core(
                    svc, problem, spec, samples, cases,
                    approach_hint="数学：数论推导 O(n log n)",
                    fallback_hint="暴力枚举：直接枚举所有组合 O(n^2)",
                )
        self.assertEqual(len(svc.prompts), 2)
        self.assertIn("数论推导", svc.prompts[0])
        # 盲写阶段：退路信息随 prompt 提供，且写明连续失败可退化
        self.assertIn("退路思路", svc.prompts[0])
        self.assertIn("连续两次没通过样例", svc.prompts[0])
        self.assertIn("不要死磕", svc.prompts[0])
        # 但不强制换：pro 那次仍可用最优解（避免中等题回归）
        self.assertNotIn("改用退路", svc.prompts[1])
        self.assertIsNotNone(svc_refs.get("python/reference"))

    def test_没有退路时不强行切换(self) -> None:
        svc = self._service()
        problem = {"id": 1, "statement_md": "题面"}
        spec: Dict[str, Any] = {"checker_type": "exact"}
        samples = [{"input": "1\n", "output": "1\n"}]
        cases = [{"id": "sample1", "input": "1\n", "expected": "1\n"}]
        with patch("autocode.app.judge.extract_code", side_effect=lambda c, _l: c), \
             patch("autocode.app.judge.code_integrity_issue", return_value=None), \
             patch("autocode.app.judge.run_solution") as run:
            run.return_value = type("B", (), {
                "compile_error": "", "all_accepted": True,
                "runs": [type("R", (), {"accepted": True})()], "max_elapsed_ms": 1,
            })()
            build_core(
                svc, problem, spec, samples, cases,
                approach_hint="数学：数论推导 O(n log n)",
                fallback_hint="",
            )
        self.assertNotIn("改用退路", svc.prompts[0])


class TestAgentFallback(unittest.TestCase):
    def test_agent后半段注入换思路(self) -> None:
        from autocode.app import code_agent

        prompts: List[str] = []
        steps = {"n": 0}

        class Svc:
            client = None

            def _chat(self, template: str, user: str, **kwargs: Any) -> _Result:
                prompts.append(user)
                steps["n"] += 1
                if steps["n"] < 3:
                    return _Result(json_obj={"action": "final", "code": "print(4)"})
                return _Result(json_obj={"action": "final", "code": "print(25)"})

            def _trial(self, *a: Any, **k: Any) -> str:
                return ""

        problem = {"id": 1, "statement_md": "题面"}
        spec: Dict[str, Any] = {"checker_type": "exact"}
        samples = [{"input": "0 2\n", "output": "25\n"}]
        with patch.object(code_agent, "judge") as j:
            j.code_integrity_issue.return_value = None
            j.run_solution.side_effect = [
                type("B", (), {"all_accepted": False, "runs": [], "failures": [],
                               "compile_error": "", "max_elapsed_ms": 1})(),
                type("B", (), {"all_accepted": False, "runs": [], "failures": [],
                               "compile_error": "", "max_elapsed_ms": 1})(),
                type("B", (), {"all_accepted": True,
                               "runs": [type("R", (), {"accepted": True})()],
                               "compile_error": "", "max_elapsed_ms": 1})(),
            ]
            code_agent.solve(
                Svc(), problem, spec, samples, lang="python", max_steps=4,
                hint="数学：数论推导", fallback_hint="暴力枚举：直接枚举",
            )
        # switch_at = max(2, 4//2+1) = 3，第 3 步应注入换思路
        self.assertGreaterEqual(len(prompts), 3)
        self.assertIn("换思路", prompts[2])
        self.assertIn("退路", prompts[2])


if __name__ == "__main__":
    unittest.main()
