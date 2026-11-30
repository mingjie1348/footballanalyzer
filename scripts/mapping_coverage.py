#!/usr/bin/env python3
"""映射覆盖率统计（可重复运行，用于前后对比）。

统计口径与主流程一致：竞彩可购买比赛 -> 联赛定位 -> 双方球队能否落到
数据源球队 ID。默认只读本地快照（不联网、不消耗额度）；加 --network 时
才允许请求当前竞彩赛程并对缺失项发起数据源请求。

用法：
    python scripts/mapping_coverage.py
    python scripts/mapping_coverage.py --network
    python scripts/mapping_coverage.py --json reports/mapping_baseline.json
"""
import argparse
import hashlib
import json
import sys
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from football_analyzer.config import (  # noqa: E402
    API_FOOTBALL_BASE, FOOTBALL_DATA_BASE, REAL_STATS_CACHE_DIR,
    REAL_STATS_LEARNED_ALIAS_FILE, REAL_STATS_TEAM_ALIAS_FILE,
)
from football_analyzer.data_fetchers.real_stats import _api_season  # noqa: E402
from football_analyzer.data_fetchers.sporttery import SportteryFetcher  # noqa: E402
from football_analyzer.data_fetchers.team_mapping import TeamMapper  # noqa: E402
from football_analyzer.snapshots import load_records  # noqa: E402

CACHE_ROOT = PROJECT_ROOT / REAL_STATS_CACHE_DIR


def log(msg):
    print(msg, flush=True)


def cache_path(provider: str, kind: str, url: str) -> Path:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return CACHE_ROOT / provider / kind / f"{digest}.json"


def read_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def build_url(base: str, path: str, params: Dict) -> str:
    url = f"{base}{path}"
    return f"{url}?{urllib.parse.urlencode(params)}" if params else url


class CachedResolver:
    """只读缓存的 ID 解析；缓存缺失即为「未能确认」"""

    def __init__(self, mapper: TeamMapper):
        self.mapper = mapper
        self._fd: Dict[str, Optional[List[Tuple[str, object]]]] = {}

    def _fd_names(self, code: str):
        if code not in self._fd:
            payload = read_json(cache_path(
                "football_data", "team_index",
                build_url(FOOTBALL_DATA_BASE, f"/competitions/{code}/teams", {})))
            names = None
            if isinstance(payload, dict) and isinstance(payload.get("teams"), list):
                teams = payload["teams"]
                names = [(t.get("name", ""), t.get("id")) for t in teams]
                names += [(t.get("shortName", ""), t.get("id")) for t in teams]
            self._fd[code] = names
        return self._fd[code]

    def _api_id(self, aliases: List[str], meta: dict, match_date: str):
        league_id = int(meta["api_football"])
        season = _api_season(match_date, meta)
        if not season:
            return None
        for alias in aliases:
            params = {"search": alias, "league": league_id, "season": season}
            payload = read_json(cache_path(
                "api_football", "team_search",
                build_url(API_FOOTBALL_BASE, "/teams", params)))
            if not isinstance(payload, dict):
                continue
            candidates = []
            for item in payload.get("response") or []:
                team = (item or {}).get("team") or {}
                league = (item or {}).get("league") or {}
                try:
                    valid = int(league.get("id")) == league_id and int(league.get("season")) == season
                except (TypeError, ValueError):
                    valid = False
                if valid and team.get("name") and team.get("id"):
                    candidates.append((team["name"], team["id"]))
            hit = self.mapper.match_payload_team(aliases, candidates)
            if hit:
                return int(hit)
        return None

    def resolve_id(self, meta: dict, league: str, team_cn: str,
                   match_date: str = "") -> Tuple[Optional[int], str]:
        """返回 (球队ID, 失败分类)"""
        if not meta:
            return None, "联赛未收录"
        alias = self.mapper.resolve(league, team_cn)
        if not alias:
            return None, "缺别名"
        code = meta.get("football_data")
        if code:
            names = self._fd_names(code)
            if names is None:
                return None, "索引未缓存"
            hit = self.mapper.match_payload_team(alias["aliases"], names)
            return (int(hit), "") if hit else (None, "数据源索引无此队")
        if not meta.get("api_football"):
            return None, "联赛无数据源"
        hit = self._api_id(alias["aliases"], meta, match_date)
        return (int(hit), "") if hit else (None, "需 API-Football（缓存无记录）")


def fetch_matches(network=False, snapshot_dir=None):
    if network:
        fetcher = SportteryFetcher()
        return fetcher.filter_purchasable_matches(fetcher.fetch_matches())
    matches = []
    seen = set()
    for record in load_records(snapshot_dir):
        identity = record.get("fixture_id") or tuple(
            record.get(key) for key in ("match_date", "match_num", "league",
                                        "home_team", "away_team"))
        if identity in seen:
            continue
        if not all(record.get(key) for key in
                   ("match_date", "match_num", "league", "home_team", "away_team")):
            continue
        seen.add(identity)
        matches.append(SimpleNamespace(
            match_num=record["match_num"], match_id=record.get("match_id", ""),
            league=record["league"], match_date=record["match_date"],
            match_time=record.get("match_time", ""),
            home_team=record["home_team"], away_team=record["away_team"],
        ))
    return matches


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="映射覆盖率统计")
    parser.add_argument("--network", action="store_true",
                        help="允许请求当前竞彩赛程及缓存缺失项（消耗 API 额度）")
    parser.add_argument("--snapshot-dir", help="离线模式读取的快照目录")
    parser.add_argument("--json", help="把明细写入 JSON 文件")
    args = parser.parse_args(argv)

    matches = fetch_matches(args.network, args.snapshot_dir)
    if not matches:
        log("[ERROR] 未获取到可购买比赛" if args.network else "[ERROR] 本地快照没有可用比赛")
        return 2

    mapper = TeamMapper(str(PROJECT_ROOT / REAL_STATS_TEAM_ALIAS_FILE),
                        str(PROJECT_ROOT / REAL_STATS_LEARNED_ALIAS_FILE))
    cached = CachedResolver(mapper)

    live = None
    if args.network:
        from football_analyzer.data_fetchers.real_stats import RealStatsFetcher
        live = RealStatsFetcher()
        if not live.available:
            log("[WARN] 未配置 Key，--network 退化为只读缓存")
            live = None

    rows = []
    for match in matches:
        meta = mapper.league_meta(match.league)
        if meta:
            provider = "football_data" if meta.get("football_data") else "api_football"
        else:
            provider = ""
        sides = []
        for side, team in (("主", match.home_team), ("客", match.away_team)):
            if live and provider:
                team_id = None
                reason = ""
                try:
                    resolved = live._resolve_team(meta, match.league, team, provider,
                                                  match.match_date)
                    team_id = resolved["id"] if resolved else None
                except Exception as exc:  # noqa: BLE001 统计脚本不因单场失败中断
                    reason = f"请求失败:{type(exc).__name__}"
                if team_id is None and not reason:
                    if not mapper.resolve(match.league, team):
                        reason = "缺别名"
                    elif provider == "football_data" and meta.get("football_data") in live._denied_competitions:
                        reason = "套餐不含联赛"
                    else:
                        reason = "数据源索引无此队"
            else:
                team_id, reason = cached.resolve_id(meta, match.league, team,
                                                    match.match_date)
            sides.append({"side": side, "team": team, "id": team_id, "reason": reason})
        mapped = all(item["id"] for item in sides)
        rows.append({
            "match_num": match.match_num,
            "league": match.league,
            "match_date": match.match_date,
            "match_time": match.match_time,
            "provider": provider,
            "league_known": bool(meta),
            "mapped": mapped,
            "sides": sides,
        })

    total = len(rows)
    mapped = sum(1 for row in rows if row["mapped"])
    log("")
    log("=== 映射覆盖率统计 ===")
    log(f"比赛总数: {total}    双方均映射: {mapped}    覆盖率: {mapped / total:.1%}"
        + ("    (模式: 只读缓存)" if live is None else "    (模式: 允许网络)"))

    by_league: Dict[str, List[dict]] = {}
    for row in rows:
        by_league.setdefault(row["league"], []).append(row)
    log("")
    log("按联赛:")
    for league, items in sorted(by_league.items(), key=lambda kv: -len(kv[1])):
        ok = sum(1 for item in items if item["mapped"])
        log(f"  {league}: {ok}/{len(items)} 场")
        if not items[0]["league_known"]:
            log("    原因: 联赛未收录（无数据源映射）")
        elif not items[0]["provider"]:
            log("    原因: 联赛无可用数据源")

    failures = [row for row in rows if not row["mapped"]]
    log("")
    log(f"未映射明细（{len(failures)} 场）:")
    if failures:
        log("  场次编号 | 联赛 | 球队 | 侧 | 分类")
        for row in failures:
            for item in row["sides"]:
                if item["id"]:
                    continue
                log(f"  {row['match_num']} | {row['league']} | {item['team']} | "
                    f"{item['side']} | {item['reason']}")
    else:
        log("  无")

    if args.json:
        payload = {
            "total": total, "mapped": mapped,
            "coverage": round(mapped / total, 4) if total else 0.0,
            "mode": "network" if live else "cache",
            "rows": rows,
        }
        path = Path(args.json)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        log(f"[OK] 明细已写入 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
