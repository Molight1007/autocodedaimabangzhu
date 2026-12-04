"""D1R 代码答案门的契约测试。

测的是"证据链"本身，不是模型好坏：
- 题面有样例时，代码必须全过才算 `anchored`；
- 题面没有样例时，代码照样执行，只是 `anchored=False`；
- 裁决只在"执行结果"与"独立复核"之间做：一致 → cross_verified，
  复核不准 → reference_only，复核自信算出不同结果且无样例锚定 → 丢弃。

这里用真实 Python 子进程跑代码（不 mock 执行器）：门的意义就是"真跑"，
若把执行也 mock 掉，这组测试就证明不了任何事。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from autocode.slim2 import reference
from autocode.slim2.llm_stage import StageRunner

SAMPLES = [{"index": 1, "input": "1 2\n", "output": "3\n"}]

GOOD_CODE = """
import sys
data = sys.stdin.buffer.read().split()
a, b = int(data[0]), int(data[1])
print(a + b)
"""

# 过得了样例（1+2=3），但其余输入全错：用来模拟"标程看着对、其实不对"
SAMPLE_ONLY_CODE = """
import sys
data = list(map(int, sys.stdin.buffer.read().split()))
if len(data) == 2 and data[0] == 1:
    print(3)
else:
    print(data[0] - data[1])
"""

BROKEN_CODE = "import sys\nraise SystemExit('boom')\n"


def _runner(code: str) -> StageRunner:
    runner = StageRunner(None, budget=8, responder=lambda *_args: {"code": code})
    runner._record = lambda *a, **kw: None  # 记账与本测试无关
    return runner


def _items() -> list:
    return [
        {"index": 0, "input": "3 5\n", "expected_output": "8\n"},   # 真值 8
        {"index": 1, "input": "10 4\n", "expected_output": "6\n"},  # 真值 14，故意写错
    ]


class TestExtractCode(unittest.TestCase):
    def test_fenced_block(self) -> None:
        text = "import sys\n```python\nprint(1)\n```\n以上。"
        self.assertEqual(reference.extract_code(text), "print(1)")

    def test_unfenced_text(self) -> None:
        self.assertEqual(reference.extract_code("print(1)\nprint(2)"), "print(1)\nprint(2)")

    def test_empty(self) -> None:
        self.assertEqual(reference.extract_code("   "), "")


class TestVerifyByRun(unittest.TestCase):
    def test_agree_when_solution_matches(self) -> None:
        result = reference.verify_by_run(
            _runner(GOOD_CODE), "<题目/>",
            samples=SAMPLES, items=_items(), judge_type="token",
        )
        self.assertTrue(result.engaged, result.reason)
        self.assertEqual((result.samples_passed, result.samples_total), (1, 1))
        self.assertEqual(result.status_of(0).status, reference.AGREE)
        self.assertEqual(result.status_of(1).status, reference.CORRECTED)
        self.assertEqual(result.status_of(1).output.strip(), "14")

    def test_gate_void_when_samples_fail(self) -> None:
        """有样例却过不了 → 代码不可信，整道题不拿它算答案。"""
        result = reference.verify_by_run(
            _runner(SAMPLE_ONLY_CODE + "\n"), "<题目/>",
            samples=[{"index": 1, "input": "5 5\n", "output": "10\n"}],
            items=_items(), judge_type="token",
        )
        self.assertFalse(result.engaged)
        self.assertFalse(result.anchored)
        self.assertIn("样例", result.reason)
        self.assertEqual(result.verdicts, {})

    def test_no_samples_still_executes(self) -> None:
        """没有样例不是作废理由：代码照跑，只是没有锚。"""
        result = reference.verify_by_run(
            _runner(GOOD_CODE), "<题目/>",
            samples=[], items=_items(), judge_type="token",
        )
        self.assertTrue(result.engaged, result.reason)
        self.assertFalse(result.anchored)
        self.assertEqual(result.status_of(0).status, reference.AGREE)
        self.assertEqual(result.status_of(1).status, reference.CORRECTED)

    def test_gate_void_when_solution_crashes(self) -> None:
        result = reference.verify_by_run(
            _runner(BROKEN_CODE), "<题目/>",
            samples=SAMPLES, items=_items(), judge_type="token",
        )
        self.assertFalse(result.engaged)
        self.assertEqual(result.verdicts, {})

    def test_gate_void_when_code_is_blocked(self) -> None:
        """标程里出现 os/subprocess 之类 → 安全守卫拦下，不执行。"""
        result = reference.verify_by_run(
            _runner("import os\nprint(os.getcwd())\n"), "<题目/>",
            samples=SAMPLES, items=_items(), judge_type="token",
        )
        self.assertFalse(result.engaged)
        self.assertIn("安全守卫", result.reason)


class TestDecideCases(unittest.TestCase):
    """两方裁决：执行结果是答案来源，复核是第二证据；无锚定时分歧就丢。"""

    def _decide(self, d3: str, *, anchored: bool = False,
                expected: str = "6\n", d3_output: str | None = None):
        ref = reference.ReferenceResult(engaged=True, anchored=anchored)
        items = [{"index": 0, "input": "10 4\n", "expected_output": expected,
                  "layer": "typical", "size_class": "small", "input_hash": "h"}]
        verdicts = {0: {"verdict": d3, "recomputed_output": d3_output, "reason": ""}}
        accepted, rejected, decisions = reference.decide_cases(
            items, verdicts, ref, "token", ""
        )
        return accepted, rejected, decisions[0], ref

    def test_review_agrees_is_cross_verified(self) -> None:
        accepted, rejected, decision, _ref = self._decide("pass", d3_output="6\n")
        self.assertEqual(decision["action"], "keep")
        self.assertEqual(decision["output"], "6\n")
        self.assertEqual(decision["trust"], "cross_verified")
        self.assertEqual((len(accepted), len(rejected)), (1, 0))

    def test_review_uncertain_is_reference_only(self) -> None:
        """复核算不准，但代码真跑过 → 数据可用，信任等级降为 reference_only。"""
        _accepted, _rejected, decision, _ref = self._decide("uncertain")
        self.assertEqual(decision["action"], "keep")
        self.assertEqual(decision["trust"], "reference_only")

    def test_confident_mismatch_without_anchor_is_rejected(self) -> None:
        """代码与复核各自算出一个数、又没有样例可裁决 → 丢弃，不猜。"""
        accepted, rejected, decision, _ref = self._decide(
            "mismatch", anchored=False, d3_output="5\n"
        )
        self.assertEqual(decision["action"], "reject")
        self.assertIn("没有样例", decision["note"])
        self.assertEqual((len(accepted), len(rejected)), (0, 1))

    def test_confident_mismatch_with_anchor_keeps_execution(self) -> None:
        """代码已过全部题面样例时，以执行结果为准，但不再标成双证据。"""
        accepted, _rejected, decision, ref = self._decide(
            "mismatch", anchored=True, expected="6\n", d3_output="5\n"
        )
        self.assertEqual(decision["action"], "keep")
        self.assertEqual(decision["trust"], "reference_only")
        self.assertEqual(accepted[0]["expected_output"], "6\n")
        self.assertEqual(ref.conflicts_kept, 1)

    def test_invalid_is_rejected_even_if_run_agrees(self) -> None:
        accepted, _rejected, decision, _ref = self._decide("invalid", anchored=True)
        self.assertEqual(decision["action"], "reject")
        self.assertEqual(len(accepted), 0)

    def test_absent_verdict_is_rejected(self) -> None:
        ref = reference.ReferenceResult(engaged=True)
        items = [{"index": 0, "input": "1 1\n", "expected_output": "2\n"}]
        accepted, rejected, decisions = reference.decide_cases(
            items, {0: {"verdict": "", "recomputed_output": None}}, ref, "token", ""
        )
        self.assertEqual(decisions[0]["action"], "reject")
        self.assertEqual((len(accepted), len(rejected)), (0, 1))


class TestCrossRun(unittest.TestCase):
    """双实现对拍：第二份代码跑同一批输入，与执行结果逐条比。

    这里也真跑子进程：对拍的价值就在于"两份程序真的算了两遍"，
    mock 掉执行等于把这条证据换成假的。
    """

    def _second(self, code: str) -> reference.Prepared:
        return reference.anchor(code, samples=[], judge_type="token")

    def _items(self) -> list:
        # expected 是"第一份实现"（加法）跑出来的
        return [
            {"index": 0, "input": "1 1\n", "expected_output": "2\n", "layer": "typical"},
            {"index": 1, "input": "2 2\n", "expected_output": "4\n", "layer": "typical"},
        ]

    def test_agree_and_differ(self) -> None:
        # 第二份写成了乘法：1*1=1 对不上 2，2*2=4 对得上 4
        second = self._second("import sys\nd=list(map(int,sys.stdin.buffer.read().split()))\nprint(d[0]*d[1])\n")
        try:
            run = reference.cross_run(second, self._items(), "token")
        finally:
            reference.release_program(second.program)
        self.assertEqual(run.agree, [1])
        self.assertEqual(run.differ, [0])
        self.assertAlmostEqual(run.ratio, 0.5)

    def test_crash_counts_as_unusable_not_differ(self) -> None:
        """第二份跑不动只是"没结论"，不能当成"结果不同"去丢数据。"""
        second = self._second("import sys\nraise SystemExit('boom')\n")
        try:
            run = reference.cross_run(second, self._items(), "token")
        finally:
            reference.release_program(second.program)
        self.assertEqual(run.unusable, [0, 1])
        self.assertEqual(run.differ, [])
        self.assertEqual(run.ratio, 0.0)

    def test_missing_second_is_empty(self) -> None:
        run = reference.cross_run(None, self._items(), "token")
        self.assertEqual((run.agree, run.differ, run.unusable), ([], [], []))

    def test_verdicts_mapping(self) -> None:
        run = reference.CrossRun(agree=[0], differ=[1], unusable=[2], details={1: "输出不同"})
        table = run.verdicts()
        self.assertEqual(table[0]["verdict"], "pass")
        self.assertEqual(table[0]["source"], "cross")
        self.assertEqual(table[0]["reviewer"], "code2")
        self.assertEqual(table[1]["verdict"], "mismatch")
        self.assertEqual(table[2]["verdict"], "uncertain")

    def test_conflict_resolved_by_review(self) -> None:
        run = reference.CrossRun(differ=[0], details={0: "输出不同"})
        table = run.verdicts([{"index": 0, "verdict": "pass"}])
        self.assertEqual(table[0]["verdict"], "pass")
        self.assertEqual(table[0]["source"], "cross_conflict")

    def test_conflict_without_resolution_stays_mismatch(self) -> None:
        run = reference.CrossRun(differ=[0], details={0: "输出不同"})
        table = run.verdicts([{"index": 0, "verdict": "uncertain"}])
        self.assertEqual(table[0]["verdict"], "mismatch")
        self.assertIn("第二份实现", table[0]["reason"])


class TestDecideCasesWithCross(unittest.TestCase):
    """`source` 决定信任等级：对拍一致是 dual_run，复核支持是 cross_verified。"""

    def _decide(self, verdict: dict, *, anchored: bool = False):
        ref = reference.ReferenceResult(engaged=True, anchored=anchored)
        items = [{"index": 0, "input": "10 4\n", "expected_output": "6\n",
                  "layer": "typical", "size_class": "small", "input_hash": "h"}]
        accepted, rejected, decisions = reference.decide_cases(
            items, {0: verdict}, ref, "token", ""
        )
        return accepted, rejected, decisions[0], ref

    def test_cross_pass_is_dual_run(self) -> None:
        accepted, _rejected, decision, _ref = self._decide(
            {"verdict": "pass", "source": "cross"}
        )
        self.assertEqual(decision["trust"], "dual_run")
        self.assertEqual(len(accepted), 1)

    def test_cross_conflict_resolved_is_cross_verified(self) -> None:
        _accepted, _rejected, decision, _ref = self._decide(
            {"verdict": "pass", "source": "cross_conflict"}
        )
        self.assertEqual(decision["trust"], "cross_verified")
        self.assertIn("第二份实现", decision["note"])

    def test_cross_conflict_unresolved_without_anchor_is_rejected(self) -> None:
        accepted, rejected, decision, _ref = self._decide(
            {"verdict": "mismatch", "source": "cross_conflict"}
        )
        self.assertEqual(decision["action"], "reject")
        self.assertIn("第二份实现", decision["note"])
        self.assertEqual((len(accepted), len(rejected)), (0, 1))


class TestSampleMismatchMessage(unittest.TestCase):
    """样例没过的说明必须带出"期望 vs 实际"。

    只说"输出不符"，下一轮重写只能盲改（实测题 57/71 两次都卡在同一处）。
    """

    def test_reason_carries_expected_and_actual(self) -> None:
        prepared = reference.anchor(
            "import sys\nprint('wrong')\n", samples=SAMPLES, judge_type="token"
        )
        try:
            self.assertFalse(prepared.result.anchored)
            self.assertIn("期望", prepared.result.reason)
            self.assertIn("实际", prepared.result.reason)
            self.assertIn("wrong", prepared.result.reason)
        finally:
            reference.release_program(prepared.program)


class TestNoNetworkLeak(unittest.TestCase):
    def test_runner_not_used_when_guard_blocks(self) -> None:
        """守卫拦下后不应再调用执行器；顺带确认 prepare_program 没被调用。"""
        with patch("autocode.slim2.reference.prepare_program") as prepare:
            result = reference.verify_by_run(
                _runner("import os\nprint(1)\n"), "<题目/>",
                samples=SAMPLES, items=_items(), judge_type="token",
            )
        self.assertFalse(result.engaged)
        prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
