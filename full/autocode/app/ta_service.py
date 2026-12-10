"""助教问答：题目详情页「助教」标签页，与本题相关的自由提问，对话留痕。

与建模引导（tutor）的分工：建模引导是结构化的分级推进（状态机控级），这里是
**对话式补充**——学生卡在哪个细节都可以问：题意、报错、复杂度、为什么某个
测试点没过。判题与判分是别的环节（judge / practice）的事，助教只解释不判题。

设计约束：
- 一次问答一次模型调用，走 PrepStore 记账（llm_calls 留痕可审计）；
- 上下文 = 题面（截断）+ 最近几轮对话 + 本次问题，拼装即改提示词契约；
- 全程留痕（ta_messages），前端刷新后对话还在。
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict

from ..prompts import loader
from ..store.db import Database
from .guide_service import make_client


#: 带进提示词的题面上限（字符）——题面太长会挤掉对话历史
STATEMENT_CHARS = 4000
#: 随问题带入的最近对话条数（一问一答各算一条）
HISTORY_MESSAGES = 12
#: 单条留痕与提问的上限——问答不是搬运工
MESSAGE_CHARS = 8000
#: 历史单条进提示词的截断长度
HISTORY_ITEM_CHARS = 1500


class TaError(ValueError):
    """业务级错误：message 直接给前端，code 用于细分。"""

    def __init__(self, message: str, code: str = "TA_FAILED") -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _history(db: Database, problem_id: int, user: str, limit: int = HISTORY_MESSAGES) -> list:
    rows = db.query_all(
        "SELECT role, content FROM ta_messages WHERE problem_id=? AND user=?"
        " ORDER BY id DESC LIMIT ?",
        (int(problem_id), str(user), int(limit)),
    )
    return list(reversed(rows))


def ta_history(db: Database, problem_id: int, user: str) -> Dict[str, Any]:
    """某人在某题的完整对话（GET，不花调用）。"""
    rows = db.query_all(
        "SELECT role, content, created_at FROM ta_messages WHERE problem_id=? AND user=?"
        " ORDER BY id",
        (int(problem_id), str(user)),
    )
    return {"messages": [dict(row) for row in rows]}


def _user_content(db: Database, problem_id: int, user: str, question: str) -> str:
    row = db.query_one("SELECT title, statement_md FROM problems WHERE id=?", (int(problem_id),))
    if row is None:
        raise TaError("题目不存在", "NOT_FOUND")
    lines = [
        f"## 题面（标题：{row['title']}）",
        str(row["statement_md"] or "")[:STATEMENT_CHARS],
        "",
        "## 最近对话",
    ]
    for msg in _history(db, problem_id, user):
        who = "学生" if msg["role"] == "user" else "助教"
        lines.append(f"{who}：{str(msg['content'] or '')[:HISTORY_ITEM_CHARS]}")
    lines += ["", "## 学生本次提问", question]
    return "\n".join(lines)


def ta_ask(
    db: Database,
    problem_id: int,
    user: str,
    payload: Dict[str, Any],
    client: Any = None,
) -> Dict[str, Any]:
    """问一次助教：拼上下文 → 模型 → 双向留痕，返回本问的回答。

    `client` 参数供测试注入桩；生产路径每次新建（复用建模功能的客户端工厂）。
    """
    question = str(payload.get("question") or "").strip()
    if not question:
        raise TaError("问题不能为空", "EMPTY_QUESTION")
    if len(question) > MESSAGE_CHARS:
        raise TaError(f"问题太长（上限 {MESSAGE_CHARS} 字符）", "QUESTION_TOO_LONG")

    content = _user_content(db, problem_id, user, question)
    system_text = loader.load(loader.SLIM_TA_CHAT)
    if client is None:
        client = make_client("")
    from .prep_store import PrepStore

    client.recorder = PrepStore(db).record_llm_call
    try:
        result = client.chat(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": content},
            ],
            json_mode=False,
            temperature=0.3,
            max_tokens=4096,
            tag="ta_chat",
            stage="ta_chat",
            problem_id=int(problem_id),
            prompt_hash=hashlib.sha256(system_text.encode("utf-8")).hexdigest()[:16],
        )
    except Exception as exc:  # noqa: BLE001 - 失败说人话，不抛 500 堆栈
        return {"error": f"助教调用失败：{str(exc)[:300]}"}
    answer = str(result.content or "").strip()
    if not answer:
        return {"error": "助教没有返回内容，请重试"}

    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO ta_messages(problem_id, user, role, content, created_at)"
            " VALUES(?,?,?,?,?)",
            (int(problem_id), str(user), "user", question, _now()),
        )
        conn.execute(
            "INSERT INTO ta_messages(problem_id, user, role, content, created_at)"
            " VALUES(?,?,?,?,?)",
            (int(problem_id), str(user), "ta", answer[:MESSAGE_CHARS], _now()),
        )
    return {"answer": answer}


def ta_clear(db: Database, problem_id: int, user: str) -> Dict[str, Any]:
    """清空某人在某题的问答记录。"""
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM ta_messages WHERE problem_id=? AND user=?",
            (int(problem_id), str(user)),
        )
    return {"ok": True, "cleared": True}
