"""教学层：建模探针的生成、进度与判定。"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from .api_common import _loads, _now
from .llm_stage import StageError, StageRunner
from .stages import PROBE
from .tutor_common import (
    ERROR_TYPES,
    ERROR_TYPE_NAMES,
    EXEMPT_STREAK,
    LAYER_NAMES,
    MAX_PACK_ATTEMPTS,
    ROUND_LIMIT,
    STATE_TYPES,
    TIER_DETAIL,
    TIER_EXEMPT,
    TutorError,
    _record_probe,
    _student_profile,
    _tier_promote,
    tier_reset,
)

# ── 建模探针：生成 ──────────────────────────────────────────────────────────

def _probe_user_content(row: Any, samples: List[Dict[str, Any]]) -> str:
    constraints = _loads(row["constraints_json"], [])
    lines = [
        "<题目>",
        f"标题：{row['title']}",
        "题面：",
        str(row["statement_md"]),
        "样例：",
    ]
    for index, sample in enumerate(samples, start=1):
        lines.append(f"[样例{index}]")
        lines.append("输入：")
        lines.append(str(sample.get("input") or ""))
        lines.append("输出：")
        lines.append(str(sample.get("output") or ""))
    if constraints:
        lines.append("约束：")
        lines.extend(str(item) for item in constraints)
    lines.append("</题目>")
    return "\n".join(lines)


def _validate_probe_pack(payload: Any) -> Dict[str, Any]:
    """严格校验模型出的探针包；不合格抛 TutorError，消息作为反馈回灌重试。"""
    if not isinstance(payload, dict):
        raise TutorError("模型输出不是 JSON 对象")
    if str(payload.get("state_type") or "") not in STATE_TYPES:
        raise TutorError(f"state_type 必须是 {'/'.join(STATE_TYPES)} 之一")
    if not str(payload.get("state_type_note") or "").strip():
        raise TutorError("state_type_note 不能为空")
    table = payload.get("table")
    if not isinstance(table, dict) or set(table) != {"1", "2", "3", "4"}:
        raise TutorError("table 必须是键 1~4 的四栏表")
    for key in ("1", "2", "3", "4"):
        if not str(table.get(key) or "").strip():
            raise TutorError(f"四栏表第 {key} 栏为空")
    probes = payload.get("probes")
    if not isinstance(probes, list) or len(probes) != 4:
        raise TutorError("probes 必须恰好 4 个（一层一个探针）")
    for index, probe in enumerate(probes, start=1):
        if not isinstance(probe, dict):
            raise TutorError(f"第 {index} 个探针不是对象")
        if int(probe.get("layer") or 0) != index:
            raise TutorError(f"第 {index} 个探针的 layer 应为 {index}，按 1→4 顺序给")
        if str(probe.get("error_type") or "") not in ERROR_TYPES:
            raise TutorError(
                f"探针 {index} 的 error_type 只允许 {'/'.join(ERROR_TYPES)}；"
                "含糊的错（表述不当之类）不许埋"
            )
        for field in ("planted", "correct", "should_find", "explain"):
            if not str(probe.get(field) or "").strip():
                raise TutorError(f"探针 {index} 缺 {field}")
        followups = probe.get("followups")
        if not isinstance(followups, list) or len(followups) != ROUND_LIMIT:
            raise TutorError(f"探针 {index} 的 followups 必须恰好 {ROUND_LIMIT} 条（逐级下降）")
        for item in followups:
            if not str(item or "").strip():
                raise TutorError(f"探针 {index} 的 followups 有空条目")
    return payload


def ensure_probe_pack(db: Any, runner: StageRunner, problem_id: int) -> Dict[str, Any]:
    """取本题探针包；没有就生成（一次对话，带结构反馈重试）。"""
    pid = int(problem_id)
    row = db.query_one("SELECT * FROM probe_packs WHERE problem_id=?", (pid,))
    if row is not None:
        return {
            "state_type": str(row["state_type"]),
            "state_type_note": str(row["state_type_note"]),
            "table": _loads(row["table_json"], {}),
            "probes": _loads(row["probes_json"], []),
        }
    problem = db.query_one("SELECT * FROM problems WHERE id=?", (pid,))
    if problem is None:
        raise KeyError(problem_id)
    samples = _loads(problem["samples_json"], [])
    user_content = _probe_user_content(problem, samples)
    feedback = ""
    last_error = ""
    for attempt in range(1, MAX_PACK_ATTEMPTS + 1):
        try:
            payload = _validate_probe_pack(runner.call(PROBE, user_content + feedback))
        except (StageError, TutorError) as exc:
            last_error = str(exc)
            feedback = (
                f"\n\n上一次输出不合格：{last_error}\n"
                "请严格按契约重出完整 JSON：state_type 五选一；table 键 1~4 全非空；"
                "probes 恰好 4 个、layer 按 1→4；每探针 followups 恰好 3 条；"
                "error_type 只允许 missing/redundant。"
            )
            continue
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO probe_packs(problem_id, state_type, state_type_note,"
                " table_json, probes_json, model, prompt_version, created_at)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(problem_id) DO NOTHING",
                (pid, str(payload["state_type"]), str(payload["state_type_note"]),
                 json.dumps(payload["table"], ensure_ascii=False),
                 json.dumps(payload["probes"], ensure_ascii=False),
                 runner.last_model, PROBE.version, _now()),
            )
        return payload
    raise TutorError(f"探针包连续 {MAX_PACK_ATTEMPTS} 次不合格：{last_error}")


# ── 建模探针：进度与判定 ────────────────────────────────────────────────────

def _ensure_progress(db: Any, problem_id: int, user: str) -> Any:
    pid, account = int(problem_id), str(user)
    row = db.query_one(
        "SELECT * FROM probe_progress WHERE problem_id=? AND user=?", (pid, account)
    )
    if row is not None:
        return row
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO probe_progress(problem_id, user, active_layer, round, tier,"
            " done, passed_json, created_at, updated_at) VALUES(?,?,1,0,?,0,'[]',?,?)"
            " ON CONFLICT(problem_id, user) DO NOTHING",
            (pid, account, TIER_DETAIL, _now(), _now()),
        )
    return db.query_one(
        "SELECT * FROM probe_progress WHERE problem_id=? AND user=?", (pid, account)
    )


def _probe_view(pack: Dict[str, Any], progress: Any, user: str) -> Dict[str, Any]:
    """界面的探针视图：整张表可见，但只有当前激活层埋着错；
    已过的层显示正确内容；未来层显示正确内容（学生要找出"唯一那处错"）。
    绝不外泄：error_type / correct / followups / explain / should_find 不出接口。"""
    active = int(progress["active_layer"])
    table = dict(pack["table"])
    probes = {int(item["layer"]): item for item in pack["probes"]}
    if active <= 4 and not int(progress["done"]):
        table[str(active)] = str(probes[active]["planted"])
    rows = [
        {
            "layer": layer,
            "name": LAYER_NAMES[layer],
            "content": str(table[str(layer)]),
            "status": (
                "passed" if layer < active or int(progress["done"]) else
                "active" if layer == active and not int(progress["done"]) else "locked"
            ),
        }
        for layer in range(1, 5)
    ]
    return {
        "state_type": str(pack["state_type"]),
        "state_type_note": str(pack["state_type_note"]),
        "rows": rows,
        "active_layer": active,
        "round": int(progress["round"]),
        "done": bool(int(progress["done"])),
        "passed": _loads(progress["passed_json"], []),
        "error_types": [{"value": value, "name": ERROR_TYPE_NAMES[value]} for value in ERROR_TYPES],
        "tier": str(progress["tier"]),
    }


def probe_status(db: Any, problem_id: int, user: str) -> Dict[str, Any]:
    pack_row = db.query_one("SELECT * FROM probe_packs WHERE problem_id=?", (int(problem_id),))
    if pack_row is None:
        return {"ok": True, "started": False}
    pack = {
        "state_type": str(pack_row["state_type"]),
        "state_type_note": str(pack_row["state_type_note"]),
        "table": _loads(pack_row["table_json"], {}),
        "probes": _loads(pack_row["probes_json"], []),
    }
    progress = _ensure_progress(db, int(problem_id), str(user))
    view = _probe_view(pack, progress, str(user))
    # 每层的个人档位（放行卡上要显示"本层免检中"）
    view["tiers"] = {
        layer: _student_profile(db, user, layer)["tier"] for layer in range(1, 5)
    }
    return {"ok": True, "started": True, "probe": view}


def start_probe(db: Any, runner: StageRunner, problem_id: int, user: str) -> Dict[str, Any]:
    pack = ensure_probe_pack(db, runner, int(problem_id))
    progress = _ensure_progress(db, int(problem_id), str(user))
    # 免检层直接放行（发题那一刻就该跳过，而不是让学生对着免检层白找一轮）
    active = int(progress["active_layer"])
    passed = _loads(progress["passed_json"], [])
    while active <= 4 and _student_profile(db, user, active)["tier"] == TIER_EXEMPT:
        passed = (passed + ["exempt"])[:4]
        _record_probe(db, int(problem_id), user, active, "", "exempt", 0, TIER_EXEMPT)
        active += 1
    done = active > 4
    with db.transaction() as conn:
        conn.execute(
            "UPDATE probe_progress SET active_layer=?, round=0, done=?, passed_json=?,"
            " updated_at=? WHERE id=?",
            (active, 1 if done else 0, json.dumps(passed, ensure_ascii=False), _now(),
             int(progress["id"])),
        )
    return probe_status(db, int(problem_id), user)


def probe_answer(db: Any, problem_id: int, user: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """学生指认：哪一层、什么错型。判定是精确匹配，不调模型。"""
    pid, account = int(problem_id), str(user)
    progress = _ensure_progress(db, pid, account)
    if int(progress["done"]):
        return {"error": "这道题的探针已经全部通过，不用再答了", "code": "ALREADY_DONE"}
    pack_row = db.query_one("SELECT * FROM probe_packs WHERE problem_id=?", (pid,))
    if pack_row is None:
        return {"error": "这道题还没有探针，请先点「开始探针」", "code": "NOT_STARTED"}
    probes = {int(item["layer"]): item for item in _loads(pack_row["probes_json"], [])}
    active = int(progress["active_layer"])
    round_no = int(progress["round"])
    tier_now = str(progress["tier"])

    said_layer = int(payload.get("layer") or 0)
    said_type = str(payload.get("error_type") or "").strip().lower()
    if said_layer not in range(1, 5):
        return {"error": "请先选出你认为埋错的那一层（①~④）", "code": "INVALID_INPUT"}
    if said_type not in ERROR_TYPES:
        return {"error": "错型只允许「缺一项」或「多一项」", "code": "INVALID_INPUT"}

    planted = probes[active]
    found = said_layer == active and said_type == str(planted["error_type"])
    passed = _loads(progress["passed_json"], [])

    if found:
        attempts = round_no + 1
        new_tier = _tier_promote(db, account, active)
        passed = (passed + ["found"])[:4]
        _record_probe(db, pid, account, active, str(planted["error_type"]), "found",
                      attempts, new_tier)
        next_layer = active + 1
        # 下一层若免检，同样直接放行
        while next_layer <= 4 and _student_profile(db, account, next_layer)["tier"] == TIER_EXEMPT:
            passed = (passed + ["exempt"])[:4]
            _record_probe(db, pid, account, next_layer, "", "exempt", 0, TIER_EXEMPT)
            next_layer += 1
        done = next_layer > 4
        with db.transaction() as conn:
            conn.execute(
                "UPDATE probe_progress SET active_layer=?, round=0, tier=?, done=?,"
                " passed_json=?, updated_at=? WHERE id=?",
                (next_layer, tier_now, 1 if done else 0, json.dumps(passed, ensure_ascii=False),
                 _now(), int(progress["id"])),
            )
        result: Dict[str, Any] = {
            "ok": True, "verdict": "found", "layer": active,
            "should_find": str(planted["should_find"]),
            "next_layer": next_layer if not done else None,
            "done": done, "tier": new_tier,
        }
        if not done and new_tier == TIER_EXEMPT:
            # 放行三动作之一：明示 + 前瞻挂一句（规范第四节），不表扬、不展开
            result["note"] = "本层已连续两题找出，转入免检。"
        return result

    # 没找出：追问一轮，提示逐级下降；三轮不中 → 代填 + 讲解 + 记"需重教"
    round_no += 1
    if round_no >= ROUND_LIMIT:
        tier_reset(db, account, active)
        passed = (passed + ["reteach"])[:4]
        _record_probe(db, pid, account, active, str(planted["error_type"]), "reteach",
                      ROUND_LIMIT, TIER_DETAIL)
        next_layer = active + 1
        while next_layer <= 4 and _student_profile(db, account, next_layer)["tier"] == TIER_EXEMPT:
            passed = (passed + ["exempt"])[:4]
            _record_probe(db, pid, account, next_layer, "", "exempt", 0, TIER_EXEMPT)
            next_layer += 1
        done = next_layer > 4
        with db.transaction() as conn:
            conn.execute(
                "UPDATE probe_progress SET active_layer=?, round=0, tier=?, done=?,"
                " passed_json=?, updated_at=? WHERE id=?",
                (next_layer, TIER_DETAIL, 1 if done else 0, json.dumps(passed, ensure_ascii=False),
                 _now(), int(progress["id"])),
            )
        return {
            "ok": True, "verdict": "reteach", "layer": active,
            "correct": str(planted["correct"]),
            "explain": str(planted["explain"]),
            "next_layer": next_layer if not done else None,
            "done": done,
        }

    with db.transaction() as conn:
        conn.execute(
            "UPDATE probe_progress SET round=?, updated_at=? WHERE id=?",
            (round_no, _now(), int(progress["id"])),
        )
    followups = [str(item) for item in planted["followups"]]
    return {
        "ok": True, "verdict": "missed", "layer": active, "round": round_no,
        "followup": followups[round_no - 1],
    }
