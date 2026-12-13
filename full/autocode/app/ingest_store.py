"""题目入库写库（从 `ingest_csp` 拆出，R4 行数门禁）。

只做一件事：按 (source, source_id, bank) 去重写入 problems。解析、样例抽取、
插图归属都还在 `ingest_csp`，这里不碰。拆出来的原因是 `ingest_csp` 已到 800 行
上限，而入库逻辑与解析逻辑本来就是两件事。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Tuple

from ..store.db import Database

if TYPE_CHECKING:  # 只为类型注解，运行时不 import，避免与 ingest_csp 循环依赖
    from .ingest_csp import ProblemSection


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def upsert_problem(
    db: Database, section: "ProblemSection", *, source: str, bank_id: int = 1
) -> Tuple[int, bool, bool]:
    """按 (source, source_id) 去重插入；返回 (problem_id, created, statement_updated)。

    已存在时**更新题面**：旧行为是直接跳过，导致"修正题面后重新导入"永远不生效
    （学生改了题面描述，工具里还是旧的）。spec_json 等付费产物绝不动。
    去重范围按题库算：同一份卷子可以分别导进默认题库和永久库。
    """
    existing = db.query_one(
        "SELECT id, statement_md FROM problems WHERE source = ? AND source_id = ? AND bank_id = ?",
        (source, section.source_id, int(bank_id)),
    )
    if existing is not None:
        statement = section.statement_md
        updated = False
        if str(existing["statement_md"] or "") != statement:
            try:
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE problems SET statement_md = ?, updated_at = ? WHERE id = ?",
                        (statement, _now(), int(existing["id"])),
                    )
                updated = True
            except sqlite3.IntegrityError:
                pass  # statement_key 撞别的题：保留旧题面，不挡导入
        return int(existing["id"]), False, updated
    now = _now()
    statement = section.statement_md
    try:
        with db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO problems(bank_id, title, source, source_id, statement_md, status, created_at, updated_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (int(bank_id), section.title, source, section.source_id, statement, "draft", now, now),
            )
            problem_id = int(cursor.lastrowid)
    except sqlite3.IntegrityError:
        hit = db.query_one(
            "SELECT id FROM problems WHERE substr(statement_md,1,500) = ? AND bank_id = ?",
            (statement[:500], int(bank_id)),
        )
        if hit is None:
            raise
        return int(hit["id"]), False, False
    return problem_id, True, False
