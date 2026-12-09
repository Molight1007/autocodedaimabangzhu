"""给库里已有题目补 PDF 原版页面，不重新切题、不调用 LLM。

现有库只保存了题面文本，没有保存每道题在 PDF 里的起止位置。这里按题目标题行
定位，下一题的标题行就是上一题的结束边界；定位不到时保留原状并报告，不猜。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from .ingest_csp import upsert_layouts
from .pdf_layout_assets import export_problem_layouts


def _pymupdf():
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except ImportError:  # pragma: no cover - 老版本包名
        import fitz as pymupdf  # type: ignore

        return pymupdf


def _figures(db: Any, problem_id: int) -> List[Dict[str, Any]]:
    rows = db.query_all(
        "SELECT page, bbox_json FROM problem_figures WHERE problem_id=? ORDER BY ordinal, id",
        (problem_id,),
    )
    figures: List[Dict[str, Any]] = []
    for row in rows:
        try:
            bbox = json.loads(row["bbox_json"] or "[]")
        except (TypeError, ValueError):
            bbox = []
        figures.append({"page": int(row["page"] or 1), "bbox": bbox})
    return figures


def backfill_layouts(
    db: Any,
    pdf_path: Path | str,
    *,
    source_prefix: str,
    assets_root: Path | str,
) -> Dict[str, Any]:
    """为 `source_id` 以 `source_prefix-` 开头的题目生成原版页面切片。"""
    prefix = str(source_prefix).strip()
    rows = db.query_all(
        "SELECT id, title, source_id FROM problems WHERE source_id LIKE ? ORDER BY id",
        (f"{prefix}-%",),
    )
    if not rows:
        return {"problems": 0, "layouts": 0, "warnings": [f"库里没有 {prefix}-* 的题目"]}

    targets: List[Dict[str, Any]] = []
    for row in rows:
        source_id = str(row["source_id"] or "")
        targets.append({
            "problem_id": int(row["id"]),
            "slug": source_id[len(prefix) + 1:],
            "title": str(row["title"] or ""),
            "figures": _figures(db, int(row["id"])),
        })

    pymupdf = _pymupdf()
    out_dir = Path(assets_root) / prefix / "layout"
    with pymupdf.open(str(pdf_path)) as doc:
        records, warnings = export_problem_layouts(
            doc,
            boundaries=[{"slug": item["slug"], "title": item["title"]} for item in targets],
            targets=targets,
            out_dir=out_dir,
            url_prefix=f"/assets/{prefix}",
        )

    total = 0
    for target in targets:
        slices = records.get(target["slug"], [])
        if not slices:
            continue
        total += upsert_layouts(db, target["problem_id"], slices)
    return {"problems": len(rows), "layouts": total, "warnings": warnings}
