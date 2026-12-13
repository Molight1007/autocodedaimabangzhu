"""题库接口（从 web/api.py 拆出，R4 行数门禁）。

三个动作：列库、建永久库（仅管理员）、把题移到另一个库。
业务规则全在 `app/banks.py`，这里只做参数校验与权限落点。
"""

from __future__ import annotations

from typing import Any, Dict

from ..app import banks
from ..store.db import get_db


def list_banks(role: str = "admin") -> Dict[str, Any]:
    """题库清单：默认题库 + 管理员建的永久库，附带题量、上限、能否改。

    `role` 一并返回：前端靠它决定「新建题库」按钮显不显示。按钮只是提示，
    真正的拒绝在 `create_bank`，绕过按钮直接发请求一样会被挡。
    """
    return {"ok": True, "role": role, "banks": banks.list_banks(get_db(), role)}


def create_bank(payload: Dict[str, Any]) -> Dict[str, Any]:
    """新建永久库：只有管理员能建。普通用户请求到这里会被明确拒绝，不静默。"""
    role = str(payload.get("_role") or "admin")
    if role != "admin":
        return {"error": banks.DENY_CREATE, "code": "FORBIDDEN"}
    return banks.create(get_db(), payload.get("name"), str(payload.get("_user") or ""))


def move_problem_bank(payload: Dict[str, Any]) -> Dict[str, Any]:
    """把一道题移到另一个题库。源库和目标库都要有写权限。

    移动是「改归属」不是「复制」：同题在两库各一份请分别导入（唯一约束按库算）。
    """
    role = str(payload.get("_role") or "admin")
    db = get_db()
    try:
        pid = int(payload.get("id"))
        target_id = int(payload.get("bank_id"))
    except (TypeError, ValueError):
        return {"error": "题号或目标题库无效"}
    row = db.query_one("SELECT id, title, bank_id FROM problems WHERE id=?", (pid,))
    if row is None:
        return {"error": f"题目 {pid} 不存在"}
    source = banks.resolve(db, row["bank_id"], role)
    if not source.get("ok"):
        return {"error": source.get("error") or "没有权限", "code": source.get("code")}
    target = banks.resolve(db, target_id, role)
    if not target.get("ok"):
        return {"error": target.get("error") or "没有权限", "code": target.get("code")}
    with db.transaction() as conn:
        conn.execute("UPDATE problems SET bank_id=? WHERE id=?", (target_id, pid))
    from ..app import problems_admin

    trimmed = problems_admin.trim_to_cap(target_id, db=db)
    return {"ok": True, "id": pid, "bank_id": target_id, "trimmed": trimmed}
