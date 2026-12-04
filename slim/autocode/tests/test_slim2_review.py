"""D3 复核的选条与分批。

重点验一件省钱的事：**两份实现对拍全部一致时，一条都不该送模型**。
（`indexes=[]` 表示"确定没有冲突"，不能退化成"没指定 → 全量复核"。）
"""

from __future__ import annotations

import unittest

from autocode.slim2 import review
from autocode.slim2.llm_stage import StageRunner


def _offline_runner() -> StageRunner:
    """一调用就炸的 runner：用来证明这条路径确实没花钱。"""

    def responder(*_args, **_kwargs):
        raise AssertionError("该路径不应该调用模型")

    runner = StageRunner(None, budget=1, responder=responder)
    runner._record = lambda *a, **kw: None
    return runner


def _items(*layers: str, size: int = 10) -> list:
    return [
        {"index": index, "layer": layer, "input": "x" * size, "expected_output": "1\n"}
        for index, layer in enumerate(layers)
    ]


class TestSelection(unittest.TestCase):
    def test_empty_indexes_skips_model(self) -> None:
        out = review.run(
            _offline_runner(), "题目", _items("typical"),
            judge_type="token", tolerance="", attempt=1, seed=1, indexes=[],
        )
        self.assertEqual(out, [])

    def test_stress_and_long_input_not_reviewed_by_default(self) -> None:
        items = _items("stress", "typical", size=4000)
        out = review.run(
            _offline_runner(), "题目", items,
            judge_type="token", tolerance="", attempt=1, seed=1,
        )
        self.assertEqual(out, [])

    def test_conflict_on_huge_input_not_sent(self) -> None:
        """冲突条目也要过"算得动"的筛：4 万字符的 stress 送复核只会得到 uncertain。"""
        out = review.run(
            _offline_runner(), "题目", _items("stress", size=40_000),
            judge_type="token", tolerance="", attempt=1, seed=1, indexes=[0],
        )
        self.assertEqual(out, [])

    def test_chunk_splits_by_char_budget(self) -> None:
        items = [{"input": "x" * 100, "expected_output": ""} for _ in range(5)]
        # 每条计 100 + 0 + 80 = 180 字符；上限 400 → 2 + 2 + 1
        self.assertEqual(len(review.chunk(items, max_chars=400)), 3)

    def test_chunk_splits_by_item_count(self) -> None:
        items = [{"input": "x", "expected_output": ""} for _ in range(5)]
        self.assertEqual(len(review.chunk(items, max_items=2)), 3)


if __name__ == "__main__":
    unittest.main()
