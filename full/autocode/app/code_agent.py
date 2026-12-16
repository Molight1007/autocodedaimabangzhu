"""带"试跑"工具的参考解生成（agent loop）。

与一次性生成的区别：模型可以先提交 (code, stdin) 看真实输出，再决定怎么改，
模拟人类"写一点、跑一下"的过程。最后仍要过一次全部样例的硬门。

协议（模型每轮回一个 JSON）：
- {"action":"run","code":"...","stdin":"..."}   → 返回 stdout/stderr
- {"action":"final","code":"..."}               → 用全部样例判分
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..llm.client import escalation_for
from ..prompts import loader as prompts
from . import judge
from .prep_models import RefArtifact, StageFailure, STAGE_REFERENCES
from .prep_rules import spec_block, statement_excerpt, user_blocks

MAX_STEPS = 12


def _trial(service: Any, lang: str, code: str, stdin: str,
           cases: List[Dict[str, str]], spec: Dict[str, Any]) -> str:
    """试跑并把结果翻成人能用的反馈。

    如果这组 stdin 恰好是题面样例，就直接判"与样例是否一致"——否则模型只能
    自己拿眼看 stdout 再回想样例输出，实测会空转掉全部步数（题 2 连续 8 步都
    在 run，一次 final 都没交）。
    """
    matched = next((c for c in cases if c["input"].strip() == stdin.strip()), None)
    if matched is not None:
        batch = judge.run_solution(
            lang, code, [matched],
            checker_type=spec.get("checker_type", "exact"),
            float_eps=float(spec.get("float_eps") or 1e-6),
            time_limit_ms=5000,
        )
        head = "样例对比："
        if batch.all_accepted:
            return head + f"{matched['id']} 通过（与样例输出一致）。下一步直接 final。"
        return head + f"{matched['id']} 未通过。\n" + judge.failure_hint(batch, cases=[matched])[:900]

    batch = judge.run_solution(
        lang, code, [{"id": "trial", "input": stdin, "expected": ""}], checker_type="exact",
        time_limit_ms=5000,
    )
    run = batch.runs[0]
    if batch.compile_error:
        return "编译错误：\n" + batch.compile_error[:800]
    body = (run.stdout or "")[:1200]
    err = (run.stderr or "")[:600]
    return f"（这组输入不是题面样例，只回显运行结果）\nstdout:\n{body}\nstderr:\n{err}"


def solve(
    service: Any,
    problem: Dict[str, Any],
    spec: Dict[str, Any],
    samples: List[Dict[str, str]],
    *,
    lang: str = "python",
    max_steps: int = MAX_STEPS,
    hint: str = "",
    model: str = "",
    fallback_hint: str = "",
) -> RefArtifact:
    """让模型在预算内自由试跑，最终返回通过全部样例的解。

    `hint` 用于"这一份必须是某种思路"的场景（暴力解、备选解）：盲写失败后
    同样交给能试跑的模式，避免整道题因为某一种角色写不出来而卡住。
    `model` 非空则全程用该模型：盲写阶段已经证明主模型写不出来，试跑阶段直接换强模型。
    """
    cases = [
        {"id": f"sample{i}", "input": s.get("input", ""), "expected": s.get("output", "")}
        for i, s in enumerate(samples, start=1)
    ]
    base = (
        user_blocks(statement_excerpt(problem), samples)
        + f"\n\n## 目标语言\nlang = {lang}\n\n## 已确认的 spec\n"
        + spec_block(spec)
    )
    if hint:
        base += f"\n\n## 这一份解法的要求\n{hint}"
        if fallback_hint:
            base += (
                f"\n\n## 退路（前面试不出来就换这条）\n{fallback_hint}"
                "\n最优思路若连续几次试跑都没过，直接改按退路写，允许更慢但必须正确。"
            )
    base += (
        "\n\n## 读题提醒\n"
        "题面里描述图示的行（形如 `图1: ...`）是 PDF 抽文字抽出来的，顺序会被打乱。"
        "遇到这种题，不要凭感觉猜结构：拿样例解释里给出的具体数字反推一遍"
        "（例如解释里写了 a=1、b=4、c=5 以及对应的输出），确认自己算出来的中间值"
        "与样例一致，再写完整代码。不一致就打印中间值定位到底哪一组对应错了。"
    )
    base += "\n\n请按交互协议行动：先用 run 试跑，确认后再 final。"
    transcript = ""
    last_error = ""
    failed_finals = 0
    # 未指定时按步数自动升级：前一半步数用主模型，剩下换 pro（pro 更慢更贵，
    # 只在主模型已经绕不出来时才值得）。
    auto_model = escalation_for(getattr(service, "client", None))
    switch_at = max(2, max_steps // 2 + 1)
    switched = False
    for step in range(1, max_steps + 1):
        use_model = model or (auto_model if (auto_model and step >= switch_at) else "")
        # 两条触发线：走到后半段，或已经两次 final 都判 WA。
        # 旧版只在 step == switch_at 切一次；模型若前半段连续交卷失败，
        # 剩下几步仍在同一条死路上试跑，正是"references 连续多次不过"的成因。
        should_switch = fallback_hint and not switched and (
            step >= switch_at or failed_finals >= 2
        )
        if should_switch:
            switched = True
            transcript += (
                "\n\n### 换思路\n"
                "前面按最优思路的试跑/交卷都没能通过样例。从这一步起**放弃那条思路**，"
                "改按上面「退路」写一份完整程序：可以只对样例规模正确、可以慢，"
                "但必须从输入计算并通过全部样例，禁止查表或硬编码样例输出。"
                "先把样例里给的具体数字手工核对清楚再写。"
            )
            if hasattr(service, "_note"):
                service._note(f"agent({lang}) 第 {step} 步换退路思路")
        result = service._chat(
            prompts.REF_AGENT, base + transcript, tag=f"agent_{lang}#{step}",
            max_tokens=16384, json_mode=True, temperature=0.2, model=use_model,
        )
        payload = result.json_obj or {}
        action = str(payload.get("action") or "").strip().lower()
        code = str(payload.get("code") or "")
        if action == "run":
            stdin = str(payload.get("stdin") or "")
            transcript += (
                f"\n\n### 第 {step} 步：试跑\n输入：\n{stdin[:600]}\n"
                f"结果：\n{_trial(service, lang, code, stdin, cases, spec)}"
            )
            continue
        if action == "final":
            issue = judge.code_integrity_issue(code, lang)
            if issue:
                transcript += (
                    f"\n\n### 第 {step} 步：final 提交的不是完整文件（{issue}）。"
                    "请用 final 重新交从第一行到最后一行的完整程序，不要片段。"
                )
                continue
            batch = judge.run_solution(
                lang, code, cases,
                checker_type=spec.get("checker_type", "exact"),
                float_eps=float(spec.get("float_eps") or 1e-6),
                time_limit_ms=5000,
            )
            if batch.all_accepted:
                return RefArtifact(
                    lang=lang, role="reference", code=code, samples_total=len(cases),
                    samples_passed=len(cases), verified=True,
                    verify_record={"agent_steps": step, "sample_max_elapsed_ms": batch.max_elapsed_ms},
                    verification_level="cross_verified",
                )
            last_error = judge.failure_hint(batch, cases=cases)
            failed_finals += 1
            # 把失败代码摘要带进上下文：只说"错了"而不给原代码，换思路时
            # 模型不知道自己错在哪一段，下一轮往往只是同一思路换变量名。
            transcript += (
                f"\n\n### 第 {step} 步：final 未通过\n{last_error[:1500]}"
                f"\n本次提交的代码（前 2500 字）：\n{code[:2500]}\n（代码结束）"
            )
            continue
        transcript += f"\n\n### 第 {step} 步：无法识别的动作 {action!r}，请用 run 或 final。"
    raise StageFailure(STAGE_REFERENCES, f"agent({lang}) {max_steps} 步内未交出通过样例的解", detail=last_error[:500])
