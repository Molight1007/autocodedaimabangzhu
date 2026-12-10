"""存量修复：剥掉已入库题面样例块里「独立成行」的 PDF 行号。

2026-12-09 CSP 整卷经 ingest_pdf 入库的题，样例框行号（灰色小数字）独立成行
混在数据里。ingest 链路已修（build_sections → strip_sample_block_numbers），
本脚本把库里已有的题面/spec 样例/插图锚点一次修齐：

  * statement_md：块内行号行删除（判定规则见 app/sample_numbers.py）；
  * spec_json.samples：用清洗后的题面重新 parse_samples，只换 samples 键，
    checker_type / float_eps 等已有产物键一律不动；
  * problem_figures.after_line：按 line_map 重定位（after_text 文本锚点不变）。

用法：python -m autocode.tools.repair_sample_line_numbers [--dry-run]
幂等：剥不动的题（已经干净）原样跳过。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
DB_PATH = REPO_ROOT / "full" / "data" / "autocode.db"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="剥掉已入库题面样例块里的 PDF 行号")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    from ..app.ingest_csp import parse_samples
    from ..app.sample_numbers import strip_sample_block_numbers

    conn = sqlite3.connect(args.db.as_posix())
    conn.row_factory = sqlite3.Row
    fixed = 0
    try:
        rows = conn.execute(
            "SELECT id, title, statement_md, spec_json FROM problems ORDER BY id"
        ).fetchall()
        for row in rows:
            lines: List[str] = row["statement_md"].splitlines()
            cleaned, mapping = strip_sample_block_numbers(lines)
            if not mapping:
                print(f"[干净] #{row['id']} {row['title']}")
                continue
            removed = len(lines) - len(cleaned)
            samples, _ext, warns = parse_samples(cleaned)
            complete = [
                {"input": s.input_text, "output": s.output_text}
                for s in samples
                if s.input_text and s.output_text
            ]
            spec = json.loads(row["spec_json"] or "{}")
            old_samples = spec.get("samples") or []
            print(f"[修复] #{row['id']} {row['title']}：剥 {removed} 行行号，"
                  f"样例 {len(old_samples)}→{len(complete)} 组")
            for warn in warns[:3]:
                print(f"    !! {warn}")
            if args.dry_run:
                continue
            new_md = "\n".join(cleaned).strip() + "\n"
            spec["samples"] = complete
            with conn:
                conn.execute(
                    "UPDATE problems SET statement_md=?, spec_json=? WHERE id=?",
                    (new_md, json.dumps(spec, ensure_ascii=False), row["id"]),
                )
                for fig in conn.execute(
                    "SELECT id, after_line FROM problem_figures WHERE problem_id=?",
                    (row["id"],),
                ).fetchall():
                    old = int(fig["after_line"] or 0)
                    new = mapping.get(old, old)
                    if new != old:
                        conn.execute(
                            "UPDATE problem_figures SET after_line=? WHERE id=?",
                            (new, fig["id"]),
                        )
            fixed += 1
        print(f"\n完成：修复 {fixed} 道" + ("（dry-run 未写库）" if args.dry_run else ""))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
