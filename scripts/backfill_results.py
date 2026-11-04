#!/usr/bin/env python3
"""赛果回填脚本（只读公开免费赛果源，取不到就留空并记录原因）。

用法示例：
    python scripts/backfill_results.py
    python scripts/backfill_results.py --dry-run
    python scripts/backfill_results.py --date-from 2026-10-31 --date-to 2026-11-03
    python scripts/backfill_results.py --force

Key 只从环境变量 FOOTBALL_DATA_TOKEN 读取，不写死、不落盘。
未配置 Key 时脚本不会修改任何快照（避免留下无意义的失败原因）。
"""
import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from football_analyzer.results import (  # noqa: E402
    ResultsFetcher, REASON_TEXT, backfill_directory, summarize,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="从 football-data.org 回填快照赛果")
    parser.add_argument("--snapshot-dir", help="快照库目录；默认使用 config.SNAPSHOT_DIR")
    parser.add_argument("--date-from", help="只回填该比赛日及之后的记录（YYYY-MM-DD）")
    parser.add_argument("--date-to", help="只回填该比赛日及之前的记录（YYYY-MM-DD）")
    parser.add_argument("--dry-run", action="store_true", help="只查询与统计，不写入")
    parser.add_argument("--force", action="store_true", help="已回填的记录也重新查询")
    parser.add_argument("--max-dates", type=int, help="单次最多查询的比赛日数")
    args = parser.parse_args()

    fetcher = ResultsFetcher()
    if not fetcher.available:
        print("[INFO] 未配置 FOOTBALL_DATA_TOKEN，未做任何回填（不写空结果、不推断赛果）")
        return 0

    stats = backfill_directory(
        snapshot_dir=args.snapshot_dir,
        date_from=args.date_from,
        date_to=args.date_to,
        dry_run=args.dry_run,
        force=args.force,
        max_dates=args.max_dates,
        fetcher=fetcher,
    )
    print("## 赛果回填结果")
    for line in summarize(stats):
        print(f"- {line}")

    reasons = stats.get("reasons") or {}
    if reasons:
        print("\n### 失败原因说明")
        for key, count in sorted(reasons.items(), key=lambda item: item[1], reverse=True):
            print(f"- {REASON_TEXT.get(key, key)}（{key}）：{count} 条记录")
    print(f"\n写入文件 {stats.get('written_files', 0)} 个"
          + ("（dry-run 未写入）" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
