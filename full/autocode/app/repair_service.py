"""题面与样例补全（流水线第 ① 步，排在 spec 之前）。

为什么需要：PDF 正文能抽出，**图里的规则抽不出**。实测题「数字变换」的
`高位←b / 中位←c⊕f(b,k) / 低位←a⊕f(c,k)` 只在插图的列对齐关系里，正文只剩
一串标签；模型凭文字猜规则，样例永远算成 446（应为 101），整题卡死。

这一层的口径：
- **不改原文**：`statement_md` 一个字符都不动，补出来的规则单独存，发给下游时追加；
- **每条规则必须有依据**（指向图的行列或原文句子），指不出就不写；
- **补完要复核**：另起一次调用，只给规则和样例输入，让它算输出，和题面样例比；
- **补不出来就停**：`need_human=true` 抛出失败，交人工，不静默放行。

三类输入的处理：
1. 没有插图 → 0 次调用，直接通过（样例已在导入时用 `layout_repair` 修过）；
2. 有插图但图中没有可读文字（纯图形）→ 0 次调用，记低置信度提示，不阻断；
3. 有插图且有文字 → 补全调用 + 复核调用，最多各 2 次。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..prompts import loader as prompts
from .figure_text import figure_lines, page_boxes, render_lines
from .prep_models import StageFailure

# 纯图形插图的 vision 补全：位图本体比 OCR 出的空文字信息量大得多。
# 单题最多送几张、单张限大小，避免把请求体积顶爆。
MAX_VISION_FIGURES = 3
MAX_FIGURE_BYTES = 3 * 1024 * 1024
_IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
}

STAGE = "repair"
MAX_ATTEMPTS = 2
MIN_CONFIDENCE = 0.5
_ISSUE_KINDS = {
    "rule_only_in_figure",
    "sample_broken",
    "sample_contradicts_text",
    "text_truncated",
}


# ── 落库 ────────────────────────────────────────────────────────────────────
def _table_exists(db: Any, name: str) -> bool:
    return db.query_one(
        "SELECT 1 AS ok FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ) is not None


def _load_cached(db: Any, problem_id: int) -> Optional[Dict[str, Any]]:
    row = db.query_one("SELECT repair_json FROM problems WHERE id=?", (int(problem_id),))
    if row is None or not row["repair_json"]:
        return None
    try:
        payload = json.loads(row["repair_json"])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _save(db: Any, problem_id: int, result: Dict[str, Any]) -> Dict[str, Any]:
    db.execute(
        "UPDATE problems SET repair_json=?, updated_at=datetime('now') WHERE id=?",
        (json.dumps(result, ensure_ascii=False), int(problem_id)),
    )
    return result


# ── 素材收集 ────────────────────────────────────────────────────────────────
def _figure_rows(db: Any, problem_id: int) -> List[Any]:
    if not _table_exists(db, "problem_figures"):
        return []
    return db.query_all(
        "SELECT label, page, bbox_json, inner_text, path FROM problem_figures"
        " WHERE problem_id=? ORDER BY page, ordinal",
        (int(problem_id),),
    )


def _line_key(line: str) -> str:
    """比较两行是不是"图上同一行"：行号 R2/R3 会因图片切块不同而漂移，剥掉。"""
    return re.sub(r"^R\d+\s+", "", str(line or "").strip())


def figure_text_of(rows: Sequence[Any]) -> str:
    """把已落库的图内文字按页拼起来。

    同一页常有多张图记录：PDF 会把一张图切成上下两块（题「数字变换」的 fig_1
    其实是 fig_2 的上半部分），直接拼会把同样的行重复喂给模型。这里按行集合做
    包含判断，只保留信息量最大的那份。
    """
    by_page: Dict[int, List[Tuple[str, List[str]]]] = {}
    for row in rows:
        text = str(row["inner_text"] or "").strip()
        if not text:
            continue
        page = int(row["page"] or 0)
        by_page.setdefault(page, []).append((str(row["label"] or ""), text.splitlines()))

    chunks: List[str] = []
    for page in sorted(by_page):
        items = by_page[page]
        kept: List[Tuple[str, List[str]]] = []
        for index, (label, lines) in enumerate(items):
            this = {_line_key(line) for line in lines if _line_key(line)}
            if not this:
                continue
            covered = False
            for other_index, (_, other_lines) in enumerate(items):
                if other_index == index:
                    continue
                other = {_line_key(line) for line in other_lines if _line_key(line)}
                if this < other or (this == other and other_index < index):
                    covered = True
                    break
            if not covered:
                kept.append((label, lines))
        for label, lines in kept:
            head = f"[第{page}页 插图{' ' + label if label else ''}]"
            chunks.append(f"{head}\n" + "\n".join(lines))
    return "\n\n".join(chunks)


def figure_images_of(rows: Sequence[Any]) -> List[str]:
    """把插图的位图本体读成 data URI，供 vision 补全用。

    `problem_figures.path` 形如 `/assets/CSP40/fig_6.png`，根目录是 `data/assets`。
    只收位图（模型普遍支持），跳过 SVG（多数多模态接口不收）；体积超限的也跳过，
    避免单题请求体爆炸。返回空列表表示没有可用的图。
    """
    from pathlib import Path
    from urllib.parse import unquote
    import base64

    from .ingest_pdf import ASSETS_ROOT

    uris: List[str] = []
    for row in rows:
        if len(uris) >= MAX_VISION_FIGURES:
            break
        rel = str(row["path"] or "") if "path" in row.keys() else ""
        if not rel.startswith("/assets/"):
            continue
        suffix = Path(rel).suffix.lower()
        mime = _IMAGE_MIME.get(suffix)
        if not mime:
            continue
        target = (Path(ASSETS_ROOT) / unquote(rel[len("/assets/"):])).resolve()
        try:
            if not target.is_file() or target.stat().st_size > MAX_FIGURE_BYTES:
                continue
            raw = target.read_bytes()
        except OSError:
            continue
        uris.append(f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}")
    return uris


def _fingerprint(
    problem: Dict[str, Any], samples: Sequence[Dict[str, str]], fig_text: str,
    fig_paths: str = "",
) -> str:
    # fig_paths 参与指纹：图本体纳入补全后，旧版"纯图形跳过"的缓存必须自然失效，
    # 否则用户升级后仍拿到那条 confidence=0.4 的跳过记录，vision 永远不触发。
    raw = json.dumps(
        {
            "statement": str(problem.get("statement_md") or ""),
            "samples": [{"i": s.get("input"), "o": s.get("output")} for s in samples],
            "figures": fig_text,
            "fig_paths": fig_paths,
            "vision": 1,  # 补全协议版本：改读图逻辑就 +1，强制旧缓存失效
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _sample_block(samples: Sequence[Dict[str, str]]) -> str:
    parts: List[str] = []
    for index, sample in enumerate(samples, start=1):
        parts.append(
            f"样例{index} 输入原文（逐字符，含换行）：\n```\n{str(sample.get('input') or '')}```\n"
            f"样例{index} 输出原文：\n```\n{str(sample.get('output') or '')}```"
        )
    return "\n\n".join(parts)


# ── 调用 ────────────────────────────────────────────────────────────────────
def _call_repair(
    service: Any,
    problem: Dict[str, Any],
    samples: Sequence[Dict[str, str]],
    fig_text: str,
    feedback: str = "",
    images: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    fig_note = fig_text or (
        "（图里没有可读文字；插图本体已作为图片附在本消息末尾，请直接看图读布局/对应关系）"
        if images else "（本题没有插图）"
    )
    user = (
        "## 题面原文（PDF 抽出，可能含排版噪声）\n"
        + str(problem.get("statement_md") or "")
        + "\n\n## 题面插图里抽出的文字（按 PDF 坐标，同一 x 即同一列）\n"
        + fig_note
        + "\n\n## 当前解析出的样例\n"
        + _sample_block(samples)
        + feedback
    )
    result = service._chat(
        prompts.REPAIR, user, tag="repair#1", max_tokens=8192, temperature=0.1,
        images=list(images or []),
    )
    payload = result.json_obj
    if not isinstance(payload, dict):
        return {}
    return payload


def _call_check(service: Any, rules: Sequence[Dict[str, Any]], samples: Sequence[Dict[str, str]]) -> Dict[str, Any]:
    lines = [f"- {str(rule.get('text') or '').strip()}" for rule in rules if str(rule.get("text") or "").strip()]
    inputs = "\n\n".join(
        f"输入{index}（原样）：\n```\n{str(sample.get('input') or '')}```"
        for index, sample in enumerate(samples, start=1)
    )
    user = "## 规则\n" + "\n".join(lines) + "\n\n## 输入\n" + inputs
    result = service._chat(
        prompts.REPAIR_CHECK, user, tag="repair_check#1", max_tokens=4096, temperature=0.1
    )
    payload = result.json_obj
    return payload if isinstance(payload, dict) else {}


def _norm(value: Any) -> str:
    """比对口径：把换行、连续空格都折叠，行尾空格不计（答案常是一行/多行混排）。"""
    return " ".join(str(value or "").split())


def _short(text: str, limit: int = 60) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


# ── 三道门 ──────────────────────────────────────────────────────────────────
def _gate(
    result: Dict[str, Any],
    samples: Sequence[Dict[str, str]],
    fig_text: str,
    has_figure: Optional[bool] = None,
) -> List[str]:
    """结构门 / 证据门 / 完整门；返回问题列表，空列表表示通过。

    `has_figure` 默认按「有图内文字」判定；vision 模式下图本体也算有图，
    不能因 fig_text 空就允许「零规则通过」（那等于把读图结果静默丢掉）。
    """
    problems: List[str] = []
    rules = result.get("rules")
    if not isinstance(rules, list):
        problems.append("rules 不是数组")
        rules = []
    new_samples = result.get("samples")
    if not isinstance(new_samples, list) or len(new_samples) != len(samples):
        problems.append(f"样例条数被改动（应为 {len(samples)} 条，实际 {len(new_samples or [])} 条）")
    else:
        for index, item in enumerate(new_samples, start=1):
            if not str(item.get("input") or "").strip():
                problems.append(f"样例{index} 输入被清空")
            if not str(item.get("output") or "").strip():
                problems.append(f"样例{index} 输出被清空")
    for index, rule in enumerate(rules, start=1):
        if not str(rule.get("text") or "").strip():
            problems.append(f"第{index}条规则正文为空")
        if not str(rule.get("evidence") or "").strip():
            problems.append(f"第{index}条规则没有给依据")
    if (has_figure if has_figure is not None else bool(fig_text.strip())) and not rules:
        problems.append("有插图（文字或图本体），却没有抽出任何规则")
    try:
        confidence = float(result.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < MIN_CONFIDENCE:
        problems.append(f"置信度过低（{confidence:.2f} < {MIN_CONFIDENCE}）")
    for issue in result.get("issues") or []:
        if str(issue.get("kind") or "") not in _ISSUE_KINDS:
            problems.append(f"未知的 issue 类型 {issue.get('kind')!r}")
    return problems


def _verify(
    service: Any, result: Dict[str, Any], samples: Sequence[Dict[str, str]]
) -> Tuple[bool, str]:
    """复核门：只给规则和输入，让它算输出，和题面样例逐条比。"""
    rules = result.get("rules") or []
    if not rules:
        return True, ""
    payload = _call_check(service, rules, samples)
    if not payload:
        return False, "复核没有返回可解析的结果"
    if not payload.get("understood"):
        return False, "复核认为规则不足以计算：" + str(payload.get("note") or "")
    computed = payload.get("results") or []
    if len(computed) != len(samples):
        return False, f"复核给出 {len(computed)} 条结果，样例有 {len(samples)} 条"
    mismatch: List[str] = []
    for index, (item, sample) in enumerate(zip(computed, samples), start=1):
        got = _norm(item.get("computed"))
        want = _norm(sample.get("output"))
        if got != want:
            mismatch.append(f"样例{index}：按规则算出「{_short(got)}」，题面样例是「{_short(want)}」")
    if mismatch:
        return False, "；".join(mismatch)
    return True, ""


def _decide(
    gate_problems: List[str], verify_only: bool, verify_detail: str
) -> Tuple[bool, str]:
    """决定补全是否放行。

    结构/证据门失败 → needs_human 阻断；**只有复核不一致时放行并注入规则**：
    复核靠 LLM 手算样例，枚举/数论题极易算错（C 形阵 25 被算成 4），
    拿它当硬门会把从图里读对的规则一起丢掉。样例真值由下游 references
    用代码实跑裁决，复核结果降为警告，不再阻断。
    """
    if verify_only:
        return True, ("复核仅供参考（规则已注入下游）：" + verify_detail)[:600]
    if gate_problems:
        return False, "；".join(gate_problems)[:600]
    return True, ""


# ── 补全产物 ────────────────────────────────────────────────────────────────
def _plain(
    fingerprint: str,
    samples: Sequence[Dict[str, str]],
    *,
    reason: str,
    confidence: float,
) -> Dict[str, Any]:
    return {
        "status": "skipped",
        "skipped_reason": reason,
        "source_hash": fingerprint,
        "rules": [],
        "samples": [
            {"index": index, "input": str(s.get("input") or ""), "output": str(s.get("output") or ""),
             "changed": False, "evidence": ""}
            for index, s in enumerate(samples, start=1)
        ],
        "issues": [],
        "confidence": confidence,
        "need_human": False,
        "has_injection": False,
        "statement_extra": "",
    }


def extra_text(result: Dict[str, Any]) -> str:
    """追加给下游模型看的补全说明（原文不动）。"""
    rules = result.get("rules") or []
    if not rules:
        return ""
    lines = ["【补全说明 · 依据题面插图与样例整理，原题文字未改动】"]
    for rule in rules:
        text = str(rule.get("text") or "").strip()
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)


def _apply_samples(db: Any, problem_id: int, samples: Sequence[Dict[str, str]]) -> None:
    """把修正后的样例写回 spec_json.samples（否则下次 load_samples 又读到旧的）。"""
    row = db.query_one("SELECT spec_json FROM problems WHERE id=?", (int(problem_id),))
    if row is None:
        return
    try:
        spec = json.loads(row["spec_json"] or "{}")
    except (TypeError, ValueError):
        return
    if not isinstance(spec, dict):
        return
    spec["samples"] = [{"input": s.get("input") or "", "output": s.get("output") or ""} for s in samples]
    db.execute(
        "UPDATE problems SET spec_json=? WHERE id=?",
        (json.dumps(spec, ensure_ascii=False), int(problem_id)),
    )


# ── 对外入口 ────────────────────────────────────────────────────────────────
def ensure_repair(
    service: Any,
    problem: Dict[str, Any],
    samples: List[Dict[str, str]],
    *,
    force: bool = False,
) -> Dict[str, Any]:
    """补全并返回结果；命中缓存时 0 次调用。`need_human` 时抛 `StageFailure`。"""
    db = service.store.db
    problem_id = int(problem["id"])
    rows = _figure_rows(db, problem_id)
    fig_text = figure_text_of(rows)
    images = figure_images_of(rows)
    fig_paths = "|".join(str(r["path"] or "") for r in rows if "path" in r.keys())
    fingerprint = _fingerprint(problem, samples, fig_text, fig_paths)

    cached = _load_cached(db, problem_id)
    if cached and not force and cached.get("source_hash") == fingerprint:
        if cached.get("need_human"):
            raise StageFailure(STAGE, str(cached.get("reason") or "题面/样例补全需要人工确认"))
        return cached

    if not rows:
        return _save(db, problem_id, _plain(fingerprint, samples, reason="本题没有插图，跳过补全", confidence=1.0))
    # 纯图形插图：图本体喂给 vision 读布局（C 形阵的 A/B/C… 摆放、箭头指向等），
    # 不再 0 次调用直接跳过——那正是老版把难题拖进 references 失败的源头。
    # 既无图内文字、也无可用位图（如 SVG / 文件缺失）时才退回低置信度跳过。
    if not fig_text.strip() and not images:
        return _save(
            db, problem_id,
            _plain(fingerprint, samples, reason="插图既无可读文字、也无可用位图，无法据此补全", confidence=0.4),
        )

    result: Dict[str, Any] = {}
    feedback = ""
    gate_problems: List[str] = []
    verify_detail = ""
    verify_only = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = _call_repair(service, problem, samples, fig_text, feedback, images=images)
        except Exception as exc:  # noqa: BLE001 - 调用失败按"补不出"处理，不吞掉原因
            gate_problems = [f"补全调用失败：{type(exc).__name__}: {str(exc)[:160]}"]
            continue
        if not result:
            gate_problems = ["补全调用没有返回可解析的 JSON"]
            continue
        gate_problems = _gate(result, samples, fig_text, has_figure=bool(fig_text.strip() or images))
        if gate_problems:
            verify_only = False
            feedback = "\n\n## 上一版的问题（逐条修正后重发）\n" + "\n".join(f"- {p}" for p in gate_problems)
            continue
        verified, verify_detail = _verify(service, result, samples)
        if verified:
            gate_problems = []
            verify_only = False
            break
        # 复核只是 LLM 心算样例，复杂题（枚举/数论）极易算错并反杀正确规则。
        # 结构门已过的规则照常注入，复核不一致降级为警告，由下游实跑裁决。
        verify_only = True
        gate_problems = []
        feedback = (
            "\n\n## 复核不一致\n" + verify_detail
            + "\n请检查规则里哪一条写错了（尤其是图里列的对应关系），修正后重新输出全部字段。"
        )

    passed, reason = _decide(gate_problems, verify_only, verify_detail)
    payload = {
        "status": "ok" if passed else "needs_human",
        "source_hash": fingerprint,
        "rules": result.get("rules") or [],
        "samples": _normalized_samples(result, samples),
        "issues": result.get("issues") or [],
        "confidence": result.get("confidence") if result else 0.0,
        "need_human": not passed,
        "has_injection": bool(result.get("has_injection")),
        "reason": reason,
        "figure_text": fig_text[:4000],
        "figure_images": len(images),
        "attempts": attempt,
    }
    payload["statement_extra"] = extra_text(payload) if passed else ""
    payload["verify_warning"] = verify_detail if verify_only else ""
    _save(db, problem_id, _merge_samples(db, problem_id, payload, samples))
    if not passed:
        raise StageFailure(STAGE, reason)
    service._note(f"题面补全：{len(payload['rules'])} 条规则，置信度 {payload['confidence']}")
    return payload


def _normalized_samples(
    result: Dict[str, Any], samples: Sequence[Dict[str, str]]
) -> List[Dict[str, Any]]:
    """以题面样例为基准，只接受"条数一致且非空"的修正。"""
    items = result.get("samples")
    out: List[Dict[str, Any]] = []
    for index, sample in enumerate(samples, start=1):
        candidate = items[index - 1] if isinstance(items, list) and index <= len(items) else {}
        inp = str(candidate.get("input") or "").strip("\n") if isinstance(candidate, dict) else ""
        out_payload = str(candidate.get("output") or "").strip("\n") if isinstance(candidate, dict) else ""
        use_new = bool(inp.strip()) and bool(out_payload.strip())
        out.append({
            "index": index,
            "input": (inp + "\n") if use_new else str(sample.get("input") or ""),
            "output": (out_payload + "\n") if use_new else str(sample.get("output") or ""),
            "changed": use_new and (_norm(inp) != _norm(sample.get("input")) or _norm(out_payload) != _norm(sample.get("output"))),
            "evidence": str(candidate.get("evidence") or "") if isinstance(candidate, dict) else "",
        })
    return out


def _merge_samples(
    db: Any,
    problem_id: int,
    payload: Dict[str, Any],
    samples: Sequence[Dict[str, str]],
) -> Dict[str, Any]:
    """有改动才回写样例；同时把"用哪份样例"记进结果，便于追溯。"""
    changed = [item for item in payload["samples"] if item.get("changed")]
    if not changed:
        return payload
    fixed = [{"input": item["input"], "output": item["output"]} for item in payload["samples"]]
    _apply_samples(db, problem_id, fixed)
    payload["samples_applied"] = True
    return payload


def repair_flag(payload: Any) -> str:
    """角标口径（与 UI 共用，避免前后端各写一份）：
    `human` 需人工 / `low` 置信度低 / `""` 正常。
    """
    if not isinstance(payload, dict) or not payload:
        return ""
    if payload.get("need_human"):
        return "human"
    try:
        confidence = float(payload.get("confidence"))
    except (TypeError, ValueError):
        return ""
    return "low" if confidence < MIN_CONFIDENCE else ""


def run_repair_stage(
    service: Any, problem: Dict[str, Any], samples: List[Dict[str, str]]
) -> Tuple[Dict[str, Any], str]:
    """流水线入口：返回 `(结果, 阶段摘要)`，与 `_run_stage` 的契约一致。"""
    result = ensure_repair(service, problem, samples)
    detail = (
        f"{result.get('status')}｜规则 {len(result.get('rules') or [])} 条"
        f"｜置信度 {result.get('confidence')}｜样例改动 "
        f"{sum(1 for s in result.get('samples') or [] if s.get('changed'))} 条"
    )
    if result.get("skipped_reason"):
        detail += f"｜{result['skipped_reason']}"
    return result, detail


# ── 图内文字回填（供导入后补跑）────────────────────────────────────────────
def backfill_inner_text(db: Any, pdf_path: str, *, source_prefix: str = "") -> Dict[str, Any]:
    """按库里记录的 bbox，把每张图里的文字抽出来写回 `problem_figures.inner_text`。

    只在需要补跑历史题时用；正常导入时由 `ingest_pdf` 直接写入。
    """
    import pymupdf

    sql = (
        "SELECT f.id, f.problem_id, f.label, f.page, f.bbox_json, p.source_id"
        " FROM problem_figures f JOIN problems p ON p.id = f.problem_id"
        " ORDER BY f.problem_id, f.page, f.ordinal"
    )
    rows = db.query_all(sql)
    if source_prefix:
        rows = [row for row in rows if str(row["source_id"] or "").startswith(source_prefix)]
    filled = 0
    detail: List[str] = []
    doc = pymupdf.open(pdf_path)
    try:
        for row in rows:
            page_no = int(row["page"] or 0)
            if page_no < 1 or page_no > doc.page_count:
                detail.append(f"fig#{row['id']} 页码 {page_no} 超出范围")
                continue
            page = doc.load_page(page_no - 1)
            boxes = page_boxes([{"page": page_no, "bbox_json": row["bbox_json"]}], page_no)
            text = render_lines(figure_lines(page, boxes))
            db.execute(
                "UPDATE problem_figures SET inner_text=? WHERE id=?",
                (text, int(row["id"])),
            )
            filled += 1
            detail.append(f"fig#{row['id']}({row['label']}) 第{page_no}页 抽出 {len(text.splitlines())} 行")
    finally:
        doc.close()
    return {"filled": filled, "detail": detail}
