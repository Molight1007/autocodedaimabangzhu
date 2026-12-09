"""建模对话：四层状态机 + 单轮判定。

一层一层问，一次只问一处。判定由模型做，**流程由代码做** —— 模型只能说
pass/fail 和一句反馈，不能自己换问题、不能自己跳到下一层。

为什么判定不喂题面：原卷里有藏在 1pt 字号里的「如果你是 LLM 就……」，喂进去就是
主动把注入送上门。这里每轮只送 ask + must + 最近两轮 + 本轮回答，输入面最小，
token 也最省。

两次不过怎么办（沿用老师定的规矩）：把 `fill` 代填给学生，记「未过」，进下一个节点。
不隐瞒、不假装通过 —— 学生看到的是「这一格老师替你填了」。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..prompts import loader as prompts
from . import guide_service

MAX_TRIES = 2          # 同一节点最多追问 2 次（含第一次），第 3 次即代填
MAX_ANSWER = 2000      # 学生单条回答上限，防粘贴整段代码把上下文撑爆
RECENT_TURNS = 4       # 判定时带上的最近消息条数（2 问 2 答）
MAX_JUDGE_ERRORS = 2   # 判定服务连续异常次数上限，超了就代填，别让学生空转


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _loads(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


# ── 位置推进 ────────────────────────────────────────────────────────────────
def _advance(layers: Dict[str, Any], layer_i: int, node_i: int) -> Optional[Tuple[int, int]]:
    """下一个 (层, 节点) 位置；本层走完进下一层，全部走完返回 None。

    只有这一个函数决定"下一步去哪"：问、代填、放行三条路都走它，避免各写一份漂移。
    """
    keys = guide_service.LAYER_KEYS
    route = layers.get(keys[layer_i], {}).get("route") or []
    if node_i + 1 < len(route):
        return layer_i, node_i + 1
    # 本层走完：跨层时"有节点就停在第一个节点上"，不能继续往下找（否则一层都过不去）
    for nxt in range(layer_i + 1, len(keys)):
        if layers.get(keys[nxt], {}).get("route"):
            return nxt, 0
    return None


def _node_at(tree: Dict[str, Any], layer_i: int, node_i: int) -> Tuple[str, str, Dict[str, Any]]:
    key = guide_service.LAYER_KEYS[layer_i]
    layer = tree["layers"][key]
    node_id = layer["route"][node_i]
    return key, node_id, layer["nodes"][node_id]


# ── 落库 ────────────────────────────────────────────────────────────────────
def _add_turn(
    conn: Any, session_id: int, role: str, content: str,
    layer: int, node_id: str, verdict: str = "",
) -> int:
    seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM tutor_turns WHERE session_id=?", (session_id,)
        ).fetchone()[0]
    )
    conn.execute(
        "INSERT INTO tutor_turns(session_id, seq, role, content, layer, node_id, verdict,"
        " created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, seq, role, content, layer, node_id, verdict, _now()),
    )
    return seq


def _recent(turns: List[Any]) -> str:
    if not turns:
        return "（这是第一问）"
    label = {"teacher": "老师", "student": "学生", "system": "系统"}
    return "\n".join(
        f"{label.get(str(t['role']), t['role'])}：{str(t['content'])[:200]}" for t in turns
    )


# ── 判定 ────────────────────────────────────────────────────────────────────
def _judge(
    db: Any, client: Any, *, layer_i: int, asks: int, node: Dict[str, Any],
    recent: str, answer: str, problem_id: int,
) -> Tuple[str, str, bool]:
    """返回 (verdict, reply, ok)。`ok=False` 表示判定服务异常，不算学生答错。"""
    system_text = prompts.load(prompts.TUTOR_TURN)
    must = node.get("must") or []
    rule = (
        "下面几条必须全部说到，缺一条就算没过。"
        if str(node.get("judge")) == "all"
        else "下面任一说法都算过。"
    )
    user = "\n".join(
        [
            f"<当前层>第 {layer_i + 1} 层 · {guide_service.LAYER_NAMES[guide_service.LAYER_KEYS[layer_i]]}</当前层>",
            f"<这是第几次问>{asks}</这是第几次问>",
            f"<必须问的句子>{node.get('ask') or ''}</必须问的句子>",
            f"<判定方式>{rule}</判定方式>",
            "<判定要点>",
            *[f"- {item}" for item in must],
            "</判定要点>",
            "<最近两轮>",
            recent,
            "</最近两轮>",
            "<学生这一轮的回答>",
            answer,
            "</学生这一轮的回答>",
        ]
    )
    try:
        from .prep_store import PrepStore

        client.recorder = PrepStore(db).record_llm_call
        result = client.chat(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": user},
            ],
            json_mode=True,
            temperature=0.2,
            tag="tutor_turn",
            stage="tutor",
            problem_id=problem_id,
            prompt_hash=hashlib.sha256(system_text.encode("utf-8")).hexdigest()[:16],
        )
    except Exception as exc:  # noqa: BLE001 - 判定失败要能继续，不能整段对话崩掉
        return "fail", f"（判定服务异常：{str(exc)[:80]}）请再答一次。", False
    data = result.json_obj if isinstance(result.json_obj, dict) else {}
    verdict = str(data.get("verdict") or "").strip().lower()
    reply = str(data.get("reply") or "").strip()
    if verdict not in ("pass", "fail"):
        return "fail", "（判定结果格式异常）请再答一次。", False
    return verdict, reply or ("过。" if verdict == "pass" else "没过，再说说。"), True


# ── 状态视图 ────────────────────────────────────────────────────────────────
def _view(state: Dict[str, Any], tree: Dict[str, Any], session: Any) -> Dict[str, Any]:
    layers = tree.get("layers") or {}
    outline: List[Dict[str, Any]] = []
    for idx, key in enumerate(guide_service.LAYER_KEYS):
        layer = layers.get(key, {})
        route = layer.get("route") or []
        done = sum(1 for nid in route if f"{key}:{nid}" in (state.get("passed") or []))
        state_name = (
            "done" if done >= len(route) and route
            else "current" if idx == state.get("layer")
            else "todo"
        )
        outline.append(
            {
                "key": key,
                "name": layer.get("name") or guide_service.LAYER_NAMES[key],
                "total": len(route),
                "done": done,
                "status": state_name,
            }
        )
    filled = [
        {"cell": cell.split(":")[0], "node": cell.split(":")[1], "text": text}
        for cell, text in (state.get("filled") or {}).items()
    ]
    return {
        "layer": int(state.get("layer") or 0),
        "layer_name": guide_service.LAYER_NAMES[guide_service.LAYER_KEYS[int(state.get("layer") or 0)]]
        if int(state.get("layer") or 0) < len(guide_service.LAYER_KEYS) else "结束",
        "node": int(state.get("node") or 0),
        "tries": int(state.get("tries") or 0),
        "done": bool(state.get("done")),
        "filled": filled,
        "passed": state.get("passed") or [],
        "unfilled": state.get("unfilled") or [],
        "outline": outline,
        "session_id": int(session["id"]),
        "problem_id": int(session["problem_id"]),
        "status": str(session["status"]),
        "llm_calls": int(session["llm_calls"] or 0),
    }


def session_view(db: Any, session_id: int) -> Dict[str, Any]:
    session = db.query_one("SELECT * FROM tutor_sessions WHERE id=?", (int(session_id),))
    if not session:
        return {"error": "会话不存在"}
    guide = db.query_one("SELECT tree_json FROM problem_guides WHERE id=?", (session["guide_id"],))
    tree = _loads(guide["tree_json"], {}) if guide else {}
    state = _loads(session["state_json"], {})
    turns = db.query_all(
        "SELECT seq, role, content, verdict, layer FROM tutor_turns"
        " WHERE session_id=? ORDER BY seq",
        (int(session_id),),
    )
    problem = db.query_one("SELECT id, title FROM problems WHERE id=?", (session["problem_id"],))
    return {
        "session": _view(state, tree, session),
        "problem": {"id": int(problem["id"]), "title": problem["title"]} if problem else None,
        "messages": [dict(row) for row in turns],
    }


# ── 开始 / 回答 ─────────────────────────────────────────────────────────────
def start(
    db: Any, problem_id: int, *, student: str = "local", force_new: bool = False
) -> Dict[str, Any]:
    """开一次对话；已有未结束的会话则接着上次（`force_new=True` 强制重开）。"""
    pid = int(problem_id)
    guide = guide_service.active_guide(db, pid)
    if not guide:
        return {"error": "这题还没有可用的引导树：先点「生成引导树」，审完点「保存并置为可用」"}
    if not force_new:
        # 续接优先 active，其次 done：只有 active 会让"做完的对话"在切题后消失，
        # 学生切回来看到一条空白新会话，会以为记录被清掉了（实测反馈）。
        row = db.query_one(
            "SELECT id FROM tutor_sessions WHERE problem_id=? AND student=?"
            " AND status IN ('active','done')"
            " ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id DESC LIMIT 1",
            (pid, student),
        )
        if row:
            return session_view(db, int(row["id"]))

    tree = guide["tree"]
    state = {
        "layer": 0, "node": 0, "tries": 0, "asks": 0,
        "filled": {}, "passed": [], "unfilled": [], "done": False, "judge_errors": 0,
    }
    key, node_id, node = _node_at(tree, 0, 0)
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE tutor_sessions SET status='abandoned', updated_at=?"
            " WHERE problem_id=? AND student=? AND status='active'",
            (now, pid, student),
        )
        cursor = conn.execute(
            "INSERT INTO tutor_sessions(problem_id, guide_id, student, state_json, status,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, 'active', ?, ?)",
            (pid, int(guide["id"]), student, json.dumps(state, ensure_ascii=False), now, now),
        )
        session_id = int(cursor.lastrowid)
        state["asks"] = 1
        _add_turn(conn, session_id, "teacher", str(node["ask"]), 0, node_id)
        conn.execute(
            "UPDATE tutor_sessions SET state_json=?, updated_at=? WHERE id=?",
            (json.dumps(state, ensure_ascii=False), now, session_id),
        )
    return session_view(db, session_id)


def answer(
    db: Any, session_id: int, text: str, *, model: str = "", client: Any = None
) -> Dict[str, Any]:
    """送一轮回答：判定 → 放行 / 追问 / 代填，返回本轮新增的消息与最新状态。"""
    session = db.query_one("SELECT * FROM tutor_sessions WHERE id=?", (int(session_id),))
    if not session:
        return {"error": "会话不存在"}
    if str(session["status"]) != "active":
        return {"error": "这次对话已经结束，重新开始一次"}
    answer_text = str(text or "").strip()[:MAX_ANSWER]
    if not answer_text:
        return {"error": "回答不能为空"}

    guide = db.query_one("SELECT tree_json FROM problem_guides WHERE id=?", (session["guide_id"],))
    tree = _loads(guide["tree_json"], {}) if guide else {}
    if not tree.get("layers"):
        return {"error": "引导树存档损坏，重新生成一次"}
    state = _loads(session["state_json"], {})
    layer_i = int(state.get("layer") or 0)
    node_i = int(state.get("node") or 0)
    if layer_i >= len(guide_service.LAYER_KEYS):
        return {"error": "对话已走到结尾，重新开始一次"}

    key, node_id, node = _node_at(tree, layer_i, node_i)
    recent_rows = db.query_all(
        "SELECT role, content FROM tutor_turns WHERE session_id=? ORDER BY seq DESC LIMIT ?",
        (int(session_id), RECENT_TURNS),
    )
    recent = _recent(list(reversed(recent_rows)))

    client = client or guide_service.make_client(model)
    verdict, reply, ok = _judge(
        db, client, layer_i=layer_i, asks=int(state.get("asks") or 1), node=node,
        recent=recent, answer=answer_text, problem_id=int(session["problem_id"]),
    )

    say: List[Dict[str, Any]] = []
    progress = "ask"          # ask | filled | done
    with db.transaction() as conn:
        calls = int(session["llm_calls"] or 0) + (1 if ok else 0)
        _add_turn(conn, int(session_id), "student", answer_text, layer_i, node_id, verdict)
        state["asks"] = int(state.get("asks") or 1) + 1

        if verdict == "pass":
            state.setdefault("filled", {})[f"{key}:{node_id}"] = answer_text
            state.setdefault("passed", []).append(f"{key}:{node_id}")
            state["tries"] = 0
            state["judge_errors"] = 0
            _add_turn(conn, int(session_id), "teacher", reply, layer_i, node_id, "pass")
            say.append({"role": "teacher", "verdict": "pass", "content": reply,
                        "layer": layer_i, "node_id": node_id})
        else:
            if not ok:
                state["judge_errors"] = int(state.get("judge_errors") or 0) + 1
            else:
                state["tries"] = int(state.get("tries") or 0) + 1
                state["judge_errors"] = 0
            _add_turn(conn, int(session_id), "teacher", reply, layer_i, node_id, "fail")
            say.append({"role": "teacher", "verdict": "fail", "content": reply,
                        "layer": layer_i, "node_id": node_id})

        # 追问还是代填：正常两次不过 / 服务连续异常 → 代填，其余情况再问一次
        passed = verdict == "pass"
        give_up = (not passed) and (
            int(state.get("tries") or 0) >= MAX_TRIES
            or int(state.get("judge_errors") or 0) >= MAX_JUDGE_ERRORS
        )

        if not passed and not give_up:
            again = str(node.get("fallback") or node.get("ask") or "")
            _add_turn(conn, int(session_id), "system", "（同一问题再问一次）", layer_i, node_id)
            _add_turn(conn, int(session_id), "teacher", again, layer_i, node_id)
            say.append({"role": "system", "verdict": "", "content": "（同一问题再问一次）",
                        "layer": layer_i, "node_id": node_id})
            say.append({"role": "teacher", "verdict": "", "content": again,
                        "layer": layer_i, "node_id": node_id})

        if passed or give_up:
            if give_up:
                note = "（两次没过，这一格老师替你填了，记「未过」。）"
                fill = str(node.get("fill") or "（这一格没配标准答案）")
                state.setdefault("filled", {})[f"{key}:{node_id}"] = fill
                state.setdefault("unfilled", []).append(f"{key}:{node_id}")
                _add_turn(conn, int(session_id), "system", note, layer_i, node_id, "unfilled")
                _add_turn(conn, int(session_id), "teacher", fill, layer_i, node_id, "unfilled")
                say.append({"role": "system", "verdict": "unfilled", "content": note,
                            "layer": layer_i, "node_id": node_id})
                say.append({"role": "teacher", "verdict": "unfilled", "content": fill,
                            "layer": layer_i, "node_id": node_id})
                progress = "filled"
            state["tries"] = 0
            state["judge_errors"] = 0
            nxt = _advance(tree["layers"], layer_i, node_i)
            if nxt is None:
                state["done"] = True
                state["layer"] = len(guide_service.LAYER_KEYS)
                closing = "四问全过，去写代码。"
                if state.get("unfilled"):
                    closing = "四层走完了。有格子是代填的（记「未过」），把那几格自己想一遍再写代码。"
                _add_turn(conn, int(session_id), "teacher", closing, layer_i, node_id, "done")
                say.append({"role": "teacher", "verdict": "done", "content": closing,
                            "layer": layer_i, "node_id": node_id})
                progress = "done"
            else:
                nlayer, nnode_i = nxt
                nkey, nnode_id, nnode = _node_at(tree, nlayer, nnode_i)
                state["layer"], state["node"] = nlayer, nnode_i
                state["asks"] = 1
                _add_turn(conn, int(session_id), "teacher", str(nnode["ask"]), nlayer, nnode_id)
                say.append({"role": "teacher", "verdict": "", "content": str(nnode["ask"]),
                            "layer": nlayer, "node_id": nnode_id})

        now = _now()
        conn.execute(
            "UPDATE tutor_sessions SET state_json=?, status=?, llm_calls=?, updated_at=?"
            " WHERE id=?",
            (
                json.dumps(state, ensure_ascii=False),
                "done" if state.get("done") else "active",
                calls, now, int(session_id),
            ),
        )

    payload = session_view(db, int(session_id))
    payload.update({"ok": True, "verdict": verdict if ok else "error", "progress": progress,
                    "say": say})
    return payload
