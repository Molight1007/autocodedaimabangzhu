"""D3 复核的调用编排：选条 → 分批 → 重试。

单独成模块的理由：这是唯一会因"复核结果不可用"把整道题判失败的环节，
分块与重试规则集中在这里，主流程只拿到一份 verdict 列表，不必关心运输细节。
"""

from __future__ import annotations

import random
from typing import Any, Dict, List, Optional, Sequence

from . import config
from .errors import StageFailure
from .llm_stage import StageError, StageRunner
from .stages import DATASET_REVIEW
from .validators import check_dataset_review


def chunk(
    items: Sequence[Dict[str, Any]], *,
    max_chars: int = config.REVIEW_MAX_CHARS, max_items: int = 20,
) -> List[List[Dict[str, Any]]]:
    """把待复核条目切成若干批：单批不超过 120 KB / 20 条。"""
    chunks: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    size = 0
    for item in items:
        length = len(str(item.get("input", ""))) + len(str(item.get("expected_output", ""))) + 80
        if current and (size + length > max_chars or len(current) >= max_items):
            chunks.append(current)
            current, size = [], 0
        current.append(item)
        size += length
    if current:
        chunks.append(current)
    return chunks


def _user_text(statement: str, items: Sequence[Dict[str, Any]]) -> str:
    parts = [str(statement).rstrip(), "", "<待复核数据>",
             "（expected_output 是参考解在评测机上真实跑出来的，不是生成者写的；仍请独立计算）"]
    for item in items:
        parts += [
            f"[index={item['index']}] [layer={item['layer']}]",
            "input:",
            str(item["input"]).rstrip("\n"),
            "expected_output:",
            str(item["expected_output"]).rstrip("\n"),
            "[/index]",
        ]
    parts.append("</待复核数据>")
    return "\n".join(parts)


def run(
    runner: StageRunner,
    statement: str,
    executed: Sequence[Dict[str, Any]],
    *,
    judge_type: str,
    tolerance: str,
    attempt: int,
    seed: int,
    indexes: Optional[Sequence[int]] = None,
) -> List[Dict[str, Any]]:
    """送 D3 复核，返回通过校验的 verdict 列表。

    `indexes` 为 None 时按默认策略选条：打乱后只送"模型算得动"的条目
    （stress 层与超长输入跳过），再按 `review_sample` 抽样。
    传入列表时只复核这几条——双实现对拍里"两份结果不同"的冲突条目走这条路径；
    传空列表表示"一条都不用复核"（两份实现全部一致）。
    """
    if indexes is not None:
        picked = []
        for raw_index in indexes:
            index = int(raw_index)
            item = executed[index]
            # 冲突条目也要过"算得动"这道筛：上万字符的 stress 送复核只会得到
            # uncertain（未送复核的冲突条目由调用方按 mismatch 处理）。
            if config.worth_reviewing(item["layer"], len(item["input"])):
                picked.append(index)
    else:
        order = list(range(len(executed)))
        random.Random(int(seed)).shuffle(order)
        # 上万字符的 stress 用例不送复核：模型手算不动，只会回 uncertain（见 config 说明）
        picked = [
            index for index in order
            if config.worth_reviewing(executed[index]["layer"], len(executed[index]["input"]))
        ]
        sample = config.review_sample()
        if sample < 1.0 and picked:
            keep = max(1, int(round(len(picked) * sample)))
            picked = [picked[int(i * len(picked) / keep)] for i in range(keep)]

    review_input = [
        {
            "index": index,
            "layer": executed[index]["layer"],
            "input": executed[index]["input"],
            "expected_output": executed[index]["expected_output"],
        }
        for index in picked
    ]

    reviewed: List[Dict[str, Any]] = []
    last_error = ""
    for batch in chunk(review_input):
        ok = False
        for _retry in (1, 2):
            try:
                payload = runner.call(
                    DATASET_REVIEW, _user_text(statement, batch), attempt=attempt,
                )
            except StageError as exc:
                raise StageFailure("dataset_review", f"复核不可用：{exc}") from exc
            verdict = check_dataset_review(payload, batch, judge_type, tolerance)
            if verdict.ok:
                reviewed.extend(verdict.items)
                ok = True
                break
            last_error = "；".join(verdict.fatal)
        if not ok:
            raise StageFailure("dataset_review", f"复核结果不可用：{last_error}")
    return reviewed


__all__ = ["chunk", "run"]
