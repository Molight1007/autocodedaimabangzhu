"""D2-G：执行模型写的生成器代码，按目标条数造出这批输入。

为什么要这一层（而不是继续让模型逐条吐数据）：
- 逐条吐数据的成本随条数线性增长，一次写出 9 万 token 仍可能被截断（实测发生过）；
- 生成器只写一份逻辑，造 12 条和造 200 条的成本几乎一样；
- 随机源由代码控制（固定种子），同一条提示词重复跑结果可复现。

安全边界：这里是**同进程 exec**，不是沙箱。隔离手段是空 builtins + 白名单命名空间，
目的是"防止误触"（读文件、联网、死循环），不是"防止恶意"。真正的边界是
"只有管理员能触发数据生成"。要跑不可信代码请用 engine/sandbox 那套子进程方案。
"""

from __future__ import annotations

import ast
import math
import random
import signal
from typing import Any, Dict, List

from . import io_spec

#: 生成器能看到的全部名字。加名字等于扩权，改这里要同时改提示词里的"可用内置"清单。
_SAFE_NAMES: Dict[str, Any] = {
    "range": range, "len": len, "int": int, "float": float, "str": str,
    "list": list, "dict": dict, "tuple": tuple, "set": set,
    "sorted": sorted, "min": min, "max": max, "abs": abs, "round": round,
    "sum": sum, "enumerate": enumerate, "zip": zip, "map": map, "filter": filter,
    "any": any, "all": all, "bool": bool, "isinstance": isinstance,
    "True": True, "False": False, "None": None,
}

#: 固定种子：同一份生成器 + 同一目标条数，每次跑出同一批数据（可复现、可对账）。
DEFAULT_SEED = 20261202


class GeneratorError(Exception):
    """生成器不可用：语法错、运行时报错、超时、条数不符。"""


class _Timeout(Exception):
    pass


class _Deadline:
    """给 exec / 函数调用加墙钟上限。

    只在支持 SIGALRM 的平台生效（Linux/macOS）。Windows 上没有这个信号，
    退化为"不设超时"——本地开发可接受，服务器才是长跑场景。
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = float(seconds)
        self.enabled = hasattr(signal, "SIGALRM") and hasattr(signal, "setitimer")
        self._old: Any = None

    def __enter__(self) -> "_Deadline":
        if self.enabled:
            self._old = signal.signal(signal.SIGALRM, self._fire)
            signal.setitimer(signal.ITIMER_REAL, self.seconds)
        return self

    def __exit__(self, *exc: Any) -> bool:
        if self.enabled:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._old)
        return False

    @staticmethod
    def _fire(signum: int, frame: Any) -> None:
        raise _Timeout()


def _namespace() -> Dict[str, Any]:
    space = dict(_SAFE_NAMES)
    space["__builtins__"] = {}          # 掐断 import / open / eval / exec
    space["math"] = math
    return space


def _compile(code: str) -> Any:
    """解析并静态拦掉最可能卡死的写法。

    `while` 是造数据场景里唯一常见的死循环来源，而它几乎总能改写成 `for`；
    禁掉它比"等超时"可靠 —— Windows 上没有 SIGALRM，超时保护根本不生效，
    真写了死循环会把整个 worker 挂住（本地实测过一次）。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise GeneratorError(f"生成器语法错误：第 {exc.lineno} 行 {exc.msg}")
    for node in ast.walk(tree):
        if isinstance(node, ast.While):
            raise GeneratorError(f"不允许 while（第 {node.lineno} 行）；造数据请用 for")
    return compile(tree, "<generator>", "exec")


def run(code: str, target: int, *, seed: int = DEFAULT_SEED, timeout_s: float = 20.0) -> List[Dict[str, Any]]:
    """执行 `code` 里的 `build(rng, target)`，返回 target 条 cases。

    返回的每项形如 `{"layer", "size_class", "input", "why"}`，与 D2 逐条吐数据的
    cases 同形——下游校验、执行、复核一行都不用改。
    """
    if not str(code or "").strip():
        raise GeneratorError("generator 为空")
    if int(target) <= 0:
        raise GeneratorError(f"目标条数非法：{target}")

    binary = _compile(str(code))
    space = _namespace()
    try:
        with _Deadline(timeout_s):
            exec(binary, space)  # noqa: S102 - 隔离手段见模块说明
    except _Timeout:
        raise GeneratorError(f"生成器定义超过 {timeout_s:g} 秒（可能有死循环）")
    except Exception as exc:  # noqa: BLE001 - 任何报错都要变成可读结论
        raise GeneratorError(f"生成器执行报错：{type(exc).__name__}: {exc}")

    build = space.get("build")
    if not callable(build):
        raise GeneratorError("生成器里没有定义 build(rng, target)")

    try:
        with _Deadline(timeout_s):
            rows = build(random.Random(seed), int(target))
    except _Timeout:
        raise GeneratorError(f"build() 运行超过 {timeout_s:g} 秒（可能有死循环）")
    except Exception as exc:  # noqa: BLE001
        raise GeneratorError(f"build() 报错：{type(exc).__name__}: {exc}")

    if not isinstance(rows, list):
        raise GeneratorError(f"build() 应返回 list，实际返回 {type(rows).__name__}")
    if len(rows) != int(target):
        raise GeneratorError(f"build() 返回 {len(rows)} 条，应为 {target} 条")
    items = [dict(row) for row in rows if isinstance(row, dict)]
    if len(items) != len(rows):
        raise GeneratorError("build() 返回的列表里有非字典元素")
    return items


def build_cases(payload: Dict[str, Any], min_cases: int) -> List[Dict[str, Any]]:
    """从 D2-G 的 payload 里取 `generator` 执行，返回 cases 列表。

    目标条数以 `plan.target_count` 为准：缺失、越界、或少于产品下限都算"生成器不可用"，
    由上层决定回退——这里不猜目标条数，猜错会让分层配额对不上。

    还要验一次"生成器产出符不符合它自己写的契约"：多行记录类题目（图论、矩阵）
    最容易出现契约写一套、生成器拼另一套。**过半不符就判定生成器不可用**，
    让上层退回逐条模式——否则这批数据会在契约校验里被整批剔光，白跑两轮。
    """
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    try:
        target = int(plan.get("target_count"))
    except (TypeError, ValueError):
        raise GeneratorError("plan.target_count 缺失或不是整数")
    if target < int(min_cases):
        raise GeneratorError(f"plan.target_count={target} 少于下限 {min_cases}")
    items = run(str(payload.get("generator") or ""), target)

    spec = payload.get("io")
    if isinstance(spec, dict) and spec.get("input"):
        # 原始 io 里的 len 可能是 "n" 这种引用名，必须走 parse 规整后才能逐条读
        parsed, problems = io_spec.parse(spec)
        if not problems and parsed.get("input"):
            bad = [
                index for index, item in enumerate(items, 1)
                if not io_spec.validate_input(parsed, str(item.get("input") or ""))[0]
            ]
            if len(bad) * 2 > len(items):
                raise GeneratorError(
                    f"生成器产出 {len(bad)}/{len(items)} 条不符它自己写的契约"
                    f"（首条不符：第 {bad[0]} 条），改为直接给数据"
                )
    return items
