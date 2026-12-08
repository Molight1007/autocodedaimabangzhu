"""教学层：建模探针 + 五步提示。

与数据链（dataset/adversarial）完全独立的第三条业务线。设计约束来自
《建模助手-探针与询问规范》与《编程题助教的五步提示法》两份操作规范：

- **判对错只用两个仪器——反例与规模**。探针判定是精确匹配（学生指层 + 错型），
  核对型提问是关键词匹配，L3 挖空是归一化比对——运行期除 L4 外零 LLM 调用，
  模型只在生成探针包 / 提示包时出场一次，之后无权决定任何级别与判定。
- **一轮只走一级**：追问提示逐级下降（反后果问 → 指位置 → 给事实），文案在
  生成探针包时一次出齐，运行期按轮数取用，不现编。
- **档位浮动不对称**（降级要敏感，升级要谨慎）：某层连续两题"找出"→ 免检；
  免检层一出错 → 立即恢复详查并清零连击。纯查表，无训练数据。
- **级别推进由状态机决定**：判断型（预测/解释/草图/失败描述）答了就放行、
  答错也放行；核对型答错不放行，只把题面那一句指回去重读。
- **全程留痕**：probe_records 聚成 (层 × 错因) 计数向量，hint_log 按
  读题/建模/复杂度/实现/策略 五类归因——向量本身即班级诊断报告。

免检口径（v1 的诚实说明）：免检层发题时直接放行（记 outcome=exempt），
"免检期间一出错恢复详查"的触发源在代码环节，留待判题链路接入后启用；
本版本该规则已实现（`tier_reset`），只是没有自动触发源。

实现按职责拆在 tutor_common / tutor_probe / tutor_ladder；
本模块保留原导入路径，调用方仍按 `tutor.xxx` 使用。
"""

from __future__ import annotations

from typing import Any, Dict

from . import config  # noqa: F401  （超时分钟数后续可挪进 config；先保留导入口径）
from .api_common import _now
from .tutor_common import (
    ATTRIBUTIONS,
    COLLAPSED_FROM,
    ERROR_TYPES,
    ERROR_TYPE_NAMES,
    EXEMPT_STREAK,
    LADDER_LEVELS,
    LAYER_NAMES,
    MAX_PACK_ATTEMPTS,
    ROUND_LIMIT,
    STATE_TYPES,
    TIER_DETAIL,
    TIER_EXEMPT,
    TIMEOUT_MIN_IMPL,
    TIMEOUT_MIN_READ,
    TutorError,
    _IMPL_LIKE,
    _log_hint,
    _norm,
    _record_probe,
    _student_profile,
    _tier_promote,
    problem_statement,
    tier_reset,
)
from .tutor_ladder import (
    _ensure_ladder_state,
    _generate_reaction,
    _has_submission,
    _judge_answer,
    _judge_result,
    _judge_user_content,
    _ladder_content,
    _ladder_user_content,
    _ladder_view,
    _react_user_content,
    _save_reaction,
    _tag_count,
    _timeout_minutes,
    _validate_ladder_pack,
    ensure_ladder_pack,
    ladder_answer,
    ladder_give_l4,
    ladder_present,
    ladder_status,
    start_ladder,
)
from .tutor_probe import (
    _ensure_progress,
    _probe_user_content,
    _probe_view,
    _validate_probe_pack,
    ensure_probe_pack,
    probe_answer,
    probe_status,
    start_probe,
)


def reset_tutor(db: Any, problem_id: int, user: str, full: bool = False,
                tiers: bool = False) -> Dict[str, Any]:
    """重置一道题的教学状态（管理员操作，用于演示与复测）。

    默认只清"进度与留痕"：probe_progress / probe_records / hint_states / hint_log，
    保留 probe_packs / hint_packs（不用再花一次模型调用）。
    full=True 连包一起删，下次「开始探针」「生成提示包」会重新生成。
    档位 probe_tiers 是跨题档案，默认不动；tiers=True 时把**该用户**的
    四层档位全部清回详查（streak=0）——免检层没有"答错降级"的触发源，
    免检一次即永久免检，档位锁死后这是唯一的恢复口（2026-12-08 实测踩坑）。
    """
    pid = int(problem_id)
    row = db.query_one("SELECT id FROM problems WHERE id=?", (pid,))
    if row is None:
        raise TutorError("题目不存在", "NOT_FOUND")
    with db.transaction() as conn:
        conn.execute("DELETE FROM probe_progress WHERE problem_id=?", (pid,))
        conn.execute("DELETE FROM probe_records WHERE problem_id=?", (pid,))
        conn.execute("DELETE FROM hint_states WHERE problem_id=?", (pid,))
        conn.execute("DELETE FROM hint_log WHERE problem_id=?", (pid,))
        if full:
            conn.execute("DELETE FROM probe_packs WHERE problem_id=?", (pid,))
            conn.execute("DELETE FROM hint_packs WHERE problem_id=?", (pid,))
        if tiers:
            conn.execute(
                "UPDATE probe_tiers SET streak=0, tier='detail', updated_at=?"
                " WHERE user=?",
                (_now(), str(user)),
            )
    return {"ok": True, "reset": "full" if full else "progress",
            "tiers_reset": bool(tiers)}
