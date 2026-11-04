#!/usr/bin/env python3
"""强分歧阈值历史模拟（独立脚本，标准库）

默认读取结构化快照库（football_analyzer/snapshots.py 写入的 JSONL），
按比赛日聚类输出剔除比例；旧的报告 HTML 解析保留为兼容路径。

分歧度复用主包 MatchAnalyzer._market_cross_check，避免两套口径。
快照库不展示让球赔率，重建投注组合遇到“让球主胜/让球客胜”时用同方向
胜平负赔率作为 pick_odds 代理，仅用于判断各票腿数是否不足、是否降级。

用法示例：
    python scripts/divergence_threshold_sim.py
    python scripts/divergence_threshold_sim.py --from 2026-10-01 --to 2026-10-31 --days 10
    python scripts/divergence_threshold_sim.py --source html
"""
import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from football_analyzer.models import Match, EuroOdds  # noqa: E402
from football_analyzer.analyzers.strategy import StrategyGenerator  # noqa: E402
import football_analyzer.analyzers.strategy as strategy_mod  # noqa: E402
from football_analyzer.snapshots import load_records  # noqa: E402
from football_analyzer.config import (  # noqa: E402
    LEAGUE_STABILITY, DEFAULT_LEAGUE_STABILITY, STRONG_DIVERGENCE_AVOID,
    REPORT_DIR,
)
from report_parser import parse_report, direction_of  # noqa: E402


def record_to_match(record: Dict) -> Optional[Match]:
    jc_odds = record.get("jc_odds") or {}
    jc = {}
    try:
        jc = {key: float(jc_odds[key]) for key in ("h", "d", "a")}
    except (KeyError, TypeError, ValueError):
        jc = {}
    if jc and any(value <= 1.0 for value in jc.values()):
        return None

    euro = record.get("euro_odds") or {}
    try:
        external = EuroOdds(source=record.get("source_detail", "快照"),
                            home=float(euro["h"]), draw=float(euro["d"]),
                            away=float(euro["a"]))
    except (KeyError, TypeError, ValueError):
        external = None

    recommendation = record.get("recommendation", "")
    direction = direction_of(recommendation)

    # 让球票面优先使用快照里的让球赔率；旧快照无该字段时退回竞彩胜平负赔率
    hhad_raw = record.get("hhad_odds") or {}
    hhad = {}
    if isinstance(hhad_raw, dict) and all(key in hhad_raw for key in ("h", "d", "a")):
        try:
            hhad = {key: float(hhad_raw[key]) for key in ("h", "d", "a")}
        except (TypeError, ValueError):
            hhad = {}
        if "line" in hhad_raw:
            hhad["line"] = hhad_raw["line"]
    # 仅让球盘可选的比赛（无胜平负赔率）也要能回放
    if not jc and not hhad:
        return None
    pick_type = record.get("pick_type") or "had"
    if pick_type != "hhad" or not hhad:
        pick_type = "had"
    pick_odds = (hhad if pick_type == "hhad" else jc).get(direction, 0.0) if direction else 0.0

    details = {
        "league_stability": LEAGUE_STABILITY.get(
            record.get("league", ""), DEFAULT_LEAGUE_STABILITY),
        "pick_odds": pick_odds,
        "pick_type": pick_type,
        "market_divergence": None,
        # 快照去重依赖 run_time 排序（同一场多次快照取最新）
        "run_time": record.get("run_time", ""),
    }
    if record.get("divergence") is not None:
        details["market_divergence"] = {
            "divergence": float(record["divergence"]),
            "flag": record.get("flag", ""),
            "jc_probs": record.get("jc_probs"),
            "external_probs": record.get("euro_probs"),
        }
    return Match(
        match_id=record.get("match_num", ""),
        match_num=record.get("match_num", ""),
        league=record.get("league", ""),
        home_team=record.get("home_team", ""),
        away_team=record.get("away_team", ""),
        home_rank="", away_rank="",
        match_date=record.get("match_date", ""),
        match_time=record.get("match_time", ""),
        status="Selling", had_odds=jc, hhad_odds=hhad, external_odds=external,
        confidence=float(record.get("confidence") or 0),
        recommendation=recommendation,
        analysis_details=details,
    )


def load_snapshot_groups(args) -> Dict[str, List[Match]]:
    records = load_records(args.snapshot_dir, args.date_from, args.date_to)
    if not records:
        return {}
    selected = select_days(records, args.days)
    grouped: Dict[str, List[Match]] = defaultdict(list)
    for record in selected:
        match = record_to_match(record)
        if match:
            grouped[match.match_date or "未知"].append(match)
    if not args.no_dedupe:
        grouped = {day: keep_latest(items, snapshot_key)
                   for day, items in grouped.items()}
    return dict(grouped)


def load_html_groups(args) -> Dict[str, List[Match]]:
    from football_analyzer.analyzers.match_analyzer import MatchAnalyzer
    analyzer = MatchAnalyzer()
    paths = collect_html_paths(args.paths)
    grouped: Dict[str, List[Match]] = defaultdict(list)
    for path in paths:
        snapshot = parse_report(path, analyzer)
        for match in snapshot.rows:
            day = match.match_date or snapshot.report_date or "未知"
            if args.date_from and day < args.date_from:
                continue
            if args.date_to and day > args.date_to:
                continue
            match.match_date = day
            match.analysis_details["run_time"] = snapshot.run_time
            grouped[day].append(match)
    days = filtered_days(sorted(grouped), args.days)
    grouped = {day: grouped[day] for day in days}
    if not args.no_dedupe:
        grouped = {day: keep_latest(items, snapshot_key)
                   for day, items in grouped.items()}
    return grouped


def snapshot_key(match):
    return match.analysis_details.get("run_time", "")


def keep_latest(matches: List[Match], key_fn) -> List[Match]:
    latest: Dict[str, Match] = {}
    for match in matches:
        if key_fn is None:
            stamp = ""  # 快照记录已按 run_time 排序，后写入者覆盖前者
        else:
            stamp = key_fn(match)
        current = latest.get(match.match_num)
        if current is None or stamp >= getattr(current, "_stamp", ""):
            match._stamp = stamp
            latest[match.match_num] = match
    return list(latest.values())


def select_days(records: List[Dict], days: Optional[int]) -> List[Dict]:
    if not days:
        return records
    ordered = sorted({record.get("match_date", "") for record in records}, reverse=True)
    keep = set(ordered[:days])
    return [record for record in records if record.get("match_date", "") in keep]


def filtered_days(days: List[str], limit: Optional[int]) -> List[str]:
    if not limit:
        return days
    return days[-limit:]


def collect_html_paths(raw_paths: List[str]) -> List[Path]:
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


def build_thresholds(minimum: float, maximum: float, step: float) -> List[float]:
    values, current = [], minimum
    while current <= maximum + 1e-9:
        values.append(round(current, 4))
        current += step
    return values


def simulated(pool: List[Match], thresholds: List[float]) -> List[Dict]:
    cross = [m for m in pool if (m.analysis_details or {}).get("market_divergence")]
    results = []
    original_log = strategy_mod.log
    strategy_mod.log = lambda *args, **kwargs: None
    try:
        for threshold in thresholds:
            excluded = [
                m for m in cross
                if m.analysis_details["market_divergence"]["divergence"] >= threshold
            ]
            strategy_mod.EURO_ODDS_DIVERGENCE_STRONG = threshold
            strategy = StrategyGenerator(total_budget=100).generate_strategy(pool)
            results.append({
                "threshold": threshold,
                "cross": len(cross),
                "excluded": len(excluded),
                "ratio": len(excluded) / len(cross) if cross else 0.0,
                "legs": [len(ticket.legs) for ticket in strategy.tickets],
                # 降级 = 有票因可用场次不足其腿数而未生成；notes 里的重叠说明不算降级
                "degraded": any(not ticket.legs for ticket in strategy.tickets),
                "notes": strategy.notes,
                "excluded_list": [
                    f"{m.match_num} {m.home_team}vs{m.away_team} "
                    f"{m.analysis_details['market_divergence']['divergence']:.1%}"
                    for m in excluded
                ],
            })
    finally:
        strategy_mod.log = original_log
    return results


def md_table(rows: List[Dict]) -> str:
    lines = [
        "| 比赛日 | 阈值 | 可交叉校验 | 剔除 | 剔除比例 | 各票腿数(2/3/4/参考5) | 是否降级 |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        legs = "/".join(str(n) for n in row["legs"]) if row["legs"] else "—"
        lines.append(
            f"| {row['day']} | {row['threshold']:.3f} | {row['cross']} | "
            f"{row['excluded']} | {row['ratio'] * 100:.1f}% | {legs} | "
            f"{row['degraded'] if row['degraded'] is not None else '—'} |"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按比赛日模拟不同强分歧阈值下的剔除比例与投注降级情况",
        epilog="示例: python scripts/divergence_threshold_sim.py --from 2026-10-01 --days 10",
    )
    parser.add_argument("paths", nargs="*", help="--source html 时使用的报告文件/目录；快照模式忽略")
    parser.add_argument("--source", choices=("snapshots", "html"), default="snapshots",
                        help="数据源：默认快照库；html 为旧报告兼容路径")
    parser.add_argument("--snapshot-dir", help="快照库目录，默认 config.SNAPSHOT_DIR")
    parser.add_argument("--from", dest="date_from", help="起始比赛日 YYYY-MM-DD")
    parser.add_argument("--to", dest="date_to", help="结束比赛日 YYYY-MM-DD")
    parser.add_argument("--days", type=int, help="只取最近 N 个比赛日")
    parser.add_argument("--min", type=float, default=0.030, help="最小阈值，默认 0.030")
    parser.add_argument("--max", type=float, default=0.080, help="最大阈值，默认 0.080")
    parser.add_argument("--step", type=float, default=0.005, help="阈值步长，默认 0.005")
    parser.add_argument("--csv", help="导出 CSV 路径")
    parser.add_argument("--markdown", help="导出 Markdown 表路径")
    parser.add_argument("--no-dedupe", action="store_true", help="同场多次快照不去重")
    args = parser.parse_args()

    if args.step <= 0 or args.min > args.max:
        parser.error("阈值参数无效：要求 step>0 且 min<=max")

    groups = (load_html_groups(args) if args.source == "html"
              else load_snapshot_groups(args))
    if not groups:
        hint = ("快照库为空，可先运行 scripts/backfill_snapshots.py 回填历史报告，"
                "或加 --source html") if args.source == "snapshots" else \
               "指定目录/文件中没有可用报告"
        print(f"[ERROR] 没有可用数据：{hint}", file=sys.stderr)
        return 3

    days = sorted(groups)
    thresholds = build_thresholds(args.min, args.max, args.step)
    all_pool = [match for day in days for match in groups[day]]
    cross_total = sum(1 for m in all_pool
                      if (m.analysis_details or {}).get("market_divergence"))
    print(f"数据源：{'快照库' if args.source == 'snapshots' else '报告 HTML'}；"
          f"比赛日 {len(days)} 个（{days[0]} ~ {days[-1]}），"
          f"{'未去重' if args.no_dedupe else '去重后'} {len(all_pool)} 场，"
          f"可交叉校验 {cross_total} 场。\n")

    detail_rows = []
    for day in days:
        pool = groups[day]
        day_cross = sum(1 for m in pool
                        if (m.analysis_details or {}).get("market_divergence"))
        if day_cross == 0:
            print(f"[WARN] {day} 无可交叉校验场次，已跳过")
            continue
        for result in simulated(pool, thresholds):
            result["day"] = day
            detail_rows.append(result)
        print(f"[OK] {day}: {len(pool)} 场，可交叉校验 {day_cross} 场")

    if not detail_rows:
        print("[ERROR] 所有比赛日都没有可交叉校验场次", file=sys.stderr)
        return 4

    print("\n## 逐日剔除比例")
    print(md_table(detail_rows))

    pooled = simulated(all_pool, thresholds)
    print("\n## 总体剔除比例（跨比赛日汇总；票面按日组建，不跨日混串）")
    print("| 阈值 | 可交叉校验 | 剔除 | 剔除比例 |")
    print("|---|---|---|---|")
    for row in pooled:
        print(f"| {row['threshold']:.3f} | {row['cross']} | {row['excluded']} | "
              f"{row['ratio'] * 100:.1f}% |")

    print("\n## 被剔除场次（逐日）")
    for row in detail_rows:
        if row["excluded"]:
            print(f"{row['day']} @ {row['threshold']:.3f}："
                  f"{'；'.join(row['excluded_list'])}")
        if row["notes"]:
            print(f"  {row['day']} 提示: {'；'.join(row['notes'])}")

    if not STRONG_DIVERGENCE_AVOID:
        print("\n[WARN] config.STRONG_DIVERGENCE_AVOID=False，主流程不会实际剔除；"
              "本表仍按阈值模拟。")

    if args.markdown:
        Path(args.markdown).write_text(md_table(detail_rows) + "\n", encoding="utf-8")
        print(f"\n[OK] Markdown 表已写入: {args.markdown}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(["match_date", "threshold", "cross_matches", "excluded_matches",
                             "excluded_ratio", "ticket_legs", "degraded", "notes",
                             "excluded_list"])
            for row in detail_rows:
                writer.writerow([
                    row["day"], f"{row['threshold']:.3f}", row["cross"],
                    row["excluded"], f"{row['ratio']:.4f}",
                    "/".join(str(n) for n in row["legs"]),
                    "yes" if row["degraded"] else "no",
                    "；".join(row["notes"]), "；".join(row["excluded_list"]),
                ])
            for row in pooled:
                writer.writerow([
                    "总体", f"{row['threshold']:.3f}", row["cross"],
                    row["excluded"], f"{row['ratio']:.4f}", "", "", "", "",
                ])
        print(f"[OK] CSV 已写入: {args.csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
