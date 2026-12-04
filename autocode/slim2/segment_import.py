"""D1 切题：确认入库与批次详情。"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Sequence

from . import banks, problem_purge
from . import difficulty as difficulty_mod
from .segment_core import _json, _now, _strip_packed_samples, normalize_statement
from .segment_figures import _save_figures, attach_math_figures

def confirm_import(
    db: Any,
    batch_id: int,
    indices: Sequence[int],
    *,
    bank_id: int = banks.DEFAULT_ID,
    role: str = "student",
    user: str = "",
) -> Dict[str, Any]:
    bank = banks.get(db, bank_id)
    if bank is None:
        return {"error": "题库不存在", "code": "NOT_FOUND"}
    # 权限在入库这一刻再判一次：切题时可能是管理员，确认时可能是另一个人；
    # 而且接口是公开的，不能只靠前端把按钮藏起来。
    if not banks.can_manage(bank, role):
        return {"error": banks.DENY_ADD, "code": "FORBIDDEN"}
    batch = db.query_one("SELECT * FROM import_batches WHERE id=?", (int(batch_id),))
    if batch is None:
        return {"error": "导入批次不存在", "code": "NOT_FOUND"}
    wanted = {int(item) for item in indices} if indices else None
    rows = db.query_all(
        "SELECT * FROM import_segments WHERE batch_id=? ORDER BY idx", (int(batch_id),)
    )
    imported: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for row in rows:
        index = int(row["idx"])
        if wanted is not None and index not in wanted:
            continue
        if str(row["status"]) != "pending":
            skipped.append({"idx": index, "reason": f"状态为 {row['status']}"})
            continue
        statement = normalize_statement(str(row["statement_md"]))
        digest = hashlib.sha256(statement.encode("utf-8")).hexdigest()
        # 查重按库算：同一道题可以在默认题库和永久库各存一份
        existed = db.query_one(
            "SELECT id FROM problems WHERE bank_id=? AND statement_hash=?",
            (int(bank["id"]), digest),
        )
        if existed is not None:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE import_segments SET status='duplicate', problem_id=? WHERE id=?",
                    (int(existed["id"]), int(row["id"])),
                )
            duplicates.append({"idx": index, "problem_id": int(existed["id"]), "title": row["title"]})
            continue
        now = _now()
        # 难度在入库这一刻评估：题目列表"待生成"栏直接显示，学生选题前就有预期。
        # 规则评估失败留空，不拦导入。
        try:
            _constraints = json.loads(str(row["constraints_json"] or "[]"))
            if not isinstance(_constraints, list):
                _constraints = []
            difficulty = difficulty_mod.estimate(
                statement, _constraints, judge_type=str(row["judge_type"] or "")
            )
        except Exception:  # noqa: BLE001
            difficulty = ""
        # 样例行号兜底剥除：切题阶段存的样例可能还带着 CSP 题面的行号前缀
        try:
            _samples = json.loads(str(row["samples_json"] or "[]"))
            if isinstance(_samples, list):
                _samples = _strip_packed_samples(_samples)
            else:
                _samples = []
        except (json.JSONDecodeError, TypeError):
            _samples = []
        samples_json = _json(_samples)
        with db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO problems(bank_id, title, statement_md, statement_hash, samples_json,"
                " constraints_json, judge_type, tolerance, multi_testcase, layout_json,"
                " difficulty, status, dataset_version, created_by, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?, 'draft', 0, ?, ?, ?)",
                (
                    int(bank["id"]),
                    str(row["title"]),
                    statement,
                    digest,
                    samples_json,
                    str(row["constraints_json"]),
                    str(row["judge_type"]),
                    str(row["tolerance"]),
                    int(row["multi_testcase"]),
                    str(row["layout_json"] or "[]"),
                    difficulty,
                    str(user or ""),
                    now,
                    now,
                ),
            )
            problem_id = int(cursor.lastrowid)
            conn.execute(
                "UPDATE import_segments SET status='confirmed', problem_id=? WHERE id=?",
                (problem_id, int(row["id"])),
            )
        imported.append({"idx": index, "problem_id": problem_id, "title": row["title"]})
        # 题建好后再裁图：没勾选的题不产生文件
        try:
            figure_list = json.loads(str(row["figures_json"] or "[]"))
        except (json.JSONDecodeError, TypeError):
            figure_list = []
        if isinstance(figure_list, list) and figure_list:
            count = _save_figures(db, problem_id, figure_list, str(batch["pdf_key"] or ""))
            imported[-1]["figures"] = count
            if count == 0 and batch["pdf_key"]:
                imported[-1]["figure_warning"] = "插图裁剪失败，可重新导入该 PDF"
        # 定义式公式（f(S) = ⊕ᵢ∈S aᵢ 这类）再补一张原图：文本行保留语义，
        # 显示层由前端用图替换，排版与原 PDF 一致
        try:
            math_count = attach_math_figures(
                db, problem_id, str(batch["pdf_key"] or ""), statement
            )
            if math_count:
                imported[-1]["figures"] = int(imported[-1].get("figures") or 0) + math_count
        except Exception:  # noqa: BLE001 - 公式截图是增强功能，失败不影响入库
            pass

    # 临时库每次确认入库都把数量压回上限：超出的删最早入库的，留下的就是最新一批。
    # 永久库在这一步直接返回 0：不设上限，也不自动删题。
    trimmed = 0
    try:
        trimmed = problem_purge.trim_to_cap(db, bank_id=int(bank["id"]))
    except Exception as exc:  # noqa: BLE001 - 上限清理是收尾动作，不该判入库失败
        print(f"题库上限清理失败：{exc}", flush=True)
    # 单批就超过上限时，刚入库的题也可能被清掉；别让前端去打开一道已经不在的题
    imported = [
        item
        for item in imported
        if db.query_one("SELECT 1 FROM problems WHERE id=?", (int(item["problem_id"]),))
    ]
    if imported:
        with db.transaction() as conn:
            conn.execute("UPDATE import_batches SET status='confirmed' WHERE id=?", (int(batch_id),))
    return {
        "ok": True,
        "imported": imported,
        "duplicates": duplicates,
        "skipped": skipped,
        "bank": banks.view(db, bank, role),
        "library_total": int(db.query_scalar(
            "SELECT COUNT(*) FROM problems WHERE bank_id=?", (int(bank["id"]),), 0
        )),
        "library_cap": banks.cap_of(bank),
        "library_replaced": trimmed,
    }


def batch_detail(db: Any, batch_id: int) -> Dict[str, Any]:
    batch = db.query_one("SELECT * FROM import_batches WHERE id=?", (int(batch_id),))
    if batch is None:
        raise KeyError(batch_id)
    rows = db.query_all("SELECT * FROM import_segments WHERE batch_id=? ORDER BY idx", (int(batch_id),))
    return {
        "batch_id": int(batch["id"]),
        "status": str(batch["status"]),
        "created_at": str(batch["created_at"]),
        "segments": [
            {
                "idx": int(row["idx"]),
                "title": str(row["title"]),
                "lines": f"{int(row['start_line'])}-{int(row['end_line'])}",
                "chars": len(str(row["statement_md"])),
                "samples": int(row["sample_count"]),
                "judge_type": str(row["judge_type"]),
                "confidence": str(row["confidence"]),
                "status": str(row["status"]),
                "problem_id": int(row["problem_id"]) if row["problem_id"] else None,
            }
            for row in rows
        ],
    }
