"""参考解生成：盲写 → 失败升级 → 报错。

从 `prep_service.py` 拆出：那边受 R4 行数门禁约束（≤800 行），而这里 80 余行只依赖
judge / prompts / 服务自身的 `_chat` 与 `store`，与数据生成无关。

升级策略：前一半尝试用主模型（flash），剩下的换 pro。依据：同一题同一提示词，flash
连续几次写不出来时再试收益极低（C 形阵连试 4 次全废），而 pro 在语法细节与边界处理
上更稳；pro 单价更高，所以只花在"已经失败"之后，日常调用口径不变。
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..llm.escalation import escalation_for
from . import judge
from .prep_models import SAMPLE_TIMEOUT_MS, STAGE_REFERENCES, RefArtifact, StageFailure
from .prep_rules import spec_block, statement_excerpt, user_blocks


class SolutionStageMixin:
    # 旧 `_stage_references` 已拆开：主链一份主解见 `_stage_references_core`，
    # 多解法 / C++ / 暴力解 / 对拍见 `_run_enrichment`（教学材料失败不拖垮数据）。
    def _build_solution(
        self,
        problem: Dict[str, Any],
        spec: Dict[str, Any],
        samples: List[Dict[str, str]],
        *,
        lang: str,
        role: str,
        template: str,
        cases: List[Dict[str, Any]],
        attempts: int,
        approach_hint: str = "",
        fallback_hint: str = "",
    ) -> RefArtifact:
        artifact = RefArtifact(lang=lang, role=role, code="", samples_total=len(cases))
        base_user = (
            user_blocks(statement_excerpt(problem), samples)
            + f"\n\n## 目标语言\nlang = {lang}\n\n## 已确认的 spec\n"
            + spec_block(spec)
        )
        # 规划会同时给「最优解」和「写得出来的退路」，两者都带上来：
        # 先用最优解；它连续写不出来时，后续尝试明确允许退化到退路。
        # 旧版只塞最优解并写「不要换成别的算法」，等于把退路锁死——
        # 需要数论推导的难题（C 形阵等）因此 10 次调用全磨在同一条死路上。
        if approach_hint:
            hint_block = f"\n\n## 指定解法\n{approach_hint}"
            hint_block += "\n先用这条思路。若连续两次没通过样例，改用下面这条退路，不要死磕。"
            if fallback_hint:
                hint_block += f"\n\n## 退路思路（写不出来时换这条）\n{fallback_hint}"
            base_user += hint_block
        feedback = ""
        last_error = ""
        # 兜底升级：前一半尝试用主模型（flash），剩下的换 pro。
        # 依据：同一题同一提示词，flash 连续几次写不出来时再试收益极低（#9 C 形阵连试
        # 4 次全废），而 pro 在语法细节与边界处理上明显更稳。pro 单价更高，
        # 所以只花在"已经失败"之后，日常调用口径不变。
        upgrade_to = escalation_for(self.client)
        switch_at = max(2, attempts // 2 + 1)   # attempts=4 → 第 3 次；attempts=2 → 第 2 次
        upgraded = False
        for attempt in range(1, attempts + 1):
            use_model = upgrade_to if (upgrade_to and attempt >= switch_at) else ""
            # 盲写阶段只在 user 里同时给出「最优 + 退路」并写明连续失败可退化；
            # 不在这里强制切换——真实 attempts=2 时第 2 次就是 pro，强制换退路会
            # 让最优解只剩 flash 一次机会，中等题反而回归。强制切换放在 agent
            # 后半段（那里有 8 步余量，足以验证一条新思路）。
            fresh = attempt % 2 == 0 and "不是完整文件" not in last_error  # 片段时须带反馈
            attempt_user = base_user if fresh else base_user + feedback
            if use_model and not upgraded:
                upgraded = True
                self._note(f"{role}({lang}) 第 {attempt} 次改用 {use_model} 重写（前 {attempt - 1} 次未过）")
            # 换模型后的第一次用低温：换人是为了重新想清楚，不是继续随机试探
            temperature = 0.2 if (use_model and attempt == switch_at) else (
                0.0 if attempt == 1 else (0.8 if fresh else 0.35)
            )
            result = self._chat(
                template, attempt_user,
                tag=f"{role}_{lang}#{attempt}", max_tokens=32768, json_mode=False,
                temperature=temperature, model=use_model,
            )
            code = judge.extract_code(result.content, lang)
            last_code = code
            broken = judge.code_integrity_issue(code, lang)
            if broken:
                last_error = f"返回的代码不是完整文件：{broken}"
                feedback = (
                    "\n\n上一次返回的**不是一份完整程序**：" + broken
                    + "\n请重新输出**从第一行 import/include 到最后一行的完整文件**，"
                    "不要只给改动的片段，也不要用「其余不变」「此处省略」代替没改的部分。"
                )
                continue
            banned = self.store.load_tags(int(problem["id"])).get("injection_tokens") or []
            hit = [name for name in banned if name in code]
            if hit:
                last_error = f"代码使用了题面注入要求的标识符 {hit}，必须改名后重出"; feedback = "\n\n" + last_error
                continue
            batch = judge.run_solution(
                lang,
                code,
                cases,
                checker_type=spec.get("checker_type", "exact"),
                float_eps=float(spec.get("float_eps") or 1e-6),
                time_limit_ms=SAMPLE_TIMEOUT_MS,
            )
            if batch.compile_error:
                last_error = batch.compile_error
            elif not batch.all_accepted:
                last_error = judge.failure_hint(batch, cases=cases)
            else:
                artifact.code = code
                artifact.samples_passed = sum(1 for run in batch.runs if run.accepted)
                artifact.verify_record = {"sample_max_elapsed_ms": batch.max_elapsed_ms}
                return artifact
            feedback = ("\n\n上一次提交的代码未通过样例。错误与输入/期望/实际如下：\n" + last_error[:2200]
                        + "\n上一次的代码：\n```" + lang + "\n" + last_code[:6000]
                        + "\n```\n请重新输出修改后的**完整文件**（从第一行 import/include 到最后一行），"
                        "不要只交改动片段，也不要省略没改的部分。")
        # 主消息带出根因（如「不是完整文件」），保留「未通过样例」兼容既有失败归类
        reason = last_error.replace("\n", " ")[:160]
        raise StageFailure(STAGE_REFERENCES,
                           f"{role}({lang}) 连续 {attempts} 次未通过样例：{reason}",
                           detail=last_error[:2000])
