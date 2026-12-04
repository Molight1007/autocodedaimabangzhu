"""D1 切题入口：模型只给行号，题面由程序从原文切片。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from . import banks, config
from .llm_stage import StageRunner
from .segment_core import (
    MIN_STATEMENT_CHARS,
    _json,
    _remap_blocks,
    _slice_statement,
    _now,
    adapt_statement_keep_lines,
    attach_figures_by_page,
    clean_text,
    extract_samples,
    normalize_layout,
    number_lines,
    snap_to_headings,
    strip_page_furniture,
)
from .stages import SEGMENT
from .validators import check_segments, judge_supported

def segment_text(
    db: Any,
    runner: StageRunner,
    text: str,
    *,
    source_name: str = "",
    kind: str = "text",
    figures: Optional[Sequence[Dict[str, Any]]] = None,
    page_ranges: Optional[Sequence[Sequence[int]]] = None,
    pdf_key: str = "",
    bank_id: int = banks.DEFAULT_ID,
    role: str = "student",
) -> Dict[str, Any]:
    # 先判库和权限，再花模型的钱：学生选了永久库就直接回去，不白烧一次调用。
    bank = banks.get(db, bank_id)
    if bank is None:
        return {"error": "题库不存在", "code": "NOT_FOUND"}
    if not banks.can_manage(bank, role):
        return {"error": banks.DENY_ADD, "code": "FORBIDDEN"}
    cleaned = clean_text(text)
    if len(cleaned) < MIN_STATEMENT_CHARS:
        return {"error": f"文本太短（{len(cleaned)} 字符），至少 {MIN_STATEMENT_CHARS} 字符", "code": "INVALID_INPUT"}
    if len(cleaned) > config.MAX_IMPORT_CHARS:
        return {
            "error": f"文本超过 {config.MAX_IMPORT_CHARS} 字符，请拆分后分批导入",
            "code": "PAYLOAD_TOO_LARGE",
        }

    lines, removed = strip_page_furniture(cleaned.split("\n"))
    # 行号与 raw_text 必须基于同一份文本：清洗后重新拼一次，避免"预览是脏的、切的是干净的"
    cleaned = clean_text("\n".join(lines))
    lines = cleaned.split("\n")

    payload = runner.call(SEGMENT, number_lines(lines))
    draft = check_segments(payload, len(lines), config.MAX_PROBLEMS_PER_BATCH)
    if removed:
        draft.warnings.append(f"已去除 {len(removed)} 行页眉页脚")
    if not draft.ok:
        return {"error": "；".join(draft.fatal), "code": "SEGMENT_FAILED", "detail": draft.warnings}
    snapped = snap_to_headings(draft.items, lines)
    if snapped:
        draft.warnings.append(f"已把 {snapped} 道题的起点对齐到题干标题行")

    rows: List[Dict[str, Any]] = []
    for item in draft.items:
        # 题面 = 原文切片，减去"不属于题面"的行。
        # 只能整行删，且删了哪几行会写进告警——不做任何改写，原文仍是唯一来源。
        body, mapping, removed = _slice_statement(item, lines)
        # 粘贴文本与 PDF 在这里汇合：切片后立刻过题面适配（课本记号/版式修复/
        # 样例行号剥除），样例抽取、排版分块、确认页看到的都是适配后的文本。
        # 行数守恒由 adapt_statement_keep_lines 保证，模型的行号分块不会错位。
        statement = adapt_statement_keep_lines(clean_text("\n".join(body)))
        if removed:
            draft.warnings.append(f"《{item['title']}》已剔除 {removed} 行不属于题面的文字")
        # 只挡"行号切出来是空的"这一种必然错误；够不够长、像不像一道题交给模型判断
        if not statement.strip():
            draft.warnings.append(f"《{item['title']}》行号 {item['start_line']}-{item['end_line']} 切出来是空的，已跳过")
            continue
        samples = extract_samples(statement)
        if item["sample_count"] and not samples:
            draft.warnings.append(f"《{item['title']}》模型说有样例，但程序没解析出来")
        if not judge_supported(item["judge_type"]):
            draft.warnings.append(
                f"《{item['title']}》判定方式为 {item['judge_type']}，本版本不支持，生成时会被拒收"
            )
        # 分块是排版用的"拼图"：坐标要跟着删行一起重映射，否则排版会错位
        blocks = _remap_blocks(item.pop("blocks", None), mapping)
        layout: Optional[List[Dict[str, Any]]] = None
        if blocks:
            layout, inserted = normalize_layout(blocks, statement.split("\n"))
            if inserted:
                draft.warnings.append(
                    f"《{item['title']}》模型漏标 {inserted} 行，已按正文补齐（不影响文字）"
                )
        rows.append(
            {**item, "statement_md": statement, "samples": samples, "figures": [], "layout": layout}
        )

    if not rows:
        return {"error": "模型没有切出可入库的题目", "code": "SEGMENT_FAILED", "detail": draft.warnings}

    # 图归属：按页码与题目行号区间做几何匹配，不额外调模型
    if figures:
        draft.warnings.extend(attach_figures_by_page(rows, figures, page_ranges or []))

    with db.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO import_batches(source_name, kind, raw_text, status, pdf_key, created_at)"
            " VALUES(?,?,?, 'segmented', ?, ?)",
            (str(source_name or "")[:120], kind, cleaned, str(pdf_key or "")[:32], _now()),
        )
        batch_id = int(cursor.lastrowid)
        for index, row in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO import_segments(batch_id, idx, title, start_line, end_line,"
                " statement_md, samples_json, constraints_json, judge_type, tolerance,"
                " multi_testcase, sample_count, confidence, note, figures_json, layout_json,"
                " status, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?)",
                (
                    batch_id,
                    index,
                    row["title"],
                    row["start_line"],
                    row["end_line"],
                    row["statement_md"],
                    _json(row["samples"]),
                    _json(row["constraints"]),
                    row["judge_type"],
                    row["tolerance"],
                    1 if row["multi_testcase"] else 0,
                    len(row["samples"]),
                    row["confidence"],
                    row["note"],
                    _json(row.get("figures") or []),
                    _json(row.get("layout") or []),
                    _now(),
                ),
            )
    return {
        "ok": True,
        "batch_id": batch_id,
        "bank": banks.view(db, bank, role),
        "library_total": int(db.query_scalar(
            "SELECT COUNT(*) FROM problems WHERE bank_id=?", (int(bank["id"]),), 0
        )),
        "library_cap": banks.cap_of(bank),
        "segments": [
            {
                "idx": index,
                "title": row["title"],
                "lines": f"{row['start_line']}-{row['end_line']}",
                "chars": len(row["statement_md"]),
                "samples": len(row["samples"]),
                "figures": len(row.get("figures") or []),
                "judge_type": row["judge_type"],
                "confidence": row["confidence"],
                "note": row["note"],
            }
            for index, row in enumerate(rows, start=1)
        ],
        "warnings": draft.warnings,
    }
