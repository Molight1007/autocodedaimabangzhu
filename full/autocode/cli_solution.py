"""`solution-set` 子命令：人工补参考解（难题兜底）。

为什么单独一个模块：`cli.py` 有 R4 行数门禁（≤800 行），这条命令连参数带
输出近 30 行，塞进去会让入口文件超限。职责也确实是独立的——它只碰
`problems_admin.set_reference`，与其它子命令没有共享逻辑。
"""

from __future__ import annotations

import argparse
from pathlib import Path


def add_parser(sub: argparse._SubParsersAction) -> None:  # noqa: SLF001 - argparse 私有类型仅作注解
    parser = sub.add_parser(
        "solution-set", help="人工补参考解（过题面全部样例才落库，难题兜底，不调 LLM）"
    )
    parser.add_argument("--problem-id", type=int, required=True)
    parser.add_argument("--file", required=True, help="参考解代码文件路径")
    parser.add_argument("--lang", default="python", choices=["python", "cpp", "c", "java"])
    parser.add_argument("--approach", default="人工提供", help="算法名（界面上显示）")
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    from .app import problems_admin
    from .store.db import get_db

    try:
        code = Path(args.file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"读不到代码文件：{exc}")
        return 1
    result = problems_admin.set_reference(
        int(args.problem_id),
        code,
        lang=str(args.lang),
        approach=str(args.approach or ""),
        db=get_db(),
    )
    if result.get("error"):
        print(result["error"])
        return 1
    print(
        f"#{result['id']} 已写入 {result['lang']} 参考解"
        f"（{result['samples_passed']} 组题面样例全部通过，方案：{result['approach']}）；"
        "状态已复位为 draft，可重新 generate"
    )
    return 0
