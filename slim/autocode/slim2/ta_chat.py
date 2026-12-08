"""助教问答：与本题相关的自由提问，一次一问，对话留痕。

与五步提示（tutor_ladder）的分工：ladder 是结构化的分级引导（状态机控级），
这里是**对话式补充**——学生卡在哪个细节都可以问：题意、报错、复杂度、
为什么某个测试点没过。判题与判分是别的仪器（verify_code / ladder）的事，
助教只负责解释，产出可信度由学生自己把关。

设计约束沿教学层惯例：
- 一次问答一次模型调用（`runner` 预算=1），计入每日额度、记 llm_calls；
- 上下文 = 题面（截断）+ 最近几轮对话 + 本次问题，拼装即改提示词契约；
- 全程留痕（ta_messages，按题按人），前端刷新后对话还在。
"""
from __future__ import annotations

from typing import Any, Dict

from ..prompts import loader
from .api_common import _now
from .llm_stage import StageError
from .stages import TA_CHAT
from .tutor_common import problem_statement

#: 带进提示词的题面上限（字符）——题面太长会挤掉对话历史
STATEMENT_CHARS = 4000
#: 随问题带入的最近对话条数（一问一答各算一条）
HISTORY_MESSAGES = 12
#: 单条留痕与提问的上限——问答不是搬运工
MESSAGE_CHARS = 8000
#: 历史单条进提示词的截断长度
HISTORY_ITEM_CHARS = 1500


class TaError(RuntimeError):
    def __init__(self, message: str, code: str = "TA_FAILED") -> None:
        super().__init__(message)
        self.code = code


def _history(db: Any, problem_id: int, user: str, limit: int = HISTORY_MESSAGES) -> list:
    rows = db.query_all(
        "SELECT role, content FROM ta_messages WHERE problem_id=? AND user=?"
        " ORDER BY id DESC LIMIT ?",
        (int(problem_id), str(user), int(limit)),
    )
    return list(reversed(rows))


def ta_history(db: Any, problem_id: int, user: str) -> Dict[str, Any]:
    """某人在某题的完整对话（GET，不花额度）。"""
    rows = db.query_all(
        "SELECT role, content, created_at FROM ta_messages WHERE problem_id=? AND user=?"
        " ORDER BY id",
        (int(problem_id), str(user)),
    )
    return {"messages": [dict(row) for row in rows]}


def _user_content(db: Any, problem_id: int, user: str, question: str) -> str:
    row = db.query_one("SELECT title FROM problems WHERE id=?", (int(problem_id),))
    if row is None:
        raise TaError("题目不存在", "NOT_FOUND")
    lines = [
        f"## 题面（标题：{row['title']}）",
        problem_statement(db, problem_id)[:STATEMENT_CHARS],
        "",
        "## 最近对话",
    ]
    for msg in _history(db, problem_id, user):
        who = "学生" if msg["role"] == "user" else "助教"
        lines.append(f"{who}：{str(msg['content'] or '')[:HISTORY_ITEM_CHARS]}")
    lines += ["", "## 学生本次提问", question]
    return "\n".join(lines)


def ta_ask(
    db: Any, runner: Any, problem_id: int, user: str, payload: Dict[str, Any]
) -> Dict[str, Any]:
    """问一次助教：拼上下文 → 模型 → 双向留痕，返回本问的回答。"""
    question = str(payload.get("question") or "").strip()
    if not question:
        raise TaError("问题不能为空", "EMPTY_QUESTION")
    if len(question) > MESSAGE_CHARS:
        raise TaError(f"问题太长（上限 {MESSAGE_CHARS} 字符）", "QUESTION_TOO_LONG")

    content = _user_content(db, problem_id, user, question)
    try:
        answer = runner.call_text(TA_CHAT, content)
    except StageError:
        raise
    answer = str(answer or "").strip()
    if not answer:
        raise TaError("助教没有返回内容，请重试", "EMPTY_ANSWER")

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


def ta_clear(db: Any, problem_id: int, user: str) -> Dict[str, Any]:
    """清空某人在某题的问答记录（不退额度，已花的调用不回收）。"""
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM ta_messages WHERE problem_id=? AND user=?",
            (int(problem_id), str(user)),
        )
    return {"ok": True, "cleared": True}
