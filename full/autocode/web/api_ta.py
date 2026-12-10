"""助教问答的接口薄封装（与 `api_tutor.py` 同款拆分，守住 R4 ≤800 行门禁）。

`api.py` 末尾把这里的函数转发回去，server.py / desktop/app.py 仍只依赖 api。
"""

from __future__ import annotations

from typing import Any, Dict

from ..app import ta_service
from ..store.db import get_db


def ta_ask(payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST /api/problems/{id}/ta-ask。"""
    try:
        problem_id = int(payload.get("problem_id") or 0)
    except (TypeError, ValueError):
        problem_id = 0
    if problem_id <= 0:
        return {"error": "缺少 problem_id"}
    user = str(payload.get("user") or "default")
    try:
        return ta_service.ta_ask(get_db(), problem_id, user, payload)
    except ta_service.TaError as exc:
        return {"error": str(exc)}


def ta_history(problem_id: int) -> Dict[str, Any]:
    """GET /api/problems/{id}/ta-history。"""
    return ta_service.ta_history(get_db(), int(problem_id), "default")


def ta_clear(payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST /api/problems/{id}/ta-clear。"""
    try:
        problem_id = int(payload.get("problem_id") or 0)
    except (TypeError, ValueError):
        problem_id = 0
    if problem_id <= 0:
        return {"error": "缺少 problem_id"}
    user = str(payload.get("user") or "default")
    return ta_service.ta_clear(get_db(), problem_id, user)
