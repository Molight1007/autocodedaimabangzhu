"""样例块「行号独立成行」剥离（2026-12-09，CSP 官方题面实测）。

从 ingest_csp 拆出（R4 门禁：单文件 ≤800 行）。PDF 抽出的样例框除了
「行号与内容同行」（layout_repair.strip_line_numbers 已处理）外，还有行号
**独立成行**与数据行交错的形态：
    【样例1 输入】
    1
    10 5
    2
    1 3 5 3 1
行号是样例框左侧的灰色小数字，抽文本时变成独立文本行。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

# PDF 抽出的样例框除了「行号与内容同行」（strip_line_numbers 已处理）外，还有
# 行号**独立成行**与数据行交错的形态：
#     【样例1 输入】
#     1
#     10 5
#     2
#     1 3 5 3 1
# 行号是样例框左侧的灰色小数字，抽文本时变成独立文本行。判定与剥离规则：
#   * 只处理「样例/示例 × 输入/输出」括号标记围起来的数据块，正文绝不碰
#     （题目描述里的编号列表「1. 2. 3.」在括号标题之外，天然不受影响）；
#   * 块内非空行必须是：行号 1..k 独立成行依次出现，每个行号之后至少一行内容，
#     首个行号之前没有内容，最后一个行号之后有内容（孤立的 1..k 更像真数据）；
#   * 文档级确认：存在 k≥2 的强信号块，且强信号数 ≥ 矛盾块数（≥3 行但不匹配的
#     输入/输出块）→ 确认全卷样例框带行号；或所有数据块（≥2 行）全是 k=1 形态
#     且块数 ≥2（如「输入仅一行」的题，每块都是 行号1+单行数据）；
#   * 只有 k≥2 的块，或确认后的 k=1 块才剥；不匹配的块原样保留——
#     输入数据本身就可能以独立数字开头，绝不「看起来像就剥」。

_BRACKET_TITLE_RE = re.compile(r"^\s*[【\[（(]([^】\]）)]{1,24})[】\]）)]\s*$")
_DATA_BLOCK_RE = re.compile(r"样例|示例|sample", re.I)


def _match_interleaved(sub: Sequence[str]) -> Optional[Tuple[int, List[int]]]:
    """块内行号独立成行判定：返回 (k, 待删局部下标)；不匹配返回 None。"""
    nonempty = [i for i, ln in enumerate(sub) if ln.strip()]
    if len(nonempty) < 2:
        return None
    if sub[nonempty[0]].strip() != "1":
        return None
    drop = [nonempty[0]]
    expect = 2
    k = 1
    content_since = False
    for i in nonempty[1:]:
        token = sub[i].strip()
        if token == str(expect) and len(token) <= 3:
            if not content_since:
                return None  # 两个行号紧挨着（中间无内容）：不是行号模式
            drop.append(i)
            k = expect
            expect += 1
            content_since = False
        else:
            content_since = True
    if not content_since:
        return None  # 最后一个行号之后没有内容
    return k, drop


def strip_sample_block_numbers(
    lines: Sequence[str],
) -> Tuple[List[str], Dict[int, int]]:
    """剥掉样例数据块里「独立成行」的 PDF 行号。

    返回 (清洗后的行, line_map)。line_map 是所有保留行的旧块内 1 基行号 → 新 1 基
    行号，供插图 after_line 重定位；无剥除时 line_map 为空。
    """
    lines = list(lines)
    blocks: List[Tuple[int, int]] = []  # (数据起始下标, 结束下标-不含)
    i = 0
    while i < len(lines):
        m = _BRACKET_TITLE_RE.match(lines[i])
        if (
            m
            and _DATA_BLOCK_RE.search(m.group(1))
            and re.search(r"输入|输出|input|output", m.group(1), re.I)
        ):
            j = i + 1
            while j < len(lines) and not _BRACKET_TITLE_RE.match(lines[j]):
                j += 1
            blocks.append((i + 1, j))
            i = j
        else:
            i += 1
    if not blocks:
        return lines, {}

    matched = [(s, e, _match_interleaved(lines[s:e])) for s, e in blocks]
    strong = [item for item in matched if item[2] is not None and item[2][0] >= 2]
    k1 = [item for item in matched if item[2] is not None and item[2][0] == 1]
    contra = sum(
        1 for s, e, m in matched
        if m is None and len([x for x in lines[s:e] if x.strip()]) >= 3
    )
    confirmed = (len(strong) >= 1 and len(strong) >= contra) or (
        not strong and len(k1) >= 2 and len(k1) >= contra and len(k1) == len(matched)
    )

    drop: set = set()
    for s, e, m in matched:
        if m is None:
            continue
        k, local_drop = m
        if k >= 2 or (k == 1 and confirmed):
            drop.update(s + d for d in local_drop)
    if not drop:
        return lines, {}

    new_lines: List[str] = []
    mapping: Dict[int, int] = {}
    for idx, line in enumerate(lines):
        if idx in drop:
            continue
        mapping[idx + 1] = len(new_lines) + 1  # 旧 1 基 → 新 1 基
        new_lines.append(line)
    return new_lines, mapping


