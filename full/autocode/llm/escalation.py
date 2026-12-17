"""兜底升级模型：主模型写不出解时换更强的模型重写。

默认升级关闭：`ESCALATION_MODEL` 与主模型同名（天翼云网关当前只开通了这一个模型）。
设环境变量 `DEEPSEEK_ESCALATION_MODEL=<模型名>` 可重新开启升级。
"""

from __future__ import annotations

import os
from typing import Any

DEFAULT_MODEL = "deepseek-v4.1-flash-1214"
ESCALATION_MODEL = "deepseek-v4.1-flash-1214"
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
