"""引擎沙箱层。

- `agent_guard.py`：LLM 生成物专用严格守卫（禁 import/input 等），精简版参考解在用。

历史：`py_validator.py`（Python 源码语法预检）只被包门面导出、无任何调用方，
已移除；语法错误现在由执行器真跑时给出，比预检更接近真实评测。
"""

from __future__ import annotations

from .agent_guard import GuardViolation, check_code_safety

__all__ = ["GuardViolation", "check_code_safety"]
