"""题库：默认题库 + 管理员新建的永久库。

规则（沿用精简版已跑通的实现，2026-12-12 移植进完整版）：

- 默认题库（kind=temp）：所有登录账号可增删题目，最多 `DEFAULT_CAP` 道，
  超限自动删最早入库的（按 id 从小到大）；
- 永久库（kind=permanent）：只有管理员可增删题目，不限数量，任何操作都不自动删题；
- 判定只在服务端做。前端把按钮置灰只是提示，绕过按钮直接发请求一样会被拒。

两类库的差别只有两条：能不能被普通用户改、有没有题量上限。别再加第三类。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

DEFAULT_ID = 1
DEFAULT_NAME = "默认题库"
KIND_TEMP = "temp"
KIND_PERMANENT = "permanent"
MAX_NAME_CHARS = 40
#: 默认题库的题量上限；永久库不受它约束。部署时可用环境变量调整。
DEFAULT_CAP = 100

DENY_ADD = "永久库的题目只能由管理员添加"
DENY_DELETE = "永久库的题目只能由管理员删除"
DENY_CREATE = "只有管理员可以新建题库"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cap_setting() -> int:
    """默认题库上限：`AUTOCODE_BANK_CAP` 覆盖，非法值退回 100。"""
    raw = os.environ.get("AUTOCODE_BANK_CAP", "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_CAP
    return value if value > 0 else DEFAULT_CAP


def get(db: Any, bank_id: Any) -> Optional[Dict[str, Any]]:
    """按 id 取一行；不存在返回 None。"""
    try:
        key = int(bank_id)
    except (TypeError, ValueError):
        return None
    row = db.query_one(
        "SELECT id, name, kind, created_by, created_at FROM banks WHERE id=?", (key,)
    )
    return dict(row) if row is not None else None


def is_permanent(bank: Optional[Dict[str, Any]]) -> bool:
    return bool(bank) and str(bank.get("kind") or "") == KIND_PERMANENT


def cap_of(bank: Optional[Dict[str, Any]]) -> int:
    """0 表示不限。永久库永远返回 0，别再拿 100 去卡它。"""
    if is_permanent(bank):
        return 0
    return cap_setting()


def can_manage(bank: Optional[Dict[str, Any]], role: str) -> bool:
    """这个角色能不能在这个库里增删题目。"""
    if bank is None:
        return False
    return (not is_permanent(bank)) or str(role or "") == "admin"


def view(db: Any, bank: Dict[str, Any], role: str = "admin") -> Dict[str, Any]:
    """界面要的形态：题量、上限、当前角色能不能改。"""
    bank_id = int(bank["id"])
    total = int(
        db.query_scalar("SELECT COUNT(*) FROM problems WHERE bank_id=?", (bank_id,), 0)
    )
    return {
        "id": bank_id,
        "name": str(bank["name"]),
        "kind": str(bank["kind"]),
        "created_by": str(bank.get("created_by") or ""),
        "created_at": str(bank.get("created_at") or ""),
        "total": total,
        "cap": cap_of(bank),
        "can_manage": can_manage(bank, role),
    }


def list_banks(db: Any, role: str = "admin") -> List[Dict[str, Any]]:
    rows = db.query_all("SELECT id, name, kind, created_by, created_at FROM banks ORDER BY id")
    return [view(db, dict(row), role) for row in rows]


def create(db: Any, name: Any, user: str = "") -> Dict[str, Any]:
    """新建永久库。名字 1~40 字，不能与已有库重名。调用方负责先判角色。"""
    text = str(name or "").strip()
    if not text:
        return {"error": "库名不能为空", "code": "INVALID_INPUT"}
    if len(text) > MAX_NAME_CHARS:
        return {"error": f"库名最多 {MAX_NAME_CHARS} 个字", "code": "INVALID_INPUT"}
    if text == DEFAULT_NAME:
        return {"error": f"「{DEFAULT_NAME}」是内置题库名，换一个", "code": "INVALID_INPUT"}
    if db.query_one("SELECT id FROM banks WHERE name=?", (text,)) is not None:
        return {"error": f"已经有叫「{text}」的题库了", "code": "INVALID_INPUT"}
    with db.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO banks(name, kind, created_by, created_at) VALUES(?,?,?,?)",
            (text, KIND_PERMANENT, str(user or ""), _now()),
        )
        bank_id = int(cursor.lastrowid)
    bank = get(db, bank_id)
    if bank is None:
        return {"error": "题库创建失败，请重试", "code": "INTERNAL"}
    return {"ok": True, "bank": view(db, bank, "admin")}


def resolve(db: Any, bank_id: Any, role: str = "admin") -> Dict[str, Any]:
    """取题库并附带写入权限判定；不存在返回 error。导入/删除前的第一道检查。"""
    bank = get(db, bank_id if bank_id not in (None, "") else DEFAULT_ID)
    if bank is None:
        return {"error": "题库不存在", "code": "NOT_FOUND"}
    if not can_manage(bank, role):
        return {"error": DENY_ADD, "code": "FORBIDDEN", "bank": view(db, bank, role)}
    return {"ok": True, "bank": bank, "role": role}
