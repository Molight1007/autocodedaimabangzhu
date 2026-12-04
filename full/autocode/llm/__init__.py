"""autoCode LLM 客户端包。

对外四个模块：
- `client`：DeepSeek 客户端（重试 + 退避 + JSON mode + usage 记账）
- `keys` / `settings`：密钥与配置的读取与落盘
- `messages`：消息体构造

历史：P0 阶段曾迁入 `analyzer`（题目算法特征分析），它只服务完整版的 agent 链路；
agent 删除后已无调用方，随之移除（连同 `engine/verify/verdict.py` 那套对拍结论结构）。
"""

from __future__ import annotations
