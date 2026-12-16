"""补齐两类内容：按方法解析、逐行代码解析；并可补生成指定语言答案。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List

from ..prompts import loader as prompts
from ..store.db import default_db_path
from . import judge, line_notes
from .prep_models import StageFailure
from .prep_rules import spec_block, statement_excerpt, user_blocks


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    """连**当前生效**的库（`AUTOCODE_DB` 优先），并在退出时提交/回滚 + 关闭。

    历史问题：这里曾硬编码 `ROOT/"data"/"autocode.db"`，绕过 `AUTOCODE_DB`——
    用副本库跑生成时，补语言/补解析被写进了真实库，还留下孤儿行。
    现在统一走 `store.db.default_db_path()`，与 api/prep 完全同一口径。
    """
    conn = sqlite3.connect(default_db_path())
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _solutions(pid: int) -> List[Dict[str, Any]]:
    with _db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT lang, role, approach, complexity, code, line_notes_json FROM reference_solutions"
            " WHERE problem_id=? AND verified=1 ORDER BY is_primary DESC, role, lang", (pid,)
        )]


def _methods(solutions: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    seen, out = set(), []
    for sol in solutions:
        name = sol["approach"] or "未标注方法"
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "complexity": sol["complexity"] or "未声明", "role": sol["role"]})
    return out


#: 按方法解析：1 次初试 + 最多 2 次带反馈重试（缺字段是模型最常犯的错，值得再要一次）。
MAX_METHOD_ATTEMPTS = 3
#: 每个方法必须有实际内容的字段。v4 起 steps / walkthrough 是硬字段：
#: 旧版只验 idea/correctness，模型常把「怎么做」和「拿样例走一遍」整个漏掉，
#: 前端于是只剩两句结论，学生看完还是不会写（用户反馈「解析太过于简单」）。
METHOD_REQUIRED_FIELDS = ("idea", "steps", "correctness", "walkthrough")
#: 字段最短长度（中文字符）；低于此值视为"写了等于没写"，同样打回重出。
METHOD_MIN_CHARS = {"idea": 100, "correctness": 100, "walkthrough": 100}
METHOD_MIN_STEPS = 5
#: 写进 `analysis_json.quality_flags` 的文案模板：必须是自解释的一句话
#:（该数组由前端逐条渲染，也供 CLI/导出直接阅读）。
METHOD_MISSING_FLAG = "方法「{name}」解析缺失"
#: 用于清理上一次 enrich 写下的同类旧标记（本次字段已补齐时不能继续告警）。
_METHOD_MISSING_RE = re.compile(r"^方法「.*」解析缺失$")


def _note(service: Any, message: str) -> None:
    """`service` 可能是测试桩（无 `_note`），有就记、没有就跳过。"""
    note = getattr(service, "_note", None)
    if callable(note):
        note(message)


def _missing_method_fields(
    by_name: Dict[str, Dict[str, Any]], methods: List[Dict[str, str]]
) -> Dict[str, List[str]]:
    """逐条校验：字段非空且够长；返回 {方法名: [不合格字段]}。"""
    missing: Dict[str, List[str]] = {}
    for method in methods:
        item = by_name.get(method["name"]) or {}
        bad: List[str] = []
        for name in METHOD_REQUIRED_FIELDS:
            value = item.get(name)
            if name == "steps":
                steps = [str(x).strip() for x in (value or []) if str(x).strip()]
                if len(steps) < METHOD_MIN_STEPS:
                    bad.append(f"steps(需≥{METHOD_MIN_STEPS}条，实得{len(steps)}条)")
                continue
            text = str(value or "").strip()
            floor = METHOD_MIN_CHARS.get(name, 1)
            if len(text) < floor:
                bad.append(f"{name}(需≥{floor}字，实得{len(text)}字)")
        if bad:
            missing[method["name"]] = bad
    return missing


def _keep(new: Any, old: Any) -> str:
    """新值非空则用新值，否则保留旧值（**不覆盖库里的非空字段**）。"""
    fresh = str(new or "").strip()
    if fresh:
        return fresh
    return str(old or "").strip()


def enrich_problem(service: Any, problem: Dict[str, Any], spec: Dict[str, Any]) -> Dict[str, Any]:
    pid = int(problem["id"])
    solutions = _solutions(pid)
    methods = _methods(solutions)
    if not methods:
        return {"ok": False, "reason": "没有已验证的解"}

    base = user_blocks(statement_excerpt(problem), spec.get("samples") or []) + "\n\n## 已有解法\n" + json.dumps(
        methods, ensure_ascii=False
    ) + "\n\n## 约束\n" + spec_block(spec)
    by_name: Dict[str, Dict[str, Any]] = {}
    missing: Dict[str, List[str]] = {}
    feedback = ""
    for attempt in range(1, MAX_METHOD_ATTEMPTS + 1):
        result = service._chat(
            prompts.METHOD_ANALYSIS, base + feedback,
            tag=f"method_analysis#{pid}", max_tokens=12288, json_mode=True,
        )
        payload = result.json_obj or {}
        got = payload.get("methods") or []
        by_name = {
            str(item.get("name") or "").strip(): item
            for item in got
            if isinstance(item, dict)
        }
        missing = _missing_method_fields(by_name, methods)
        if not missing:
            break
        detail = "；".join(f"{name} 缺 {'/'.join(fields)}" for name, fields in missing.items())
        feedback = (
            f"\n\n上一次输出不合格：\n{detail}\n"
            "请按「已有解法」清单逐条重出完整 JSON：methods 的条数与 name 必须与清单完全一致；"
            "每种方法都要写满 idea / correctness / walkthrough（各≥100字）、"
            f"steps≥{METHOD_MIN_STEPS}条且每条≥20字。不许只给结论，不许写空话。"
        )
        _note(service, f"按方法解析第 {attempt}/{MAX_METHOD_ATTEMPTS} 次缺字段：{detail}")

    with _db() as conn:
        row = conn.execute("SELECT analysis_json FROM problems WHERE id=?", (pid,)).fetchone()
        analysis = json.loads(row["analysis_json"]) if row and row["analysis_json"] else {}
    previous = {
        str(item.get("name") or ""): item
        for item in (analysis.get("approaches") or [])
        if isinstance(item, dict)
    }
    approaches = []
    for method in methods:
        item = by_name.get(method["name"]) or {}
        old = previous.get(method["name"]) or {}
        approaches.append({
            "name": method["name"],
            "idea": _keep(item.get("idea"), old.get("idea")),
            # steps / walkthrough 是 v3 新增：解析要讲"怎么做"和"拿样例走一遍"。
            # 旧版按白名单重建，模型写了也会被丢掉，前端永远只显示结论。
            "steps": [str(x).strip() for x in (item.get("steps") or old.get("steps") or [])][:8],
            "correctness": _keep(item.get("correctness"), old.get("correctness")),
            "complexity": _keep(item.get("complexity"), old.get("complexity")) or method["complexity"],
            "walkthrough": _keep(item.get("walkthrough"), old.get("walkthrough")),
            "pitfalls": [str(x) for x in (item.get("pitfalls") or old.get("pitfalls") or [])][:3],
        })

    # 重试用尽仍缺字段：不伪造内容，把缺失情况记进 quality_flags（合并去重）并回传
    # 口径（与前端约定）：`quality_flags` 每项都是**自解释的人话**，
    # 前端逐条渲染，所以这里不写裸方法名（裸名用户看不出"它怎么了"）。
    # `flagged` 保留裸方法名，供脚本/报表做结构化消费。
    flagged = sorted(missing) if missing else []
    analysis["approaches"] = approaches
    # 标记有生命周期：先清掉上一次 enrich 写下的「方法缺失」旧标记（本次已补齐的不该继续告警），
    # 再合并本次缺失；其它来源的人话标记（如题解质检）原样保留。
    raw_flags = analysis.get("quality_flags")
    merged = [str(x) for x in raw_flags] if isinstance(raw_flags, list) else []
    merged = [x for x in merged if not _METHOD_MISSING_RE.match(x)]
    for name in flagged:
        message = METHOD_MISSING_FLAG.format(name=name)
        if message not in merged:
            merged.append(message)
    if merged:
        analysis["quality_flags"] = merged
    else:
        analysis.pop("quality_flags", None)
    if flagged:
        _note(service, f"按方法解析仍缺字段，已标记 quality_flags：{flagged}")

    with _db() as conn:
        conn.execute(
            "UPDATE problems SET analysis_json=? WHERE id=?",
            (json.dumps(analysis, ensure_ascii=False), pid),
        )

    notes_done = 0
    for sol in solutions:
        if line_notes.is_current_notes(sol["line_notes_json"]):
            continue
        code = str(sol["code"] or "")[:12000]
        body = (
            user_blocks(statement_excerpt(problem), spec.get("samples") or [])
            + "\n\n## 方法\n"
            + json.dumps(
                {"name": sol["approach"] or "未标注方法",
                 "complexity": sol["complexity"] or "未声明"},
                ensure_ascii=False,
            )
            + f"\n\n## 目标语言\n{sol['lang']}\n\n## 带行号的完整代码（L<n> 为真实行号）\n"
            + line_notes.number_code(code)
        )
        res = service._chat(
            prompts.CODE_NOTES, body,
            tag=f"code_notes#{pid}_{sol['lang']}_{sol['role']}",
            max_tokens=line_notes.NOTES_MAX_TOKENS, json_mode=True,
        )
        payload = line_notes.format_line_notes(res.json_obj or {}, code)
        if not payload:
            continue
        with _db() as conn:
            conn.execute(
                "UPDATE reference_solutions SET line_notes_json=? WHERE problem_id=? AND lang=? AND role=?",
                (json.dumps(payload, ensure_ascii=False), pid, sol["lang"], sol["role"]),
            )
        notes_done += 1
    return {"ok": True, "methods": len(approaches), "notes": notes_done, "flagged": flagged}


def _samples_passed(artifact: Any) -> bool:
    """生成时样例回放是否全过（_build_solution 与 code_agent 都会填这两个计数）。

    不能按 role 猜 verified：暴力/备选解同样跑过样例，只是历史代码写死成 0。
    """
    total = int(getattr(artifact, "samples_total", 0) or 0)
    passed = int(getattr(artifact, "samples_passed", 0) or 0)
    if total:
        return passed >= total
    return bool(getattr(artifact, "verified", 0))


def verify_pending_solutions(pid: int, spec: Dict[str, Any]) -> Dict[str, Any]:
    """对已落库但 verified=0 的解回放样例，全过则补标 verified=1。不调用 LLM。

    参赛模式一次性生成多语言×多解法时，历史版本把非主解一律写成 verified=0，
    即使代码本来就通过了样例。这条通道纯运行、不烧 token，用来把这类存量补正。
    """
    samples = spec.get("samples") or []
    cases = [
        {"id": f"s{i}", "input": s.get("input", ""), "expected": s.get("output", "")}
        for i, s in enumerate(samples, 1)
    ]
    if not cases:
        return {"ok": False, "reason": "无样例，无法补验"}
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, lang, role, code FROM reference_solutions"
            " WHERE problem_id=? AND verified=0 AND code!=''", (pid,)
        )]
    checked = passed = 0
    failed: List[str] = []
    for row in rows:
        checked += 1
        batch = judge.run_solution(
            row["lang"], row["code"], cases,
            checker_type=spec.get("checker_type", "exact"),
            float_eps=float(spec.get("float_eps") or 1e-6),
        )
        if not batch.compile_error and batch.all_accepted:
            with _db() as conn:
                conn.execute(
                    "UPDATE reference_solutions SET verified=1, verification_level='cross_verified'"
                    " WHERE id=?", (row["id"],),
                )
            passed += 1
        else:
            failed.append(f"{row['lang']}/{row['role']}")
    return {"ok": True, "checked": checked, "passed": passed, "failed": failed}


def add_language(service: Any, problem: Dict[str, Any], spec: Dict[str, Any], lang: str) -> Dict[str, Any]:
    """补一门语言。参赛模式按本题已有解法逐条补（含暴力/备选），普通模式只补主解。"""
    pid = int(problem["id"])
    samples = spec.get("samples") or []
    cases = [{"id": f"sample{i}", "input": s.get("input", ""), "expected": s.get("output", "")} for i, s in enumerate(samples, 1)]
    contest = str(os.environ.get("AUTOCODE_CONTEST_MODE") or "").lower() in ("1", "true", "yes", "on")
    with _db() as conn:
        rows = conn.execute(
            "SELECT role, approach, complexity FROM reference_solutions"
            " WHERE problem_id=? ORDER BY is_primary DESC, (lang='python') DESC, role", (pid,)
        ).fetchall()
    sources: Dict[str, Any] = {}
    for row in rows:
        if row["role"] not in sources:
            sources[row["role"]] = row
    if not sources:
        sources["reference"] = {"approach": "", "complexity": ""}
    roles = list(sources) if contest else ["reference"]
    done: List[str] = []
    chars = 0
    for role in roles:
        src = sources.get(role, {})
        with _db() as conn:
            existing = conn.execute(
                "SELECT id, verified FROM reference_solutions WHERE problem_id=? AND lang=? AND role=?",
                (pid, lang, role),
            ).fetchone()
        # 已有通过验证的解不重复生成；网页重跑时只增量补缺的那几份。
        if existing and int(existing["verified"] or 0) == 1:
            continue
        hint = str(src["approach"] or "").strip()
        if src["complexity"]:
            hint += f"（{src['complexity']}）"
        template = prompts.BRUTE if role == "brute" else prompts.REF_SOLUTION
        try:
            artifact = service._build_solution(
                problem, spec, samples, lang=lang, role=role, template=template,
                cases=cases, attempts=6 if role == "reference" else 3, approach_hint=hint,
            )
        except StageFailure:
            from . import code_agent
            artifact = code_agent.solve(
                service, problem, spec, samples, lang=lang, max_steps=6, hint=hint,
            )
        if not artifact.approach:
            artifact.approach = src["approach"] or "参考解"
            artifact.complexity = src["complexity"] or artifact.complexity
        # 生成时已经跑过样例，按实际结果决定是否 verified，不再按 role 写死 0。
        verified = 1 if _samples_passed(artifact) else 0
        level = "cross_verified" if verified else "reference_only"
        with _db() as conn:
            if existing:
                conn.execute(
                    "UPDATE reference_solutions SET code=?, verified=?, verification_level=?,"
                    " approach=?, complexity=?, line_notes_json=NULL WHERE id=?",
                    (artifact.code, verified, level,
                     artifact.approach, artifact.complexity, existing["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO reference_solutions(problem_id, lang, role, code, verified,"
                    " verification_level, approach, complexity, is_primary)"
                    " VALUES(?,?,?,?,?,?,?,?,0)",
                    (pid, lang, role, artifact.code, verified,
                     level, artifact.approach, artifact.complexity),
                )
        done.append(role)
        chars += len(artifact.code or "")
    if not done and not sources:
        return {"ok": False, "lang": lang, "reason": "没有可补的解法"}
    return {"ok": True, "lang": lang, "roles": done, "chars": chars}


def regenerate_public_analysis(service: Any, problem: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    """重生成公共解析（题眼/推理链/按方法思路），供 CLI --public 调用。"""
    from .solutions import explain

    pid = int(problem["id"])
    store = getattr(service, "store", None)
    refs = store.load_references(pid) if store is not None and hasattr(store, "load_references") else None
    return bool(explain(service, problem, spec, refs, strict=True))


def complete_contest(db: Any, problem: Dict[str, Any], budget: int) -> Dict[str, Any]:
    """参赛模式一站式收尾：补齐全部语言 → 补解析 → 一次性验收发布。

    `prepare` 在参赛模式下只生成内容、不落 prepared/不盖版本号（`defer_publish`）；
    这里等全语言与逐行解析都补齐后统一验收，产物齐全才一次性发布为 prepared +
    当前版本号。这样前端只会看到「生成中… → 已就绪」，不会再出现
    「先出一份只有 Python 的旧版、后台再慢慢补语言升级」的中间态。
    """
    from . import artifact_gate
    from .prep_models import ARTIFACT_VERSION
    from .prep_rules import available_langs
    from .prep_service import PrepService
    from .prep_store import PrepStore
    from ..llm.client import LlmClient

    pid = int(problem["id"])
    spec_dict = json.loads(problem.get("spec_json") or "{}")
    raw = str(problem.get("lang_available") or "")
    langs = [x.strip() for x in raw.split(",") if x.strip()] or list(available_langs())

    # 独立 service：与 prepare 分开记账，避免一次生成把单题预算耗穿。
    post = PrepService(db=db, client=LlmClient(verbose=False), max_calls=int(budget), verbose=False)
    post.preferred_lang = "python"
    post.use_problem(pid)

    # 先把存量里"样例其实能过、只是没记 verified"的解补验掉，
    # 这样下面 add_language 会跳过它们，不重复烧 API。
    try:
        print(verify_pending_solutions(pid, spec_dict))
    except Exception as exc:  # noqa: BLE001
        print(f"补验存量解失败：{str(exc)[:120]}")

    for lang in langs:
        try:
            print(add_language(post, problem, spec_dict, lang))
        except Exception as exc:  # noqa: BLE001
            print(f"补 {lang} 失败：{str(exc)[:120]}")

    # 补语言后方法集合可能变了（新语言的备选解带来新 approach），
    # 必须基于**全部**解法重出提示与逐行解析。注意 store.load_references 只返回
    # 主链口径的一份解，这里直接读库构造完整 refs（含所有语言×角色×方法）。
    from .prep_models import RefArtifact
    with _db() as conn:
        all_rows = [dict(r) for r in conn.execute(
            "SELECT lang, role, code, verified, approach, complexity, is_primary,"
            " verification_level, line_notes_json FROM reference_solutions WHERE problem_id=?",
            (pid,),
        ).fetchall()]
    final_refs: Dict[str, Any] = {}
    for row in all_rows:
        art = RefArtifact(
            lang=row["lang"], role=row["role"], code=row["code"] or "",
            verified=int(row["verified"] or 0), approach=row["approach"] or "",
            complexity=row["complexity"] or "", is_primary=int(row["is_primary"] or 0),
            verification_level=row["verification_level"] or "",
        )
        if row.get("line_notes_json"):
            art.line_notes = row["line_notes_json"]
        final_refs[f"{row['lang']}/{row['role']}"] = art
    from . import line_notes as _line_notes
    from .hint_service import run_hints_stage
    try:
        run_hints_stage(post, problem, spec_dict, final_refs)
    except Exception as exc:  # noqa: BLE001
        _note(post, f"参赛模式重出提示失败：{str(exc)[:120]}")
    try:
        _line_notes.generate(post, problem, spec_dict, final_refs)
    except Exception as exc:  # noqa: BLE001
        _note(post, f"参赛模式重出逐行解析失败：{str(exc)[:120]}")
    try:
        print(enrich_problem(post, problem, spec_dict))
    except Exception as exc:  # noqa: BLE001
        print(f"补解析失败：{str(exc)[:120]}")

    # 一次性验收：全语言/全解析齐全才发布；不合格留 failed 供重跑，绝不半发布。
    # 不清空 artifact_version：历史完整产物仍可用，别因为它被打成「旧版」。
    issues = artifact_gate.audit(PrepStore(db), pid, strict=True, profile="full")
    if issues:
        db.execute(
            "UPDATE problems SET status='failed', failed_stage='artifacts' WHERE id=?",
            (pid,),
        )
        return {"ok": False, "reason": "产物未达标：" + "；".join(issues[:5])}
    db.execute(
        "UPDATE problems SET status='prepared', failed_stage=NULL, artifact_version=? WHERE id=?",
        (ARTIFACT_VERSION, pid),
    )
    return {"ok": True, "artifact_version": ARTIFACT_VERSION, "langs": langs}


def judge_all(pid: int, spec: Dict[str, Any]) -> bool:
    """用已存解回放样例，确认新生成的语言答案真的能跑。"""
    cases = [{"id": f"s{i}", "input": s.get("input", ""), "expected": s.get("output", "")}
             for i, s in enumerate(spec.get("samples") or [], 1)]
    with _db() as conn:
        solutions = [
            dict(row)
            for row in conn.execute(
                "SELECT lang, code FROM reference_solutions"
                " WHERE problem_id=? AND role='reference' AND verified=1",
                (pid,),
            )
        ]
    for sol in solutions:
        batch = judge.run_solution(
            sol["lang"], sol["code"], cases, checker_type=spec.get("checker_type", "exact")
        )
        if not batch.all_accepted:
            return False
    return True
