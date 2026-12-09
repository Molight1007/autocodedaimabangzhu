"""PDF 原版题面页面切片：按题目边界导出 SVG，供界面按原版显示。

为什么不让模型参与：题目边界已经由切题结果给出，页面坐标、公式线条和上下标都在
PDF 里，代码可以确定地读取。模型若再猜一次坐标，只会引入误差。

导出前会删除 ≤2pt 的隐形文字（试卷自带的提示注入），但保留图片、公式线条和正常文字。
SVG 使用 `text_as_path=True`：文字转成路径，不依赖观看者电脑是否装有原字体。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .pdf_layout import hidden_spans, visible_rows

#: 裁剪时上下留白（pt）。太小会贴边，太大会带入相邻题目的首行。
PAD_PT = 10.0
#: 同一页下一题标题前至少留出的空隙，避免把下一题标题的顶部裁进来。
NEXT_TITLE_GAP_PT = 2.0
#: SVG 导出失败时的位图分辨率。
FALLBACK_DPI = 200
#: 页眉页脚不参与题目范围计算；与 ingest_pdf 的清洗规则保持同一口径。
_FURNITURE_RE = re.compile(
    r"^\s*(?:第\s*\d+\s*页|共\s*\d+\s*页|CCF\s*CSP|第\s*\d+\s*次认证)"
)
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _pymupdf():
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except ImportError:  # pragma: no cover - 老版本包名
        import fitz as pymupdf  # type: ignore

        return pymupdf


def _safe_slug(value: str) -> str:
    return _SAFE_SLUG_RE.sub("-", str(value or "problem").lower()).strip("-") or "problem"


def _row_matches_title(row: Dict[str, Any], title: str, slug: str) -> bool:
    """标题行必须短，并以 `(slug)` 结尾。

    不能只按题名匹配：试卷首页有“题目名称”表格，五道题名都出现在同一页，
    实测会把五题全部定位到首页。`slug` 来自切题结果，是唯一可靠的区分依据。
    """
    text = str(row.get("text") or "").strip()
    if not text or len(text) > 80 or not slug:
        return False
    return bool(re.search(rf"[\(（]\s*{re.escape(slug)}\s*[\)）]\s*$", text, re.I))


def _page_rows(doc: Any) -> List[List[Dict[str, Any]]]:
    """每页的可见文字行，按纵向位置排序；页眉页脚不参与边界和裁剪。"""
    pages: List[List[Dict[str, Any]]] = []
    for page in doc:
        rows = []
        for row in visible_rows(page):
            if _FURNITURE_RE.match(str(row.get("text") or "")):
                continue
            item = dict(row)
            item["bbox"] = tuple(float(v) for v in row["bbox"])
            rows.append(item)
        rows.sort(key=lambda item: (item["bbox"][1], item["bbox"][0]))
        pages.append(rows)
    return pages


def _find_starts(
    pages: Sequence[Sequence[Dict[str, Any]]], boundaries: Sequence[Dict[str, Any]]
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """返回 `{slug: {page, bbox}}` 与未找到的告警。"""
    starts: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []
    for boundary in boundaries:
        slug = str(boundary.get("slug") or "")
        title = str(boundary.get("title") or "")
        found: Optional[Dict[str, Any]] = None
        for page_no, rows in enumerate(pages, start=1):
            for row in rows:
                if _row_matches_title(row, title, slug):
                    found = {"page": page_no, "bbox": row["bbox"]}
                    break
            if found:
                break
        if found:
            starts[slug] = found
        else:
            warnings.append(f"{title or slug}: PDF 中没找到题目标题行，未生成原版页面")
    return starts, warnings


def _union(boxes: Iterable[Sequence[float]]) -> Optional[Tuple[float, float, float, float]]:
    items = [tuple(float(v) for v in box) for box in boxes]
    if not items:
        return None
    return (
        min(box[0] for box in items),
        min(box[1] for box in items),
        max(box[2] for box in items),
        max(box[3] for box in items),
    )


def _figure_boxes(figures: Sequence[Dict[str, Any]], page_no: int) -> List[Sequence[float]]:
    boxes = []
    for figure in figures:
        if int(figure.get("page") or 0) != page_no:
            continue
        box = figure.get("bbox") or []
        if len(box) == 4:
            boxes.append(tuple(float(v) for v in box))
    return boxes


def _crop_rects(
    doc: Any,
    pages: Sequence[Sequence[Dict[str, Any]]],
    starts: Dict[str, Dict[str, Any]],
    slug: str,
    figures: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """一道题在每页的裁剪范围：横向整页，纵向只取本题。"""
    pymupdf = _pymupdf()
    start = starts.get(slug)
    if not start:
        return []
    ordered = sorted(starts.values(), key=lambda item: (item["page"], item["bbox"][1]))
    position = ordered.index(start)
    following = ordered[position + 1] if position + 1 < len(ordered) else None
    last_page = int(following["page"]) if following else int(doc.page_count)
    slices: List[Dict[str, Any]] = []

    for page_no in range(int(start["page"]), last_page + 1):
        page = doc.load_page(page_no - 1)
        page_rect = page.rect
        lower = float(start["bbox"][1]) if page_no == int(start["page"]) else float(page_rect.y0)
        upper = float(page_rect.y1)
        if following and page_no == int(following["page"]):
            upper = float(following["bbox"][1])
        boxes: List[Sequence[float]] = []
        for row in pages[page_no - 1]:
            center = (row["bbox"][1] + row["bbox"][3]) / 2
            if lower <= center < upper:
                boxes.append(row["bbox"])
        for box in _figure_boxes(figures, page_no):
            center = (box[1] + box[3]) / 2
            if lower <= center < upper:
                boxes.append(box)
        content = _union(boxes)
        if content is None:
            continue
        top = max(float(page_rect.y0), content[1] - PAD_PT)
        bottom = min(float(page_rect.y1), content[3] + PAD_PT)
        if following and page_no == int(following["page"]):
            bottom = min(bottom, float(following["bbox"][1]) - NEXT_TITLE_GAP_PT)
        if bottom - top < 20:
            continue
        rect = pymupdf.Rect(float(page_rect.x0), top, float(page_rect.x1), bottom)
        slices.append({"page": page_no, "bbox": [round(v, 2) for v in rect]})
    return slices


def _remove_hidden_text(doc: Any, page_no: int) -> bool:
    """只删除隐形文字，不碰图片和矢量线条；返回该页是否处理过。"""
    pymupdf = _pymupdf()
    page = doc.load_page(page_no - 1)
    spans = hidden_spans(page)
    if not spans:
        return False
    for span in spans:
        page.add_redact_annot(pymupdf.Rect(span["bbox"]), fill=False)
    page.apply_redactions(images=0, graphics=0, text=0)
    doc.reload_page(page)
    return True


def _write_slice(doc: Any, page_no: int, bbox: Sequence[float], stem: Path) -> Tuple[Path, str]:
    """优先写 SVG；失败时写 PNG。两种格式的裁剪范围完全相同。"""
    pymupdf = _pymupdf()
    page = doc.load_page(page_no - 1)
    rect = pymupdf.Rect(*bbox)
    original = pymupdf.Rect(page.cropbox)
    changed = False
    try:
        page.set_cropbox(rect)
        changed = True
        svg = page.get_svg_image(text_as_path=True)
        target = stem.with_suffix(".svg")
        target.write_text(svg, encoding="utf-8")
        return target, "svg"
    except Exception:  # noqa: BLE001 - SVG 失败不应让整题没有原版显示
        if changed:
            page.set_cropbox(original)
            changed = False
        pix = page.get_pixmap(clip=rect, dpi=FALLBACK_DPI, alpha=False)
        target = stem.with_suffix(".png")
        target.write_bytes(pix.tobytes("png"))
        return target, "png"
    finally:
        if changed:
            page.set_cropbox(original)


def export_problem_layouts(
    doc: Any,
    *,
    boundaries: Sequence[Dict[str, Any]],
    targets: Sequence[Dict[str, Any]],
    out_dir: Path | str,
    url_prefix: str,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[str]]:
    """导出目标题目的原版页面，返回 `{slug: [切片]}` 与告警。

    `boundaries` 要包含整卷所有题目（即使某题因缺样例未入库），这样未入库题仍能
    作为下一道题的结束边界；`targets` 只包含需要生成文件的题。
    """
    pages = _page_rows(doc)
    starts, warnings = _find_starts(pages, boundaries)
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    records: Dict[str, List[Dict[str, Any]]] = {}
    cleaned: set = set()

    for target in targets:
        slug = str(target.get("slug") or "")
        figures = list(target.get("figures") or [])
        slices = _crop_rects(doc, pages, starts, slug, figures)
        if not slices:
            records[slug] = []
            continue
        items: List[Dict[str, Any]] = []
        for ordinal, item in enumerate(slices, start=1):
            page_no = int(item["page"])
            if page_no not in cleaned:
                _remove_hidden_text(doc, page_no)
                cleaned.add(page_no)
            stem = target_dir / f"{_safe_slug(slug)}-p{page_no}"
            path, fmt = _write_slice(doc, page_no, item["bbox"], stem)
            box = item["bbox"]
            items.append({
                "ordinal": ordinal,
                "page": page_no,
                "bbox": box,
                "path": f"{url_prefix.rstrip('/')}/layout/{path.name}",
                "format": fmt,
                "width": round(box[2] - box[0], 2),
                "height": round(box[3] - box[1], 2),
            })
        records[slug] = items
    return records, warnings
