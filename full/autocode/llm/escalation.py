"""兜底升级模型：主模型写不出解时换更强的 pro 重写。

单独成文件的原因：`llm/client.py` 受 R4 行数门禁约束（≤800 行），而这段策略
与 HTTP 调用无关，放在一起会把 client 顶过门禁。

默认主模型是 `deepseek-flash`（便宜快），只有「已经失败」的调用才按次覆盖成
`deepseek-v4-pro`；日常调用与计费口径不变。设环境变量
`DEEPSEEK_ESCALATION_MODEL=""` 可整体关掉升级。
"""

from __future__ import annotations

import os
from typing import Any

DEFAULT_MODEL = "deepseek-flash"
ESCALATION_MODEL = "deepseek-v4-pro"
_ENV_ESCALATION = "DEEPSEEK_ESCALATION_MODEL"


def escalation_model(main_model: str = "") -> str:
    """返回兜底模型名；为空或与主模型相同表示"不升级"。"""
    name = os.environ.get(_ENV_ESCALATION, ESCALATION_MODEL).strip()
    if not name or name == str(main_model or DEFAULT_MODEL):
        return ""
    return name


def escalation_for(client: Any) -> str:
    """从客户端取主模型再算兜底模型；测试桩没有 config 时按默认主模型算。"""
    config = getattr(client, "config", None)
    return escalation_model(str(getattr(config, "model", "") or ""))
