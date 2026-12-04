"""引擎判定层。

- `comparator.py`：checker_type 分派与输出比对（完整版判题在用）
- `cross_check.py`：对拍重写（`app/prep_service` 在用）
- `invariants.py`：输入不变量自检（`engine/datagen/input_parser` 在用）

历史：`verdict.py`（对拍结论数据结构 + `create_skipped_verdict`）只服务 analyzer，
agent 删除后一并移除。
"""

from __future__ import annotations
