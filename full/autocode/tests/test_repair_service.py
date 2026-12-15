"""补全环节的纯函数测试：图内文字重排、代码完整性、三道门与样例归一。

全部用假数据，不碰生产库、不调模型。
"""

from __future__ import annotations

import unittest

from autocode.app.figure_text import figure_lines, render_lines
from autocode.app.judge import generator_integrity_issue
from autocode.app.repair_service import (
    _decide,
    _fingerprint,
    _gate,
    _norm,
    _normalized_samples,
    figure_images_of,
    repair_flag,
    figure_text_of,
)


class FakePage:
    """只提供 `get_text("dict")`，形状与 PyMuPDF 一致。"""

    def __init__(self, spans):
        self._spans = spans

    def get_text(self, mode="dict"):
        return {"blocks": [{"type": 0, "lines": [{"spans": self._spans}]}]}


def span(text, x0, y0, x1, y1):
    return {"text": text, "bbox": (x0, y0, x1, y1), "size": 12.0, "font": "F1"}


class TestFigureText(unittest.TestCase):
    def test_三列按坐标还原(self):
        # 题「数字变换」的真实坐标（取自 CSP40 第 4 页）
        page = FakePage([
            span("高位", 183.6, 277.4, 198.6, 284.9),
            span("低位", 438.7, 277.4, 453.7, 284.9),
            span("a", 230.6, 325.4, 236.7, 337.4),
            span("b", 316.2, 327.0, 321.2, 339.0),
            span("c", 401.2, 325.4, 406.2, 337.4),
        ])
        boxes = [(191.1, 279.0, 446.2, 342.1)]
        lines = figure_lines(page, boxes)
        self.assertEqual(len(lines), 2, render_lines(lines))
        self.assertEqual([c["text"] for c in lines[0]["cells"]], ["高位", "低位"])
        self.assertEqual([c["text"] for c in lines[1]["cells"]], ["a", "b", "c"])

    def test_框外的贴边标注靠外扩拿到(self):
        # "高位" 起点 183.6 在框外 7.5pt，不外扩就丢
        page = FakePage([span("高位", 183.6, 277.4, 198.6, 284.9)])
        lines = figure_lines(page, [(191.1, 279.0, 446.2, 342.1)])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["cells"][0]["text"], "高位")

    def test_相邻片段合并成完整公式(self):
        page = FakePage([
            span("c", 292.3, 410.9, 297.4, 422.9),
            span("⊕", 297.4, 410.6, 309.4, 422.6),
            span("f", 312.0, 410.9, 317.8, 422.9),
            span("(", 319.1, 410.9, 323.7, 422.9),
            span("b, k", 323.7, 410.9, 340.0, 422.9),
            span(")", 340.5, 410.9, 345.0, 422.9),
        ])
        lines = figure_lines(page, [(138.2, 289.6, 446.2, 427.2)])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["cells"][0]["text"], "c⊕f(b, k)")

    def test_两列之间不合并(self):
        page = FakePage([
            span("a", 230.6, 325.4, 236.7, 337.4),
            span("b", 316.2, 327.0, 321.2, 339.0),
        ])
        lines = figure_lines(page, [(138.2, 289.6, 446.2, 427.2)])
        self.assertEqual([c["text"] for c in lines[0]["cells"]], ["a", "b"])

    def test_空框返回空列表(self):
        self.assertEqual(figure_lines(FakePage([]), []), [])
        self.assertEqual(figure_lines(FakePage([span("x", 0, 0, 5, 5)]), []), [])


class TestFigureTextOf(unittest.TestCase):
    def test_同页子集去重(self):
        # fig_1 是 fig_2 的上半截：行号不同、内容相同，只保留信息量大的那份
        rows = [
            {"label": "fig_1", "page": 4, "inner_text":
                "R1 y=281.1: [183.6] 高位 | [438.7] 低位\nR2 y=331.9: [230.6] a | [316.2] b"},
            {"label": "fig_2", "page": 4, "inner_text":
                "R1 y=281.1: [183.6] 高位 | [438.7] 低位\n"
                "R2 y=299.9: [158.6] x\n"
                "R3 y=331.9: [230.6] a | [316.2] b"},
        ]
        text = figure_text_of(rows)
        self.assertIn("fig_2", text)
        self.assertNotIn("fig_1", text)

    def test_空文字跳过(self):
        rows = [{"label": "fig_6", "page": 10, "inner_text": ""}]
        self.assertEqual(figure_text_of(rows), "")


class TestGeneratorIntegrity(unittest.TestCase):
    def test_片段被拦(self):
        self.assertIsNotNone(generator_integrity_issue("ms = [0] * n\nprint(ms)"))

    def test_缩进片段被拦(self):
        self.assertIsNotNone(generator_integrity_issue("    sum_m = rng.randint(1, 10)\n"))

    def test_缺命令行参数被拦(self):
        code = "import random\n\ndef main():\n    print(random.Random(1).randint(1, 9))\n\nmain()\n"
        self.assertIsNotNone(generator_integrity_issue(code))

    def test_完整文件通过(self):
        code = (
            "import sys, random\n\n"
            "def main():\n"
            "    seed = int(sys.argv[1])\n"
            "    rng = random.Random(seed)\n"
            "    print(rng.randint(1, 9))\n\n"
            "main()\n"
        )
        self.assertIsNone(generator_integrity_issue(code))

    def test_语法错误被拦(self):
        self.assertIn("语法不完整", generator_integrity_issue("import sys\ndef main(:\n    pass\n") or "")


class TestRepairGate(unittest.TestCase):
    def _ok(self):
        return {
            "rules": [{"text": "高位 3 位输出 = 原中位 b", "evidence": "图1 列对齐"}],
            "samples": [{"index": 1, "input": "1 2\n3 5\n504\n", "output": "101\n"}],
            "issues": [],
            "confidence": 0.8,
            "need_human": False,
        }

    def _samples(self):
        return [{"input": "1 2\n3 5\n504\n", "output": "101\n"}]

    def test_齐备时通过(self):
        self.assertEqual(_gate(self._ok(), self._samples(), "R1 ..."), [])

    def test_规则缺依据被拦(self):
        data = self._ok()
        data["rules"][0]["evidence"] = "  "
        self.assertTrue(any("没有给依据" in p for p in _gate(data, self._samples(), "R1 ...")))

    def test_图有字但没规则被拦(self):
        data = self._ok()
        data["rules"] = []
        self.assertTrue(any("没有抽出任何规则" in p for p in _gate(data, self._samples(), "R1 ...")))

    def test_样例被清空被拦(self):
        data = self._ok()
        data["samples"][0]["input"] = ""
        self.assertTrue(any("输入被清空" in p for p in _gate(data, self._samples(), "R1 ...")))

    def test_样例条数被改被拦(self):
        data = self._ok()
        data["samples"] = []
        self.assertTrue(any("条数" in p for p in _gate(data, self._samples(), "R1 ...")))

    def test_低置信度被拦(self):
        data = self._ok()
        data["confidence"] = 0.3
        self.assertTrue(any("置信度过低" in p for p in _gate(data, self._samples(), "R1 ...")))

    def test_未知issue类型被拦(self):
        data = self._ok()
        data["issues"] = [{"kind": "瞎写的类型", "detail": "x"}]
        self.assertTrue(any("未知的 issue" in p for p in _gate(data, self._samples(), "R1 ...")))

    def test_图无文字时不要求规则(self):
        data = self._ok()
        data["rules"] = []
        self.assertEqual(_gate(data, self._samples(), ""), [])

    def test_纯图形插图也要求规则(self):
        # vision 模式：fig_text 空但图本体已附上，零规则等于把读图结果丢掉
        data = self._ok()
        data["rules"] = []
        problems = _gate(data, self._samples(), "", has_figure=True)
        self.assertTrue(any("没有抽出任何规则" in p for p in problems))


class TestVisionFigures(unittest.TestCase):
    def test_位图读成data_uri(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            sub = Path(d) / "CSP40"
            sub.mkdir()
            (sub / "fig_x.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            rows = [{"path": "/assets/CSP40/fig_x.png"}]
            with patch("autocode.app.ingest_pdf.ASSETS_ROOT", Path(d)):
                uris = figure_images_of(rows)
        self.assertEqual(len(uris), 1)
        self.assertTrue(uris[0].startswith("data:image/png;base64,"))

    def test_svg与非assets路径被跳过(self):
        rows = [
            {"path": "/assets/CSP40/fig.svg"},   # 矢量图，多模态接口多不收
            {"path": "relative/fig.png"},         # 非 /assets/ 前缀
            {"path": ""},
        ]
        self.assertEqual(figure_images_of(rows), [])

    def test_文件缺失不报错(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            with patch("autocode.app.ingest_pdf.ASSETS_ROOT", Path(d)):
                self.assertEqual(figure_images_of([{"path": "/assets/x/missing.png"}]), [])

    def test_图路径变化使缓存失效(self):
        problem = {"statement_md": "题面"}
        samples = [{"input": "1\n", "output": "2\n"}]
        base = _fingerprint(problem, samples, "")
        self.assertNotEqual(base, _fingerprint(problem, samples, "", "/assets/CSP40/fig_6.png"))


class TestVerifyDowngrade(unittest.TestCase):
    """复核是 LLM 心算，错杀正确规则时只降级为警告，不阻断。"""

    def test_复核不一致但结构通过时放行(self):
        passed, reason = _decide([], True, "样例1：算出4，题面是25")
        self.assertTrue(passed)
        self.assertIn("复核仅供参考", reason)
        self.assertIn("25", reason)

    def test_结构门不过仍然阻断(self):
        passed, reason = _decide(["低置信度"], False, "")
        self.assertFalse(passed)
        self.assertIn("低置信度", reason)

    def test_复核一致时无警告(self):
        passed, reason = _decide([], False, "")
        self.assertTrue(passed)
        self.assertEqual(reason, "")


class TestSampleNormalize(unittest.TestCase):
    def test_比对忽略换行与空格(self):
        self.assertEqual(_norm("1 2\n3 5\n504\n"), _norm("  1   2 3 5 504 "))

    def test_空结果保持原样(self):
        samples = [{"input": "1\n", "output": "2\n"}]
        out = _normalized_samples({}, samples)
        self.assertEqual(out[0]["input"], "1\n")
        self.assertFalse(out[0]["changed"])

    def test_有改动时标记(self):
        samples = [{"input": "1\n1 2\n2\n3 5\n3\n504\n", "output": "101\n"}]
        result = {"samples": [{"index": 1, "input": "1 2\n3 5\n504\n", "output": "101\n"}]}
        out = _normalized_samples(result, samples)
        self.assertTrue(out[0]["changed"])
        self.assertEqual(out[0]["input"], "1 2\n3 5\n504\n")


class TestRepairFlag(unittest.TestCase):
    """角标口径与后端口径同源（这里直接测 JSON 解析）。"""

    def test_需人工(self):
        self.assertEqual(repair_flag({"need_human": True, "confidence": 0.1}), "human")

    def test_低置信(self):
        self.assertEqual(repair_flag({"confidence": 0.3}), "low")

    def test_正常不标(self):
        self.assertEqual(repair_flag({"confidence": 0.9}), "")
        self.assertEqual(repair_flag(None), "")


class TestStatementExtra(unittest.TestCase):
    """补全内容只能追加在原文后面，原文一个字都不能动。"""

    def test_拼在原文之后(self):
        from autocode.app.prep_rules import statement_excerpt

        problem = {"statement_md": "原始题面", "statement_extra": "【补全说明】高位=b"}
        text = statement_excerpt(problem)
        self.assertTrue(text.startswith("原始题面"))
        self.assertIn("【补全说明】高位=b", text)

    def test_没有补全时就是原文(self):
        from autocode.app.prep_rules import statement_excerpt

        self.assertEqual(statement_excerpt({"statement_md": "abc"}), "abc")


if __name__ == "__main__":
    unittest.main()
