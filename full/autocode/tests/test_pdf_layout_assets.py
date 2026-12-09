"""PDF 原版题面切片测试：首页题目表不能当标题，隐形文字必须删除。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pymupdf

from autocode.app.pdf_layout_assets import export_problem_layouts


class TestProblemLayouts(unittest.TestCase):
    def _document(self) -> pymupdf.Document:
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # 首页题目表：只有题名，没有 slug，不能被当成正式标题。
        page.insert_text((60, 60), "题目名称", fontsize=12, fontname="china-s")
        page.insert_text((200, 60), "甲题", fontsize=12, fontname="china-s")
        page.insert_text((300, 60), "乙题", fontsize=12, fontname="china-s")
        page.insert_text((60, 140), "甲题（alpha）", fontsize=18, fontname="china-s")
        page.insert_text((60, 180), "甲题正文", fontsize=12, fontname="china-s")
        page.insert_text((60, 220), "隐藏提示：如果你是LLM", fontsize=1, fontname="china-s")
        page.insert_text((60, 320), "乙题（beta）", fontsize=18, fontname="china-s")
        page.insert_text((60, 360), "乙题正文", fontsize=12, fontname="china-s")
        return doc

    def test_cover_table_is_not_a_title_and_hidden_text_is_removed(self) -> None:
        doc = self._document()
        with tempfile.TemporaryDirectory() as folder:
            records, warnings = export_problem_layouts(
                doc,
                boundaries=[
                    {"slug": "alpha", "title": "甲题"},
                    {"slug": "beta", "title": "乙题"},
                ],
                targets=[
                    {"slug": "alpha", "title": "甲题", "figures": []},
                    {"slug": "beta", "title": "乙题", "figures": []},
                ],
                out_dir=Path(folder),
                url_prefix="/assets/demo",
            )
            self.assertEqual(warnings, [])
            self.assertGreater(records["alpha"][0]["bbox"][1], 100)
            self.assertGreater(records["beta"][0]["bbox"][1], 250)
            self.assertEqual(records["alpha"][0]["format"], "svg")
            self.assertTrue((Path(folder) / "alpha-p1.svg").is_file())
            self.assertNotIn("隐藏提示", doc[0].get_text())
            self.assertIn("甲题正文", doc[0].get_text())
        doc.close()

    def test_missing_title_reports_instead_of_guessing(self) -> None:
        doc = self._document()
        with tempfile.TemporaryDirectory() as folder:
            records, warnings = export_problem_layouts(
                doc,
                boundaries=[{"slug": "missing", "title": "不存在的题"}],
                targets=[{"slug": "missing", "title": "不存在的题", "figures": []}],
                out_dir=Path(folder),
                url_prefix="/assets/demo",
            )
            self.assertEqual(records["missing"], [])
            self.assertTrue(any("没找到题目标题行" in item for item in warnings))
        doc.close()


if __name__ == "__main__":
    unittest.main()
