"""autoCode 算法题学习工具包。

分层（上游 -> 下游，禁止逆流，见 tools/check_layering.py）::

    app/     编排层（预生成流水线 / 导入 / 提示 / 导出）
    engine/  确定性引擎（零 LLM：runner / sandbox / datagen / verify）
    llm/     DeepSeek 客户端（chat / 记账 / 设置）
    store/   SQLite + 仓储 + schema
    prompts/ 提示词模板（.md + 插值）
    web/     完整版业务层（HTTP 8765，桌面端共用同一份）
    desktop/ 桌面壳（pywebview，只做 JS 桥）
    slim2/   精简版（服务器多人：导入 / 数据 / 对抗 / 教学）
    tools/   门禁脚本
    tests/   自动化测试

完整版与精简版共用 engine / llm / store / prompts 四层底座，
生成链路各有一份实现：完整版在 app/prep_service，精简版在 slim2/dataset。
"""

from __future__ import annotations

__version__ = "0.0.1-p0"

__all__ = ["__version__"]
