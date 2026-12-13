"""按当前规则重算已有题目的样例（纯本地规则，不调 LLM）。

为什么需要它：样例解析规则修好之后，**已经落库**的题不会自动受益——脏样例还留在
`spec_json.samples` 与 `test_cases` 的 sample 层里。真实事故（C 形阵）：PDF 把
「样例1 输入」的序号抽成独立一行，输入变成 `1\\n0 2`，任何正确的解读到第一个 token
都是序号、永远过不了样例，题就永远生成不出来。

做法：读 `statement_md` 重新解析样例 → 与库里的比 → 变了就写回 samples、清 sample
层用例，并把题退回 `draft`（旧的参考解与数据是在错样例上算的，必须重跑）。
默认只报告不落库，加 `apply=True` 才写。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from ..store.db import Database, get_db
from .ingest_csp import _upsert_samples, parse_samples
from .prep_models import utc_now


def _sample_pairs(items: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for item in items or []:
        if isinstance(item, dict):
            out.append({"input": str(item.get("input") or ""), "output": str(item.get("output") or "")})
    return out


def _stored_samples(spec_json: Any) -> List[Dict[str, str]]:
    if not spec_json:
        return []
    try:
        payload = json.loads(spec_json)
    except (TypeError, json.JSONDecodeError):
        return []
    return _sample_pairs(payload.get("samples") if isinstance(payload, dict) else None)


def fix_problem(
    problem_id: int, *, db: Optional[Database] = None, apply: bool = False
) -> Dict[str, Any]:
    """重算一道题的样例。返回 {id,title,before,after,changed,notes,applied} 或 {error}。"""
    database = db or get_db()
    row = database.query_one(
        "SELECT id, title, statement_md, spec_json, status FROM problems WHERE id=?", (int(problem_id),)
    )
    if row is None:
        return {"error": f"题目 {problem_id} 不存在"}
    title = str(row["title"] or "")
    parsed, external, warnings = parse_samples(
        str(row["statement_md"] or "").splitlines(), section_title=title
    )
    after = [{"input": item.input_text, "output": item.output_text} for item in parsed if item.complete]
    before = _stored_samples(row["spec_json"])
    changed = bool(after) and before != after
    notes = sorted({note for item in parsed for note in item.notes})
    result: Dict[str, Any] = {
        "id": int(problem_id),
        "title": title,
        "before": before,
        "after": after,
        "changed": changed,
        "notes": notes,
        "external": external,
        "warnings": warnings[:5],
        "applied": False,
    }
    if not after:
        result["warning"] = "重新解析后没有成对的样例，未改动（题面可能本来就没有样例）"
        return result
    if not (apply and changed):
        return result

    # 样例本身变了：写回 samples 与 sample 层用例，并把题退回 draft 让它重算。
    _upsert_samples(database, int(problem_id), parsed)
    if str(row["status"] or "") != "draft":
        database.execute(
            "UPDATE problems SET status='draft', failed_stage=NULL, artifact_version=NULL, updated_at=?"
            " WHERE id=?",
            (utc_now(), int(problem_id)),
        )
    result["applied"] = True
    return result


def fix_all(*, db: Optional[Database] = None, apply: bool = False) -> List[Dict[str, Any]]:
    database = db or get_db()
    ids = [int(row["id"]) for row in database.connect().execute("SELECT id FROM problems ORDER BY id")]
    return [fix_problem(pid, db=database, apply=apply) for pid in ids]


def format_report(item: Dict[str, Any]) -> str:
    """一行摘要 + 变更细节（给人看的，别在 CLI 里重复拼）。"""
    if item.get("error"):
        return f"#{item.get('id', '?')} {item['error']}"
    head = f"#{item['id']} {item['title']}"
    if not item["changed"]:
        return f"{head}：样例无变化"
    lines = [f"{head}：样例有变化{'（已写回）' if item['applied'] else '（预览）'}"]
    for index, (old, new) in enumerate(zip(item["before"], item["after"]), start=1):
        if old == new:
            continue
        lines.append(f"  样例{index} 输入 {old['input']!r} → {new['input']!r}")
        lines.append(f"  样例{index} 输出 {old['output']!r} → {new['output']!r}")
    if item["notes"]:
        lines.append(f"  规则命中：{', '.join(item['notes'])}")
    return "\n".join(lines)
