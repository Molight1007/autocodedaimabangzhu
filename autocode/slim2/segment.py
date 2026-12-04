"""D1 切题：模型只给行号，题面由程序从原文切片。

这是与 v1 最大的差别。v1 让模型复述题面，`10^9` 被写成 `109` 也无人察觉；
v2 的契约里没有题面字段，模型想改也没有地方写。

送模型前先删页眉/页脚/页码：这些行不属于题面，留着会跟着行号一起被切进去。
切完不直接入库：先落 `import_segments`，人工勾选确认后才写 `problems`。

实现按职责拆在 segment_core / segment_text / segment_figures / segment_import；
本模块只做统一导出，调用方仍按原路径导入。
"""

from __future__ import annotations

from .segment_core import (
    MIN_STATEMENT_CHARS,
    SNAP_WINDOW,
    _json,
    _now,
    _remap_blocks,
    _slice_statement,
    _strip_packed_samples,
    adapt_statement_keep_lines,
    attach_figures_by_page,
    clean_text,
    extract_samples,
    is_page_furniture,
    normalize_layout,
    normalize_math,
    normalize_statement,
    number_lines,
    refresh_samples,
    repair_pdf_layout,
    snap_to_headings,
    strip_page_furniture,
    strip_sample_line_numbers,
)
from .segment_figures import (
    _find_formula_bbox,
    _math_def_lines,
    _save_figures,
    attach_math_figures,
)
from .segment_import import batch_detail, confirm_import
from .segment_text import segment_text
