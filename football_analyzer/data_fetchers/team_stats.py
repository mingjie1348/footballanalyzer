"""球队统计数据

排名来自竞彩官网；近期战绩与历史交锋来自真实数据源（football-data.org /
API-Football）。未配置 Key、映射失败或接口异常时返回空值，由分析层跳过对应
维度，绝不使用随机数、赔率反推或固定值填充。
"""
from typing import List

from ..models import Match, TeamStats, H2HRecord
from .real_stats import RealStatsFetcher

UNKNOWN_RANK = 99


class TeamStatsFetcher:
    """球队统计数据抓取器（真实数据 + 缓存 + 降级）"""

    def __init__(self):
        self.real = RealStatsFetcher()

    def plan(self, matches):
        """赛前规划：未覆盖优先生效，缓存齐全场次免费直出"""
        self.real.plan(matches)

    def transport_for(self, match) -> str:
        """本场真实数据来源：cache / network / 空"""
        return self.real.transport_for(match)

    def no_source_reason(self, match) -> str:
        """本场是否属于已知无数据源缺口；返回原因或空串"""
        return self.real.no_source_reason(match)

    def extract_rank_from_name(self, team_rank: str) -> int:
        """从 '[挪超5]' 中提取排名数字，无法识别时返回 UNKNOWN_RANK"""
        if not team_rank:
            return UNKNOWN_RANK
        try:
            import re
            match = re.search(r'(\d+)', team_rank)
            if not match:
                return UNKNOWN_RANK
            rank = int(match.group(1))
            return rank if rank > 0 else UNKNOWN_RANK
        except (TypeError, ValueError):
            return UNKNOWN_RANK

    def get_team_stats(self, match: Match, is_home: bool = True) -> TeamStats:
        """排名始终可用；近期战绩仅在真实数据成功时填充"""
        team_name = match.home_team if is_home else match.away_team
        stats = TeamStats(
            team_name=team_name,
            league=match.league,
            rank=self.extract_rank_from_name(match.home_rank if is_home else match.away_rank),
            recent_form=[],
            home_record={},
            away_record={},
        )
        info = self.real.ensure_match(match)
        side = info.get("home" if is_home else "away") if info else None
        if side:
            stats.recent_form = list(side.get("recent_form") or [])
            stats.goals_scored = int(side.get("goals_scored") or 0)
            stats.goals_conceded = int(side.get("goals_conceded") or 0)
            stats.source = side.get("source", "")
            # home_record / away_record: 同一支球队，分别取其主场/客场子集
            # （解析函数已从同一份 /teams/{id}/matches 响应中拆好，零额外 API）
            stats.home_record = side.get("home_record") or {}
            stats.away_record = side.get("away_record") or {}
        return stats

    def get_h2h_record(self, match: Match) -> H2HRecord:
        """真实历史交锋；无数据时返回空记录（total_matches=0，分析层跳过）"""
        record = self.real.fetch_h2h(match)
        if record:
            return record
        return H2HRecord(
            home_team=match.home_team,
            away_team=match.away_team,
            total_matches=0,
        )

    def summary_lines(self) -> List[str]:
        return self.real.summary_lines()
