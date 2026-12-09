"""补全结果的接口视图（薄封装，不碰 SQL）。

从 `api.py` 拆出：`api.py` 受 R4 行数门禁（≤800 行）约束。这里只把库里存的
`repair_json` 整理成前端要的字段，判断口径一律复用 `app.repair_service.repair_flag`，
避免前后端各写一份。
"""

from __future__ import annotations

from typing import Any, Dict


def repair_detail(payload: Dict[str, Any]) -> Dict[str, Any]:
    """题目详情里的 `repair` 块；无补全记录时返回空结构。"""
    data = payload if isinstance(payload, dict) else {}
    return {
        "status": data.get("status") or "",
        "confidence": data.get("confidence"),
        "need_human": bool(data.get("need_human")),
        "reason": data.get("reason") or data.get("skipped_reason") or "",
        "rules": data.get("rules") or [],
        "issues": data.get("issues") or [],
        "figure_text": data.get("figure_text") or "",
        "samples": data.get("samples") or [],
        "has_injection": bool(data.get("has_injection")),
    }
