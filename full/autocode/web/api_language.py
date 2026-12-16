"""按语言补生成参考解（从 web/api.py 拆出，R4 行数门禁）。

网页端「提示 / 代码解析」页的语言切换旁提供入口：某门语言还没有参考解时，
点一下就按 CLI `add-lang` 同一套逻辑（盲写 → 试跑 → 落库）补一份。
所有 LLM 调用都经 `service.use_problem(pid)` 装 recorder，落 llm_calls 记账。

`web/api.py` 从本模块 re-export，`__all__` 与路由不变。
"""

from __future__ import annotations

import json
from typing import Any, Dict

from ..app.enrich_service import add_language
from ..app.prep_service import PrepService
from ..llm.client import LlmClient
from ..store.db import get_db

#: 与 CLI add-lang、导入页勾选保持同一份白名单，避免网页能生成判题器跑不了的语言。
LANGS = ("python", "cpp", "c", "java")


def add_problem_language(pid: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """为指定题目补生成一门语言的参考解；结果直接落库，前端刷新题目详情即可。"""
    lang = str(payload.get("lang") or "").strip().lower()
    if lang not in LANGS:
        return {"error": "不支持的语言：请选择 Python / C++ / C / Java"}
    db = get_db()
    rows = db.query_all("SELECT * FROM problems WHERE id=?", (int(pid),))
    if not rows:
        return {"error": "题目不存在"}
    problem = rows[0]
    try:
        spec = json.loads(problem["spec_json"] or "{}")
    except (TypeError, ValueError):
        spec = {}
    try:
        budget = max(4, min(40, int(payload.get("budget") or 8)))
        service = PrepService(db=db, client=LlmClient(verbose=False), max_calls=budget, verbose=False)
        # 任何 LLM 调用前先绑题装 recorder，补语言的 token 才能落到本题账上。
        service.use_problem(int(pid))
        result = add_language(service, dict(problem), spec, lang)
    except Exception as exc:  # noqa: BLE001 - 不把内部栈透到前端
        return {"error": str(exc)[:200]}
    if not result.get("ok"):
        return {"error": str(result.get("reason") or "生成失败")[:200]}
    return {
        "ok": True,
        "lang": lang,
        "chars": int(result.get("chars") or 0),
    }
