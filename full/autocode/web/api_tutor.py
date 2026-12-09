"""建模对话的接口薄封装（从 `api.py` 拆出，守住 R4「文件 ≤800 行」门禁）。

`api.py` 末尾把这里的函数转发回去，所以 `web/server.py` 与 `desktop/app.py` 仍然
只 `import autocode.web.api`，两端行为一致（契约 §1）。业务全在
`app/guide_service.py`（树）与 `app/tutor_service.py`（会话），本文件只做参数整形。
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..app import guide_service, tutor_service
from ..store.db import get_db


def _int(payload: Dict[str, Any], key: str) -> int:
    try:
        return int(payload.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _progress(state_json: Any) -> Dict[str, int]:
    try:
        import json

        state = json.loads(state_json or "{}")
    except (TypeError, ValueError):
        return {"done_nodes": 0, "total_nodes": 0, "layer": 0}
    filled = state.get("filled") or {}
    passed = state.get("passed") or []
    # 代填的节点也算“已走完”，但不能算答对；界面另有未过数量。
    return {
        "done_nodes": len(filled),
        "passed_nodes": len(passed),
        "unfilled_nodes": len(state.get("unfilled") or []),
        "layer": int(state.get("layer") or 0),
    }


def tutor_problems() -> Dict[str, Any]:
    """建模页的题目列表：哪些题已有树、树是不是 ready、有没有没结束的会话。"""
    db = get_db()
    rows = db.query_all("SELECT id, title, status, tier FROM problems ORDER BY id")
    items: List[Dict[str, Any]] = []
    for row in rows:
        pid = int(row["id"])
        guide = db.query_one(
            "SELECT id, version, status FROM problem_guides WHERE problem_id=?"
            " ORDER BY CASE status WHEN 'ready' THEN 0 ELSE 1 END, version DESC LIMIT 1",
            (pid,),
        )
        session = db.query_one(
            "SELECT id, status, state_json FROM tutor_sessions"
            " WHERE problem_id=? AND status IN ('active','done') ORDER BY id DESC LIMIT 1",
            (pid,),
        )
        progress = _progress(session["state_json"] if session else "")
        done_nodes = progress["done_nodes"]
        guide_status = str(guide["status"]) if guide else ""
        items.append(
            {
                "id": pid,
                "title": str(row["title"]),
                "status": str(row["status"]),
                "tier": str(row["tier"] or ""),
                "guide_id": int(guide["id"]) if guide else 0,
                "guide_status": guide_status,
                "guide_version": int(guide["version"]) if guide else 0,
                "usable": guide_status == "ready",
                "session_id": int(session["id"]) if session else 0,
                "session_status": str(session["status"]) if session else "",
                "session_done": done_nodes,
                "session_passed": progress["passed_nodes"],
                "session_unfilled": progress["unfilled_nodes"],
            }
        )
    return {"items": items}


def tutor_guide(problem_id: int) -> Dict[str, Any]:
    return guide_service.guide_view(get_db(), int(problem_id))


def tutor_generate_guide(payload: Dict[str, Any]) -> Dict[str, Any]:
    """生成一棵树（耗时数十秒，走 HTTP 层 heavy 名额）。落库状态一律 draft。"""
    pid = _int(payload, "problem_id")
    if pid <= 0:
        return {"error": "缺少 problem_id"}
    return guide_service.generate_guide(
        get_db(), pid, model=str(payload.get("model") or "")
    )


def tutor_guide_save(payload: Dict[str, Any]) -> Dict[str, Any]:
    pid = _int(payload, "problem_id")
    tree = payload.get("tree")
    if pid <= 0 or not isinstance(tree, dict):
        return {"error": "缺少 problem_id 或 tree"}
    return guide_service.save_guide(
        get_db(),
        pid,
        tree,
        guide_id=_int(payload, "guide_id"),
        make_ready=bool(payload.get("make_ready")),
    )


def tutor_start(payload: Dict[str, Any]) -> Dict[str, Any]:
    pid = _int(payload, "problem_id")
    if pid <= 0:
        return {"error": "缺少 problem_id"}
    return tutor_service.start(
        get_db(),
        pid,
        student=str(payload.get("student") or "local"),
        force_new=bool(payload.get("force_new")),
    )


def tutor_answer(payload: Dict[str, Any]) -> Dict[str, Any]:
    sid = _int(payload, "session_id")
    if sid <= 0:
        return {"error": "缺少 session_id"}
    return tutor_service.answer(
        get_db(), sid, str(payload.get("text") or ""), model=str(payload.get("model") or "")
    )


def tutor_session(session_id: int) -> Dict[str, Any]:
    return tutor_service.session_view(get_db(), int(session_id))
