"""补全相关的 CLI 子命令（`repair` / `figures-text`）。

从 `cli.py` 拆出：`cli.py` 受 R4 行数门禁（≤800 行）约束，而这两个命令各自
带参数解析与逐条打印，合起来 70 余行。这里只依赖 store 与 app 层，不依赖
`cli.py` 的私有函数，避免循环导入。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import List

from .app.prep_service import PrepService
from .app.repair_service import backfill_inner_text, ensure_repair
from .llm.client import LlmClient
from .store.db import Database


def _db(args: argparse.Namespace) -> Database:
    path = Path(args.db) if getattr(args, "db", None) else None
    db = Database(path) if path is not None else Database()
    db.init_schema()
    return db


def cmd_figures_text(args: argparse.Namespace) -> int:
    """给已有题目补「图里抽出的文字」；只解析本地 PDF，不调用模型。"""
    db = _db(args)
    result = backfill_inner_text(db, args.pdf, source_prefix=args.source_prefix)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["filled"] else 1


def cmd_repair(args: argparse.Namespace) -> int:
    """补全题面/样例（图里的规则 → 文字、拆坏的样例 → 还原）。

    补不出来就落 `need_human` 并返回非 0，交人工确认；不静默放行。
    """
    db = _db(args)
    targets: List[int] = []
    if args.problem_id:
        targets = [int(args.problem_id)]
    elif args.all:
        rows = db.query_all(
            "SELECT id FROM problems WHERE status IN ('draft','failed','preparing') ORDER BY id"
        )
        targets = [int(row["id"]) for row in rows]
    if not targets:
        print("没有可补全的题目")
        return 0 if args.all else 1

    failures = 0
    for problem_id in targets:
        problem = dict(db.query_one("SELECT * FROM problems WHERE id=?", (problem_id,)) or {})
        if not problem:
            print(f"#{problem_id} 不存在")
            failures += 1
            continue
        service = PrepService(db=db, client=LlmClient(verbose=False), max_calls=args.budget)
        service.use_problem(problem_id)
        samples = service.store.load_samples(problem_id)
        try:
            result = ensure_repair(service, problem, samples, force=args.force)
        except Exception as exc:  # noqa: BLE001 - 单题失败不拖垮批量
            print(f"#{problem_id} {problem.get('title')}: 需要人工 —— {str(exc)[:200]}")
            failures += 1
            continue
        _print_result(problem_id, problem, result)
    return 0 if failures == 0 else 1


def _print_result(problem_id: int, problem: dict, result: dict) -> None:
    rules = result.get("rules") or []
    changed = sum(1 for item in result.get("samples") or [] if item.get("changed"))
    print(
        f"#{problem_id} {problem.get('title')}: {result.get('status')}"
        f"｜规则 {len(rules)} 条｜样例改动 {changed} 条｜置信度 {result.get('confidence')}"
    )
    for rule in rules:
        print(f"   - {rule.get('text')}  ← {rule.get('evidence')}")
