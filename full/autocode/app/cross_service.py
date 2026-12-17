"""参考解小规模对拍与认证回写（从 `prep_service` 拆出，受 R4 行数门禁约束）。

为什么单独成文件：对拍是"纯判定 + 运行"，不涉及 LLM 编排；放在流水线类里会让
`prep_service.py` 顶破 800 行。调用方传入 `service`，只借用它的 `_note` 与两个
对拍状态字段，不反向依赖流水线。

口径（不变）：
- 主解（默认 `python/reference`，跟随常用语言）为基准，其余实现逐条对齐；
- **分歧不投票**：只要有一份对不上，该份降级为 reference_only，不搞多数决；
- 样例未全过的解，对拍结论一律不采信。
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..engine.verify import cross_check as cross_check_engine
from . import judge
from .prep_models import ORACLE_TIMEOUT_MS, RefArtifact
from .prep_rules import peer_consistent


def cross_check(
    service: Any,
    spec: Dict[str, Any],
    refs: Dict[str, RefArtifact],
    tiny_cases: List[Dict[str, Any]],
) -> str:
    """小规模对拍：ref_py 为基准，ref_cpp / brute 对齐；分歧不投票，直接降级。"""
    service._cross_outputs = {}
    service._cross_result = None
    if not tiny_cases:
        return "无小规模用例，未对拍"
    outputs: Dict[str, Dict[str, str]] = {}
    elapsed: Dict[str, float] = {}
    for key, artifact in refs.items():
        batch = judge.run_solution(
            artifact.lang,
            artifact.code,
            tiny_cases,
            checker_type=spec.get("checker_type", "exact"),
            float_eps=float(spec.get("float_eps") or 1e-6),
            time_limit_ms=ORACLE_TIMEOUT_MS,
            compare_expected=False,
        )
        if batch.compile_error:
            service._note(f"{key} 对拍编译失败：{batch.compile_error[:200]}")
            continue
        outputs[key] = judge.batch_outputs(batch)
        elapsed[key] = batch.max_elapsed_ms
    baseline_key = str(getattr(service, "_primary_key", "") or "python/reference")
    if baseline_key not in outputs:
        return "ref_py 未产出，未对拍"
    candidates = {key: value for key, value in outputs.items() if key != baseline_key}
    result = cross_check_engine.cross_check(
        baseline_name=baseline_key,
        baseline=outputs[baseline_key],
        candidates=candidates,
        checker_type=spec.get("checker_type", "exact"),
        float_eps=float(spec.get("float_eps") or 1e-6),
    )
    service._cross_result = result
    service._cross_outputs = outputs
    spend = {key: round(value, 1) for key, value in elapsed.items()}
    return (
        f"{len(tiny_cases)} 例 × {sorted(outputs)} | 一致={result.ok} "
        f"分歧={len(result.disagreements)} 缺输出={result.missing_cases} "
        f"max_elapsed_ms={spend}"
    )


def verify_from_cross(
    service: Any, refs: Dict[str, RefArtifact], tiny_cases: List[Dict[str, Any]]
) -> None:
    """把对拍结论回写每份产物的 verified（样例全过 && 对拍一致 才置 1）。"""
    result = service._cross_result
    outputs = service._cross_outputs
    # baseline_key 定义在 run_cross 里；这里必须从 service 重取，否则 NameError
    # 会让对拍结论回写失败，教学材料（多解法/对拍）被误标为未补齐。
    baseline_key = str(getattr(service, "_primary_key", "") or "python/reference")
    for key, artifact in refs.items():
        artifact.cross_ok = False
        record = dict(artifact.verify_record)
        record.update(
            {
                "samples_passed": artifact.samples_passed,
                "samples_total": artifact.samples_total,
                "small_cases": len(tiny_cases),
                "max_n_covered": "tiny",
                "disagreements": (result.disagreements[:3] if result else []),
            }
        )
        if artifact.samples_total and artifact.samples_passed < artifact.samples_total:
            artifact.verified = 0
            artifact.verification_level = cross_check_engine.TRUST_REFERENCE_ONLY
            artifact.degrade_reason = "样例未全过"
        elif peer_consistent(key, result, outputs, baseline_key=baseline_key):
            artifact.cross_ok = True
            artifact.verified = 1
            artifact.verification_level = cross_check_engine.TRUST_CROSS_VERIFIED
            artifact.degrade_reason = ""
        else:
            artifact.verified = 0
            artifact.verification_level = cross_check_engine.TRUST_REFERENCE_ONLY
            artifact.degrade_reason = "小规模对拍不一致（见 verify_record.disagreements）"
        artifact.verify_record = record
