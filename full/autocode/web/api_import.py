"""题目导入与批量入口（从 web/api.py 拆出，R4 行数门禁）。

粘贴导入 / 批量导入 / 批量生成都在这里，共用同一套样例解析与写库口径：
- 粘贴导入与 PDF 导入都走 `ingest_csp._upsert_samples`，避免「同一种题、两条路径、库里两种内容」；
- 批量生成复用 `jobs.start_generate` 的查重与调度，不另起线程。

`web/api.py` 从本模块 re-export 这些名字，`__all__` 与路由不变。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Sequence

from ..app import jobs
from ..store.db import get_db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log_dir() -> Path:
    """生成子进程日志目录；与 `api._debug_log_dir` 同口径（项目根 .tmp/）。"""
    root = Path(__file__).resolve().parents[2]
    target = root / ".tmp"
    target.mkdir(exist_ok=True)
    return target


def _import_warnings(
    statement: str, samples: List[Dict[str, str]], parse_warnings: Sequence[str]
) -> List[str]:
    """导入检查：把发现的问题如实列出来返回给界面，不静默吞掉。"""
    warnings = [str(item) for item in parse_warnings]
    if not re.search(
        r"输入格式|输出格式|输入描述|输出描述|输入说明|输出说明|input\s*format|output\s*format",
        statement, re.I,
    ):
        warnings.append("题面里没找到「输入格式 / 输出格式」小节，模型可能读不准读入方式")
    for index, sample in enumerate(samples, start=1):
        if not sample["input"].strip() or not sample["output"].strip():
            warnings.append(f"样例 {index} 内容为空")
    return warnings


def import_problem(payload: Dict[str, Any]) -> Dict[str, Any]:
    """导入一道题：解析样例 → 检查 → 写题目与样例用例。

    样例既写 `spec_json.samples`（给模型看），也写 `test_cases` 的 sample 层（给判题用）。
    PDF 整卷导入走 `ingest_pdf_file`，用的是同一套写法，避免「同一种题、两条路径、
    库里两种内容」——旧行为只写前者，粘贴导入的题在题库里显示 0 用例。

    题库权限：永久库只有管理员能加；默认题库按上限自动清理，永久库不清。
    """
    from ..app import ingest_csp
    from ..app.ingest_csp import parse_samples
    from ..app import banks, problems_admin

    title = str(payload.get("title") or "").strip()
    statement = str(payload.get("statement") or "").strip()
    languages = [str(x) for x in (payload.get("languages") or []) if str(x) in ("c", "cpp", "python", "java")]
    if not title or not statement:
        return {"error": "标题和题面都不能为空"}
    role = str(payload.get("_role") or "admin")
    db = get_db()
    try:
        bank_id = int(payload.get("bank_id") or banks.DEFAULT_ID)
    except (TypeError, ValueError):
        return {"error": "目标题库无效"}
    allowed = banks.resolve(db, bank_id, role)
    if not allowed.get("ok"):
        return {"error": allowed.get("error") or "没有权限写入该题库", "code": allowed.get("code")}
    parsed, external, parse_warnings = parse_samples(statement.splitlines(), section_title=title)
    samples = [
        {"input": item.input_text, "output": item.output_text}
        for item in parsed
        if item.input_text and item.output_text
    ]
    warnings = _import_warnings(statement, samples, parse_warnings)
    if not samples:
        detail = "；".join(warnings[:2])
        return {
            "error": "导入未完成：没有识别到成对的样例输入/输出。"
            + (f"（{detail}）" if detail else "")
            + " 请检查题面里的样例标签（如「样例输入 / 样例输出」「示例 1 输入」），或改用 PDF 导入。",
            "warnings": warnings,
        }
    spec_json = json.dumps({"samples": samples}, ensure_ascii=False)
    now = _now()
    try:
        with db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO problems(bank_id, title, source, statement_md, spec_json, lang_available, status,"
                " created_at, updated_at) VALUES(?, ?, '用户导入', ?, ?, ?, 'draft', ?, ?)",
                (bank_id, title, statement, spec_json,
                 json.dumps(languages or ["cpp", "c", "python"]), now, now),
            )
            pid = cursor.lastrowid
    except sqlite3.IntegrityError:
        # 同库内题面/标题重复（唯一约束按库算，另一个库可以有同一道题）
        return {"error": "该题库里题面或标题重复"}
    ingest_csp._upsert_samples(db, pid, parsed)
    trimmed = problems_admin.trim_to_cap(bank_id, db=db)
    return {
        "id": pid, "samples": len(samples), "warnings": warnings,
        "external": external, "bank_id": bank_id, "trimmed": trimmed,
    }


def split_batch_text(text: str) -> List[Dict[str, Any]]:
    """按单独一行 `---` 分块；每块第一行标题，其余题面（契约 §4.5）。

    `index` 是**原始块序号**（0 基，含中间的空块位置），用于把失败原因准确回给调用方；
    只带标题没有题面的块**保留**在结果里（`statement==""`），由 `import_batch` 记进 failed，
    不允许静默丢弃。完全空白的块（连标题都没有）才忽略。
    """
    raw_blocks: List[List[str]] = []
    current: List[str] = []
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        if line.strip() == "---":
            raw_blocks.append(current)
            current = []
            continue
        current.append(line)
    raw_blocks.append(current)

    blocks: List[Dict[str, Any]] = []
    for index, lines in enumerate(raw_blocks):
        body = list(lines)
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        if not body:
            continue
        first = body[0].strip().lstrip("#").strip()
        if not first:
            continue
        # 只有「短、不带句读、不像正文开头」的第一行才当标题。
        # 从 Word/PDF 直接粘贴时第一行常常是正文，旧逻辑无条件把它删掉当标题，
        # 题面开头（往往正是输入格式）就整段丢了，后面所有模型调用都基于残缺题面。
        looks_like_title = (
            len(first) <= 40
            and not re.search(r"[。；，,;：:！？!?]", first)
            and not first.startswith(("给定", "输入", "输出", "描述", "设有", "现在有", "有一个"))
        )
        if looks_like_title:
            title = first
            statement = "\n".join(body[1:]).strip()
        else:
            title = first[:24] or f"未命名题目 {index + 1}"
            statement = "\n".join(body).strip()
        blocks.append({"index": index, "title": title, "statement": statement})
    return blocks


def import_batch(payload: Dict[str, Any]) -> Dict[str, Any]:
    """批量导入：逐块复用 `import_problem`，**单块失败不中断、不 500**（B3）。

    每块独立 try/except（数据库唯一约束、参数错误、其它异常都不许穿透），
    失败一律进 `failed:[{index,title,error}]`，`index` 是原始块序号。
    """
    blocks = split_batch_text(str(payload.get("text") or ""))
    if not blocks:
        return {"error": "没有可导入的题目（按单独一行 --- 分块）"}
    languages = list(payload.get("languages") or [])
    imported: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for block in blocks:
        index = int(block.get("index", 0))
        title = str(block.get("title") or "")
        if not str(block.get("statement") or "").strip():
            failed.append({"index": index, "title": title, "error": "题面为空"})
            continue
        try:
            result = import_problem({
                "title": title,
                "statement": block["statement"],
                "languages": languages,
                "bank_id": payload.get("bank_id"),
                "_role": payload.get("_role"),
                "_user": payload.get("_user"),
            })
        except sqlite3.IntegrityError as exc:
            failed.append({"index": index, "title": title, "error": f"题面或标题重复：{exc}"})
            continue
        except (ValueError, TypeError) as exc:
            failed.append({"index": index, "title": title, "error": f"参数错误：{exc}"})
            continue
        except Exception as exc:  # noqa: BLE001 - 单块异常绝不能拖垮整批
            failed.append({"index": index, "title": title, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if result.get("error"):
            failed.append({
                "index": index, "title": title, "error": result["error"],
                "warnings": result.get("warnings") or [],
            })
        else:
            imported.append({
                "id": result["id"], "title": title, "samples": result["samples"],
                "warnings": result.get("warnings") or [],
            })
    return {"imported": imported, "failed": failed}


def start_generate_batch(payload: Dict[str, Any]) -> Dict[str, Any]:
    """把选中的题依次放进生成队列，一次只跑一题，其余排队。

    复用 `jobs.start_generate` 的查重与调度：同一题已有任务、题号无效都逐条如实
    回报，不因为一题失败就让整批失败，也不额外起线程（避免与常驻调度器抢任务）。
    预算不在这里写死，交给 jobs 用统一缺省值。
    """
    raw_ids = payload.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return {"error": "没有选中题目"}
    if len(raw_ids) > 100:
        return {"error": "一次最多选 100 道题"}
    root = Path(__file__).resolve().parents[2]
    log_dir = _log_dir()
    db = get_db()
    results: List[Dict[str, Any]] = []
    queued = 0
    for raw in raw_ids:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            results.append({"id": raw, "ok": False, "error": "题号无效"})
            continue
        result = jobs.start_generate(db, {"id": pid}, root=root, log_dir=log_dir)
        if result.get("error"):
            results.append({"id": pid, "ok": False, "error": str(result["error"])})
            continue
        queued += 1
        results.append(
            {
                "id": pid,
                "ok": True,
                "job_id": result.get("job_id"),
                "queued": bool(result.get("queued")),
                "position": int(result.get("position") or 0),
            }
        )
    return {"queued": queued, "failed": len(results) - queued, "total": len(results), "results": results}
