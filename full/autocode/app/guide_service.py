"""建模引导树：生成、规整、校验、入库。

教学层资产，与出题流水线完全独立：不参与 `prep_service` 的阶段预算，失败也不改
`problems.status`。题能出、树不一定有；树没了题照样能用。

**规范 v1**（本文件是唯一权威）：

```text
{ "schema": "v1", "qid": "...", "title": "...", "model_summary": "...",
  "layers": { "layer1_data": {
      "name": "数据",
      "route": ["A1", "A2"],                 # 主干链，按序问
      "nodes": { "A1": {"ask": "...", "must": ["..."], "judge": "all",
                        "fill": "...", "fallback": "..."} } } } }
```

为什么不用原型 `201403-1.json` 的形态：它靠 `next` 串链，`A1→A2` 之后链就断了，
15 个节点里实际只跑 4 个。这里改成显式 `route`，让"问哪几个、按什么顺序"变成数据。

`must` 有两种语义，写错整棵树就废：
- `judge="all"` —— 必须全部说到的要点（数据层/输出层的硬条件）
- `judge="any"` —— 任一种说法都算过的接受池（算法层/状态层的多种做法）
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..prompts import loader as prompts

LAYER_KEYS: Tuple[str, ...] = (
    "layer1_data",
    "layer2_output",
    "layer3_algorithm",
    "layer4_state",
)
LAYER_NAMES = {
    "layer1_data": "数据",
    "layer2_output": "输出",
    "layer3_algorithm": "算法",
    "layer4_state": "状态",
}
MAX_NODES = 10
MAX_ROUTE = 3
MAX_ASK = 120
MAX_MUST = 5
MAX_FILL = 200
MAX_REF_CODE = 3000


def make_client(model: str = ""):
    """建模功能共用的客户端工厂（判定与生成同一套重试/记账口径）。"""
    from dataclasses import replace

    from ..llm.client import LlmClient

    client = LlmClient(verbose=False)
    name = str(model or "").strip()
    if name and name != client.config.model:
        client = LlmClient(config=replace(client.config, model=name), verbose=False)
    return client


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── 规整 + 校验 ──────────────────────────────────────────────────────────────
def _clean_list(value: Any, limit: int, max_len: int) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: List[str] = []
    for item in value[:limit]:
        text = str(item or "").strip()
        if not text:
            continue
        out.append(text[:max_len])
    return out


def normalize_tree(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """把模型输出修成规范形状；返回 (树, 处理过的问题清单)。

    只修**软问题**（多余节点、超长字段、judge 缺省、name 缺省）。
    硬问题（缺层、route 指向不存在的节点、ask/must/fill 全空）留给 validate 报错，
    因为那说明这一层根本没建起来，猜不出来。
    """
    issues: List[str] = []
    tree: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if tree.get("schema") != "v1":
        issues.append(f"schema 不是 v1（读到 {tree.get('schema')!r}），按 v1 处理")
        tree["schema"] = "v1"

    layers_in = tree.get("layers") if isinstance(tree.get("layers"), dict) else {}
    total = 0
    layers_out: Dict[str, Any] = {}
    for key in LAYER_KEYS:
        src = layers_in.get(key) if isinstance(layers_in.get(key), dict) else {}
        nodes_in = src.get("nodes") if isinstance(src.get("nodes"), dict) else {}
        nodes: Dict[str, Any] = {}
        for node_id, node in nodes_in.items():
            if not isinstance(node, dict):
                continue
            clean_id = str(node_id).strip()
            if not clean_id:
                continue
            judge = str(node.get("judge") or "all").strip().lower()
            if judge not in ("all", "any"):
                issues.append(f"{clean_id}: judge={judge!r} 非法，按 all 处理")
                judge = "all"
            entry: Dict[str, Any] = {
                "ask": str(node.get("ask") or "").strip()[:MAX_ASK],
                "must": _clean_list(node.get("must") or node.get("accept"), MAX_MUST, 80),
                "judge": judge,
                "fill": str(node.get("fill") or "").strip()[:MAX_FILL],
            }
            fallback = str(node.get("fallback") or "").strip()
            if fallback:
                entry["fallback"] = fallback[:MAX_ASK]
            nodes[clean_id] = entry
        route = [str(x).strip() for x in (src.get("route") or []) if str(x).strip()]
        route = list(dict.fromkeys(route))[:MAX_ROUTE]
        dropped = [nid for nid in nodes if nid not in route]
        if dropped:
            issues.append(f"{key}: 丢弃 route 之外的节点 {dropped}")
        layers_out[key] = {
            "name": str(src.get("name") or LAYER_NAMES[key]).strip(),
            "route": route,
            "nodes": {nid: nodes[nid] for nid in route if nid in nodes},
        }
        total += len(layers_out[key]["nodes"])

    if total > MAX_NODES:
        issues.append(f"节点总数 {total} 超过上限 {MAX_NODES}，只保留各层 route")
    tree["layers"] = layers_out
    for key in ("qid", "title", "model_summary"):
        tree[key] = str(tree.get(key) or "").strip()
    return tree, issues


def validate_tree(tree: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """硬条件校验：不过就不能入库，也不许学生用。"""
    errors: List[str] = []
    if not isinstance(tree, dict):
        return False, ["树不是对象"]
    if tree.get("schema") != "v1":
        errors.append("schema 必须是 v1")
    layers = tree.get("layers")
    if not isinstance(layers, dict):
        return False, ["缺少 layers"]
    for key in LAYER_KEYS:
        layer = layers.get(key)
        if not isinstance(layer, dict):
            errors.append(f"缺少 {key}")
            continue
        route = layer.get("route")
        nodes = layer.get("nodes")
        if not isinstance(route, list) or not route:
            errors.append(f"{key}: route 为空")
            continue
        if not isinstance(nodes, dict):
            errors.append(f"{key}: nodes 缺失")
            continue
        for node_id in route:
            node = nodes.get(node_id)
            if not isinstance(node, dict):
                errors.append(f"{key}: route 指向不存在的节点 {node_id}")
                continue
            if not node.get("ask"):
                errors.append(f"{node_id}: ask 为空")
            if not node.get("must"):
                errors.append(f"{node_id}: must 为空（判定标准不能缺）")
            if node.get("judge") not in ("all", "any"):
                errors.append(f"{node_id}: judge 必须是 all/any")
            if not node.get("fill"):
                errors.append(f"{node_id}: fill 为空（两次不过时没话可说）")
    return (not errors), errors


# ── 生成输入 ────────────────────────────────────────────────────────────────
def _guide_input(db: Any, problem: Any) -> str:
    pid = int(problem["id"])
    statement = str(problem["statement_md"] or "")[:6000]
    spec = str(problem["spec_json"] or "")
    try:
        spec = json.dumps(json.loads(spec), ensure_ascii=False)
    except (TypeError, ValueError):
        pass
    samples = db.query_all(
        "SELECT input_data, expected_output FROM test_cases"
        " WHERE problem_id=? AND layer='sample' ORDER BY ordinal LIMIT 3",
        (pid,),
    )
    ref = db.query_one(
        "SELECT lang, code FROM reference_solutions"
        " WHERE problem_id=? AND verified=1 AND role='reference'"
        " ORDER BY length(code) LIMIT 1",
        (pid,),
    )
    blocks = [
        "<题目>",
        f"标题：{problem['title']}",
        "题面（PDF 抽取原文，可能有排版噪声）：",
        statement,
        "",
        "样例：",
        *[
            f"输入：{str(row['input_data'] or '')[:400]}\n输出：{str(row['expected_output'] or '')[:400]}"
            for row in samples
        ],
        "",
        "约束：",
        spec[:2000] or "（未解析出结构化约束，以题面为准）",
    ]
    if ref:
        blocks += [
            "",
            f"已验证参考解（{ref['lang']}，仅供核对建模，不得泄露进 ask/must/fill）：",
            str(ref["code"] or "")[:MAX_REF_CODE],
        ]
    blocks.append("</题目>")
    return "\n".join(blocks)


# ── 对外 ────────────────────────────────────────────────────────────────────
def generate_guide(
    db: Any, problem_id: int, *, model: str = "", client: Any = None
) -> Dict[str, Any]:
    """生成一棵引导树，以 `draft` 落库（必须人工审过才能置 ready）。"""
    pid = int(problem_id)
    problem = db.query_one("SELECT * FROM problems WHERE id=?", (pid,))
    if not problem:
        return {"error": "题目不存在"}

    system_text = prompts.load(prompts.TUTOR_GUIDE)
    body = _guide_input(db, problem)
    client = client or make_client(model)
    try:
        from .prep_store import PrepStore

        client.recorder = PrepStore(db).record_llm_call
        result = client.chat(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": body},
            ],
            json_mode=True,
            max_tokens=8192,
            temperature=0.2,
            tag="tutor_guide",
            stage="tutor",
            problem_id=pid,
            prompt_hash=hashlib.sha256(system_text.encode("utf-8")).hexdigest()[:16],
        )
    except Exception as exc:  # noqa: BLE001 - 失败要说人话，不能抛给 HTTP 层成 500 堆栈
        return {"error": f"生成失败：{str(exc)[:300]}"}

    raw = result.json_obj
    if not isinstance(raw, dict):
        return {"error": "模型没有返回 JSON 对象"}
    tree, issues = normalize_tree(raw)
    ok, errors = validate_tree(tree)
    if not ok:
        return {"error": "引导树不合规：" + "；".join(errors[:6]), "issues": issues}

    version = int(
        db.query_scalar(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM problem_guides WHERE problem_id=?",
            (pid,),
            1,
        )
    )
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO problem_guides(problem_id, version, tree_json, status, source,"
            " model, note, created_at, updated_at) VALUES(?, ?, ?, 'draft', 'llm', ?, ?, ?, ?)",
            (pid, version, json.dumps(tree, ensure_ascii=False), client.config.model, None, now, now),
        )
    saved = db.query_one(
        "SELECT id FROM problem_guides WHERE problem_id=? AND version=?", (pid, version)
    )
    return {
        "ok": True,
        "guide_id": int(saved["id"]) if saved else 0,
        "version": version,
        "status": "draft",
        "tree": tree,
        "issues": issues,
        "model": client.config.model,
    }


def save_guide(
    db: Any, problem_id: int, tree: Any, *, guide_id: int = 0, make_ready: bool = False
) -> Dict[str, Any]:
    """人工改完保存。`make_ready=True` 时把同题其它 ready 树退役（唯一索引兜底）。"""
    pid = int(problem_id)
    clean, issues = normalize_tree(tree)
    ok, errors = validate_tree(clean)
    if not ok:
        return {"error": "引导树不合规：" + "；".join(errors[:6]), "issues": issues}

    row = None
    if guide_id:
        row = db.query_one("SELECT * FROM problem_guides WHERE id=? AND problem_id=?", (int(guide_id), pid))
    if row is None:
        row = db.query_one(
            "SELECT * FROM problem_guides WHERE problem_id=? ORDER BY version DESC LIMIT 1", (pid,)
        )
    if row is None:
        return {"error": "这题还没有引导树，先生成"}

    status = "ready" if make_ready else str(row["status"] or "draft")
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE problem_guides SET tree_json=?, status=?, source='manual', updated_at=?"
            " WHERE id=?",
            (json.dumps(clean, ensure_ascii=False), status, now, int(row["id"])),
        )
        if status == "ready":
            conn.execute(
                "UPDATE problem_guides SET status='retired', updated_at=?"
                " WHERE problem_id=? AND id<>? AND status='ready'",
                (now, pid, int(row["id"])),
            )
    return {"ok": True, "guide_id": int(row["id"]), "status": status, "tree": clean, "issues": issues}


def guide_view(db: Any, problem_id: int, *, status: Optional[str] = None) -> Dict[str, Any]:
    """读一棵树（默认取最新版）。前端审阅/编辑用。"""
    pid = int(problem_id)
    sql = "SELECT * FROM problem_guides WHERE problem_id=?"
    params: List[Any] = [pid]
    if status:
        sql += " AND status=?"
        params.append(status)
    row = db.query_one(sql + " ORDER BY version DESC LIMIT 1", tuple(params))
    if row is None:
        return {"guide": None}
    try:
        tree = json.loads(row["tree_json"])
    except (TypeError, ValueError):
        return {"error": "引导树存档损坏（JSON 解析失败）"}
    return {
        "guide": {
            "id": int(row["id"]),
            "problem_id": pid,
            "version": int(row["version"]),
            "status": str(row["status"]),
            "source": str(row["source"]),
            "model": str(row["model"] or ""),
            "updated_at": str(row["updated_at"]),
            "tree": tree,
        }
    }


def active_guide(db: Any, problem_id: int) -> Optional[Dict[str, Any]]:
    """学生可用的那棵（status='ready'）。没有就返回 None —— 不允许拿 draft 去教人。"""
    payload = guide_view(db, problem_id, status="ready")
    return payload.get("guide")
