"""D1 切题：PDF 插图裁切与定义式公式原图化。"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import config
from .segment_core import _json, _now

def _save_figures(
    db: Any, problem_id: int, figures: Sequence[Dict[str, Any]], pdf_key: str
) -> int:
    """按已算好的 bbox 从缓存 PDF 裁剪落盘，并写 `problem_figures`。

    图在切题时只拿到坐标（很小），到这一步才真正裁图：用户没勾选的题不裁，
    磁盘上不会留一堆没人引用的 PNG。
    """
    if not figures or not pdf_key:
        return 0
    cache = config.DATA_DIR / "pdf_cache" / f"{pdf_key}.pdf"
    if not cache.is_file():
        return 0
    try:
        import pymupdf  # type: ignore
    except ImportError:
        return 0
    from ..app.pdf_figures import FigureBlock, crop_figure_png

    out_dir = config.DATA_DIR / "assets" / f"problem_{problem_id}"
    saved = 0
    try:
        with pymupdf.open(str(cache)) as doc:
            out_dir.mkdir(parents=True, exist_ok=True)
            with db.transaction() as conn:
                conn.execute("DELETE FROM problem_figures WHERE problem_id=?", (int(problem_id),))
                for ordinal, figure in enumerate(figures, start=1):
                    bbox = figure.get("bbox") or []
                    if len(bbox) != 4:
                        continue
                    block = FigureBlock(
                        id=str(figure.get("id") or f"fig_{ordinal}"),
                        page=int(figure.get("page") or 1),
                        bbox=tuple(float(value) for value in bbox),
                        kind="",
                        width=float(figure.get("width") or 0),
                        height=float(figure.get("height") or 0),
                    )
                    data = crop_figure_png(doc, block)
                    (out_dir / f"{block.id}.png").write_bytes(data)
                    conn.execute(
                        "INSERT INTO problem_figures(problem_id, label, page, bbox_json, path,"
                        " width, height, after_line, ordinal, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            int(problem_id),
                            block.id,
                            block.page,
                            _json([float(value) for value in bbox]),
                            f"/assets/problem_{problem_id}/{block.id}.png",
                            block.width,
                            block.height,
                            int(figure.get("after_line") or 1),
                            ordinal,
                            _now(),
                        ),
                    )
                    saved += 1
    except Exception:  # noqa: BLE001 - 裁图失败不该让整题入库失败
        return saved
    return saved


#: 定义式显示公式：行以「lhs = 大运算符」开头（f(S) = ⊕ᵢ∈S aᵢ）。
#: 这类公式竖排转出来的单行文本（⊕ᵢ∈S aᵢ）语义对但排版不是原文，
#: 学生看得别扭——从缓存 PDF 裁原图，前端在该行位置用图替换文字。
_MATH_DEF_RE = re.compile(r"^\s*([^\s，。；、]{1,15}?)\s*=\s*([⊕∑∏∫⊗])")


def _math_def_lines(statement: str) -> List[Tuple[int, str, str]]:
    """题面里的定义式公式 → [(行号, lhs, 大运算符)]。"""
    out: List[Tuple[int, str, str]] = []
    for no, line in enumerate(str(statement).split("\n"), start=1):
        match = _MATH_DEF_RE.match(line)
        if match:
            out.append((no, match.group(1).strip(), match.group(2)))
    return out


def _find_formula_bbox(doc: Any, lhs: str) -> Optional[Tuple[int, Tuple[float, float, float, float]]]:
    """在 PDF 文本层定位 `lhs =` 锚点行，把右侧相邻的小字行（大运算符与上下限）并进 bbox。

    只收锚点右侧、纵向 ±2.2 倍行高内的短行：竖排公式的 ⊕、i∈S、aᵢ 都符合；
    正文段落行（起点在左版心、或宽度超 120pt）一律排除。
    """
    try:
        import pymupdf  # type: ignore
    except ImportError:
        return None
    key = (lhs + "=").replace(" ", "")
    for page_index in range(int(doc.page_count)):
        page = doc.load_page(page_index)
        try:
            data = page.get_text("dict")
        except Exception:  # noqa: BLE001
            continue
        lines: List[Tuple[Any, str]] = []
        for block in data.get("blocks", []):
            if int(block.get("type", -1)) != 0:
                continue
            for line in block.get("lines", []):
                text = "".join(str(sp.get("text") or "") for sp in line.get("spans", []))
                if text.strip():
                    lines.append((pymupdf.Rect(line["bbox"]), text))
        for anchor, text in lines:
            if text.replace(" ", "") != key:
                continue
            height = float(anchor.y1) - float(anchor.y0)
            top = float(anchor.y0) - 2.2 * height
            bottom = float(anchor.y1) + 2.2 * height
            # 右侧候选按 x0 排序，只收与前一部件横向间隙 ≤3 倍行高的短行——
            # 竖排公式的 ⊕、i∈S、aᵢ 贴着锚点，同排的后续正文隔着大空隙
            candidates: List[Tuple[Any, float]] = []
            for rect, other in lines:
                if rect is anchor or float(rect.width) > 120.0:
                    continue
                if float(rect.x0) < float(anchor.x1) - 3.0:
                    continue
                if float(rect.y1) < top or float(rect.y0) > bottom:
                    continue
                candidates.append((rect, float(rect.x0)))
            candidates.sort(key=lambda item: item[1])
            members = [anchor]
            cursor_x = float(anchor.x1)
            for rect, _x0 in candidates:
                if float(rect.x0) - cursor_x > 3.0 * height:
                    break
                members.append(rect)
                cursor_x = max(cursor_x, float(rect.x1))
                if len(members) >= 10:
                    break
            merged = members[0]
            for rect in members[1:]:
                merged = merged | rect
            return page_index + 1, (
                float(merged.x0),
                float(merged.y0),
                float(merged.x1),
                float(merged.y1),
            )
    return None


def attach_math_figures(db: Any, problem_id: int, pdf_key: str, statement: str) -> int:
    """定义式公式从缓存 PDF 裁原图作插图，label 为 `math_<行号>`。

    前端见到 `math_` 前缀的图会把对应行文字替换成图（而不是追加显示），
    题面行数不变，layout 分块与既有插图定位不受影响。
    """
    if not pdf_key:
        return 0
    cache = config.DATA_DIR / "pdf_cache" / f"{pdf_key}.pdf"
    if not cache.is_file():
        return 0
    targets = _math_def_lines(statement)
    if not targets:
        return 0
    try:
        import pymupdf  # type: ignore
    except ImportError:
        return 0
    from ..app.pdf_figures import FigureBlock, crop_figure_png

    out_dir = config.DATA_DIR / "assets" / f"problem_{problem_id}"
    saved = 0
    try:
        with pymupdf.open(str(cache)) as doc:
            for line_no, lhs, _op in targets:
                found = _find_formula_bbox(doc, lhs)
                if not found:
                    continue
                page, bbox = found
                out_dir.mkdir(parents=True, exist_ok=True)
                fig_id = f"math_{line_no}"
                block = FigureBlock(
                    id=fig_id,
                    page=page,
                    bbox=bbox,
                    kind="math",
                    width=bbox[2] - bbox[0],
                    height=bbox[3] - bbox[1],
                )
                data = crop_figure_png(doc, block, dpi=220, pad=4.0)
                (out_dir / f"{fig_id}.png").write_bytes(data)
                with db.transaction() as conn:
                    conn.execute(
                        "DELETE FROM problem_figures WHERE problem_id=? AND label=?",
                        (int(problem_id), fig_id),
                    )
                    conn.execute(
                        "INSERT INTO problem_figures(problem_id, label, page, bbox_json, path,"
                        " width, height, after_line, ordinal, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            int(problem_id),
                            fig_id,
                            page,
                            _json([round(float(v), 1) for v in bbox]),
                            f"/assets/problem_{problem_id}/{fig_id}.png",
                            block.width,
                            block.height,
                            int(line_no),
                            900 + int(line_no),
                            _now(),
                        ),
                    )
                saved += 1
    except Exception:  # noqa: BLE001 - 公式截图失败不该让整题入库失败
        return saved
    return saved
