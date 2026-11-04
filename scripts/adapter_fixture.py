"""适配器级 fixture 录制 / 回放工具。

- 录制：固定输入调用四类数据源适配器，由 infra HttpClient 把「真实网络响应」
  或「现有磁盘缓存」写成 tests/fixtures/adapter_responses/<source>/<kind>/<key>.json；
  不编造响应，不绕过解析层。
- 回放：同一组固定输入，从 fixture 目录读取响应，不联网；结束后打印每类请求的
  发起次数、缓存命中、负缓存命中、重试次数与最终状态。

示例：
  python scripts/adapter_fixture.py --record
  python scripts/adapter_fixture.py --replay
  python scripts/adapter_fixture.py --replay --assert-calls sporttery:matches=1
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from football_analyzer.data_fetchers.euro_odds import EuroOddsFetcher
from football_analyzer.data_fetchers.sporttery import SportteryFetcher
from football_analyzer.data_fetchers.weather import WeatherFetcher
from football_analyzer.infra import DEFAULT_STATS
from football_analyzer.models import Match
from football_analyzer.results import ResultsFetcher

DEFAULT_FIXTURE_DIR = PROJECT / "tests" / "fixtures" / "adapter_responses"
RESULT_WINDOW = ("2026-10-31", "2026-11-03")


def fixed_euro_match():
    return Match(
        match_id="adapter-fixture-001", match_num="001", league="英超",
        home_team="阿森纳", away_team="切尔西", home_rank="", away_rank="",
        match_date="2026-11-05", match_time="20:00:00", status="Selling",
        had_odds={"h": 2.05, "d": 3.45, "a": 3.30},
    )


def run_adapters(include_results: bool, results_cache_dir=None):
    print("[RUN] Open-Meteo 天气")
    WeatherFetcher().fetch_weather("London", datetime(2026, 11, 5, 20, 0))

    print("[RUN] 欧赔列表页")
    EuroOddsFetcher().fetch_for_matches([fixed_euro_match()])

    print("[RUN] 竞彩官方接口")
    SportteryFetcher().fetch_matches()

    if include_results:
        print("[RUN] football-data 赛果窗口")
        results = ResultsFetcher(cache_dir=results_cache_dir)
        if results.available:
            results._request_window(*RESULT_WINDOW)
        else:
            print("[SKIP] 未设置 FOOTBALL_DATA_TOKEN，跳过赛果窗口（回放同样需要该变量）")


def parse_assertions(items) -> dict:
    expected = {}
    for item in items or []:
        key, _, value = item.partition("=")
        expected[key] = int(value)
    return expected


def main():
    parser = argparse.ArgumentParser(description="适配器级 fixture 录制/回放")
    parser.add_argument("--record", action="store_true", help="录制真实响应/磁盘缓存")
    parser.add_argument("--replay", action="store_true", help="离线回放并打印计数")
    parser.add_argument("--fixture-dir", default=str(DEFAULT_FIXTURE_DIR))
    parser.add_argument("--no-results", action="store_true",
                        help="不调用 football-data 赛果窗口")
    parser.add_argument("--assert-calls", action="append", default=[],
                        metavar="SOURCE:KIND=N",
                        help="回放后断言某类请求的发起次数，可重复")
    parser.add_argument("--json-out", help="把本次请求计数写入 JSON，便于改前/改后 diff")
    args = parser.parse_args()
    if not (args.record or args.replay):
        parser.error("至少指定 --record 或 --replay")

    fixture_dir = str(Path(args.fixture_dir))
    if args.record:
        os.environ["FA_ADAPTER_RECORD_DIR"] = fixture_dir
        os.environ.pop("FA_ADAPTER_REPLAY_DIR", None)
    else:
        os.environ["FA_ADAPTER_REPLAY_DIR"] = fixture_dir
        os.environ.pop("FA_ADAPTER_RECORD_DIR", None)

    DEFAULT_STATS.reset()
    results_cache_dir = None
    if args.replay:
        # 回放必须绕开现场磁盘缓存，否则缓存命中会掩盖「回放命中」计数
        import tempfile
        results_cache_dir = tempfile.mkdtemp(prefix="fa_adapter_replay_")
    run_adapters(include_results=not args.no_results,
                 results_cache_dir=results_cache_dir)

    snapshot = DEFAULT_STATS.snapshot()
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n[请求计数]")
    for key in sorted(snapshot):
        row = snapshot[key]
        print(f"  {key:<28} 发起={row['calls']} 缓存命中={row['cache_hits']} "
              f"负缓存={row['negative_hits']} 重试={row['retries']} "
              f"回放命中={row['replay_hits']} 状态={row['statuses']}")

    expected = parse_assertions(args.assert_calls)
    failures = []
    for key, want in expected.items():
        got = snapshot.get(key, {}).get("calls", 0)
        if got != want:
            failures.append(f"{key}: 期望 calls={want}，实际 {got}")
    if failures:
        print("\n[FAIL] " + "; ".join(failures))
        return 1
    if expected:
        print("\n[PASS] 请求计数断言全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
