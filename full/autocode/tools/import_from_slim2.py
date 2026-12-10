"""精简版（slim2）数据一次性迁入完整版。

用法：
    python -m autocode.tools.import_from_slim2 --slim-db <slim2.db 路径> [--dry-run]

口径（2026-12-09 与两边 schema 对齐后定死）：
  * problems：spec_json={"samples":[{input,output}...], "checker_type", "float_eps"}；
    judge_type 映射 token/exact→exact、line→line、float→float（special/interactive 退 exact 并告警）；
    status 映射 ready→prepared，其余→draft；source='精简版迁移'，source_id='slim2:<旧id>'
    （ux_src 唯一索引兜底，重跑自动跳过已迁入的题）。
  * test_cases：只迁当前 dataset_version 且 status='active' 的用例；
    layer 映射 typical→exhaustive、trap→adversarial，其余同名；
    trust 映射 dual_run→(dual_impl, cross_verified)、sample→(sample, oracle)、
    cross_verified→(oracle, cross_verified)、reference_only→(reference, reference_only)、
    unreviewed/partial→(oracle, reference_only)；source 映射 generated→generated、sample→user。
  * problem_figures：PNG 从 slim data/assets 复制到 full data/assets/problem_<新id>/，
    path 改写为 /assets/problem_<新id>/fig_N.png，kind='bitmap'；
    after_text 取题面第 after_line 行原文（行号漂移时的定位退路）。
  * submissions / adversarial_cases：完整版无对应表；当前 slim 数据 0 条对抗用例，
    错解本身不迁（提示里报出来）。
  * banks：完整版无题库概念；slim 题全在默认题库，第二库 'ccf33' 无题，不迁。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[3]
FULL_DB = REPO_ROOT / "full" / "data" / "autocode.db"
FULL_ASSETS = REPO_ROOT / "full" / "data" / "assets"

CHECKER_MAP = {"token": "exact", "exact": "exact", "line": "line", "float": "float"}
LAYER_MAP = {"sample": "sample", "boundary": "boundary", "typical": "exhaustive", "stress": "stress", "trap": "adversarial"}
TRUTH_MAP = {
    "dual_run": ("dual_impl", "cross_verified"),
    "sample": ("sample", "oracle"),
    "cross_verified": ("oracle", "cross_verified"),
    "reference_only": ("reference", "reference_only"),
    "unreviewed": ("oracle", "reference_only"),
    "partial": ("oracle", "reference_only"),
}
SOURCE_MAP = {"generated": "generated", "sample": "user"}


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.as_posix())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _map_judge(judge_type: str) -> Tuple[str, Optional[str]]:
    jt = (judge_type or "token").strip().lower()
    if jt in CHECKER_MAP:
        return CHECKER_MAP[jt], None
    return "exact", f"slim judge_type={jt!r} 完整版不支持，退 exact"


def import_problem_row(slim: sqlite3.Connection, full: sqlite3.Connection,
                       prob: sqlite3.Row, assets_src: Path, dry: bool) -> Dict[str, Any]:
    pid_old = prob["id"]
    report: Dict[str, Any] = {"old_id": pid_old, "title": prob["title"], "notes": []}

    exists = None
    if full is not None:
        exists = full.execute(
            "SELECT id FROM problems WHERE source='精简版迁移' AND source_id=?",
            (f"slim2:{pid_old}",),
        ).fetchone()
    if exists:
        report["skipped"] = f"已迁入过（full id={exists['id']}）"
        return report

    checker, warn = _map_judge(prob["judge_type"])
    if warn:
        report["notes"].append(warn)
    samples = [
        {"input": s.get("input", ""), "output": s.get("output", "")}
        for s in json.loads(prob["samples_json"] or "[]")
    ]
    spec = {"samples": samples, "checker_type": checker}
    tolerance = (prob["tolerance"] or "").strip()
    if checker == "float":
        try:
            spec["float_eps"] = float(tolerance) if tolerance else 1e-6
        except ValueError:
            spec["float_eps"] = 1e-6
    status = "prepared" if prob["status"] == "ready" else "draft"
    statement = prob["statement_md"]

    if dry:
        report["would_insert"] = {"status": status, "samples": len(samples), "checker": checker}
        return report

    cur = full.execute(
        "INSERT INTO problems(title, source, source_id, statement_md, spec_json,"
        " lang_available, status, created_at, updated_at)"
        " VALUES(?, '精简版迁移', ?, ?, ?, ?, ?, ?, ?)",
        (
            prob["title"], f"slim2:{pid_old}", statement,
            json.dumps(spec, ensure_ascii=False),
            json.dumps(["cpp", "c", "python"]), status,
            prob["created_at"], prob["updated_at"],
        ),
    )
    pid_new = cur.lastrowid

    # ── 测试数据 ────────────────────────────────────────────────
    version = prob["dataset_version"]
    n_cases = 0
    if version:
        for case in slim.execute(
            "SELECT * FROM test_cases WHERE problem_id=? AND version=? AND status='active'"
            " ORDER BY ordinal, id",
            (pid_old, version),
        ):
            layer = LAYER_MAP.get(case["layer"])
            if layer is None:
                report["notes"].append(f"用例 {case['id']} 未知层 {case['layer']!r}，跳过")
                continue
            truth, trust = TRUTH_MAP.get(case["trust"] or "unreviewed", ("oracle", "reference_only"))
            full.execute(
                "INSERT INTO test_cases(problem_id, layer, ordinal, input_data, input_hash,"
                " expected_output, source_of_truth, trust_level, size_class, source)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    pid_new, layer, case["ordinal"], case["input_data"], case["input_hash"],
                    case["expected_output"], truth, trust, case["size_class"] or None,
                    SOURCE_MAP.get(case["source"] or "generated", "generated"),
                ),
            )
            n_cases += 1

    # ── 插图 ───────────────────────────────────────────────────
    n_figs = 0
    src_dir = assets_src / f"problem_{pid_old}"
    for fig in slim.execute(
        "SELECT * FROM problem_figures WHERE problem_id=? ORDER BY ordinal, id", (pid_old,)
    ):
        src_file = src_dir / f"{fig['label']}.png"
        if not src_file.is_file():
            report["notes"].append(f"插图 {fig['label']} 文件缺失，跳过")
            continue
        dst_dir = FULL_ASSETS / f"problem_{pid_new}"
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_dir / f"{fig['label']}.png")
        lines = statement.splitlines()
        after_line = int(fig["after_line"] or 0)
        after_text = lines[after_line - 1] if 1 <= after_line <= len(lines) else ""
        full.execute(
            "INSERT INTO problem_figures(problem_id, label, page, bbox_json, path, kind,"
            " width, height, after_line, after_text, ordinal, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid_new, fig["label"], fig["page"], fig["bbox_json"] or "[]",
                f"/assets/problem_{pid_new}/{fig['label']}.png", "bitmap",
                fig["width"] or 0, fig["height"] or 0,
                after_line, after_text, fig["ordinal"], fig["created_at"],
            ),
        )
        n_figs += 1

    report["inserted"] = {
        "full_id": pid_new, "status": status, "samples": len(samples),
        "cases": n_cases, "figures": n_figs,
    }
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="把精简版 slim2 数据迁入完整版")
    ap.add_argument("--slim-db", type=Path,
                    default=REPO_ROOT / "slim" / "data" / "slim2.db")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    slim = _open_ro(args.slim_db)
    slim_assets = args.slim_db.parent / "assets"

    subs = slim.execute("SELECT problem_id, lang, status FROM submissions").fetchall()
    adv_n = slim.execute("SELECT COUNT(*) FROM adversarial_cases").fetchone()[0]

    if args.dry_run:
        full = None
        problems = slim.execute("SELECT * FROM problems ORDER BY id").fetchall()
        for prob in problems:
            r = import_problem_row(slim, None, prob, slim_assets, dry=True)
            print(r["title"], "->", r.get("would_insert") or r.get("skipped"), r["notes"])
        print(f"\n[dry-run] 错解 {len(subs)} 条、对抗用例 {adv_n} 条（均不迁，完整版无对应表）")
        return 0

    full = _open_rw(FULL_DB)
    print(f"目标库：{FULL_DB}")
    imported = 0
    try:
        with full:
            for prob in slim.execute("SELECT * FROM problems ORDER BY id").fetchall():
                r = import_problem_row(slim, full, prob, slim_assets, dry=False)
                if "inserted" in r:
                    imported += 1
                    print(f"[迁入] {r['title']} -> full id={r['inserted']['full_id']}"
                          f" {r['inserted']}")
                else:
                    print(f"[跳过] {r['title']}: {r.get('skipped')}")
                for note in r["notes"]:
                    print(f"  !! {note}")
        print(f"\n完成：迁入 {imported} 道题；"
              f"错解 {len(subs)} 条、对抗用例 {adv_n} 条未迁（完整版无对应表）")
    finally:
        full.close()
        slim.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
