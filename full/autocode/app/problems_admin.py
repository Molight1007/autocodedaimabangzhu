"""题目级管理操作：删除整题、人工注入 spec（契约 §1 领域层 / 确定性代码）。

为什么单独成模块：删除要跨 11 张表对账（FK 级联只覆盖一半），spec 注入要走
"归一化 + 样例回放"同一道门——两处调用点（CLI、web/api）共用一份实现，
避免两份删除清单漂移（漏一张表就是脏数据）。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from ..store.db import Database, get_db
from .prep_rules import normalize_spec, replay_samples
from .prep_store import PrepStore

#: 无 FK 级联、需要手工清理的子表（schema.sql 里没有 REFERENCES problems 的）
_ORPHAN_TABLES = (
    "problem_stage_runs",
    "problem_progress",
    "problem_drafts",
    "export_history",
    "generation_jobs",
)


def delete_problem(
    problem_id: int, *, db: Optional[Database] = None, role: str = "admin"
) -> Dict[str, Any]:
    """删除一道题及其全部产物。返回 {ok, title, removed} 或 {error}。

    顺序：study_records 是 RESTRICT（练习记录阻止删题），先显式删它
    （run_results 随之级联）；再删 problems 让 FK 级联清掉
    test_cases/reference_solutions/generators/hints/similar_problems/llm_calls；
    最后清没有 FK 的对账表。

    题库权限在这里判：永久库只有管理员能删。判定只看服务端传入的 role，
    前端把按钮置灰只是提示。
    """
    from . import banks

    database = db or get_db()
    row = database.query_one(
        "SELECT id, title, status, bank_id FROM problems WHERE id=?", (problem_id,)
    )
    if row is None:
        return {"error": f"题目 {problem_id} 不存在"}
    bank = banks.get(database, row["bank_id"] if "bank_id" in row.keys() else banks.DEFAULT_ID)
    if bank is not None and not banks.can_manage(bank, role):
        return {"error": banks.DENY_DELETE, "code": "FORBIDDEN"}
    if row["status"] == "preparing":
        return {"error": "题目正在生成中，先等任务结束（或在任务列表里终止）再删除"}
    removed: Dict[str, int] = {}
    with database.transaction() as conn:
        # generation_jobs 里若有 running/queued 记录（历史残留），先落 failed，防止对账时复活；
        # 排队中的任务还没起进程，改状态即可，下面整表删除会一并带走
        conn.execute(
            "UPDATE generation_jobs SET status='failed', error='题目已删除',"
            " finished_at=datetime('now') WHERE problem_id=? AND status IN ('running','queued')",
            (problem_id,),
        )
        removed["study_records"] = conn.execute(
            "DELETE FROM study_records WHERE problem_id=?", (problem_id,)
        ).rowcount
        conn.execute("DELETE FROM problems WHERE id=?", (problem_id,))
        for table in _ORPHAN_TABLES:
            removed[table] = conn.execute(
                f"DELETE FROM {table} WHERE problem_id=?", (problem_id,)
            ).rowcount
    return {"ok": True, "id": problem_id, "title": row["title"], "removed": removed}


def set_spec(problem_id: int, spec_raw: Dict[str, Any], *, db: Optional[Database] = None) -> Dict[str, Any]:
    """人工注入 spec：过与流水线相同的门（normalize + 样例回放），全过才落库。

    用途：spec 阶段连续失败的题（变体输入、怪格式），由人/外部工具写好 spec JSON
    后直接接管，后续 prepare 的 `_stage_spec_reuse` 会自动复用、跳过 LLM 生成。
    """
    database = db or get_db()
    store = PrepStore(database)
    problem = store.load_problem(problem_id)
    if problem is None:
        return {"error": f"题目 {problem_id} 不存在"}
    samples = store.load_samples(problem_id)
    if not samples:
        return {"error": "题目没有可用样例，无法验证 spec（先重新导入题面）"}
    spec, problems = normalize_spec(spec_raw)
    if problems:
        return {"error": "spec 不合格：" + "；".join(problems)}
    errors = replay_samples(spec, samples)
    if errors:
        return {"error": "spec 样例回放失败：" + "；".join(errors[:3])}
    spec["samples"] = samples
    store.save_spec(problem_id, spec)
    # 状态复位：failed/draft 统一回 draft，让 generate 愿意再跑（且 spec 阶段会复用）
    store.update_problem(problem_id, status="draft", failed_stage=None)
    return {
        "ok": True,
        "id": problem_id,
        "grammar_nodes": len(spec.get("input_grammar") or []),
        "samples_replayed": len(samples),
    }


def trim_to_cap(
    bank_id: int = 1, *, db: Optional[Database] = None, cap: Optional[int] = None
) -> int:
    """把某个临时库的题目数量压回上限，返回删掉的道数；永久库恒为 0。

    保留最新入库的那一批（按 id 从小到大删）。生成中的题跳过——它正在跑，
    删了会让后台进程把结果写进一道不存在的题。
    """
    from . import banks

    database = db or get_db()
    bank = banks.get(database, bank_id)
    if bank is None or banks.is_permanent(bank):
        return 0
    limit = banks.cap_of(bank) if cap is None else int(cap)
    total = int(
        database.query_scalar("SELECT COUNT(*) FROM problems WHERE bank_id=?", (bank_id,), 0)
    )
    excess = total - limit
    if excess <= 0:
        return 0
    candidates = database.query_all(
        "SELECT id FROM problems WHERE bank_id=? AND status!='preparing' ORDER BY id LIMIT ?",
        (bank_id, excess),
    )
    removed = 0
    for row in candidates:
        result = delete_problem(int(row["id"]), db=database)
        if result.get("ok"):
            removed += 1
    return removed


def set_reference(
    problem_id: int,
    code: str,
    *,
    lang: str = "python",
    approach: str = "",
    db: Optional[Database] = None,
) -> Dict[str, Any]:
    """人工补一份参考解：必须通过题面全部样例才落库，然后状态复位成 draft。

    用途：模型偶发写不出解的难题（真实案例：C 形阵，数论+整除分块，NOIP 压轴级）。
    旧流程唯一出路是反复重跑烧钱；现在人写一份能过样例的解就能接着造数据。
    不调 LLM，不伪造验证等级——过的就是题面样例，与模型解同一道门。
    """
    from . import judge
    from .prep_models import RefArtifact

    database = db or get_db()
    store = PrepStore(database)
    problem = store.load_problem(problem_id)
    if problem is None:
        return {"error": f"题目 {problem_id} 不存在"}
    text = str(code or "").strip("\n")
    if not text.strip():
        return {"error": "代码不能为空"}
    samples = store.load_samples(problem_id)
    if not samples:
        return {"error": "题目没有可用样例，无法验证参考解（先重新导入题面）"}
    try:
        spec = json.loads(problem.get("spec_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        spec = {}
    cases = [
        {
            "id": f"sample{index}",
            "input": str(item.get("input") or ""),
            "expected": str(item.get("output") or ""),
        }
        for index, item in enumerate(samples, start=1)
    ]
    batch = judge.run_solution(
        lang,
        text,
        cases,
        checker_type=str(spec.get("checker_type") or "exact"),
        float_eps=float(spec.get("float_eps") or 1e-6),
        time_limit_ms=8000,
    )
    if batch.compile_error:
        return {"error": "编译失败：" + str(batch.compile_error)[:400]}
    if not batch.all_accepted:
        failure = batch.first_failure()
        detail = ""
        if failure is not None:
            detail = f"（{failure.verdict}：期望 {str(failure.expected)[:60]!r}，实际 {str(failure.actual)[:60]!r}）"
        return {
            "error": f"样例未全过：{len(batch.failures)}/{len(cases)} 条失败{detail}",
            "verdicts": batch.verdict_counts(),
        }
    key = f"{lang}/reference"
    refs = store.load_references(problem_id)
    refs[key] = RefArtifact(
        lang=lang,
        role="reference",
        code=text,
        verified=1,
        verification_level="oracle",
        samples_passed=len(cases),
        samples_total=len(cases),
        approach=str(approach or "人工提供"),
        is_primary=1,
    )
    for other_key, artifact in refs.items():
        if other_key != key:
            artifact.is_primary = 0
    store.save_references(problem_id, refs)
    # 状态复位：failed/draft 都回 draft，下一次 generate 会复用这份解、跳过 references 阶段
    store.update_problem(problem_id, status="draft", failed_stage=None)
    return {
        "ok": True,
        "id": problem_id,
        "lang": lang,
        "samples_passed": len(cases),
        "approach": refs[key].approach,
    }


def load_spec_file(text: str) -> Dict[str, Any]:
    """解析人工 spec 文本（允许 ```json 围栏包裹）。"""
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.split("\n")
        lines = [line for line in lines if not line.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"spec 文件不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("spec 文件必须是一个 JSON 对象")
    return payload
