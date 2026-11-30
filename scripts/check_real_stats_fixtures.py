"""离线固定样本验证：真实数据解析 + 维度计算（不联网、不需要 Key）"""
import json
import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from football_analyzer.data_fetchers.real_stats import (
    parse_api_fixtures, parse_api_h2h, parse_fd_h2h, parse_fd_team_matches,
    RealStatsFetcher,
)
from football_analyzer.data_fetchers.team_mapping import TeamMapper
from football_analyzer.models import H2HRecord, Match, TeamStats, WeatherInfo
from football_analyzer.analyzers.match_analyzer import MatchAnalyzer

FIXTURES = PROJECT / "tests" / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


fd_form = parse_fd_team_matches(load("fd_team_matches.json"), 57, "2026-10-31", 5)
api_form = parse_api_fixtures(load("api_fixtures.json"), 42, "2026-10-31", 5)
assert fd_form["recent_form"] == ["W", "W", "D", "L", "W"], fd_form
assert fd_form["goals_scored"] == 8 and fd_form["goals_conceded"] == 5, fd_form
assert api_form["recent_form"] == fd_form["recent_form"], api_form
assert api_form["goals_scored"] == 8 and api_form["goals_conceded"] == 5, api_form

fd_h2h = parse_fd_h2h(load("fd_h2h.json"), 57, "2026-10-31", 5)
api_h2h = parse_api_h2h(load("api_h2h.json"), 42, "2026-10-31", 5)
assert fd_h2h["total_matches"] == 5 and fd_h2h["home_wins"] == 2 \
    and fd_h2h["draws"] == 2 and fd_h2h["away_wins"] == 1, fd_h2h
assert api_h2h["home_wins"] == 3 and api_h2h["draws"] == 1 \
    and api_h2h["away_wins"] == 1, api_h2h

mapper = TeamMapper(str(PROJECT / "data" / "team_aliases.json"))
assert mapper.resolve("英超", "阿森纳")["aliases"] == ["Arsenal"]
assert mapper.resolve("英超", "不存在队") is None
assert mapper.resolve("英超", "阿仙奴") is None  # 未收录别名，放弃而不是猜

match = Match(
    match_id="周六020", match_num="周六020", league="英超",
    home_team="阿森纳", away_team="切尔西", home_rank="英超1", away_rank="英超5",
    match_date="2026-10-31", match_time="21:00", status="Selling",
    had_odds={"h": 1.60, "d": 3.80, "a": 5.20},
)
home_stats = TeamStats("阿森纳", "英超", 1, fd_form["recent_form"],
                       fd_form["goals_scored"], fd_form["goals_conceded"],
                       source="football_data")
away_stats = TeamStats("切尔西", "英超", 5, ["D", "L", "W", "D", "L"],
                       5, 6, source="football_data")
h2h = H2HRecord("阿森纳", "切尔西", fd_h2h["total_matches"],
                fd_h2h["home_wins"], fd_h2h["draws"], fd_h2h["away_wins"],
                source="football_data")

analyzer = MatchAnalyzer()
certainty, direction, features = analyzer._calculate_scores(
    match, home_stats, away_stats, h2h, None, None, None)
assert "team_form" in direction and "h2h_record" in direction, direction
assert "team_form" in certainty and "h2h_record" in certainty, certainty

probs = analyzer._normalized_probs(match.had_odds)
print("=== 离线固定样本验证 ===")
print("近期战绩(主):", fd_form)
print("近期战绩(客):", {"recent_form": away_stats.recent_form,
                      "goals": (away_stats.goals_scored, away_stats.goals_conceded)})
print("交锋:", {k: fd_h2h[k] for k in ("total_matches", "home_wins", "draws", "away_wins")})
print("状态支持度: h=%.4f a=%.4f" % (direction["team_form"]["h"], direction["team_form"]["a"]))
print("交锋支持度: h=%.4f d=%.4f a=%.4f" % (
    direction["h2h_record"]["h"], direction["h2h_record"]["d"], direction["h2h_record"]["a"]))
for side in ("h", "a"):
    score = analyzer._option_score(direction, side, probs[side])
    print(f"option {side}: 支持度={score:.4f} 置信(乘稳定性0.78)={score * 0.78:.4f}")

os.environ.pop("FOOTBALL_DATA_TOKEN", None)
os.environ.pop("API_FOOTBALL_KEY", None)
offline = RealStatsFetcher()
print("无 Key 行为: available=%s, ensure_match=%s, calls=%d" % (
    offline.available, offline.ensure_match(match), offline.calls))

# ---- API-Football 兜底选源（离线，只检查选择逻辑，不发任何请求） ----
os.environ["FOOTBALL_DATA_TOKEN"] = "test-fd-token"
os.environ["API_FOOTBALL_KEY"] = "test-api-key"
fb = RealStatsFetcher()
assert fb.available and fb.calls == 0
assert fb._provider_for(mapper.league_meta("英超")) == "football_data"
assert fb._provider_for(mapper.league_meta("挪超")) == "api_football"
fb._denied_competitions.add("FL2")
assert fb._provider_for(mapper.league_meta("法乙")) == "api_football"
fb.fd_disabled = True
assert fb._provider_for(mapper.league_meta("英超")) == "api_football"
fb.fd_disabled = False
fb.api_disabled = True
assert fb._provider_for(mapper.league_meta("挪超")) is None
fb.api_disabled = False

fl2_match = Match(
    match_id="周一005", match_num="周一005", league="法乙",
    home_team="圣旺红星", away_team="南锡", home_rank="", away_rank="",
    match_date="2026-11-03", match_time="03:45", status="Selling",
)
fb._unav_competitions["FL2"] = {
    "competition": "FL2", "revisit_after": "2099-01-01", "reason": "403",
}
assert fb.known_skip_reason(fl2_match) == "", fb.known_skip_reason(fl2_match)
assert fb._provider_for(mapper.league_meta("法乙")) == "api_football"
fb._unav_competitions.pop("FL2")

fb._unav_leagues["挪超"] = {"league": "挪超", "revisit_after": "2099-01-01"}
no_match = Match(
    match_id="周日011", match_num="周日011", league="挪超",
    home_team="布兰", away_team="莫尔德", home_rank="", away_rank="",
    match_date="2026-11-01", match_time="23:00", status="Selling",
)
assert fb.known_skip_reason(no_match) == ""  # 有 API Key 时旧缺口让位给兜底
fb.api_key = ""
assert fb.known_skip_reason(no_match) == "已知无数据源"
fb.api_key = os.environ["API_FOOTBALL_KEY"]
fb._unav_leagues.pop("挪超")
fb.api_daily_calls = 100
assert fb._network_allowed("api_football") is False
fb.api_daily_calls = 0
assert fb.calls == 0, fb.calls

# ---- football-data 索引缺队 -> 整场切换 API-Football（stub 网络层，不联网） ----
class _StubFetcher(RealStatsFetcher):
    def _fd_team_index(self, code):
        return [{"name": "Lazio", "id": 1}]  # 故意不含科莫/威尼斯

    def _request(self, provider, path, params, kind, ttl=None):
        if provider == "football_data":
            return None
        if path == "/teams":
            return {"response": [{
                "team": {"id": 42, "name": params.get("search", "")},
                "league": {"id": params.get("league"), "season": params.get("season")},
            }]}
        if path == "/fixtures":
            return load("api_fixtures.json")
        return None


stub = _StubFetcher()
como_match = Match(
    match_id="周日007", match_num="周日007", league="意甲",
    home_team="科莫", away_team="威尼斯", home_rank="", away_rank="",
    match_date="2026-11-03", match_time="03:45", status="Selling",
)
info = stub.ensure_match(como_match)
assert info and info["provider"] == "api_football", info
assert info["home"]["source"] == "api_football", info
assert stub.calls == 0, stub.calls
print("索引缺队兜底: provider=%s 主队近5场=%s" % (
    info["provider"], info["home"]["recent_form"]))
os.environ.pop("FOOTBALL_DATA_TOKEN", None)
os.environ.pop("API_FOOTBALL_KEY", None)
print("API_FALLBACK_CHECK_OK")
print("FIXTURE_CHECK_OK")
