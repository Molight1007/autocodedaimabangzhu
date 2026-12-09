"""各层数据预览的取样逻辑（从 `api.py` 拆出，R4 行数门禁）。

`rows_fn` 由调用方传入（`api._rows`），本模块不直接持有数据库门面，
避免与 `api.py` 互相 import。
"""

from __future__ import annotations

from typing import Any, Dict, List

USER_LAYER = "user"


def layer_previews(pid: int, rows_fn: Any) -> Dict[str, List[Dict[str, Any]]]:
    """各层取样预览：每层按档位均衡取，避免只看到某一档的数据。

    layer 的真实取值是 sample/boundary/exhaustive/stress/adversarial/user；
    edge/tiny/small/mid/max 是 size_class（档位），不是 layer。历史 bug 把两者混用，
    导致预览只命中 sample+stress 两层、每层 2 条 → UI 上永远只看到 3 条数据。
    """
    previews: Dict[str, List[Dict[str, Any]]] = {}
    for layer in ("sample", "boundary", "exhaustive", "stress", "adversarial", USER_LAYER):
        rows = rows_fn(
            "SELECT input_data, expected_output, size_class, trust_level FROM test_cases"
            " WHERE problem_id=? AND layer=? ORDER BY ordinal LIMIT 60",
            (pid, layer),
        )
        picked: List[Any] = []
        per_size: Dict[str, int] = {}
        for r in rows:
            size = str(r["size_class"] or "")
            if per_size.get(size, 0) >= 2:
                continue
            per_size[size] = per_size.get(size, 0) + 1
            picked.append(r)
            if len(picked) >= 8:
                break
        if picked:
            previews[layer] = [
                {
                    "input": r["input_data"][:1200],
                    "output": (r["expected_output"] or "")[:600],
                    "size": r["size_class"],
                    "trust": r["trust_level"],
                }
                for r in picked
            ]
    return previews


