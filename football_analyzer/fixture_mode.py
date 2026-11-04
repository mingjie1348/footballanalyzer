"""离线 fixture 模式：用真实快照导出的轮次数据跑完整分析，不联网、不需要 Key。

fixture 只包含竞彩接口同结构的真实赔率字段（由 scripts/make_round_fixture.py
从 snapshots/*.jsonl 导出）。真实球队数据/天气在离线模式下明确停用，
分析层按缺失维度自动重归一化，不填充默认值。
"""
import json
import re
from pathlib import Path
from typing import Dict, List, Tuple

from .models import EuroOdds, H2HRecord, Match, TeamStats
from .data_fetchers.sporttery import SportteryFetcher

UNKNOWN_RANK = 99


def _rank_from_text(text: str) -> int:
    matched = re.search(r"(\d+)", str(text or ""))
    if not matched:
        return UNKNOWN_RANK
    value = int(matched.group(1))
    return value if value > 0 else UNKNOWN_RANK


class OfflineTeamStatsFetcher:
    """离线球队数据：只保留比赛自带排名，不请求、不推断。"""

    def plan(self, matches) -> None:
        return None

    def get_team_stats(self, match: Match, is_home: bool = True) -> TeamStats:
        team_name = match.home_team if is_home else match.away_team
        rank_text = match.home_rank if is_home else match.away_rank
        return TeamStats(
            team_name=team_name,
            league=match.league,
            rank=_rank_from_text(rank_text),
            recent_form=[],
            home_record={},
            away_record={},
        )

    def get_h2h_record(self, match: Match) -> H2HRecord:
        return H2HRecord(home_team=match.home_team, away_team=match.away_team,
                         total_matches=0)

    def transport_for(self, match: Match) -> str:
        return ""

    def no_source_reason(self, match: Match) -> str:
        return "fixture 模式：真实球队数据已停用"

    def summary_lines(self) -> List[str]:
        return ["fixture 模式：真实球队数据/天气已停用（不联网、不伪造）"]


class OfflineWeatherFetcher:
    """离线天气：一律返回 None，分析层跳过天气维度。"""

    def fetch_for_match(self, match: Match):
        return None


def _resolve_fixture_dir(fixture_dir) -> Path:
    path = Path(fixture_dir)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[1] / path
    return path


def load_round_fixture(fixture_dir) -> Tuple[List[Match], Dict[str, str]]:
    """读取 round.json，返回 (比赛列表, 场次->外部来源说明)。

    解析复用 SportteryFetcher._parse_match，保证 fixture 与线上接口同一条解析路径。
    """
    root = _resolve_fixture_dir(fixture_dir)
    path = root / "round.json"
    if not path.exists():
        raise FileNotFoundError(f"fixture 文件不存在: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    items = payload.get("matches") or []
    if not isinstance(items, list) or not items:
        raise ValueError(f"fixture 中没有比赛数据: {path}")

    parser = SportteryFetcher(init_session=False)  # 仅复用解析器，离线不建会话
    matches: List[Match] = []
    origins: Dict[str, str] = {}
    source_label = payload.get("source") or str(path)
    for item in items:
        if not isinstance(item, dict):
            continue
        match = parser._parse_match(item)
        if not match:
            continue
        external = item.get("externalOdds")
        if isinstance(external, dict):
            try:
                match.external_odds = EuroOdds(
                    source="fixture·快照第二路欧赔",
                    home=float(external["home"]),
                    draw=float(external["draw"]),
                    away=float(external["away"]),
                    fetched_at="",
                )
            except (KeyError, TypeError, ValueError):
                match.external_odds = None
        matches.append(match)
        origins[match.match_id or match.match_num] = str(source_label)

    if not matches:
        raise ValueError(f"fixture 解析后没有有效比赛: {path}")
    return matches, origins


def apply_offline_mode(analyzer) -> None:
    """把分析器的联网组件替换为离线实现；不改评分/推荐逻辑。"""
    analyzer.team_fetcher = OfflineTeamStatsFetcher()
    analyzer.weather_fetcher = OfflineWeatherFetcher()
