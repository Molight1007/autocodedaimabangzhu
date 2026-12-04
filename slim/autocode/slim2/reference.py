"""D1R：代码答案 —— 先写程序，再用它跑出每一条数据的期望输出。

为什么答案要由代码算：
两轮 LLM 口算一致，并不等于正确 —— 同一类错误（大数、取模、浮点、边界下标）
会一起犯，而且很难被对方发现。真正的判据只有一条：
**同一道题的代码答案，喂进这条输入，吐出来的就是这个输出**。

做法：
1. 让模型写一份 Python 参考解（`slim_reference` 模板，只输出代码块）；
2. 先过静态安全守卫，再交给评测机（沙箱）编译/运行；
3. **样例锚定（可选）**：题面有样例时，代码必须在全部样例上与题面输出一致；
   没有样例时照常执行，只把 `anchored` 标成 False —— 样例是加分项，不是门槛；
4. 逐条跑生成的输入，stdout 直接作为期望输出；跑不动的那条丢弃；
5. **双实现对拍（默认开）**：再写一份思路不同的代码，跑同一批输入，
   两份输出一致 → `dual_run`（两条互相独立的机器证据）；不一致的少数条目
   才送 D3 手算仲裁。这一步替代了"全量送模型手算"，见 `cross_run`。
6. 只开一份代码时退回 D3 独立复核：
   - 复核一致            → `cross_verified`
   - 复核算不准          → `reference_only`（执行结果为准）
   - 复核给出不同结果：
       * 代码已过全部样例 → 仍按执行结果（`reference_only`）
       * 没有样例可锚定   → 无法证明谁对，丢弃该条

注意：本模块只产出结论，不写库。入库与计数在 `dataset.py`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..engine.runner import (
    LANG_PYTHON,
    VERDICT_AC,
    prepare_program,
    release_program,
    run_prepared,
)
from ..engine.sandbox.agent_guard import check_code_safety
from . import config
from .llm_stage import StageError, StageRunner
from .stages import REFERENCE
from .validators import MAX_OUTPUT_CHARS, compare_output

# 执行状态：`execute_all` 用前两个，`run_items`（事后审计）用后四个
EXECUTED = "executed"
FAILED = "failed"
AGREE = "agree"
CORRECTED = "corrected"
CONFLICT = "conflict"
UNVERIFIED = "unverified"

_FENCE_RE = re.compile(r"```(?:[Pp]ython3?|py)?\s*\n(.*?)```", re.S)


@dataclass
class RunVerdict:
    """单条用例的复算结论。`output` 是代码答案真跑出来的完整 stdout。"""

    index: int
    status: str
    output: str = ""
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"index": self.index, "status": self.status,
                "output": self.output, "note": self.note}


@dataclass
class ReferenceResult:
    """整道题的门结论。

    `engaged=False` 表示代码答案不可用（编译失败 / 样例不符 / 安全守卫拦下）。
    `anchored` 只表示"题面样例全部通过"；没有样例时它必然是 False，
    但代码仍然可以执行、仍然产出期望输出。
    """

    engaged: bool
    anchored: bool = False
    reason: str = ""
    code: str = ""
    samples_passed: int = 0
    samples_total: int = 0
    #: 题面解析不出样例时，D2 会按契约重写一组。代码答案跑通它们也要记下来：
    #: 这些不是题面原文，不能算 `anchored`，但"完全没验过"也是错的。
    contract_passed: int = 0
    contract_total: int = 0
    verdicts: Dict[int, RunVerdict] = field(default_factory=dict)
    calls: int = 0
    tokens: int = 0
    #: 复核给出不同结果、但代码已过样例而保留的条数（见 `decide_cases`）
    conflicts_kept: int = 0

    def status_of(self, index: int) -> Optional[RunVerdict]:
        return self.verdicts.get(int(index))

    def counts(self) -> Dict[str, int]:
        tally: Dict[str, int] = {
            EXECUTED: 0, FAILED: 0, AGREE: 0, CORRECTED: 0, CONFLICT: 0, UNVERIFIED: 0,
        }
        for item in self.verdicts.values():
            tally[item.status] = tally.get(item.status, 0) + 1
        return tally


def extract_code(text: str) -> str:
    """从模型回复里取出代码：优先第一个围栏块，没有围栏就整段当代码。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    match = _FENCE_RE.search(raw)
    if match:
        return match.group(1).strip("\n")
    # 没围栏：去掉常见的"以下是代码："引导行
    lines = [line for line in raw.splitlines() if not line.strip().startswith(("以下是", "代码如下"))]
    return "\n".join(lines).strip("\n")


def _brief(value: Any, limit: int = 40) -> str:
    """单行摘要：喂给下一轮模型看的差异，别把整份数据塞进提示词。"""
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _sample_check(
    program: Any, samples: Sequence[Dict[str, Any]], judge: str, tolerance: str,
    timeout_ms: int,
) -> Tuple[int, List[str]]:
    """在题面样例上跑代码答案，返回 `(通过数, 失败说明)`。"""
    passed = 0
    problems: List[str] = []
    for order, sample in enumerate(samples, start=1):
        run = run_prepared(program, str(sample.get("input", "")), timeout_ms)
        if run["verdict"] != VERDICT_AC:
            problems.append(f"样例{order} 运行 {run['verdict']}")
            continue
        expected = sample.get("output", "")
        ok, _detail = compare_output(judge, expected, run["stdout"], tolerance)
        if ok:
            passed += 1
        else:
            # 只说"不符"的话，下一轮重写等于盲改（实测两次都卡在同一处）。
            # 把期望值与实际输出各带一小段，模型才知道是格式、边界还是题意理解错了。
            problems.append(
                f"样例{order} 输出不符（期望 {_brief(expected)!r}，实际 {_brief(run['stdout'])!r}）"
            )
    return passed, problems


@dataclass
class Prepared:
    """代码答案已落地并（或）已锚定。`program` 非空时由**调用方**负责 release。

    写代码只依赖题面；执行要等 D2 出输入，所以拆成"准备"与"跑数据"两段。
    """

    result: ReferenceResult
    program: Any = None


def write_and_anchor(
    runner: StageRunner,
    user_content: str,
    *,
    samples: Sequence[Dict[str, Any]],
    judge_type: str,
    tolerance: str = "",
) -> Prepared:
    """让模型写代码答案并做样例锚定。不抛异常：失败一律转成 `engaged=False`。"""
    try:
        text = runner.call_text(REFERENCE, user_content)
    except StageError as exc:
        return Prepared(ReferenceResult(
            engaged=False, reason=f"参考解不可用：{exc}",
            calls=runner.calls, tokens=runner.tokens,
        ))

    code = extract_code(text)
    if len(code) < 20:
        return Prepared(ReferenceResult(
            engaged=False, reason="参考解为空或过短",
            calls=runner.calls, tokens=runner.tokens,
        ))
    return anchor(code, samples=samples, judge_type=judge_type, tolerance=tolerance,
                  calls=runner.calls, tokens=runner.tokens)


def anchor(
    code: str,
    *,
    samples: Sequence[Dict[str, Any]],
    judge_type: str,
    tolerance: str = "",
    calls: int = 0,
    tokens: int = 0,
) -> Prepared:
    """安全守卫 + 准备程序 + 在全部题面样例上跑一遍。"""
    violation = check_code_safety(code)
    if violation is not None:
        return Prepared(ReferenceResult(
            engaged=False, code=code,
            reason=f"参考解未通过安全守卫（{violation.rule}：{violation.detail[:120]}）",
            calls=calls, tokens=tokens,
        ))

    try:
        program = prepare_program(LANG_PYTHON, code)
    except Exception as exc:  # noqa: BLE001 - 环境问题要变成人话
        return Prepared(ReferenceResult(
            engaged=False, code=code, reason=f"参考解无法准备：{exc}",
            calls=calls, tokens=tokens,
        ))

    result = ReferenceResult(engaged=False, code=code, samples_total=len(samples),
                             calls=calls, tokens=tokens)
    if not program.ok:
        result.reason = "参考解无法运行：" + (program.error or "prepare_failed")
        return Prepared(result, program)
    if not samples:
        # 没有样例只是没有"锚"，不是没有代码：照常执行，由 D3 独立复核兜底。
        # 这条是 2026-11-22 改的 —— 旧实现到这里直接判门作废，代码写了却一次没跑。
        result.engaged = True
        result.reason = "题面没有样例，代码答案未锚定（照常执行）"
        return Prepared(result, program)

    passed, problems = _sample_check(
        program, samples, judge_type, tolerance, int(config.REFERENCE_TIMEOUT_MS)
    )
    result.samples_passed = passed
    if passed != len(samples):
        result.reason = "代码答案未通过题面样例（" + "；".join(problems[:3]) + "）"
        return Prepared(result, program)

    result.engaged = True
    result.anchored = True
    return Prepared(result, program)


def check_samples(
    prepared: Prepared,
    samples: Sequence[Dict[str, Any]],
    judge_type: str,
    tolerance: str = "",
) -> List[str]:
    """契约改写样例后，再确认代码读得动它们。

    契约是 D2 按代码的读入方式描述的；两者一旦走岔，样例就是最早暴露的地方。
    返回失败说明，空列表表示全部通过（或无样例可查）。
    """
    result, program = prepared.result, prepared.program
    if not samples:
        return []
    if not result.engaged or program is None:
        return ["代码答案不可用，无法校验样例"]
    passed, problems = _sample_check(
        program, samples, judge_type, tolerance, int(config.REFERENCE_TIMEOUT_MS)
    )
    if passed == len(samples):
        return []
    return [f"代码答案读不了按契约改写的样例（{passed}/{len(samples)} 通过）：" + "；".join(problems[:3])]


def run_items(
    prepared: Prepared,
    items: Sequence[Dict[str, Any]],
    judge_type: str,
    tolerance: str = "",
) -> ReferenceResult:
    """逐条复算。门没生效（样例未全过 / 程序不可用）时原样返回。"""
    result = prepared.result
    program = prepared.program
    if not result.engaged or program is None:
        return result

    timeout_ms = int(config.REFERENCE_TIMEOUT_MS)
    for item in items:
        index = int(item["index"])
        run = run_prepared(program, str(item.get("input", "")), timeout_ms)
        if run["verdict"] != VERDICT_AC:
            result.verdicts[index] = RunVerdict(
                index, UNVERIFIED, "",
                f"代码答案运行 {run['verdict']}（{run['elapsed_ms']:.0f} ms）",
            )
            continue
        actual = str(run["stdout"])
        ok, detail = compare_output(
            judge_type, item.get("expected_output", ""), actual, tolerance
        )
        result.verdicts[index] = RunVerdict(
            index, AGREE if ok else CORRECTED, actual, "" if ok else (detail or "输出不同")
        )
    return result


def execute_all(
    prepared: Prepared,
    items: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """逐条执行代码答案，把 stdout 作为 `expected_output`。

    这是新版流水线的答案来源：LLM 只负责"设计合法、分层的输入"，
    算术交给同一份代码，避免大数/边界口算错误，也解开了"压力层只能出
    闭式可算的小数据"这个自我限制。

    返回 `(可用条目, 丢弃说明)`：单条 TLE/RE 只丢这一条，不影响整批。
    """
    result, program = prepared.result, prepared.program
    if not result.engaged or program is None:
        return [], ["代码答案不可用，无法执行"]
    timeout_ms = int(config.REFERENCE_TIMEOUT_MS)
    kept: List[Dict[str, Any]] = []
    notes: List[str] = []
    # 按下标（不是 item["index"]）编号：丢弃几条后仍与复核批次一一对应
    for index, item in enumerate(items):
        run = run_prepared(program, str(item.get("input", "")), timeout_ms)
        if run["verdict"] != VERDICT_AC:
            notes.append(
                f"第 {index} 条代码运行 {run['verdict']}（{run['elapsed_ms']:.0f} ms），已丢弃"
            )
            result.verdicts[index] = RunVerdict(
                index, FAILED, "", f"{run['verdict']}（{run['elapsed_ms']:.0f} ms）"
            )
            continue
        actual = str(run["stdout"])
        if len(actual) > MAX_OUTPUT_CHARS:
            notes.append(
                f"第 {index} 条输出 {len(actual)} 字符，超过上限 {MAX_OUTPUT_CHARS}，已丢弃"
            )
            result.verdicts[index] = RunVerdict(index, FAILED, "", "输出过长")
            continue
        result.verdicts[index] = RunVerdict(index, EXECUTED, actual)
        row = dict(item)
        row["expected_output"] = actual
        kept.append(row)
    return kept, notes


#: 双实现对拍的最低一致率。低于它说明两份代码对题意的理解已经走岔
#: （常见于第二份读错了输入格式），此时对拍结论没有意义，整批按单份处理。
CROSS_MIN_AGREE = 0.8


@dataclass
class CrossRun:
    """两份实现跑同一批输入的比对结果。纯执行，不产生任何模型调用。"""

    agree: List[int] = field(default_factory=list)
    differ: List[int] = field(default_factory=list)
    unusable: List[int] = field(default_factory=list)
    #: 只存分歧/不可用的一句原因（不存 stdout：单条最大 128 KB，20 条就撑爆内存）
    details: Dict[int, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return len(self.agree) + len(self.differ) + len(self.unusable)

    @property
    def ratio(self) -> float:
        return (len(self.agree) / self.total) if self.total else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "agree": len(self.agree),
            "differ": len(self.differ),
            "unusable": len(self.unusable),
            "ratio": round(self.ratio, 3),
        }

    def verdicts(
        self, reviewed: Sequence[Dict[str, Any]] = ()
    ) -> Dict[int, Dict[str, Any]]:
        """把对拍结论转成 `decide_cases` 认的 verdict 表。

        一致 → `pass`（source=cross）；跑不动 → `uncertain`；结果不同 → `mismatch`，
        再让 D3 对少数冲突条目仲裁（`reviewed`）——复核支持执行结果就改回 `pass`，
        复核也没结论则维持 `mismatch`（两份实现都给不出同一个数，不能入库）。
        """
        table: Dict[int, Dict[str, Any]] = {}
        for index in self.agree:
            table[index] = {"verdict": "pass", "source": "cross",
                            "reason": "第二份实现独立复算一致",
                            "reviewer": "code2", "prompt_version": "code2-cross"}
        for index in self.unusable:
            table[index] = {"verdict": "uncertain", "source": "cross",
                            "reason": self.details.get(index, ""),
                            "reviewer": "code2", "prompt_version": "code2-cross"}
        for index in self.differ:
            table[index] = {"verdict": "mismatch", "source": "cross_conflict",
                            "reason": "第二份实现结果不同，该条未送复核",
                            "reviewer": "code2", "prompt_version": "code2-cross"}
        for item in reviewed:
            index = int(item["index"])
            if index not in self.differ:
                continue
            if str(item.get("verdict")) == "pass":
                table[index] = dict(item, source="cross_conflict")
            else:
                table[index] = dict(
                    item, verdict="mismatch", source="cross_conflict",
                    reason=f"第二份实现结果不同（{self.details.get(index, '')}）；"
                           f"复核{item.get('verdict') or '无结论'}",
                )
        return table


def cross_run(
    second: Optional[Prepared],
    items: Sequence[Dict[str, Any]],
    judge_type: str,
    tolerance: str = "",
) -> CrossRun:
    """用第二份实现复算同一批输入，与第一份的 stdout 逐条比对。

    为什么这比 D3 手算可靠：D3 让模型把上万个数字在上下文里算一遍，
    算不准只能回 `uncertain`（实测 stress 层必然如此）；换一份代码来算，
    成本是几次进程启动，结论只有三种——一致 / 不同 / 跑不动，没有"说不清"。

    两份代码由同一个模型写出，**可能同错**（同一处题意误解）。所以这里只提供
    "一份额外的独立实现"这一条证据，不宣称它等价于形式化证明。
    """
    result = CrossRun()
    if second is None or not second.result.engaged or second.program is None:
        return result
    timeout_ms = int(config.REFERENCE_TIMEOUT_MS)
    for index, item in enumerate(items):
        run = run_prepared(second.program, str(item.get("input", "")), timeout_ms)
        if run["verdict"] != VERDICT_AC:
            result.unusable.append(index)
            result.details[index] = f"第二份实现运行 {run['verdict']}"
            continue
        ok, detail = compare_output(
            judge_type, str(item.get("expected_output", "")), str(run["stdout"]), tolerance
        )
        if ok:
            result.agree.append(index)
        else:
            result.differ.append(index)
            result.details[index] = detail or "输出不同"
    return result


def verify_by_run(
    runner: StageRunner,
    user_content: str,
    *,
    samples: Sequence[Dict[str, Any]],
    items: Sequence[Dict[str, Any]],
    judge_type: str,
    tolerance: str = "",
    code: str = "",
) -> ReferenceResult:
    """写代码答案 → 样例锚定 → 逐条复算（串行版本，保留给自测与事后审计）。

    `code` 非空时跳过 LLM，直接用给定代码答案复算 —— 用于事后审计：
    拿 `quality_json.run_verification.code` 就能把一批数据重新核一遍。
    """
    if code.strip():
        prepared = anchor(code, samples=samples, judge_type=judge_type,
                          tolerance=tolerance, calls=runner.calls, tokens=runner.tokens)
    else:
        prepared = write_and_anchor(runner, user_content, samples=samples,
                                    judge_type=judge_type, tolerance=tolerance)
    try:
        return run_items(prepared, items, judge_type, tolerance)
    finally:
        release_program(prepared.program)


def decide_cases(
    items: Sequence[Dict[str, Any]],
    verdicts: Dict[int, Dict[str, Any]],
    ref: "ReferenceResult",
    judge_type: str,
    tolerance: str = "",
) -> Tuple[List[Dict[str, Any]], List[Tuple[int, Dict[str, Any], Dict[str, Any]]], Dict[int, Dict[str, Any]]]:
    """两方裁决：代码执行结果（`items` 里的期望输出）+ 第二证据。

    `verdicts` 里的 `source` 说明第二证据是什么：
    - `cross`：第二份实现的输出与此一致（两条独立的机器证据）；
    - `cross_conflict`：两份实现结果不同，这一条送过 LLM 复核；
    - 其它/缺失：D3 独立复核（旧路径）。

    信任等级的来源必须说清楚：
    - `dual_run`：两份独立实现算出同一个结果（`cross`）；
    - `cross_verified`：复核自己算出来的结果与执行一致，或复核支持执行结果；
    - `reference_only`：只有执行这一条证据（复核算不准，或代码已过全部样例
      但复核算出了别的数）；
    - 复核明确算出不同结果、又没有样例可锚定 → 无法证明谁对，丢弃该条。
      "宁可少一条，不可错一条"：错误答案比缺数据更危险。

    这是**唯一**的裁决点：调用方不要再自行判断一遍，否则两条规则迟早会走岔。
    """
    accepted: List[Dict[str, Any]] = []
    rejected: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []
    decisions: Dict[int, Dict[str, Any]] = {}

    for index, item in enumerate(items):
        verdict = verdicts.get(index)
        source = str((verdict or {}).get("source") or "")
        # 抽样复核时会出现"这条没送复核"：它只有执行这一条证据，按 reference_only 保留，
        # 不能落进 else 分支被当成"复核没有结论"丢掉。
        d3 = "__not_reviewed__" if verdict is None else str(verdict.get("verdict") or "")
        expected = str(item["expected_output"])

        if d3 == "invalid":
            decisions[index] = {"action": "reject", "output": expected,
                                "trust": "unreviewed", "note": "输入非法"}
            rejected.append((index, item, verdict))
            continue

        if d3 == "pass":
            if source == "cross":
                decisions[index] = {"action": "keep", "output": expected,
                                    "trust": "dual_run",
                                    "note": "第二份实现独立复算，结果一致"}
            elif source == "cross_conflict":
                decisions[index] = {"action": "keep", "output": expected,
                                    "trust": "cross_verified",
                                    "note": "第二份实现结果不同，独立复核支持执行结果"}
            else:
                decisions[index] = {"action": "keep", "output": expected,
                                    "trust": "cross_verified",
                                    "note": "独立复核与代码执行结果一致"}
        elif d3 == "__not_reviewed__":
            decisions[index] = {"action": "keep", "output": expected,
                                "trust": "reference_only",
                                "note": "本条未抽样复核，按代码执行结果"}
        elif d3 == "mismatch":
            if ref.anchored:
                decisions[index] = {
                    "action": "keep", "output": expected, "trust": "reference_only",
                    "note": "代码答案已过全部题面样例，按执行结果",
                }
                ref.conflicts_kept += 1
            else:
                note = "代码答案与独立复核不一致，且没有样例可锚定"
                if source == "cross_conflict":
                    note = "第二份实现结果不同，复核未能确认，且没有样例可锚定"
                decisions[index] = {
                    "action": "reject", "output": expected, "trust": "unreviewed",
                    "note": note,
                }
                rejected.append((index, item, verdict))
                continue
        elif d3 == "uncertain":
            note = "复核算不准，按代码执行结果"
            if source == "cross":
                note = "第二份实现未能跑通该条，按代码执行结果"
            decisions[index] = {"action": "keep", "output": expected,
                                "trust": "reference_only", "note": note}
        else:
            decisions[index] = {"action": "reject", "output": expected,
                                "trust": "unreviewed", "note": "复核没有给出有效结论"}
            rejected.append((index, item, verdict))
            continue

        materialized = dict(item)
        materialized["expected_output"] = decisions[index]["output"]
        accepted.append(materialized)

    return accepted, rejected, decisions

