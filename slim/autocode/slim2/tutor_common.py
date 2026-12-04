"""教学层公共常量、档位表与留痕工具。"""

from __future__ import annotations

import re
from typing import Any, Dict

from .api_common import _now

# ── 常量 ────────────────────────────────────────────────────────────────────

#: 四栏表：layer 序号 1~4 → 展示名
LAYER_NAMES: Dict[int, str] = {1: "① 输入", 2: "② 输出", 3: "③ 转移", 4: "④ 状态"}

#: 探针只埋这两类错，判据明确；含糊的错（表述不当之类）一律拒绝入库
ERROR_TYPES: Tuple[str, ...] = ("missing", "redundant")
ERROR_TYPE_NAMES: Dict[str, str] = {"missing": "缺一项", "redundant": "多一项"}

STATE_TYPES: Tuple[str, ...] = ("积累", "演化", "匹配", "搜索", "维护")

#: 追问轮数上限：三轮不中 → 代填 + 讲解 + 记"需重教"（规范第四节）
ROUND_LIMIT = 3

#: 档位浮动：连续两题找出 → 免检（规范第五节，不对称规则）
EXEMPT_STREAK = 2

TIER_DETAIL = "detail"
TIER_EXEMPT = "exempt"

#: 五步提示法
ATTRIBUTIONS: Tuple[str, ...] = ("读题", "建模", "复杂度", "实现", "策略")
LADDER_LEVELS = 4

#: 停留超时（分）弹出本级提问：读题/建模 15 分钟，实现/调试 30 分钟（规范二节）
TIMEOUT_MIN_READ = 15
TIMEOUT_MIN_IMPL = 30
#: attribution → 超时口径的映射；实现/策略/复杂度按"动手类"算
_IMPL_LIKE = ("复杂度", "实现", "策略")

#: 同一考点标签第 N 次做到 → 起始级别 = N-1；第 3 次起梯子塌缩成 L1 + L4
COLLAPSED_FROM = 3

#: 探针/提示包生成的 JSON 校验失败时，最多带反馈重试的次数
MAX_PACK_ATTEMPTS = 2


class TutorError(RuntimeError):
    """教学层可预期的失败（生成不合格 / 状态冲突），消息直接给人看。"""

    def __init__(self, message: str, code: str = "TUTOR_FAILED") -> None:
        super().__init__(message)
        self.code = code


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _norm(text: Any) -> str:
    """归一化：去空白、转小写。用于核对型匹配与挖空比对。"""
    return re.sub(r"\s+", "", str(text or "")).lower()


def _student_profile(db: Any, user: str, layer: int) -> Dict[str, Any]:
    """(user, layer) 的档位查表行，没有就当场建（连击从 0、详查起）。"""
    row = db.query_one(
        "SELECT streak, tier FROM probe_tiers WHERE user=? AND layer=?", (str(user), int(layer))
    )
    if row is not None:
        return {"streak": int(row["streak"]), "tier": str(row["tier"])}
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO probe_tiers(user, layer, streak, tier, updated_at) VALUES(?,?,?,?,?)"
            " ON CONFLICT(user, layer) DO NOTHING",
            (str(user), int(layer), 0, TIER_DETAIL, _now()),
        )
    return {"streak": 0, "tier": TIER_DETAIL}


def _tier_promote(db: Any, user: str, layer: int) -> str:
    """该层"找出"一次：连击 +1，连续 EXEMPT_STREAK 次 → 免检。返回新档位。
    免检后继续找出保持免检（连击继续涨），只有出错才清零。"""
    profile = _student_profile(db, user, layer)
    streak = int(profile["streak"]) + 1
    tier = TIER_EXEMPT if (profile["tier"] == TIER_EXEMPT or streak >= EXEMPT_STREAK) else TIER_DETAIL
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO probe_tiers(user, layer, streak, tier, updated_at) VALUES(?,?,?,?,?)"
            " ON CONFLICT(user, layer) DO UPDATE SET streak=excluded.streak,"
            " tier=excluded.tier, updated_at=excluded.updated_at",
            (str(user), int(layer), streak, tier, _now()),
        )
    return tier


def tier_reset(db: Any, user: str, layer: int) -> None:
    """免检层一出错：恢复详查并清零（不对称规则里"降级要敏感"的那一半）。"""
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO probe_tiers(user, layer, streak, tier, updated_at) VALUES(?,?,?,?,?)"
            " ON CONFLICT(user, layer) DO UPDATE SET streak=0, tier=?, updated_at=excluded.updated_at",
            (str(user), int(layer), 0, TIER_DETAIL, _now(), TIER_DETAIL),
        )


def _record_probe(
    db: Any, problem_id: int, user: str, layer: int, error_type: str,
    outcome: str, attempts: int, tier: str,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO probe_records(problem_id, user, layer, error_type, outcome,"
            " attempts, tier, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (int(problem_id), str(user), int(layer), str(error_type), str(outcome),
             int(attempts), str(tier), _now()),
        )


def _log_hint(
    db: Any, problem_id: int, user: str, level: int, trigger: str, kind: str,
    outcome: str, attribution: str, detail: str = "",
) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO hint_log(problem_id, user, level, trigger, kind, outcome,"
            " attribution, detail, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (int(problem_id), str(user), int(level), str(trigger), str(kind),
             str(outcome), str(attribution), str(detail)[:300], _now()),
        )


def problem_statement(db: Any, problem_id: int) -> str:
    row = db.query_one("SELECT statement_md FROM problems WHERE id=?", (int(problem_id),))
    return str(row["statement_md"] or "") if row is not None else ""
