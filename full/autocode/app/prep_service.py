"""预生成流水线（设计 §5，P4）：主链先出数据，教学材料随后补。

主链四步（必须全过，任一失败只停在出问题的那一步）：

    ① 题面/样例补全 + spec   门：schema + grammar 定义 + 样例回放解析
    ② generator               门：子进程执行 → grammar.parse+validate → 多 profile 覆盖
    ③ 一份能过样例的参考解     门：样例全过（多解法/C++/暴力解不在这里）
    ④ 分层数据 + 期望输出      门：格式门 + 一致性投票

主链走完即 `status='prepared'`：数据已经能用。之后跑「增强链」
（多解法 / 对拍 / 提示 / 逐行解析 / 题解），逐项独立，补不齐只记 note，
不回滚主链、不改 prepared；全部达标才盖 `artifact_version`。

每步产物单独记账（`prep_stage_artifacts`），输入指纹有效就复用（0 次 LLM），
失败不整题回滚 —— 重跑从断点继续，不重烧前面成功的调用。

文件分工（R4 行数门禁）：
- 数据结构/词表 → `prep_models.py`
- 纯判定规则   → `prep_rules.py`
- SQL 写入     → `prep_store.py`
- 指纹/断点/增强链 → `prep_chain.py`
- 本文件只做编排 + 每阶段的门
"""

from __future__ import annotations

import json
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

from ..engine.datagen import grammar as grammar_engine
from ..engine.datagen import input_parser
from ..engine.runner import VERDICT_AC, run_case
from ..engine.verify import cross_check as cross_check_engine
from ..llm.client import escalation_for
from ..prompts import loader as prompts
from ..store.db import Database, get_db
from . import artifact_gate, judge, repair_service
from .prep_models import (
    ARTIFACT_VERSION,
    DEFAULT_MAX_CALLS,
    DEFAULT_TOKEN_CAP,
    GENERATOR_TIMEOUT_MS,
    MAX_GENERATOR_ATTEMPTS,
    MAX_SPEC_ATTEMPTS,
    ORACLE_BATCH_BUDGET_MS,
    ORACLE_TIMEOUT_MS,
    SAMPLE_TIMEOUT_MS,
    STAGE_ARTIFACTS,
    STAGE_DATASETS,
    STAGE_GENERATOR,
    STAGE_HINTS,
    STAGE_REFERENCES,
    STAGE_REPAIR,
    STAGE_SPEC,
    STATUS_PREPARED,
    STATUS_PREPARING,
    Budget,
    BudgetExhausted,
    PrepReport,
    RefArtifact,
    StageFailure,
    StageRecord,
)
from .prep_rules import (
    agree,
    available_langs,
    normalize_spec,
    replay_samples,
    references_ready,
    spec_block,
    statement_excerpt,
    user_blocks,
)
from .prep_llm import LlmStageMixin
from .prep_solution import SolutionStageMixin
from .prep_chain import (
    chain_stage, ensure_data_floor, fingerprint, reuse_layers, run_enrichment,
    stage_references_core,
)
from .prep_store import PrepStore
from .solutions import build_core
from .spec_fallback import parser_fallback

__all__ = [
    "Budget",
    "BudgetExhausted",
    "PrepReport",
    "PrepService",
    "RefArtifact",
    "StageFailure",
    "StageRecord",
    "STAGE_SPEC",
    "STAGE_GENERATOR",
    "STAGE_REFERENCES",
    "STAGE_DATASETS",
    "STAGE_HINTS",
    "STAGE_ARTIFACTS",
]


#: 分阶段思考策略与 tag→stage 解析见 `prep_models.THINKING_POLICY / stage_key`。


class PrepService(LlmStageMixin, SolutionStageMixin):
    """流水线编排器。`client` 允许注入（测试用桩），默认按环境变量建真实客户端。"""

    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        client: Any = None,
        max_calls: int = DEFAULT_MAX_CALLS,
        budget: Optional[Budget] = None,
        call_cap: Optional[int] = None,
        deadline_ts: Optional[float] = None,
        verbose: bool = False,
        cross_cases: int = 12,
        exhaustive_cases: int = 30,
        stress_cases: int = 2,
        boundary_cases: int = 3,
        enable_teaching: bool = True,
        progress_cb: Any = None,
    ) -> None:
        self.db = db or get_db()
        self.store = PrepStore(self.db)
        self.client = client
        # 批量跑时由外部注入共享 Budget（全局熔断）与单题 call_cap / deadline
        self.budget = budget or Budget(max_calls=max_calls)
        self.call_cap = int(call_cap if call_cap is not None else self.budget.max_calls)
        self.deadline_ts = deadline_ts
        self._calls_this_run = 0
        self._tokens_this_run = 0
        self.token_cap = int(DEFAULT_TOKEN_CAP)
        self.verbose = verbose
        self.cross_cases = max(1, cross_cases)
        self.exhaustive_cases = max(1, exhaustive_cases)
        self.stress_cases = max(1, stress_cases)
        self.boundary_cases = max(1, boundary_cases)
        self._notes: List[str] = []
        self._cross_result: Any = None
        self._cross_outputs: Dict[str, Dict[str, str]] = {}
        self._problem_id: Optional[int] = None
        self.allow_parser_fallback = True
        self.enable_llm_extras = True
        # 精简版（服务器）只生产数据：关掉提示/题解/逐行解析，产物门切到 data 档。
        # 默认 True ⇒ 完整版行为与以前完全一致。
        self.enable_teaching = bool(enable_teaching)
        self.gate_profile = "full" if self.enable_teaching else "data"
        # 主链（造数据）与增强链（教学材料）的调用预算上限。
        # 旧值：盲写 4 次 + 12 步 agent，实测单题 references 阶段就能烧掉 163 次调用；
        # 主链只需要一份能过样例的解，失败就明确报错，不再无限试跑。
        self.core_ref_attempts = 2
        # 试跑步数：盲写失败后要「暴力验证 + 小步优化」，6 步常在收尾前用完
        self.core_agent_steps = 8
        # 增强链是否真的全部补齐（由库里的产物审计决定，不是"我跑过了"）。
        self.teaching_complete = False
        # 参赛模式：prepare 只生成内容、不对外发布（保持 preparing / 不盖版本号），
        # 等 cmd_generate 把全部语言与解析补齐后由 contest_generation.finalize 一次性盖章。
        # 默认 False ⇒ 完整版行为完全不变。
        self.defer_publish = False
        # 进度回调（可选）：精简版用它把「当前阶段」写进任务表；默认 None ⇒ 旧行为不变。
        self.progress_cb = progress_cb

    def use_problem(self, problem_id: int) -> None:
        """绑定题目并把 `client.recorder` 装好（实现见 `prep_llm.LlmStageMixin`）。"""
        LlmStageMixin.use_problem(self, problem_id)

    def prepare(self, problem_id: int) -> PrepReport:
        """主链四步先出数据，教学材料随后补；失败只停在出问题的那一步。

        旧行为九步串成一条，任一阶段失败就 restore_problem 把整题还原。现在每步
        单独记账（prep_stage_artifacts）、输入指纹有效就复用；主链成功即 prepared，
        教学材料失败只记 note；失败不回滚已成功的阶段，下次从断点继续。
        """
        started = time.perf_counter()
        report = PrepReport(problem_id=int(problem_id))
        self._notes = []
        self._problem_id = int(problem_id)
        self._calls_this_run = 0
        self._tokens_this_run = 0
        self.teaching_complete = False
        problem = self.store.load_problem(int(problem_id))
        if problem is None:
            report.error = f"题目 {problem_id} 不存在"
            report.failed_stage = STAGE_SPEC
            return report
        samples = self.store.load_samples(int(problem_id))
        if not samples:
            report.error = "题目没有可用样例（ingest 未解出内联样例），拒绝开始预生成"
            report.failed_stage = STAGE_SPEC
            self.store.mark_failed(int(problem_id), STAGE_SPEC, report.error)
            return report
        self.use_problem(int(problem_id))
        pid = int(problem_id)
        self.store.update_problem(pid, status=STATUS_PREPARING, failed_stage=None)
        # repair / spec 只依赖题面与样例；generator 之后还要依赖生成的 spec。
        fp_input = fingerprint(problem, samples)
        try:
            # ① 题面/样例补全
            try:
                repair = chain_stage(
                    self, report, STAGE_REPAIR, fp_input,
                    repair_service.run_repair_stage, self, problem, samples,
                    reuse=lambda: {"status": "reused"},
                )
            except StageFailure as exc:
                # 复核失败只说明没补出插图规则；账本已记 failed，主链用原题面继续。
                self._note(f"题面补全未完成（不阻断主链）：{exc.message[:160]}")
                repair = {}
            problem["statement_extra"] = str(repair.get("statement_extra") or "")
            report.repair = {key: repair.get(key) for key in ("status", "confidence", "need_human")}
            samples = self.store.load_samples(pid)

            # ② spec（账本命中时直接复用库里的 spec，0 次 LLM）
            spec = chain_stage(
                self, report, STAGE_SPEC, fp_input,
                self._stage_spec_reuse, problem, samples,
                reuse=lambda: self._stage_spec_reuse(problem, samples)[0],
            )
            report.spec = {key: value for key, value in spec.items() if key != "samples"}
            problem["spec_json"] = spec_block(spec, drop_samples=False)
            fp_spec = fingerprint(problem, samples, spec)

            # ③ 生成器
            generator_code = chain_stage(
                self, report, STAGE_GENERATOR, fp_spec,
                self._stage_generator, problem, spec,
                reuse=lambda: self.store.load_generator(pid),
            )
            report.generator_ok = True

            # ④ 主链参考解：一份能过样例的解即可
            refs = chain_stage(
                self, report, STAGE_REFERENCES, fp_spec,
                stage_references_core, self, problem, spec, samples,
                reuse=lambda: self.store.load_references(pid),
            )
            report.refs = list(refs.values())
            ready, missing = references_ready(refs)
            if not ready:
                raise StageFailure(STAGE_REFERENCES, f"参考解未通过样例：{', '.join(missing)}")
            codes = {"generator": generator_code}
            for key, artifact in refs.items():
                codes[key] = artifact.code
            hits = self.store.check_injection_followed(pid, codes)
            if hits:
                self._note(f"生成代码命中题面注入标识符（injection_followed）：{sorted(hits)}")
            report.injection_followed = bool(hits)
            report.injection_hits_in_code = sorted(hits or [])

            # ⑤ 分层数据 + 期望输出
            report.layers = chain_stage(
                self, report, STAGE_DATASETS, fp_spec,
                self._stage_datasets, problem, pid, spec, generator_code, refs,
                reuse=lambda: reuse_layers(self.store, pid),
            )

            # 主链走完 = 数据已就绪。先落 prepared，教学材料随后补，补不上不影响它。
            # 参赛模式例外：此时只有一份主解，先别对外发布，等全语言/全解析补齐后
            # 由 finalize 一次性盖章，避免用户看到「先旧版再升级」的中间态。
            if not self.defer_publish:
                self.store.update_problem(
                    pid, status=STATUS_PREPARED, failed_stage=None,
                    tier=spec.get("tier") or "A",
                    lang_available=",".join(available_langs()),
                )
            self.teaching_complete = run_enrichment(
                self, report, problem, spec, samples, generator_code, refs, pid, fp_spec
            )

            # 产物门写进阶段账本，界面才能看到「产物验收」通过/卡住
            self._run_stage(report, STAGE_ARTIFACTS, artifact_gate.gate_stage, self, pid,
                            source_hash=fp_spec)
            keep_version = int(problem.get("artifact_version") or 0)
            # 参赛模式不在这里盖章/发布：全部语言与解析要等 cmd_generate 补齐后统一验收。
            if not self.defer_publish:
                self.store.update_problem(
                    pid,
                    status=STATUS_PREPARED,
                    failed_stage=None,
                    tier=spec.get("tier") or "A",
                    lang_available=",".join(available_langs()),
                    artifact_version=ARTIFACT_VERSION
                    if (self.enable_llm_extras and self.enable_teaching and self.teaching_complete)
                    else keep_version,
                )
            report.ok = True
        except BudgetExhausted as exc:
            report.failed_stage = "budget"
            report.error = str(exc)
            # 失败只停在出问题的那一步：已成功的阶段产物保留，不再整题回滚。
            self.store.mark_failed(pid, "budget", str(exc))
        except StageFailure as exc:
            report.failed_stage = exc.stage
            report.error = f"{exc.message}\n{exc.detail}".strip()
            self.store.mark_failed(pid, exc.stage, report.error)
        finally:
            report.elapsed_ms = (time.perf_counter() - started) * 1000.0
            report.budget = self.budget.to_dict()
            report.llm_calls = self._calls_this_run
            for note in self._notes:
                if note not in report.notes:
                    report.notes.append(note)
        return report

    # ── 阶段骨架 ────────────────────────────────────────────────────────────
    def _run_stage(
        self, report: PrepReport, stage: str, func: Any, *args: Any,
        source_hash: str = "",
    ) -> Any:
        """跑一个阶段：记录 stage_runs、把任何异常收敛成 StageFailure。

        `source_hash` 非空时顺手把「这一步在什么输入下成功/失败」写进阶段账本，
        供下次重跑判定能不能复用。失败也写，界面才知道卡在哪一步。
        """
        if self.deadline_ts is not None and time.monotonic() > self.deadline_ts:
            error = f"单题超过时限（进入阶段 {stage} 前 deadline 已到）"
            report.stages.append(StageRecord(stage, False, 0.0, error=error))
            self.store.record_stage_run(report.problem_id, stage, detail="", error=error)
            if source_hash:
                self.store.save_stage(report.problem_id, stage, source_hash=source_hash,
                                      status="failed", error=error)
            raise StageFailure("timeout", error)
        started = time.perf_counter()
        if self.progress_cb is not None:
            try:
                self.progress_cb(stage)
            except Exception:  # noqa: BLE001 - 进度写失败绝不能影响流水线
                pass
        self._log(f"== 阶段 {stage} 开始 ==")
        try:
            value, detail = func(*args)
        except (BudgetExhausted, StageFailure) as exc:
            elapsed = (time.perf_counter() - started) * 1000.0
            error = getattr(exc, "detail", "") or str(exc)
            if isinstance(exc, BudgetExhausted):
                error = str(exc)
            report.stages.append(StageRecord(stage, False, elapsed, error=error))
            self.store.record_stage_run(report.problem_id, stage, detail="", error=error)
            if source_hash:
                self.store.save_stage(report.problem_id, stage, source_hash=source_hash,
                                      status="failed", error=error)
            raise
        except Exception as exc:  # noqa: BLE001 - 任何异常都归到该阶段，禁止静默
            elapsed = (time.perf_counter() - started) * 1000.0
            detail_text = traceback.format_exc(limit=3)[-1500:]
            report.stages.append(StageRecord(stage, False, elapsed, error=repr(exc)))
            self.store.record_stage_run(report.problem_id, stage, detail="", error=detail_text)
            if source_hash:
                self.store.save_stage(report.problem_id, stage, source_hash=source_hash,
                                      status="failed", error=detail_text)
            raise StageFailure(stage, f"阶段异常：{exc}", detail=detail_text) from exc
        elapsed = (time.perf_counter() - started) * 1000.0
        report.stages.append(StageRecord(stage, True, elapsed, detail=detail))
        self.store.record_stage_run(report.problem_id, stage, detail=detail, error="")
        if source_hash:
            self.store.save_stage(report.problem_id, stage, source_hash=source_hash,
                                  status="ok", detail=str(detail))
        self._log(f"== 阶段 {stage} 通过（{elapsed:.0f}ms）：{detail}")
        return value

    # 主链参考解见 prep_chain.stage_references_core；增强链见 prep_chain.run_enrichment。

    # ── ① spec ──────────────────────────────────────────────────────────────
    def _stage_spec_reuse(
        self, problem: Dict[str, Any], samples: List[Dict[str, str]]
    ) -> Tuple[Dict[str, Any], str]:
        """已有有效 spec 时直接复用（0 次 LLM 调用），否则走 `_stage_spec` 生成。

        两个来源：上次成功流水线落库的 spec；`spec-set` 命令人工注入的 spec。
        复用前必须用当前样例重新回放——题面/样例可能被重新导入过。
        """
        raw = problem.get("spec_json")
        if raw:
            try:
                stored = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                stored = None
            if (
                isinstance(stored, dict)
                and (stored.get("input_grammar") or stored.get("input_parser_code"))
                and stored.get("output_type")
            ):
                spec = {key: value for key, value in stored.items() if key != "samples"}
                if not replay_samples(spec, samples):
                    spec["samples"] = samples
                    return spec, "复用已有 spec（样例回放通过，0 次 LLM 调用）"
                self._note("已有 spec 未通过当前样例回放，重新生成 spec")
        return self._stage_spec(problem, samples)

    def _stage_spec(
        self, problem: Dict[str, Any], samples: List[Dict[str, str]]
    ) -> Tuple[Dict[str, Any], str]:
        base_user = user_blocks(statement_excerpt(problem), samples)
        feedback = ""
        last_error = ""
        last_spec = None
        for attempt in range(1, MAX_SPEC_ATTEMPTS + 1):
            result = self._chat(prompts.SPEC, base_user + feedback, tag=f"spec#{attempt}")
            spec, problems = normalize_spec(result.json_obj or {})
            last_spec = spec
            # 构造题（any_solution）判题器没有自定义 checker：如实选它的题第一次就停，
            # 不重试、不进 parser 兜底（重试只会烧调用，模型也无从改）。
            if any(str(item).startswith("output_type=any_solution 暂不支持") for item in problems):
                raise StageFailure(STAGE_SPEC, "；".join(problems), detail="；".join(problems))
            if problems:
                last_error = "；".join(problems)
                feedback = f"\n\n上一次输出不合格：{last_error}\n请严格按字段要求重出完整 JSON。"
                continue
            sample_errors = replay_samples(spec, samples)
            if sample_errors:
                last_error = "样例回放失败：" + "；".join(sample_errors[:3])
                feedback = (
                    f"\n\n上一次的 input_grammar 无法解析题面样例：{last_error}\n"
                    "请修正节点顺序 / count 引用 / allow_empty 后重出完整 JSON。"
                )
                continue
            spec["samples"] = samples
            self.store.save_spec(int(problem["id"]), spec)
            detail = (
                f"tier={spec.get('tier')} checker={spec.get('checker_type')} "
                f"output_type={spec.get('output_type')} grammar=[{grammar_engine.describe(spec['input_grammar'])}] "
                f"constraints={len(spec.get('constraints_exec') or [])} 条 "
                f"样例回放 {len(samples)}/{len(samples)} 通过"
            )
            return spec, detail
        fallback, fallback_detail = parser_fallback(self, problem, last_spec, samples, last_error)
        if fallback is not None:
            return fallback, fallback_detail
        raise StageFailure(STAGE_SPEC, f"spec 连续 {MAX_SPEC_ATTEMPTS} 次不合格", detail=fallback_detail)

    def _normalize_spec(self, raw: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        return normalize_spec(raw)

    # ── ② generator ─────────────────────────────────────────────────────────
    def _stage_generator(
        self, problem: Dict[str, Any], spec: Dict[str, Any]
    ) -> Tuple[str, str]:
        base_user = (
            user_blocks(statement_excerpt(problem), spec.get("samples") or [])
            + "\n\n## 已确认的 spec\n"
            + spec_block(spec)
        )
        feedback = ""
        last_error = ""
        last_code = ""
        # 与写解同口径：前一半尝试用主模型，剩下的换 pro。生成器写不出来时整题卡死
        # （真实事故：数据抢修卡在 generator），而同一提示词让 flash 反复试收益很低。
        upgrade_to = escalation_for(self.client)
        switch_at = max(2, MAX_GENERATOR_ATTEMPTS // 2 + 1)
        for attempt in range(1, MAX_GENERATOR_ATTEMPTS + 1):
            use_model = upgrade_to if (upgrade_to and attempt >= switch_at) else ""
            if use_model and attempt == switch_at:
                self._note(f"generator 第 {attempt} 次改用 {use_model}（前 {attempt - 1} 次未通过验证）")
            result = self._chat(
                prompts.GENERATOR, base_user + feedback, tag=f"generator#{attempt}",
                max_tokens=16384, json_mode=False, model=use_model,
            )
            code = judge.extract_code(result.content, "python")
            last_code = code
            # 先验"是不是完整文件"，再验"跑不跑得通"。片段直接退回重发，不送执行器：
            # 否则只会拿到 `NameError`，把方向误导成"数据格式有问题"（实测题「数据抢修」）。
            broken = judge.code_integrity_issue(code, "python") or judge.generator_integrity_issue(code)
            if broken:
                last_error = f"生成器代码不完整：{broken}"
                self._note(f"generator#{attempt} 返回的不是完整文件：{broken}")
                feedback = (
                    "\n\n上一次返回的**不是一份完整文件**：" + broken
                    + "\n请重新输出**从 import 开始、到最后一行 main() 调用**的完整程序，"
                    "不要只给改动的片段，也不要用\"改动如下\"的方式省略没改的部分。"
                    "\n运行环境不会预先提供 rng / n / seed / profile，这些必须自己在代码里创建。"
                )
                continue
            ok, detail = self._probe_generator(spec, code)
            if ok:
                self.store.save_generator(int(problem["id"]), code, verified=1)
                return code, detail
            last_error = detail
            feedback = (
                "\n\n上一次生成的 generator.py 未通过验证，错误如下：\n"
                + detail[:1800]
                + "\n下面是上一版的完整代码：\n```python\n" + last_code[:6000]
                + "\n```\n请输出修改后的**完整文件**（从 import 到最后的 main() 调用），"
                "不要只给改动的片段。"
            )
        if last_code.strip():
            self.store.save_generator(int(problem["id"]), last_code, verified=0)
        raise StageFailure(
            STAGE_GENERATOR,
            f"generator 连续 {MAX_GENERATOR_ATTEMPTS} 次未通过",
            detail=last_error,
        )

    def _probe_generator(self, spec: Dict[str, Any], code: str) -> Tuple[bool, str]:
        """真起进程验生成器（含 edge 的 seed 敏感性，见 `generator_probe`）。"""
        from . import generator_probe

        return generator_probe.probe(spec, code)

    # ── ④⑤ 分层数据 + 期望输出 ───────────────────────────────────────────────
    def _stage_datasets(
        self,
        problem: Dict[str, Any],
        problem_id: int,
        spec: Dict[str, Any],
        generator_code: str,
        refs: Dict[str, RefArtifact],
    ) -> Tuple[Dict[str, int], str]:
        """按「数据计划」生成：模型定分组/档位/条数，本地照单造并逐条过格式门。"""
        from . import data_plan

        layers: Dict[str, List[Dict[str, Any]]] = {
            "sample": [
                {
                    "id": f"sample{i}",
                    "input": sample.get("input", ""),
                    "expected": sample.get("output", ""),
                    "seed": None,
                    "size_class": "sample",
                }
                for i, sample in enumerate(spec.get("samples") or [], start=1)
                if str(sample.get("input") or "").strip()
            ],
            "boundary": [],
            "exhaustive": [],
            "stress": [],
        }
        fallback = data_plan.default_plan(
            self.boundary_cases, self.exhaustive_cases, self.stress_cases
        )
        payload = data_plan.request_plan(self, problem, spec) if self.enable_llm_extras else None
        plan = data_plan.normalize_plan(payload, fallback)

        raw_hand = list(plan.get("hand_cases") or [])
        hand = [item for item in raw_hand if data_plan.hand_case_ok(spec, item["input"])]
        if hand:
            layers["boundary"].extend(
                {
                    "id": f"hand{i}",
                    "input": item["input"],
                    "seed": None,
                    "size_class": "llm_edge",
                }
                for i, item in enumerate(hand, start=1)
            )
        if len(hand) < len(raw_hand):
            self._note(f"模型手写用例 {len(raw_hand) - len(hand)} 条未通过格式门，已丢弃")

        seen: set[str] = set()
        picked_detail: List[str] = []
        for index, group in enumerate(plan["groups"]):
            cases, rejected = self._generate_cases(
                spec,
                generator_code,
                profile=group["profile"],
                count=data_plan.attempt_budget(group["profile"], group["count"]),
                seed_base=data_plan.group_seed(index),
            )
            picked = data_plan.diverse_select(cases, group["count"], seen)
            layers[group["layer"]].extend(picked)
            picked_detail.append(f"{group['name']}({group['profile']})={len(picked)}/{group['count']}")
            if rejected:
                self._note(f"数据组「{group['name']}」被格式门拒绝 {rejected} 条")

        generated = sum(len(layers[layer]) for layer in data_plan.LAYERS)
        # 产物门要求非样例数据 ≥MIN_TOTAL；多造 3 条缓冲，因为后面跑参考解算
        # 期望输出还会再筛掉一批。不看 plan 来源，default 计划也会被格式门砍空。
        if generated < data_plan.MIN_TOTAL + 3:
            want = data_plan.MIN_TOTAL + 3 - generated
            extra, _rejected = self._generate_cases(
                spec, generator_code, profile="tiny", count=want + 2, seed_base=8000
            )
            layers["exhaustive"].extend(data_plan.diverse_select(extra, want, seen))
            self._note(f"有效数据不足 {data_plan.MIN_TOTAL} 条，已补生成 {want} 条")

        # 产物门要 boundary+exhaustive、评分门要 boundary+stress；缺组当场补齐。
        # stress 按 max→mid→small 依次尝试：生成器造不出该规模时，直接放弃会让压力层
        # 恒为 0。降档要明说（note 里写清），不拿小数据冒充「大规模压力」。
        for layer, profiles, seed_base in (
            ("boundary", ("edge",), 9100),
            ("exhaustive", ("tiny", "edge"), 9300),
            ("stress", ("max", "mid", "small"), 9200),
        ):
            if layers[layer]:
                continue
            for profile in profiles:
                extra, _rejected = self._generate_cases(
                    spec, generator_code, profile=profile, count=6, seed_base=seed_base
                )
                picked = data_plan.diverse_select(extra, 3, seen)
                if not picked:
                    continue
                layers[layer].extend(picked)
                if profile != profiles[0]:
                    self._note(
                        f"{layer} 层按 {profiles[0]} 档造不出合法数据，已降档到 {profile}"
                        f"（{len(picked)} 条；实际规模见各条 size_class）"
                    )
                break
            if not layers[layer]:
                self._note(
                    f"{layer} 层补生成仍无合法数据（已试 {'/'.join(profiles)}），请检查生成器"
                )

        self._note(
            "adversarial 层需学生错解，由独立入口 generate_adversarial 按需生成，"
            "prepare 不产出"
        )
        rows: List[Dict[str, Any]] = []
        for layer, cases in layers.items():
            if not cases:
                if layer != "sample":
                    self._note(f"{layer} 层没有合法数据（生成全被拒），跳过")
                continue
            rows.extend(self._build_layer_rows(spec, refs, layer=layer, cases=cases))
        rows = ensure_data_floor(self, spec, refs, generator_code, rows, seen)
        self.store.clear_generated_layers(problem_id)
        counts = self.store.save_cases(problem_id, rows)
        self.store.save_data_plan(problem_id, data_plan.summary(plan, counts))

        actual = sum(count for layer, count in counts.items() if layer != "sample")
        self._note(
            f"数据计划（{plan.get('source')}）：计划 {plan.get('total')} 条 / 实际 {actual} 条 | "
            + " ".join(picked_detail)
        )
        if plan.get("must_cover"):
            self._note("建议覆盖：" + "；".join(plan["must_cover"]))
        return counts, " ".join(f"{layer}={count}" for layer, count in sorted(counts.items()))

    def _build_layer_rows(
        self,
        spec: Dict[str, Any],
        refs: Dict[str, RefArtifact],
        *,
        layer: str,
        cases: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        checker = spec.get("checker_type", "exact")
        eps = float(spec.get("float_eps") or 1e-6)
        impls: Dict[str, Dict[str, str]] = {}
        for key, artifact in refs.items():
            if artifact.role == "brute" and layer == "stress":
                continue  # 大数据层不跑暴力解（无 oracle 意义，且会跑到天荒地老）
            batch = judge.run_solution(
                artifact.lang, artifact.code, cases, checker_type=checker,
                float_eps=eps, time_limit_ms=ORACLE_TIMEOUT_MS, compare_expected=False,
                budget_ms=ORACLE_BATCH_BUDGET_MS,
            )
            if batch.compile_error:
                self._note(f"{key} 在 {layer} 层编译失败，跳过该实现")
                continue
            if batch.skipped:
                # 参考解跑不动这层规模：如实记账，不假装「这层数据就是不够」
                self._note(
                    f"{key} 在 {layer} 层超预算，跳过 {batch.skipped} 条"
                    f"（参考解处理不了该规模，需更优解法或降档）"
                )
            impls[key] = judge.batch_outputs(batch)
        if not impls:
            raise StageFailure(STAGE_DATASETS, f"{layer} 层没有任何实现产出期望输出")

        rows: List[Dict[str, Any]] = []
        for case in cases:
            case_id = case["id"]
            values = {key: outputs.get(case_id) for key, outputs in impls.items()}
            verdict = agree(values, checker, eps)
            if verdict["output"] is None:
                self._note(f"{layer}/{case_id} 无一致期望输出，跳过")
                continue
            trust = cross_check_engine.decide_trust_level(
                layer=layer,
                agreeing_impls=verdict["agreeing"],
                disagreeing_impls=0 if verdict["consistent"] else 1,
            )
            source = cross_check_engine.source_of_truth_for(layer, impls=verdict["agreeing"])
            if layer == "sample":
                trust = cross_check_engine.TRUST_ORACLE
                source = cross_check_engine.SOURCE_SAMPLE
            if trust == cross_check_engine.TRUST_CONFLICT:
                self._note(f"{layer}/{case_id} 各实现分歧，标 conflict 待人工复核")
            rows.append(
                {
                    "layer": layer,
                    "input": case["input"],
                    "expected": verdict["output"],
                    "seed": case.get("seed"),
                    "size_class": case.get("size_class") or layer,
                    "source": source,
                    "trust": trust,
                    "impls": verdict["agreeing"],
                }
            )
        return rows

    def _agree(self, values: Any, checker: str, eps: float) -> Dict[str, Any]:
        return agree(values, checker, eps)

    # ── 数据生成工具 ────────────────────────────────────────────────────────
    def _generate_cases(
        self,
        spec: Dict[str, Any],
        generator_code: str,
        *,
        profile: str,
        count: int,
        seed_base: int,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """真跑 generator 出数据；过大输入（>512KB，实测 11.9MB 会拖垮 oracle）也拒。"""
        cases: List[Dict[str, Any]] = []
        rejected = 0
        for offset in range(count):
            seed = seed_base + offset
            result = run_case(
                "python", generator_code, "", GENERATOR_TIMEOUT_MS, args=(str(seed), profile)
            )
            if str(result.get("verdict")) != VERDICT_AC:
                rejected += 1
                continue
            text = str(result.get("stdout") or "")
            try:
                parsed = input_parser.parse_input(spec, text)
            except grammar_engine.GrammarError:
                rejected += 1
                continue
            if input_parser.validate_input(spec, parsed) or len(text) > 512_000:
                rejected += 1
                continue
            checks = grammar_engine.evaluate_constraints(spec.get("constraints_exec") or [], parsed)
            # 只对"确实求值为假"的约束拒数据；写不出来的约束是未判定，不能反过来卡死生成
            if any(check.evaluated and not check.ok for check in checks):
                rejected += 1
                continue
            cases.append(
                {
                    "id": f"{profile}{seed}",
                    "input": text,
                    "seed": seed,
                    "size_class": profile,
                }
            )
        return cases, rejected
