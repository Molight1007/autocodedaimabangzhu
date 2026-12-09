"""把题面插图里的文字按**版面坐标**重建成矩阵。

为什么需要这个文件：PDF 正文抽取按"行"拼接，图里的标签一旦散落在不同 block，
顺序就全乱。实测题「数字变换」：图里写着 `a b c` 与 `b / c⊕f(b,k) / a⊕f(c,k)`，
抽成文本后变成一串无位置关系的标签，模型只能靠猜，把位映射猜错，样例永远算不对。

这里不改任何字，只保留"谁在哪"：
- 按图块 bbox 取回落在里面的文字片段；
- 按纵坐标聚成视觉行（容忍 `y_tol`）；
- 行内按横坐标排序，输出时**带上原始 x 坐标**。

带坐标的好处：模型能直接看出 `a(x=195)` 与 `b(x=196)` 是同一列，从而确定
"输入的哪一组对应输出的哪一组"。不做列聚类、不做压缩，避免再次丢信息。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Sequence, Tuple

#: 同一视觉行允许的纵向抖动（pt）。公式上下标与主行差 2~3pt。
Y_TOL = 3.0
#: 片段落在图块内多少才算"属于这张图"（按面积比）。
COVER_MIN = 0.5
#: 图块外扩（pt）。PDF 图块 bbox 会切掉贴边的标注——实测题「数字变换」的
#: "高位"标在 x=183.6，而记录框从 191.1 开始，不外扩就丢了这个词。
PAD = 12.0
#: 行内相邻片段合并的间隙上限（pt）。`c` / `⊕` / `f(b, k)` 在 PDF 里是多个
#: span，间距 0~3pt；不合并会输出成一串碎片，读不出是一个公式。
JOIN_GAP = 3.5


def _covered(bbox: Sequence[float], boxes: Sequence[Sequence[float]]) -> float:
    """片段被图块并集覆盖的最大比例（0~1）。"""
    x0, y0, x1, y1 = (float(v) for v in bbox[:4])
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if area <= 0:
        return 0.0
    best = 0.0
    for box in boxes:
        bx0, by0, bx1, by1 = (float(v) for v in box[:4])
        ix = max(0.0, min(x1, bx1) - max(x0, bx0))
        iy = max(0.0, min(y1, by1) - max(y0, by0))
        best = max(best, (ix * iy) / area)
    return best


def _spans(page: Any, boxes: Sequence[Sequence[float]]) -> List[Dict[str, Any]]:
    picked: List[Dict[str, Any]] = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            for span in line["spans"]:
                text = str(span.get("text") or "").strip()
                if not text:
                    continue
                if _covered(span["bbox"], boxes) >= COVER_MIN:
                    picked.append(span)
    return picked


def _pad(boxes: Sequence[Sequence[float]], pad: float) -> List[Tuple[float, float, float, float]]:
    out: List[Tuple[float, float, float, float]] = []
    for box in boxes:
        x0, y0, x1, y1 = (float(v) for v in box[:4])
        out.append((x0 - pad, y0 - pad, x1 + pad, y1 + pad))
    return out


def _join(row: Sequence[Dict[str, Any]], gap: float = JOIN_GAP) -> List[Dict[str, Any]]:
    """把行内紧邻的片段拼成一个 cell（`c` / `⊕` / `f(b, k)` → `c⊕f(b, k)`）。

    只按**几何间隙**拼，不看语义：间隙大于 `gap` 说明是两列，不拼。
    """
    cells: List[Dict[str, Any]] = []
    for span in row:
        text = str(span["text"]).strip()
        if cells and float(span["bbox"][0]) - float(cells[-1]["x1"]) <= gap:
            cells[-1]["text"] += text
            cells[-1]["x1"] = float(span["bbox"][2])
            continue
        cells.append({"x": round(float(span["bbox"][0]), 1), "x1": float(span["bbox"][2]), "text": text})
    return cells


def _group_rows(spans: Sequence[Dict[str, Any]], y_tol: float = Y_TOL) -> List[List[Dict[str, Any]]]:
    """按纵坐标中心聚行；行内按 x0 升序。"""
    ordered = sorted(spans, key=lambda s: ((s["bbox"][1] + s["bbox"][3]) / 2, s["bbox"][0]))
    rows: List[List[Dict[str, Any]]] = []
    for span in ordered:
        center = (span["bbox"][1] + span["bbox"][3]) / 2
        if rows:
            prev = rows[-1]
            prev_center = sum((s["bbox"][1] + s["bbox"][3]) / 2 for s in prev) / len(prev)
            if abs(center - prev_center) <= y_tol:
                prev.append(span)
                continue
        rows.append([span])
    for row in rows:
        row.sort(key=lambda s: s["bbox"][0])
    return rows


def figure_lines(
    page: Any, boxes: Sequence[Sequence[float]], *, pad: float = PAD
) -> List[Dict[str, Any]]:
    """某一页、若干图块内的文字，按视觉行返回。

    返回 `[{"y": 310.1, "cells": [{"x": 195.0, "text": "a"}, ...]}, ...]`。
    无文字时返回空列表（纯图/纯装饰）。
    """
    if not boxes:
        return []
    rows = _group_rows(_spans(page, _pad(boxes, pad)))
    lines: List[Dict[str, Any]] = []
    for row in rows:
        cells = _join(row)
        if not cells:
            continue
        lines.append({
            "y": round(sum((s["bbox"][1] + s["bbox"][3]) / 2 for s in row) / len(row), 1),
            "cells": [{"x": c["x"], "text": c["text"]} for c in cells],
        })
    return lines


def render_lines(lines: Iterable[Dict[str, Any]]) -> str:
    """把 `figure_lines` 的结果写成一眼能看出对齐关系的文本。

    格式：`R{行号} y={纵坐标}: [x=横坐标] 文字 | [x=...] 文字`
    例：`R2 y=310.1: [195.0] a | [262.0] b | [330.0] c`
    """
    out: List[str] = []
    for index, line in enumerate(lines, start=1):
        cells = " | ".join(f"[{cell['x']}] {cell['text']}" for cell in line["cells"])
        out.append(f"R{index} y={line['y']}: {cells}")
    return "\n".join(out)


def page_boxes(figures: Sequence[Dict[str, Any]], page_no: int) -> List[Tuple[float, float, float, float]]:
    """某页上所有图块的 bbox（同一个图被 PDF 切成上下两块时，取并集由调用方负责）。"""
    boxes: List[Tuple[float, float, float, float]] = []
    for fig in figures:
        if int(fig.get("page") or 0) != int(page_no):
            continue
        raw = fig.get("bbox_json")
        if isinstance(raw, str):
            import json

            try:
                raw = json.loads(raw)
            except Exception:  # noqa: BLE001 - 坐标坏了就当没有图
                continue
        if isinstance(raw, (list, tuple)) and len(raw) >= 4:
            boxes.append(tuple(float(v) for v in raw[:4]))  # type: ignore[arg-type]
    return boxes
