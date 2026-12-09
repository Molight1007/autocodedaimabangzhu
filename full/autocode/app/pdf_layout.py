"""PDF 版面规整：把「人能看见、文字看不见」的东西还原成可读文本。

从 `ingest_pdf.py` 拆出（那个文件受 R4「≤800 行」门禁约束）。这里只做几何判定，
不猜语义：

- 字号 ≤2pt 的隐形文字（整卷自带的提示注入）→ 调用方丢弃并记告警；
- 小字号上下标 → `^{..}` / `_{..}`；
- 着重号被抽成句点 → 删点（只删"点后紧跟汉字"的）；
- 分子/分母两行 + 矢量横线 → 拼回 `A/B`。

为什么要用矢量横线：PDF 里的分式横线是画出来的线段，不是文字。只靠纵向距离判定
会把矩阵的数字列、求和下标误判成分式（实测 CSP33 第 8 页、CSP40 第 16 页都踩过）。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence

# ── 版面规整 ────────────────────────────────────────────────────────────────
# 直接取 PDF 文本会有三类"人能看见、文字看不见"的东西：
#   1. 字号小的上下标被摊平成普通字符（10⁹ → "109"、f(i-1) → "fi−1"）；
#   2. 着重号（字下小圆点）被抽成句点（完美的 → ".完.美.的"）；
#   3. 隐形文字：纸面不可见，却是冲着模型写的提示注入（实测 CSP40）。同一段提示在
#      续页上还会以 2.99pt 再写一遍，所以阈值取 4pt——正文最小实际字号是 5.98pt
#      （CSP32 的次下标），4pt 以下没有任何合法内容。
# 三者都用几何信息判定，不靠猜：
HIDDEN_SIZE_MAX = 4.0       # ≤4pt 视为隐形文字，直接丢弃
_SMALL_RATIO = 0.90          # 小于行内主字号的这个比例才算上/下标候选
_SUP_DY = -1.5               # 底边比基线高出这么多（pt）算上标
_SUB_DY = -0.5               # 底边不低于基线这么多就算下标（PDF 里通常低 0.9pt）
_EMPHASIS_DOT_RE = re.compile(r"\.(?=[\u4e00-\u9fff])")


def hidden_spans(page: Any) -> List[Dict[str, Any]]:
    """页面上 ≤2pt 的文字片段（含坐标），供导出原版页面前精确删除。"""
    spans: List[Dict[str, Any]] = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            for span in line["spans"]:
                if span["size"] <= HIDDEN_SIZE_MAX and str(span["text"]).strip():
                    spans.append(span)
    return spans


def hidden_texts(page: Any) -> List[str]:
    """页面上 ≤2pt 的隐形文字（按行拼接），用于导入告警。"""
    runs: List[str] = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            text = "".join(s["text"] for s in line["spans"] if s["size"] <= HIDDEN_SIZE_MAX)
            if text.strip():
                runs.append(text.strip())
    return runs


def _row_text(line: Dict[str, Any]) -> str:
    """一行文字的可读化：上标写 ^{..}、下标写 _{..}、去掉着重号抽出的句点。"""
    spans = [s for s in line["spans"] if s["size"] > HIDDEN_SIZE_MAX]
    if not spans:
        return ""
    main = max(s["size"] for s in spans)
    # 基线取“正文片段底边”的中位数，不能取最大值：着重号被抽成 12pt 的句点后，
    # 它的底边比正文低 4pt，取最大值会把整行基线下压，真下标（低 1.8pt）就被误判成上标
    # （实测 CSP40「非空不可重」那一行的 S_i 变成了 S^{i}）。
    bottoms = sorted(s["bbox"][3] for s in spans if s["size"] >= main * 0.95)
    baseline = bottoms[len(bottoms) // 2] if bottoms else 0.0
    parts: List[str] = []
    run: List[str] = []
    marker = ""

    def flush() -> None:
        nonlocal run, marker
        if run:
            parts.append(f"{marker}{{{''.join(run)}}}" if marker else "".join(run))
            run = []
        marker = ""

    for span in spans:
        text = span["text"]
        small = span["size"] < main * _SMALL_RATIO
        delta = span["bbox"][3] - baseline
        kind = "^" if small and delta <= _SUP_DY else "_" if small and delta >= _SUB_DY else ""
        if kind and not text.strip():
            continue  # 上下标里的空白不写进花括号
        if kind and kind == marker:
            run.append(text)
            continue
        flush()
        if kind:
            marker = kind
            run.append(text)
        else:
            parts.append(text)
    flush()
    return _EMPHASIS_DOT_RE.sub("", "".join(parts))


# ── 分式还原 ────────────────────────────────────────────────────────────────
# PDF 用"分子一行、分母一行"排版分式，直接取文本会得到两行，模型会把
# `A/B = B/C` 读成 `A`、`B = B`、`C` 三条互不相干的语句（实测 CSP40 的
# C 形阵就是这样，参考解因此一直过不了样例）。分式横线在 PDF 里是矢量线，
# 用它可以确定地认出分子/分母，再把它们拼回 `A/B`。
_FRAC_SIZE_MAX = 10.6
_FRAC_CHARS_MAX = 8
_FRAC_DY = (0.62, 1.22)      # 上下两片段中心距 / 字号
_FRAC_X_COVER = 0.72         # 水平重叠占较窄片段的比
_LINE_MERGE_PT = 6.0         # 同一视觉行允许的纵向抖动
_LIST_MARKER_RE = re.compile(r"^\d{1,2}[.、)．]$")


def _span_y(span: Dict[str, Any]) -> float:
    return (span["bbox"][1] + span["bbox"][3]) / 2


def _x_cover(a: Sequence[float], b: Sequence[float]) -> float:
    left, right = max(a[0], b[0]), min(a[2], b[2])
    if right <= left:
        return 0.0
    narrow = min(a[2] - a[0], b[2] - b[0]) or 1e-6
    return (right - left) / narrow


def _inline_bars(page: Any) -> List[tuple]:
    """页面上的水平矢量线段 (x0, y, x1)：分式横线、表格框线都在其中。"""
    bars: List[tuple] = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] != "l":
                continue
            start, end = item[1], item[2]
            if abs(start.y - end.y) <= 0.8 and abs(start.x - end.x) >= 2.0:
                bars.append((min(start.x, end.x), start.y, max(start.x, end.x)))
    return bars


def _has_fraction_bar(top: Dict[str, Any], bottom: Dict[str, Any], bars: List[tuple]) -> bool:
    """分子下沿与分母上沿之间是否真有一条横线，且横线覆盖两者。"""
    for x0, y, x1 in bars:
        if not (top["bbox"][3] - 2.0 <= y <= bottom["bbox"][1] + 2.0):
            continue
        covered = True
        for box in (top["bbox"], bottom["bbox"]):
            width = box[2] - box[0]
            if width <= 0 or (min(box[2], x1) - max(box[0], x0)) / width < 0.8:
                covered = False
                break
        if covered:
            return True
    return False


def _text_rows(page: Any) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for block in page.get_text("dict")["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            spans = [
                s for s in line["spans"]
                if s["text"].strip() and s["size"] > HIDDEN_SIZE_MAX
            ]
            if not spans:
                continue
            text = _row_text(line).rstrip()
            if not text.strip():
                continue
            rows.append({
                "spans": spans,
                "text": text,
                "y": (line["bbox"][1] + line["bbox"][3]) / 2,
                "bbox": (
                    min(s["bbox"][0] for s in spans),
                    min(s["bbox"][1] for s in spans),
                    max(s["bbox"][2] for s in spans),
                    max(s["bbox"][3] for s in spans),
                ),
            })
    return rows


def visible_rows(page: Any) -> List[Dict[str, Any]]:
    """公开给版面导出使用：每行的可读文字与 PDF 坐标。"""
    return _text_rows(page)


def _fraction_pairs(rows: Sequence[Dict[str, Any]], bars: List[tuple]) -> List[tuple]:
    """找出 (上行, 上片段号, 下行, 下片段号)；一个片段只能属于一个分式。"""
    flat = [(ri, si, span) for ri, row in enumerate(rows) for si, span in enumerate(row["spans"])]
    pairs: List[tuple] = []
    used: set = set()
    for index, (ri, si, top) in enumerate(flat):
        if (ri, si) in used or top["size"] > _FRAC_SIZE_MAX:
            continue
        if len(top["text"].strip()) > _FRAC_CHARS_MAX:
            continue
        for rj, sj, bottom in flat[index + 1:]:
            if (rj, sj) in used or bottom["size"] > _FRAC_SIZE_MAX:
                continue
            if len(bottom["text"].strip()) > _FRAC_CHARS_MAX:
                continue
            size = max(top["size"], bottom["size"], 1.0)
            if not (_FRAC_DY[0] * size < _span_y(bottom) - _span_y(top) < _FRAC_DY[1] * size):
                continue
            if _x_cover(top["bbox"], bottom["bbox"]) < _FRAC_X_COVER:
                continue
            if not _has_fraction_bar(top, bottom, bars):
                continue
            pairs.append((ri, si, rj, sj))
            used.update({(ri, si), (rj, sj)})
            break
    return pairs


def page_text(page: Any) -> str:
    """按视觉行输出一页文字；分式还原成 `分子/分母`，上下标与着重号一并规整。"""
    try:
        rows = _text_rows(page)
        pairs = _fraction_pairs(rows, _inline_bars(page))
    except Exception:  # noqa: BLE001 - 结构异常时退回原生抽取，宁可乱也不能丢内容
        return page.get_text()
    if not rows:
        return page.get_text()
    if not pairs:
        return "\n".join(row["text"] for row in rows) + "\n"

    fraction = {
        (ri, si): f"{rows[ri]['spans'][si]['text'].strip()}/"
                  f"{rows[rj]['spans'][sj]['text'].strip()}"
        for ri, si, rj, sj in pairs
    }
    taken = {(ri, si) for ri, si, _, _ in pairs} | {(rj, sj) for _, _, rj, sj in pairs}
    touched = {ri for ri, _, _, _ in pairs} | {rj for _, _, rj, _ in pairs}

    # 分式的分子/分母常被拆成相邻的两三行，按纵向抖动聚成一行再按 x 重排
    clusters: List[List[int]] = []
    for ri in sorted(touched):
        if clusters and rows[ri]["y"] - rows[clusters[-1][-1]]["y"] <= _LINE_MERGE_PT:
            clusters[-1].append(ri)
        else:
            clusters.append([ri])

    claimed = {ri for cluster in clusters for ri in cluster}

    def _pull(cluster: List[int], index: int) -> bool:
        """把同一视觉行的序号行（如 `2.`）并进来；只认序号，避免吞掉表格列。"""
        if index < 0 or index >= len(rows) or index in claimed:
            return False
        low = min(rows[r]["y"] for r in cluster)
        high = max(rows[r]["y"] for r in cluster)
        if not (low - _LINE_MERGE_PT <= rows[index]["y"] <= high + _LINE_MERGE_PT):
            return False
        return bool(_LIST_MARKER_RE.match(rows[index]["text"].strip()))

    for cluster in clusters:
        while _pull(cluster, cluster[0] - 1):
            cluster.insert(0, cluster[0] - 1)
            claimed.add(cluster[0])
        while _pull(cluster, cluster[-1] + 1):
            cluster.append(cluster[-1] + 1)
            claimed.add(cluster[-1])

    merged: Dict[int, str] = {}
    for cluster in clusters:
        tokens: List[tuple] = []
        for ri in cluster:
            for si, span in enumerate(rows[ri]["spans"]):
                if (ri, si) in fraction:
                    tokens.append((span["bbox"][0], span["bbox"][2], fraction[(ri, si)]))
                elif (ri, si) not in taken:
                    tokens.append((span["bbox"][0], span["bbox"][2], span["text"].rstrip()))
        tokens.sort(key=lambda item: item[0])
        line = ""
        right = 0.0
        for x, x_end, text in tokens:
            if not line:
                line = text
            else:
                gap = x - right
                need_space = gap > 2.0 and not (
                    "\u4e00" <= line[-1] <= "\u9fff" or (text and "\u4e00" <= text[0] <= "\u9fff")
                )
                line += (" " if need_space else "") + text
            right = x_end
        merged[cluster[0]] = line.strip()

    out: List[str] = []
    for ri, row in enumerate(rows):
        if ri in merged:
            if merged[ri]:
                out.append(merged[ri])
        elif ri not in touched:
            out.append(row["text"])
    # pyMuPDF 的 get_text() 每页结尾带一个换行；这里保持一致，免得页边界多/少一行
    return "\n".join(out) + ("\n" if out else "")

