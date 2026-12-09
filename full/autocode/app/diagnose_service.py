"""学生代码错因诊断（从 `web/api.py` 拆出，守住 R4「≤800 行」门禁）。

唯一在前台同步调 LLM 的业务：失败用例 + 代码 → 结构化错因。产物是给人看的建议，
不参与判题（判题永远是 `judge.py` 的确定性对拍）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any, Dict

from ..app.prep_rules import spec_block, statement_excerpt
from ..app.prep_store import PrepStore
from ..llm.client import LlmClient
from ..prompts import loader as prompts
from ..store.db import get_db


def _one(sql: str, params: tuple = ()) -> Any:
    rows = get_db().query_all(sql, params)
    return rows[0] if rows else None


def _jsonable(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError:
        return value


def diagnose_student_code(payload: Dict[str, Any]) -> Dict[str, Any]:
    pid = int(payload.get("problem_id") or 0)
    problem = _one("SELECT * FROM problems WHERE id=?", (pid,))
    if not problem:
        return {"error": "题目不存在"}
    spec = _jsonable(problem["spec_json"]) or {}
    case = payload.get("case") or {}
    lang = str(payload.get("lang") or "")
    code = str(payload.get("code") or "")[:20000]
    body = "\n".join(
        [
            statement_excerpt(dict(problem)),
            "",
            "## 约束",
            spec_block(spec),
            "",
            f"## 学生代码（{lang}）",
            f"```{lang}",
            code,
            "```",
            "",
            "## 失败用例",
            "输入：",
            str(case.get("input") or "")[:3000],
            "",
            "标准答案：",
            str(case.get("expected") or "")[:2000],
            "",
            "实际输出：",
            str(case.get("actual") or "")[:2000],
            "",
            f"判定：{case.get('verdict') or 'wa'}",
        ]
    )
    try:
        client = LlmClient(verbose=False)
        model = str(payload.get("model") or "").strip()
        if model and model != client.config.model:
            client = LlmClient(config=replace(client.config, model=model), verbose=False)
        # 记账：诊断与生成同口径（失败/重试也落库），否则成本审计缺一段。
        # 历史 bug：这里从未装配 recorder，stage/problem_id/prompt_hash 全成了死参数。
        client.recorder = PrepStore(get_db()).record_llm_call
        system_text = prompts.load(prompts.STUDENT_DIAGNOSE)
        # prompt 版本可追溯：与 PrepService._chat 同一口径（sha256 前 16 位）
        prompt_hash = hashlib.sha256(system_text.encode("utf-8")).hexdigest()[:16]
        result = client.chat(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": body},
            ],
            json_mode=True,
            max_tokens=4096,
            temperature=0.2,
            tag="student_diagnose",
            stage="diagnose",
            problem_id=pid,
            prompt_hash=prompt_hash,
        )
        data = result.json_obj or {}
        data["model"] = client.config.model
        return data
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:300]}


