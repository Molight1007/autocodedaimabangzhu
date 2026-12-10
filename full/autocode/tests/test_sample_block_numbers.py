"""样例块「行号独立成行」剥离测试（2026-12-09，CSP 官方题面实测形态）。

行号是样例框左侧灰色小数字，PDF 抽文本后变成独立文本行，与数据行交错：
    【样例1 输入】
    1
    10 5
    2
    1 3 5 3 1
覆盖 2026-12-09 CSP 卷 5 道题的全部实测形态 + 反例（真数据开头是独立数字）。
"""

from __future__ import annotations

import unittest

from autocode.app.ingest_csp import parse_samples
from autocode.app.sample_numbers import strip_sample_block_numbers


class StripInterleavedCase(unittest.TestCase):
    def test_k1_uniform_document(self) -> None:
        """CSP37 数值积分：输入仅一行，四个块全是「行号1 + 单行数据」的 k=1 形态。"""
        lines = [
            "数值积分（integral）",
            "【题目描述】",
            "估算二次函数在[l, r] 区间的积分：",
            "【输入格式】",
            "输入仅一行，包含四个整数b、c、l、r。",
            "【输出格式】",
            "输出一个整数s。",
            "【样例1 输入】",
            "1",
            "1 2 0 5",
            "【样例1 输出】",
            "1",
            "64",
            "【样例2 输入】",
            "1",
            "‐20 ‐20 1 1000",
            "【样例2 输出】",
            "1",
            "324294000",
            "【子任务】",
            "全部测试数据保证0 ≤l < l + 2 ≤r ≤1000。",
        ]
        cleaned, mapping = strip_sample_block_numbers(lines)
        self.assertEqual(cleaned[7:9], ["【样例1 输入】", "1 2 0 5"])
        self.assertEqual(cleaned[9:11], ["【样例1 输出】", "64"])
        self.assertEqual(cleaned[11:13], ["【样例2 输入】", "‐20 ‐20 1 1000"])
        self.assertEqual(cleaned[13:15], ["【样例2 输出】", "324294000"])
        # 前 7 行（含正文编号列表所在区域）未位移
        self.assertEqual(cleaned[:7], lines[:7])
        self.assertEqual(len(mapping), len(lines) - 4)  # 剥掉 4 个行号行

    def test_k2_and_wrapped_k3(self) -> None:
        """CSP37 机器人饲养指南（k=2）与模板展开（k≥3、折行）形态。"""
        lines = [
            "【样例1 输入】",
            "1",
            "10 5",
            "2",
            "1 3 5 3 1",
            "【样例1 输出】",
            "1",
            "16",
            "【样例2 输入】",
            "1",
            "4 3",
            "2",
            "1 60 100",
            "【样例2 输出】",
            "1",
            "120",
        ]
        cleaned, _ = strip_sample_block_numbers(lines)
        self.assertEqual(
            cleaned,
            [
                "【样例1 输入】",
                "10 5",
                "1 3 5 3 1",
                "【样例1 输出】",
                "16",
                "【样例2 输入】",
                "4 3",
                "1 60 100",
                "【样例2 输出】",
                "120",
            ],
        )

    def test_wrapped_long_lines(self) -> None:
        """模板展开：行号与折行数据交错（slim 版实测同款事故）。"""
        lines = [
            "【样例1 输入】",
            "1",
            "6",
            "2",
            "1 a hello",
            "3",
            "2 b 3",
            "4",
            "3 c",
            "【样例1 输出】",
            "1",
            "10",
            "2",
            "7",
        ]
        cleaned, _ = strip_sample_block_numbers(lines)
        self.assertEqual(
            cleaned,
            [
                "【样例1 输入】",
                "6",
                "1 a hello",
                "2 b 3",
                "3 c",
                "【样例1 输出】",
                "10",
                "7",
            ],
        )

    def test_prose_numbered_list_untouched(self) -> None:
        """题目描述里的编号列表在括号标题之外，绝不能碰。"""
        lines = [
            "【题目描述】",
            "方法如下：",
            "1. 给定二次函数；",
            "2. 选取闭区间内所有偶数坐标点；",
            "3. 分别计算并求和。",
            "【样例1 输入】",
            "1",
            "1 2 0 5",
            "【样例1 输出】",
            "1",
            "64",
            "【子任务】",
            "保证 0 ≤ l ≤ 1000。",
        ]
        cleaned, _ = strip_sample_block_numbers(lines)
        self.assertEqual(cleaned[1:5], lines[1:5])
        self.assertEqual(cleaned[6], "1 2 0 5")
        self.assertEqual(cleaned[8], "64")

    def test_genuine_data_not_stripped(self) -> None:
        """真数据开头是独立数字、且文档无行号模式 → 原样保留。"""
        lines = [
            "【样例1 输入】",
            "2",
            "1 100",
            "2 200",
            "【样例1 输出】",
            "100",
            "200",
        ]
        cleaned, mapping = strip_sample_block_numbers(lines)
        self.assertEqual(cleaned, lines)
        self.assertEqual(mapping, {})

    def test_isolated_sequence_not_stripped(self) -> None:
        """孤立的 1..k（行号后没有内容）更像真数据，不剥。"""
        lines = [
            "【样例1 输入】",
            "1",
            "2",
            "3",
            "【样例1 输出】",
            "6",
        ]
        cleaned, _ = strip_sample_block_numbers(lines)
        self.assertEqual(cleaned, lines)

    def test_parse_samples_after_strip(self) -> None:
        """剥完再 parse_samples：样例内容干净、无行号残留。"""
        lines = [
            "【样例1 输入】",
            "1",
            "10 5",
            "2",
            "1 3 5 3 1",
            "【样例1 输出】",
            "1",
            "16",
        ]
        cleaned, _ = strip_sample_block_numbers(lines)
        samples, _ext, _warn = parse_samples(cleaned)
        self.assertEqual(len(samples), 1)
        # _join_block 会在块尾补一个换行（管线既有口径），这里只验证行号已剥干净
        self.assertEqual(samples[0].input_text.rstrip("\n"), "10 5\n1 3 5 3 1")
        self.assertEqual(samples[0].output_text.rstrip("\n"), "16")

    def test_line_map_covers_displacement(self) -> None:
        """line_map 必须覆盖所有位移行：旧行号 → 新行号一一对应。"""
        lines = [
            "标题",
            "【样例1 输入】",
            "1",
            "10 5",
            "2",
            "1 3 5 3 1",
            "【子任务】",
            "保证 n ≤ 10。",
        ]
        cleaned, mapping = strip_sample_block_numbers(lines)
        # mapping 覆盖所有保留行（旧 1 基 → 新 1 基）；被删的行号 2 个
        self.assertEqual(mapping, {1: 1, 2: 2, 4: 3, 6: 4, 7: 5, 8: 6})
        self.assertEqual(cleaned[mapping[4] - 1], "10 5")
        self.assertEqual(cleaned[mapping[6] - 1], "1 3 5 3 1")


if __name__ == "__main__":
    unittest.main()
