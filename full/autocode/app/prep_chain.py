"""预生成流水线的「链」层：输入指纹、断点续跑、教学材料增强链。

为什么从 `prep_service` 拆出来：编排文件受 R4 门禁（≤800 行）约束，而
「每步产物单独存 / 失败不整题回滚 / 教学材料后补」这三件事加起来近 200 行。
放在这里，`prep_service` 只保留阶段定义与各自的门，职责仍然单一。
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional

from . import artifact_gate, cross_service
from .hint_service import run_hints_stage
from .prep_models import STAGE_HINTS, StageFailure, StageRecord
from .solutions import (
    _hint, _tag, build_core, build_extras, explain, mark_primary, pick_approaches,
    plan, sample_fallback_hint, similar_local, target_lang,
)

#: 流程版本号：**改了提示词模板或阶段编排就 +1**。它参与 `fingerprint()`，
#: 旧产物随之过期、下次真重算；否则断点续跑会用旧产物盖住新流程（见 fingerprint 注释）。
#: v2（2026-12-12）：解析提示词加「题眼 / 分步做法 / 样例走查」，参考解支持 Java。
#: v3（2026-12-12）：参考解提示词改为「先定读入、允许退化路线、输出前自检」，写不出时兜底换 pro。
#: v4（2026-12-15）：主解换 pro 时同步换「退路思路」，agent 后半段也切退路；
#:   修掉「规划要求留退路、实现又禁止换算法」导致难题 10 次调用死磕同一条最优解的问题。
#: v5（2026-12-16）：退路不再靠数组顺序猜——规划显式标 role；没有退路时合成一份
#:   「只保证样例正确、但必须从输入计算」的保底解，agent 连续两次 final 失败即提前切换。
#: v6（2026-12-16）：解析 v5 强制题眼/推理链/steps/样例走查与篇幅下限，旧解析算过期产物。
#: v7（2026-12-16）：逐行代码解析按「语言 × 解法」生成；提示页 L4 与代码解析页可切换语言，
#:   只有 Python 解析的旧产物算过期。
#: v8（2026-12-16）：设置页「常用语言」决定生成语言和对拍基准，旧多语言流程产物过期。
FLOW_VERSION = 8


def stage_references_core(
    service: Any,
    problem: Dict[str, Any],
    spec: Dict[str, Any],
    samples: List[Dict[str, str]],
) -> Any:
    """主链只要一份能过样例的 python 主解；多解法 / C++ / 暴力解属于增强链。

    这里先做**解法规划**（1 次调用），把「能过数据上界」那条作为主解提示。
    旧流程把规划放在增强链，主解自由发挥写成暴力枚举——样例只有 n=2/4，秒过，
    到 datasets 造大数据时才发现跑不动（真实事故：某题 n=1e3 就 3 秒）。
    规划结果存到 service 上，增强链复用，不重复调用。

    **库里已有一份通过样例的参考解就直接复用**：人工补的解（`solution-set` /
    详情页「验证并入库」）就靠这条生效。否则 `--force` 重跑会把人工解盖掉、
    再让模型重新写一遍——难题正是写不出来才需要人补，重跑只会白烧调用。
    """
    from .prep_rules import references_ready

    existing = service.store.load_references(int(problem["id"]))
    ready, _missing = references_ready(existing)
    if ready:
        service._note("库里已有通过样例的参考解，跳过重新写解（人工补的解从这条路径生效）")
        return existing, f"复用库中参考解：{len(existing)} 份（未调 LLM）"

    sample_cases = [
        {
            "id": f"sample{i}",
            "input": sample.get("input", ""),
            "expected": sample.get("output", ""),
        }
        for i, sample in enumerate(samples, start=1)
    ]
    approaches = []
    if getattr(service, "enable_llm_extras", True):
        try:
            approaches = plan(service, problem, spec)
        except Exception as exc:  # noqa: BLE001 - 规划失败不该阻断主链
            service._note(f"解法规划失败，主解自由发挥：{str(exc)[:100]}")
    service._approaches = approaches
    best, fallback = pick_approaches(approaches)
    # 规划可能只给一条「能过上界」的思路，却没有样例级退路；agent 只有样例门，
    # 没有退路就会一直死磕推导。这里补一份通用保底（禁止查表/硬编码样例输出）。
    fallback_text = _hint(fallback) if fallback else sample_fallback_hint()
    if not fallback:
        service._note("规划没给样例级退路，已合成一份按题面枚举的保底思路")
    refs = build_core(
        service, problem, spec, samples, sample_cases,
        approach_hint=_hint(best) if best else "",
        fallback_hint=fallback_text,
    )
    primary_key = f"{target_lang(service)}/reference" if refs else ""
    if best and primary_key in refs:
        _tag(refs[primary_key], best)
    service.store.save_references(int(problem["id"]), refs)
    tail = f"；按「{best.get('name')} {best.get('complexity')}」实现" if best else ""
    return refs, f"主解通过 {len(sample_cases)}/{len(sample_cases)} 个题面样例{tail}"


def fingerprint(
    problem: Dict[str, Any], samples: List[Dict[str, str]],
    spec: Optional[Dict[str, Any]] = None,
) -> str:
    """把「这一步依赖什么」压成短哈希。

    题面 / 样例 / spec 任一变了，指纹就变，依赖它的阶段自动过期——
    不会出现「题面改了，还拿旧生成器造数据」这种静默错配。
    """
    spec_part = ""
    if spec:
        spec_part = json.dumps(
            {key: value for key, value in spec.items() if key != "samples"},
            ensure_ascii=False, sort_keys=True, default=str,
        )
    raw = json.dumps(
        {
            # 流程版本参与指纹：改了提示词 / 阶段编排就 +1，让旧产物自动过期。
            # 不这么做的话，改词后断点续跑会静默复用旧产物——真实事故：把
            # solution_plan 改成「按数据上界选最优解」后重跑，references 阶段
            # 直接显示「复用」，主解仍是旧的暴力解，改动完全没生效。
            "flow": FLOW_VERSION,
            "statement": str(problem.get("statement_md") or ""),
            "samples": list(samples or []),
            "spec": spec_part,
        },
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def chain_stage(
    service: Any, report: Any, stage: str, source_hash: str,
    func: Any, *args: Any, reuse: Any = None,
) -> Any:
    """先查账本：产物有效就复用（0 次 LLM），否则真跑并记账。"""
    pid = report.problem_id
    store = service.store
    if store.stage_is_fresh(pid, stage, source_hash):
        value = reuse() if reuse is not None else None
        if value is not None and value != "" and value != {} and value != []:
            row = store.load_stage(pid, stage) or {}
            detail = (
                "复用已完成阶段（0 次 LLM 调用）："
                f"{str(row.get('detail') or '产物有效')[:160]}"
            )
            report.stages.append(StageRecord(stage, True, 0.0, detail=detail))
            store.record_stage_run(pid, stage, detail=detail, error="")
            service._log(f"== 阶段 {stage} 复用 ==")
            return value
        service._note(f"阶段 {stage} 账本记着已完成，但库里产物不在了，重新生成")
    return service._run_stage(report, stage, func, *args, source_hash=source_hash)


def reuse_layers(store: Any, problem_id: int) -> Dict[str, int]:
    """断点续跑的复用判据：三层生成数据必须都在，只有样例不算「产物有效」。

    `layer_counts` 会把 sample 层一起算进来，而 `chain_stage` 只看「值非空」；
    若直接把它传给 reuse，库里只剩样例时也会跳过整个数据生成阶段，
    等于把「没有分层数据」这件事藏起来。
    """
    from . import data_plan

    counts = store.layer_counts(problem_id)
    total = sum(counts.get(layer) or 0 for layer in data_plan.LAYERS)
    # 三层齐还不够：产物门要求非样例数据 ≥MIN_TOTAL。只判「层非空」会把
    # 「三层各 1 条、总共 9 条」当成有效产物复用，重跑也修不回来。
    if all(counts.get(layer) for layer in data_plan.LAYERS) and total >= data_plan.MIN_TOTAL:
        return counts
    return {}


def ensure_data_floor(
    service: Any,
    spec: Dict[str, Any],
    refs: Dict[str, Any],
    generator_code: str,
    rows: List[Dict[str, Any]],
    seen: set,
) -> List[Dict[str, Any]]:
    """按「真正落库」的条数保底补齐，而不是「生成器吐出了多少条」。

    只用 tiny 档补总量：small/mid/max 的大输入会让 Python 参考解跑满 oracle
    超时，一条都算不出期望输出，却每条白等 20s（真实事故：6 条 mid 磨到单题
    超时被杀）。tiny 秒出。只补进 exhaustive，不拿小规模数据硬冒充 stress 层；
    缺层如实记 note，由质量评分显示，不藏。补量不调 LLM，单题 deadline 查不到
    这段纯 CPU 循环，所以自带 30s 硬上限。
    """
    from . import data_plan

    # 先按输入文本去重：小规模输入空间小，不同 seed 常生成同一条（edge 档尤甚）。
    # save_cases 按 input_hash 去重，若这里不去重就会「note 说 11 条、库里只落 8 条」，
    # 产物门拿 8 条判失败（真实事故 #4：连跑三次都差 1~2 条）。
    unique: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        unique.setdefault(str(row.get("input") or ""), row)
    rows = list(unique.values())

    counts = {
        layer: sum(1 for row in rows if row.get("layer") == layer)
        for layer in data_plan.LAYERS
    }
    total = sum(counts.values())
    if total >= data_plan.MIN_TOTAL and all(counts.values()):
        return rows
    existing = set(unique)
    started = time.monotonic()
    for round_no in range(2):
        if total >= data_plan.MIN_TOTAL:
            break
        deadline = getattr(service, "deadline_ts", None)
        if (deadline is not None and time.monotonic() > deadline) or time.monotonic() - started > 30.0:
            service._note(f"数据保底：补量超过 30s / 单题时限已到，停止（当前非样例 {total} 条）")
            break
        extra, _rejected = service._generate_cases(
            spec, generator_code, profile="tiny", count=6,
            seed_base=9500 + round_no * 100,
        )
        picked = [c for c in extra if str(c.get("input") or "") not in existing][:6]
        if not picked:
            continue
        try:
            built = service._build_layer_rows(spec, refs, layer="exhaustive", cases=picked)
        except Exception as exc:  # noqa: BLE001 - 补量失败只记 note，不拖垮主链
            service._note(f"补量失败：{type(exc).__name__}: {str(exc)[:120]}")
            continue
        fresh = [r for r in built if str(r.get("input") or "") not in existing]
        if not fresh:
            continue
        rows.extend(fresh)
        for item in fresh:
            existing.add(str(item.get("input") or ""))
            counts[item["layer"]] = counts.get(item["layer"], 0) + 1
            total += 1
    missing = [layer for layer in data_plan.LAYERS if not counts[layer]]
    if missing:
        service._note(f"数据保底：{','.join(missing)} 层无可信数据，如实留空")
    service._note(f"数据保底：非样例 {total} 条 / 分层 {counts}")
    return rows


def reuse_hints(service: Any, problem_id: int) -> List[Dict[str, Any]]:
    return [
        {
            "level": int(row["level"]),
            "content": str(row["content"] or ""),
            "approach": str(row["approach"] or ""),
        }
        for row in service.db.query_all(
            "SELECT level, content, approach FROM hints"
            " WHERE problem_id=? AND is_active=1 ORDER BY level",
            (int(problem_id),),
        )
    ]


def run_enrichment(
    service: Any,
    report: Any,
    problem: Dict[str, Any],
    spec: Dict[str, Any],
    samples: List[Dict[str, str]],
    generator_code: str,
    refs: Dict[str, Any],
    problem_id: int,
    source_hash: str,
) -> bool:
    """补齐教学材料。是否全部达标由**库里的产物**审计，不看「我跑过了」。

    每一项都独立 try：教学材料写不出来只记 note，不抛回主链，也不改
    `status='prepared'`。返回 True 才允许盖完整版 v4 版本号。
    """
    pid = int(problem_id)
    store = service.store
    sample_cases = [
        {"id": f"sample{i}", "input": item.get("input", ""), "expected": item.get("output", "")}
        for i, item in enumerate(samples, start=1)
    ]
    # ① 多解法 / C++ / 暴力解 / 小规模对拍
    if service.enable_llm_extras:
        try:
            merged = build_extras(service, refs, problem, spec, samples, sample_cases)
            store.save_references(pid, merged)
            # merged 必须是独立副本；若哪天改成就地返回同一 dict，clear() 会
            # 连带清空它，随后 save_references(空 refs) 会把主解删光。
            if merged is not refs:
                refs.clear()
                refs.update(merged)
            tiny_cases, rejected = service._generate_cases(
                spec, generator_code, profile="tiny", count=service.cross_cases, seed_base=1000
            )
            detail = cross_service.cross_check(service, spec, refs, tiny_cases)
            if rejected:
                detail += f"，生成被拒 {rejected} 条"
            cross_service.verify_from_cross(service, refs, tiny_cases)
            mark_primary(refs)
            store.save_references(pid, refs)
            report.refs = list(refs.values())
            store.save_stage(pid, "enrich_references", source_hash=source_hash,
                             status="ok", detail=str(detail))
        except Exception as exc:  # noqa: BLE001 - 教学材料失败绝不拖垮主链
            store.save_stage(pid, "enrich_references", source_hash=source_hash,
                             status="failed", error=str(exc)[:2000])
            service._note(f"教学材料（多解法/对拍）未补齐：{str(exc)[:160]}")
    # ② 参考解复杂度声明审计（纯 AST，不调 LLM）
    if service.enable_llm_extras:
        try:
            from . import ref_audit

            dropped = ref_audit.audit_claims(service, refs)
            if dropped:
                store.save_references(pid, refs)
                report.refs = list(refs.values())
        except Exception as exc:  # noqa: BLE001
            service._note(f"参考解复杂度声明审计跳过：{str(exc)[:160]}")
    # ③ 提示（这一步进 report.stages，保持原有阶段序列）
    if service.enable_teaching:
        try:
            report.hints = chain_stage(
                service, report, STAGE_HINTS, source_hash,
                run_hints_stage, service, problem, spec, refs,
                reuse=lambda: reuse_hints(service, pid),
            )
        except StageFailure as exc:
            service._note(f"提示生成未补齐：{exc.message[:120]}")
    # ④ 逐行代码解析 / 题解（软阶段，失败只记 note，保持历史口径）
    if service.enable_llm_extras and service.enable_teaching:
        try:
            from . import line_notes

            line_notes.generate(service, problem, spec, refs)
        except StageFailure as exc:
            service._note(f"逐行代码解析跳过：{exc.message[:100]}")
        try:
            analysis = explain(service, problem, spec, refs, strict=True)
            if analysis:
                similar_local(service, pid, analysis.get("tags") or [])
        except StageFailure as exc:
            service._note(f"题解生成失败：{exc.message[:120]}")
    if not (service.enable_llm_extras and service.enable_teaching):
        return False
    return not artifact_gate.audit(store, pid, strict=True, profile="full")
