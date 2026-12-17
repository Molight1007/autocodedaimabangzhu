"""兜底升级测试：主模型写不出解时，后面几次必须真的换 pro 重写。

只测「换没换」（`model` 参数与 `llm_calls.model`），不测 pro 写得更好——
后者是模型能力，不是代码能保证的。断言点：
1. 第 1 次用主模型（model=""），第 2 次起用 `deepseek-v4-pro`；
2. 只升级一次并留下 note（否则日志里看不出发生过什么）；
3. 最终通过样例的代码来自第 2 次（升级后那次）。
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from autocode.app.prep_service import PrepService
from autocode.llm.client import ChatResult, ChatUsage
from autocode.llm.escalation import escalation_model

from autocode.tests.test_prep_service import PipelineTestCase

GOOD = '''```python
import sys
d = sys.stdin.read().split()
n = int(d[0])
print(sum(int(x) for x in d[1:1 + n]))
```'''

BAD = '''```python
import sys
sys.stdin.read()
print(0)
```'''

#: 生成器必须读 sys.argv（否则被完整性门判为"片段"，与模型能力无关）。
GEN = '''```python
import sys
seed = int(sys.argv[1])
print(seed)
```'''


class RecordModelClient:
    """按调用次序返回预置代码，并记录每次用的模型名。"""

    def __init__(self, replies: List[str]) -> None:
        self.replies = list(replies)
        self.models: List[str] = []
        self.usage = ChatUsage()

    def chat(self, messages: List[Dict[str, str]], *, json_mode: bool = True,
             tag: str = "", model: str = "", **_kw: Any) -> ChatResult:
        index = min(len(self.models), len(self.replies) - 1)
        self.models.append(str(model or "deepseek-flash"))
        self.usage.prompt_tokens += 100
        self.usage.completion_tokens += 20
        self.usage.total_tokens += 120
        return ChatResult(content=self.replies[index], usage=ChatUsage(100, 20, 120),
                          attempts=1, elapsed_ms=1.0, model=model or "deepseek-flash",
                          json_obj=None, finish_reason="stop")


class TestModelEscalation(PipelineTestCase):
    def setUp(self) -> None:
        super().setUp()
        # 默认网关只开通一个模型，升级关闭；这里用环境变量显式开启以测「换模型」机制。
        self._escalation_env = patch.dict(os.environ, {"DEEPSEEK_ESCALATION_MODEL": "deepseek-v4-pro"})
        self._escalation_env.start()

    def tearDown(self) -> None:
        self._escalation_env.stop()
        super().tearDown()

    def test_default_escalation_is_off(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEPSEEK_ESCALATION_MODEL", None)
            self.assertEqual(escalation_model("deepseek-v4.1-flash-1214"), "")
            self.assertEqual(escalation_model(""), "")

    def build_service(self, client: Any) -> PrepService:
        service = PrepService(db=self.db, client=client, cross_cases=1, exhaustive_cases=1,
                              stress_cases=1, boundary_cases=1)
        service.allow_parser_fallback = False
        service.enable_llm_extras = False
        return service

    def _args(self):
        problem = dict(self.db.query_one("SELECT * FROM problems WHERE id=?", (self.problem_id,)))
        spec = json.loads(problem["spec_json"]) | {"checker_type": "exact"}
        samples = [{"input": "3\n1 2 3\n", "output": "6\n"}]
        cases = [{"id": "sample1", "input": "3\n1 2 3\n", "expected": "6\n"}]
        return problem, spec, samples, cases

    def test_second_attempt_switches_to_pro(self) -> None:
        from autocode.prompts import loader as prompts

        client = RecordModelClient([BAD, GOOD])
        service = self.build_service(client)
        problem, spec, samples, cases = self._args()

        artifact = service._build_solution(
            problem, spec, samples, lang="python", role="reference",
            template=prompts.REF_SOLUTION, cases=cases, attempts=2,
        )

        self.assertEqual(artifact.samples_passed, 1, artifact)
        self.assertEqual(client.models, ["deepseek-flash", "deepseek-v4-pro"], client.models)
        self.assertTrue(any("deepseek-v4-pro" in note for note in service._notes), service._notes)

    def test_first_attempt_ok_does_not_escalate(self) -> None:
        """一次就过时不许调 pro：升级是兜底，不是默认口径（否则每题都按 pro 计费）。"""
        from autocode.prompts import loader as prompts

        client = RecordModelClient([GOOD])
        service = self.build_service(client)
        problem, spec, samples, cases = self._args()

        service._build_solution(
            problem, spec, samples, lang="python", role="reference",
            template=prompts.REF_SOLUTION, cases=cases, attempts=2,
        )
        self.assertEqual(client.models, ["deepseek-flash"], client.models)

    def test_generator_escalates_after_probe_failures(self) -> None:
        """生成器写不出来时也要换 pro：整题卡在 generator 是真实事故（数据抢修）。

        探针打桩（不真跑子进程），只验证阈值：8 次上限 → 前 4 次 flash、第 5 次起 pro。
        """
        client = RecordModelClient([GEN] * 5)
        service = self.build_service(client)
        problem, spec, _samples, _cases = self._args()
        verdicts = [(False, "profile=tiny 执行失败")] * 4 + [(True, "profiles=ok")]

        def fake_probe(_spec, _code):
            return verdicts.pop(0) if verdicts else (True, "ok")

        service._probe_generator = fake_probe  # type: ignore[assignment]
        _code, detail = service._stage_generator(problem, spec)
        self.assertEqual(detail, "profiles=ok")
        self.assertEqual(
            client.models,
            ["deepseek-flash"] * 4 + ["deepseek-v4-pro"],
            client.models,
        )
        self.assertTrue(any("deepseek-v4-pro" in note for note in service._notes), service._notes)


if __name__ == "__main__":
    unittest.main()
