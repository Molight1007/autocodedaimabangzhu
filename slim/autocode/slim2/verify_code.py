"""验证代码：把一份解法代码（学生的作业、老师的演示）对着题库测试数据判题。

流程与口径（2026-12-06 与用户对齐）：

1. **直接编译**：语言支持 Python / C / C++（`prepare_program` 对 C 系真编译，
   编译失败直接给 CE 与编译器输出）。
2. **用生成的样例验证**：active 用例按层配额选取（样例/边界/陷阱优先全保、
   一般规模抽样、极限大输入必选），逐条跑、与期望输出对拍，得到 AC / WA / TLE / RE。
3. **CSP 风格计分**：每个测试点等分 100 分（分值 = 100 / 测试点数，向下取整），
   通过该点得满分，WA / TLE / RE 得 0 分——与 CSP-J/S 的测试点计分口径一致。

运行期**零 LLM**：安全守卫、执行、对拍全是本地确定性操作，不花模型额度，
也不写库——验证是抽查理解，不是评测记录。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..engine.runner import (
    LANG_C,
    LANG_CPP,
    LANG_PYTHON,
    VERDICT_AC,
    VERDICT_RE,
    VERDICT_TLE,
    prepare_program,
    release_program,
    run_prepared,
)
from ..engine.sandbox.agent_guard import check_c_family_safety, check_code_safety
from . import config
from .validators import compare_output

#: 结果里输入/输出的预览截断长度——完整数据在用例表里都有，这里够定位错误即可
PREVIEW_CHARS = 400

#: 展示顺序（CSP 习惯：样例在前，从易到难）
_LAYER_ORDER = ("sample", "boundary", "trap", "typical", "stress")


def _select_cases(db: Any, pid: int) -> List[Dict[str, Any]]:
    """按层配额选 active 用例：每层先取规模最大的（stress）或按 ordinal，层内截断。

    选取逻辑：
    - 每层最多 `VERIFY_LAYER_CAPS[layer]` 条；层内 unknown 层归入 typical 配额。
    - stress 层取输入最大的几条（极限检验的意义就在最大的输入上）；
      其余层按 ordinal 取。
    - 总量超过 VERIFY_MAX_CASES 时按层顺序（样例→边界→陷阱→一般→极限）截断。
    """
    rows = db.query_all(
        "SELECT id, ordinal, layer, size_class, input_data, expected_output,"
        " LENGTH(input_data) AS input_len FROM test_cases"
        " WHERE problem_id=? AND status='active'",
        (pid,),
    )
    caps = dict(config.VERIFY_LAYER_CAPS)
    default_cap = caps.get("typical", 6)
    by_layer: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        layer = str(row["layer"]) if str(row["layer"]) in caps else "typical"
        by_layer.setdefault(layer, []).append(dict(row))

    picked: List[Dict[str, Any]] = []
    for layer in _LAYER_ORDER:
        group = by_layer.pop(layer, [])
        if not group:
            continue
        if layer == "stress":
            group.sort(key=lambda r: int(r["input_len"]), reverse=True)
        else:
            group.sort(key=lambda r: (int(r["ordinal"]), int(r["id"])))
        picked.extend(group[: int(caps.get(layer, default_cap))])
    # 兜底：出现在库里的未知层（上面被归入 typical，这里防遗漏）
    for group in by_layer.values():
        picked.extend(group[:default_cap])

    picked.sort(key=lambda r: (int(r["ordinal"]), int(r["id"])))
    return picked[: int(config.VERIFY_MAX_CASES)]

#: 前端语言选择 → 引擎常量
LANGS: Dict[str, str] = {
    "python": LANG_PYTHON,
    "cpp": LANG_CPP,
    "c": LANG_C,
}


def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（共 {len(text)} 字符）"


def verify_code(db: Any, problem_id: int, code: str, lang: str = "python") -> Dict[str, Any]:
    """编译 + 逐条对拍。返回汇总与逐条结果；出错时返回 {error, code}。

    不抛异常（引擎的 RunnerEnvError 已在 prepare_program 内部转成 ok=False 或
    在调用层拦截），调用方拿到的一定是可直接渲染的结构。
    """
    pid = int(problem_id)
    engine_lang = LANGS.get(str(lang or "").lower())
    if engine_lang is None:
        return {"error": "语言只支持 python / cpp / c", "code": "BAD_LANG"}
    problem = db.query_one(
        "SELECT judge_type, tolerance FROM problems WHERE id=?", (pid,)
    )
    if problem is None:
        return {"error": "题目不存在", "code": "NOT_FOUND"}

    source = str(code or "")
    if len(source.strip()) < 10:
        return {"error": "代码为空或过短", "code": "EMPTY_CODE"}
    # 守卫按语言分流：Python 走 AST 静态检查；C/C++ 是编译型语法，
    # Python AST 必然解析失败，只做文本级危险调用拦截，语法问题交给真编译（CE）。
    if engine_lang == LANG_PYTHON:
        violation = check_code_safety(source)
    else:
        violation = check_c_family_safety(source)
    if violation is not None:
        return {
            "error": f"代码未通过安全守卫（{violation.rule}：{violation.detail[:160]}）",
            "code": "UNSAFE",
        }

    try:
        program = prepare_program(engine_lang, source)
    except Exception as exc:  # noqa: BLE001 —— 环境问题要变成人话
        return {"error": f"代码无法准备：{exc}", "code": "PREPARE_FAILED"}

    results: List[Dict[str, Any]] = []
    try:
        if not program.ok:
            return {
                "error": "编译失败（CE）",
                "code": "COMPILE_ERROR",
                "compile_output": _preview(program.compile_output, 2000),
            }

        cases = _select_cases(db, pid)
        if not cases:
            return {
                "error": "这道题还没有可用的测试数据，先「生成测试数据」再验证代码",
                "code": "NO_CASES",
            }

        judge_type = str(problem["judge_type"] or "token")
        tolerance = str(problem["tolerance"] or "")
        timeout_ms = int(config.VERIFY_TIMEOUT_MS)
        passed = 0
        for row in cases:
            run = run_prepared(program, str(row["input_data"]), timeout_ms)
            verdict = str(run["verdict"])
            note = ""
            if verdict == VERDICT_AC:
                ok, detail = compare_output(
                    judge_type,
                    str(row["expected_output"]),
                    str(run["stdout"]),
                    tolerance,
                )
                status = "AC" if ok else "WA"
                if ok:
                    passed += 1
                else:
                    note = str(detail or "输出不同")
            elif verdict == VERDICT_TLE:
                status = "TLE"
                note = f"超过 {timeout_ms // 1000} 秒上限"
            elif verdict == VERDICT_RE:
                status = "RE"
                note = _preview(str(run.get("stderr") or f"退出码 {run.get('rc')}"), 200)
            else:
                status = "SE"
                note = "运行环境异常"
            results.append({
                "ordinal": int(row["ordinal"]),
                "layer": str(row["layer"]),
                "size_class": str(row["size_class"] or ""),
                "verdict": status,
                "elapsed_ms": round(float(run.get("elapsed_ms") or 0)),
                "input_preview": _preview(row["input_data"]),
                "actual_preview": _preview(run.get("stdout")),
                "expected_preview": _preview(row["expected_output"]),
                "note": note,
            })
        total = len(results)
        # CSP 风格计分：每个测试点等分，分值向下取整；WA/TLE/RE 该点 0 分。
        # 全过时直接给满分，避免 (19/19)×100 取整成 99 的尴尬。
        per_point = (100 // total) if total else 0
        score = 100 if passed == total else passed * per_point
        # 分层汇总（前端做分层徽标）
        layers: Dict[str, Dict[str, int]] = {}
        for row, item in zip(cases, results):
            stat = layers.setdefault(str(row["layer"]), {"total": 0, "passed": 0})
            stat["total"] += 1
            if item["verdict"] == "AC":
                stat["passed"] += 1
        return {
            "lang": str(lang),
            "total": total,
            "passed": passed,
            "all_pass": passed == total,
            "capped": int(db.query_one(
                "SELECT COUNT(*) AS n FROM test_cases WHERE problem_id=? AND status='active'",
                (pid,),
            )["n"]) > total,
            "score": score,
            "per_point": per_point,
            "layers": layers,
            "results": results,
        }
    finally:
        release_program(program)
