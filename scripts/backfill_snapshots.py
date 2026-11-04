#!/usr/bin/env python3
"""把历史报告 HTML 回填到结构化快照库（幂等）。

用法示例：
    python scripts/backfill_snapshots.py
    python scripts/backfill_snapshots.py --snapshot-dir snapshots
    python scripts/backfill_snapshots.py reports/竞彩策略分析_20261031_141046.html --dry-run
"""
import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from football_analyzer.models import Match  # noqa: F401,E402
from football_analyzer.analyzers.match_analyzer import MatchAnalyzer  # noqa: E402
from football_analyzer.snapshots import (  # noqa: E402
    append_records, record_from_match,
)
from football_analyzer.config import REPORT_DIR  # noqa: E402
from report_parser import parse_report  # noqa: E402


def collect_paths(raw_paths):
    if raw_paths:
        paths = []
        for raw in raw_paths:
            path = Path(raw)
            if path.is_dir():
                paths.extend(sorted(path.glob("*.html")))
            elif path.is_file():
                paths.append(path)
            else:
                print(f"[WARN] 路径不存在，已忽略: {raw}", file=sys.stderr)
        return paths
    # 报告默认输出到 reports/；兼容旧版留在项目根目录的报告
    paths = sorted((PROJECT_ROOT / REPORT_DIR).glob("竞彩策略分析_*.html"))
    if not paths:
        paths = sorted(PROJECT_ROOT.glob("竞彩策略分析_*.html"))
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description="回填历史报告到结构化快照库（重复执行不重复写入）")
    parser.add_argument("paths", nargs="*",
                        help=f"报告 HTML 文件或目录；默认 {REPORT_DIR}/ 下 竞彩策略分析_*.html（无则回退项目根目录）")
    parser.add_argument("--snapshot-dir", help="快照库目录；默认使用 config.SNAPSHOT_DIR")
    parser.add_argument("--dry-run", action="store_true", help="只解析不写入")
    args = parser.parse_args()

    paths = collect_paths(args.paths)
    if not paths:
        print("[ERROR] 未找到任何报告 HTML", file=sys.stderr)
        return 2

    analyzer = MatchAnalyzer()
    total_written = total_skipped = total_rows = 0

    print("## 回填结果")
    print("| 报告文件 | 原始生成时间 | 比赛日行数 | 可交叉校验 | 本次写入 | 跳过重复 | 说明 |")
    print("|---|---|---|---|---|---|---|")
    for path in paths:
        snapshot = parse_report(path, analyzer)
        run_time = snapshot.run_time or f"{snapshot.report_date}T00:00:00"
        records = [
            record_from_match(
                match, run_time, source="report_backfill",
                match_date_default=snapshot.report_date,
                source_detail="report_html", report_file=path.name,
                avoided=bool((match.analysis_details or {}).get("avoided_by_report")),
            )
            for match in snapshot.rows
        ]
        written = skipped = 0
        if not args.dry_run and records:
            try:
                written, skipped = append_records(records, args.snapshot_dir)
            except Exception as exc:
                print(f"| {path.name} | {run_time} | {len(records)} | {snapshot.cross_rows} | "
                      f"0 | 0 | 写入失败: {exc} |")
                continue
        total_written += written
        total_skipped += skipped
        total_rows += len(records)
        note = snapshot.note or "已回填"
        print(f"| {path.name} | {run_time or '—'} | {len(records)} | {snapshot.cross_rows} | "
              f"{written} | {skipped} | {note} |")

    print(f"\n合计：解析 {total_rows} 条，写入 {total_written} 条，跳过重复 {total_skipped} 条"
          + ("（dry-run 未写入）" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
