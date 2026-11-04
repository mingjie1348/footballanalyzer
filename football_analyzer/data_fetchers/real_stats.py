"""真实球队数据接入（近期战绩 / 历史交锋）。

原则：
- 没有 Key 就完全不工作：不请求、不伪造、不参与权重；
- football-data.org 优先，失败/额度受限时在同一场尝试 API-Football（若配置了 Key）；
- 磁盘缓存 + 超时重试 + 每分钟限流 + 单轮调用/场次上限，避免拖慢主流程；
- 球队映射只做精确/规范化匹配，不确定就放弃该场。
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..config import (
    API_FOOTBALL_BASE, API_FOOTBALL_DAILY_CAP, API_FOOTBALL_KEY_ENV,
    FOOTBALL_DATA_BASE,
    FOOTBALL_DATA_TOKEN_ENV, REAL_STATS_CACHE_DIR, REAL_STATS_CACHE_TTL,
    REAL_STATS_DAILY_CALL_CAP, REAL_STATS_DEGRADE_CALLS_LEFT,
    REAL_STATS_ENABLED, REAL_STATS_FORM_MATCHES, REAL_STATS_H2H_MATCHES,
    REAL_STATS_LEDGER_FILE, REAL_STATS_MAX_CALLS_PER_RUN,
    REAL_STATS_MAX_MATCHES_PER_RUN, REAL_STATS_RATE_LIMIT_PER_MIN,
    REAL_STATS_RETRIES, REAL_STATS_TEAM_ALIAS_FILE, REAL_STATS_TIMEOUT,
    REAL_STATS_UNAVAILABLE_FILE, REAL_STATS_LEARNED_ALIAS_FILE,
)
from ..models import H2HRecord
from ..infra import HttpClient, RateLimiter
from .team_mapping import TeamMapper, normalize_name

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def log(msg):
    print(msg, flush=True)


def _safe_date(value: str) -> str:
    return (value or "")[:10]


def parse_fd_team_matches(payload: dict, team_id: int, before_date: str,
                          limit: int) -> Optional[Dict]:
    """解析 football-data.org /teams/{id}/matches"""
    matches = (payload or {}).get("matches")
    if not isinstance(matches, list):
        return None
    finished = []
    for item in matches:
        if not isinstance(item, dict):
            continue
        if (item.get("status") or "").upper() != "FINISHED":
            continue
        date = _safe_date(item.get("utcDate"))
        if before_date and date >= before_date:
            continue
        score = (item.get("score") or {}).get("fullTime") or {}
        try:
            home_goals = int(score["home"])
            away_goals = int(score["away"])
        except (KeyError, TypeError, ValueError):
            continue
        home_id = ((item.get("homeTeam") or {}).get("id"))
        away_id = ((item.get("awayTeam") or {}).get("id"))
        if team_id not in (home_id, away_id):
            continue
        was_home = home_id == team_id
        if was_home:
            scored, conceded = home_goals, away_goals
        else:
            scored, conceded = away_goals, home_goals
        result = "W" if scored > conceded else "D" if scored == conceded else "L"
        finished.append({"date": date, "result": result,
                         "scored": scored, "conceded": conceded,
                         "was_home": was_home})
    finished.sort(key=lambda row: row["date"], reverse=True)
    picked = finished[:limit]
    home_rec = {"wins": 0, "draws": 0, "losses": 0, "gf": 0, "ga": 0}
    away_rec = {"wins": 0, "draws": 0, "losses": 0, "gf": 0, "ga": 0}
    for row in finished:
        if row.get("was_home"):
            bucket = home_rec
        else:
            bucket = away_rec
        bucket["gf"] += row["scored"]
        bucket["ga"] += row["conceded"]
        if row["result"] == "W":
            bucket["wins"] += 1
        elif row["result"] == "D":
            bucket["draws"] += 1
        else:
            bucket["losses"] += 1
    return {
        "recent_form": [row["result"] for row in picked],
        "goals_scored": sum(row["scored"] for row in picked),
        "goals_conceded": sum(row["conceded"] for row in picked),
        "home_record": home_rec,
        "away_record": away_rec,
    }


def parse_fd_h2h(payload: dict, home_id: int, before_date: str,
                 limit: int) -> Optional[Dict]:
    """解析 football-data.org /matches/{id}/head2head，按当前主队视角统计"""
    matches = (payload or {}).get("matches")
    if not isinstance(matches, list):
        return None
    rows = []
    for item in matches:
        if not isinstance(item, dict):
            continue
        date = _safe_date(item.get("utcDate"))
        if before_date and date >= before_date:
            continue
        score = (item.get("score") or {}).get("fullTime") or {}
        try:
            home_goals = int(score["home"])
            away_goals = int(score["away"])
        except (KeyError, TypeError, ValueError):
            continue
        this_home = ((item.get("homeTeam") or {}).get("id"))
        if this_home == home_id:
            scored, conceded = home_goals, away_goals
        else:
            scored, conceded = away_goals, home_goals
        rows.append({"date": date, "scored": scored, "conceded": conceded,
                     "score": f"{home_goals}-{away_goals}"})
    rows.sort(key=lambda row: row["date"], reverse=True)
    picked = rows[:limit]
    if not picked:
        return None
    wins = sum(1 for row in picked if row["scored"] > row["conceded"])
    draws = sum(1 for row in picked if row["scored"] == row["conceded"])
    return {
        "total_matches": len(picked),
        "home_wins": wins,
        "draws": draws,
        "away_wins": len(picked) - wins - draws,
        "recent_results": picked,
    }


def parse_fd_opponent(payload: dict, known_id: int, known_is_home: bool,
                      match_date: str) -> Optional[Tuple[str, int]]:
    """从 football-data 同联赛赛程中推断未知对手。

    只有在「同一天、已知球队在预期主/客一侧、且唯一命中」时才返回
    (对手英文名, 对手ID)；否则返回 None，绝不接近似配对。
    """
    matches = (payload or {}).get("matches")
    if not isinstance(matches, list) or not known_id or not match_date:
        return None
    found = {}
    for item in matches:
        if not isinstance(item, dict):
            continue
        if _safe_date(item.get("utcDate")) != match_date:
            continue
        home = item.get("homeTeam") or {}
        away = item.get("awayTeam") or {}
        actual_home = home.get("id") == known_id
        if actual_home != known_is_home:
            continue
        other = away if known_is_home else home
        name = other.get("name") or other.get("shortName")
        other_id = other.get("id")
        if not name or not other_id:
            continue
        found[(str(name), int(other_id))] = True
    if len(found) != 1:
        return None
    return next(iter(found))


def parse_api_fixtures(payload: dict, team_id: int, before_date: str,
                       limit: int) -> Optional[Dict]:
    """解析 API-Football /fixtures?team=..."""
    items = (payload or {}).get("response")
    if not isinstance(items, list):
        return None
    finished = []
    for item in items:
        if not isinstance(item, dict):
            continue
        status = ((item.get("fixture") or {}).get("status") or {}).get("short")
        if status not in ("FT", "AET", "PEN"):
            continue
        date = _safe_date((item.get("fixture") or {}).get("date"))
        if before_date and date >= before_date:
            continue
        home_id = ((item.get("teams") or {}).get("home") or {}).get("id")
        away_id = ((item.get("teams") or {}).get("away") or {}).get("id")
        goals = item.get("goals") or {}
        try:
            home_goals = int(goals["home"])
            away_goals = int(goals["away"])
        except (KeyError, TypeError, ValueError):
            continue
        if team_id not in (home_id, away_id):
            continue
        scored, conceded = (home_goals, away_goals) if home_id == team_id \
            else (away_goals, home_goals)
        was_home = home_id == team_id
        result = "W" if scored > conceded else "D" if scored == conceded else "L"
        finished.append({"date": date, "result": result,
                         "scored": scored, "conceded": conceded,
                         "was_home": was_home})
    finished.sort(key=lambda row: row["date"], reverse=True)
    picked = finished[:limit]
    home_rec = {"wins": 0, "draws": 0, "losses": 0, "gf": 0, "ga": 0}
    away_rec = {"wins": 0, "draws": 0, "losses": 0, "gf": 0, "ga": 0}
    for row in finished:
        if row.get("was_home"):
            bucket = home_rec
        else:
            bucket = away_rec
        bucket["gf"] += row["scored"]
        bucket["ga"] += row["conceded"]
        if row["result"] == "W":
            bucket["wins"] += 1
        elif row["result"] == "D":
            bucket["draws"] += 1
        else:
            bucket["losses"] += 1
    return {
        "recent_form": [row["result"] for row in picked],
        "goals_scored": sum(row["scored"] for row in picked),
        "goals_conceded": sum(row["conceded"] for row in picked),
        "home_record": home_rec,
        "away_record": away_rec,
    }


def parse_api_h2h(payload: dict, home_id: int, before_date: str,
                  limit: int) -> Optional[Dict]:
    """解析 API-Football /fixtures/headtohead"""
    items = (payload or {}).get("response")
    if not isinstance(items, list):
        return None
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        status = ((item.get("fixture") or {}).get("status") or {}).get("short")
        if status not in ("FT", "AET", "PEN"):
            continue
        date = _safe_date((item.get("fixture") or {}).get("date"))
        if before_date and date >= before_date:
            continue
        home_goals = ((item.get("goals") or {}).get("home"))
        away_goals = ((item.get("goals") or {}).get("away"))
        try:
            home_goals = int(home_goals)
            away_goals = int(away_goals)
        except (TypeError, ValueError):
            continue
        this_home = ((item.get("teams") or {}).get("home") or {}).get("id")
        scored, conceded = (home_goals, away_goals) if this_home == home_id \
            else (away_goals, home_goals)
        rows.append({"date": date, "scored": scored, "conceded": conceded,
                     "score": f"{home_goals}-{away_goals}"})
    rows.sort(key=lambda row: row["date"], reverse=True)
    picked = rows[:limit]
    if not picked:
        return None
    wins = sum(1 for row in picked if row["scored"] > row["conceded"])
    draws = sum(1 for row in picked if row["scored"] == row["conceded"])
    return {
        "total_matches": len(picked),
        "home_wins": wins,
        "draws": draws,
        "away_wins": len(picked) - wins - draws,
        "recent_results": picked,
    }


class RealStatsFetcher:
    def __init__(self):
        self.fd_token = os.environ.get(FOOTBALL_DATA_TOKEN_ENV, "").strip()
        self.api_key = os.environ.get(API_FOOTBALL_KEY_ENV, "").strip()
        self.mapper = TeamMapper(str(PROJECT_ROOT / REAL_STATS_TEAM_ALIAS_FILE),
                                 str(PROJECT_ROOT / REAL_STATS_LEARNED_ALIAS_FILE))
        self.cache_root = PROJECT_ROOT / REAL_STATS_CACHE_DIR
        self.limiter = RateLimiter(REAL_STATS_RATE_LIMIT_PER_MIN)
        self.http = HttpClient(
            "real_stats", retries=REAL_STATS_RETRIES, backoff=1.0,
            timeout=REAL_STATS_TIMEOUT, limiter=self.limiter,
            max_backoff=8.0, rate_limit_backoff=60.0,
        )
        self._memory: Dict[str, object] = {}
        self._match_cache: Dict[str, Optional[dict]] = {}
        self.calls = 0
        self.cache_hits = 0
        self.fd_disabled = False
        self.api_disabled = False
        self.quota_info: Dict[str, str] = {}
        self.stats = {
            "matches_considered": 0,
            "mapped_matches": 0,
            "unmapped_matches": 0,
            "budget_skipped_matches": 0,
            "network_served": 0,
            "cache_served": 0,
            "form_ok": 0,
            "h2h_ok": 0,
            "api_errors": 0,
            "learned_aliases": 0,
        }
        self._budget_logged = False
        self._api_daily_logged = False
        self._api_error_logged = False
        # 日累计调用记账（仅日期+计数，不含任何密钥）
        self._ledger_path = PROJECT_ROOT / REAL_STATS_LEDGER_FILE
        self.api_daily_calls = 0
        self.daily_calls = self._load_ledger()
        self._daily_logged = False
        # 降级开关：单轮额度不足时只抓战绩、跳过交锋
        self._degraded = False
        # 「未覆盖优先」选取计划：num -> "cache"（缓存直出）/ "network"（占预算新抓）/ "skip"
        self._plan: Dict[str, str] = {}
        self._plan_reason: Dict[str, str] = {}
        self._plan_active = False
        self._transport: Dict[str, str] = {}  # num -> "cache" | "network"（本轮数据来源）
        self._denied_competitions: set = set()  # 套餐不含的联赛（403），本轮跳过
        # 已知缺口清单：到期前不再试探，到期后自动重试一次
        self._unavailable_path = PROJECT_ROOT / REAL_STATS_UNAVAILABLE_FILE
        self._raw_unavailable: Dict = {}
        self._unav_leagues: Dict[str, dict] = {}
        self._unav_competitions: Dict[str, dict] = {}
        self._unav_teams: Dict[Tuple[str, str], dict] = {}
        self._load_unavailable()
        self.available = bool(REAL_STATS_ENABLED and (self.fd_token or self.api_key))
        # 回放模式不联网，也不需要 Key
        if self.http.replay_dir is not None:
            self.available = True
        if not self.available:
            log("[INFO] 未配置 FOOTBALL_DATA_TOKEN / API_FOOTBALL_KEY，"
                "近期战绩与历史交锋维度跳过（不伪造数据）")
        elif self.daily_calls >= REAL_STATS_DAILY_CALL_CAP:
            log(f"[WARN] 今日已用 {self.daily_calls} 次调用，达到日上限 "
                f"{REAL_STATS_DAILY_CALL_CAP}，本轮只读缓存")
        if self.available and self.api_key:
            log("[INFO] API-Football 兜底已启用：football-data 无该联赛/套餐 403/"
                "接口失败或队名不在索引时自动切换（Key 仅从环境变量读取，不落盘）")

    # ---------- 日累计记账 ----------
    def _load_ledger(self) -> int:
        self.api_daily_calls = 0
        try:
            payload = json.loads(self._ledger_path.read_text(encoding="utf-8"))
            if payload.get("date") == time.strftime("%Y-%m-%d"):
                self.api_daily_calls = max(0, int(payload.get("api_football_calls", 0)))
                return max(0, int(payload.get("calls", 0)))
        except (OSError, ValueError, TypeError):
            pass
        return 0

    def _flush_ledger(self):
        try:
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            self._ledger_path.write_text(
                json.dumps({"date": time.strftime("%Y-%m-%d"),
                            "calls": self.daily_calls,
                            "api_football_calls": self.api_daily_calls},
                           ensure_ascii=False),
                encoding="utf-8")
        except OSError:
            pass

    def _record_call(self, provider: str):
        self.calls += 1
        self.daily_calls += 1
        if provider == "api_football":
            self.api_daily_calls += 1
        self._flush_ledger()

    @property
    def daily_left(self) -> int:
        return max(0, REAL_STATS_DAILY_CALL_CAP - self.daily_calls)

    @property
    def api_daily_left(self) -> int:
        return max(0, API_FOOTBALL_DAILY_CAP - self.api_daily_calls)

    @property
    def run_calls_left(self) -> int:
        return max(0, REAL_STATS_MAX_CALLS_PER_RUN - self.calls)

    def _network_allowed(self, provider: str = "") -> bool:
        if provider == "api_football" and self.api_daily_calls >= API_FOOTBALL_DAILY_CAP:
            if not self._api_daily_logged:
                log(f"[WARN] API-Football 今日已达免费额度上限 "
                    f"{API_FOOTBALL_DAILY_CAP} 次，本轮仅使用其缓存")
                self._api_daily_logged = True
            return False
        if self.daily_calls >= REAL_STATS_DAILY_CALL_CAP:
            if not self._daily_logged:
                log(f"[WARN] 今日调用已达日上限 {REAL_STATS_DAILY_CALL_CAP} 次，"
                    "本轮仅使用缓存（不伪造数据）")
                self._daily_logged = True
            return False
        return True

    # ---------- 已知缺口清单 ----------
    def _today(self) -> str:
        return time.strftime("%Y-%m-%d")

    def _load_unavailable(self):
        """载入已知缺口；文件缺失/损坏时按空清单运行"""
        try:
            raw = json.loads(self._unavailable_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict):
            return
        self._raw_unavailable = raw
        self._unav_leagues = {
            item["league"]: item
            for item in raw.get("leagues_without_source", [])
            if isinstance(item, dict) and item.get("league")
        }
        self._unav_competitions = {
            item["competition"]: item
            for item in raw.get("competition_restricted", [])
            if isinstance(item, dict) and item.get("competition")
        }
        self._unav_teams = {
            (item.get("league", ""), item["team"]): item
            for item in raw.get("teams_missing", [])
            if isinstance(item, dict) and item.get("team")
        }

    def _save_unavailable(self):
        """回写清单（仅在新增/移除条目时调用），失败不影响主流程"""
        if not self._raw_unavailable:
            return
        try:
            self._raw_unavailable["updated"] = self._today()
            self._raw_unavailable["leagues_without_source"] = list(self._unav_leagues.values())
            self._raw_unavailable["competition_restricted"] = list(self._unav_competitions.values())
            self._raw_unavailable["teams_missing"] = list(self._unav_teams.values())
            self._unavailable_path.parent.mkdir(parents=True, exist_ok=True)
            self._unavailable_path.write_text(
                json.dumps(self._raw_unavailable, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError:
            pass

    def _entry_active(self, entry: dict) -> bool:
        """未到期即视为已结案缺口；到期后自动重新试探"""
        revisit = str(entry.get("revisit_after") or "9999-12-31")
        return revisit > self._today()

    def _api_ready(self, meta: dict) -> bool:
        """该联赛是否可用 API-Football 兜底"""
        return bool(meta.get("api_football") and self.api_key and not self.api_disabled)

    def known_skip_reason(self, match) -> str:
        """命中了未到期的已知缺口则返回原因；返回空串表示需要正常抓取。

        配置了 API-Football Key 时，football-data 侧的联赛/套餐/球队缺口改为
        走 API-Football 重试，不再因旧清单直接跳过。"""
        if not self.available:
            return ""
        league = getattr(match, "league", "")
        meta = self.mapper.league_meta(league)
        api_ready = self._api_ready(meta)
        entry = self._unav_leagues.get(league)
        if entry and self._entry_active(entry) and not api_ready:
            return "已知无数据源"
        code = meta.get("football_data")
        entry = self._unav_competitions.get(code) if code else None
        if entry and self._entry_active(entry) and not api_ready:
            return "套餐不含该联赛"
        for team in (getattr(match, "home_team", ""), getattr(match, "away_team", "")):
            entry = self._unav_teams.get((league, team))
            if entry and self._entry_active(entry) and not api_ready:
                return "源站无此队"
        return ""

    def no_source_reason(self, match) -> str:
        """供报告/快照标注使用：仅在实际生效的已知缺口上返回原因"""
        return self.known_skip_reason(match)

    def _clear_unavailable_on_success(self, match):
        """过期条目重试成功后自动从清单移除"""
        league = getattr(match, "league", "")
        entry = self._unav_leagues.get(league)
        if entry and not self._entry_active(entry):
            del self._unav_leagues[league]
            log(f"[INFO] 已知缺口已恢复，移出清单：联赛 {league}")
            self._save_unavailable()
        code = self.mapper.league_meta(league).get("football_data")
        entry = self._unav_competitions.get(code) if code else None
        if entry and not self._entry_active(entry):
            del self._unav_competitions[code]
            log(f"[INFO] 已知缺口已恢复，移出清单：联赛代码 {code}")
            self._save_unavailable()
        for team in (getattr(match, "home_team", ""), getattr(match, "away_team", "")):
            entry = self._unav_teams.get((league, team))
            if entry and not self._entry_active(entry):
                del self._unav_teams[(league, team)]
                log(f"[INFO] 已知缺口已恢复，移出清单：{league} {team}")
                self._save_unavailable()

    def _record_restricted(self, code: str):
        """403 即套餐不含，落清单并顺延复查日期，避免每轮重复探测"""
        league = self.mapper.league_for_code(code)
        entry = self._unav_competitions.get(code) or {}
        entry.update({
            "league": league or entry.get("league", ""),
            "competition": code,
            "reason": "403 restricted：套餐不含该联赛",
            "confirmed": self._today(),
            "revisit_after": time.strftime(
                "%Y-%m-%d", time.localtime(time.time() + 30 * 86400)),
        })
        self._unav_competitions[code] = entry
        self._save_unavailable()

    # ---------- HTTP / 缓存 ----------
    def _cache_path(self, provider: str, kind: str, url: str) -> Path:
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
        return self.cache_root / provider / kind / f"{digest}.json"

    def _read_cache(self, path: Path) -> Optional[dict]:
        try:
            if not path.exists() or time.time() - path.stat().st_mtime > REAL_STATS_CACHE_TTL:
                return None
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_cache(self, path: Path, payload: dict):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _request(self, provider: str, path: str, params: Dict,
                 kind: str, ttl: Optional[int] = None) -> Optional[dict]:
        if not self.available:
            return None

        base = FOOTBALL_DATA_BASE if provider == "football_data" else API_FOOTBALL_BASE
        url = f"{base}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        memory_key = f"{provider}|{url}"
        if memory_key in self._memory:
            self.cache_hits += 1
            return self._memory[memory_key]

        # 缓存优先由统一客户端负责：命中缓存不占配额，即使额度耗尽也能继续服务
        cache_path = self._cache_path(provider, kind, url)

        def _network_gate() -> bool:
            if self.calls >= REAL_STATS_MAX_CALLS_PER_RUN:
                if not self._budget_logged:
                    log(f"[WARN] 单轮真实数据 API 调用达到上限 "
                        f"{REAL_STATS_MAX_CALLS_PER_RUN} 次，后续请求跳过")
                    self._budget_logged = True
                return False
            if not self._network_allowed(provider):
                return False
            if provider == "football_data" and self.fd_disabled:
                return False
            if provider == "api_football" and self.api_disabled:
                return False
            return True

        headers = {"User-Agent": "football-analyzer/1.0", "Accept": "application/json"}
        if provider == "football_data":
            headers["X-Auth-Token"] = self.fd_token
        else:
            headers["x-apisports-key"] = self.api_key

        result = self.http.get_json(
            url, kind=f"{provider}/{kind}", headers=headers,
            cache_path=cache_path, ttl=REAL_STATS_CACHE_TTL,
            before_attempt=lambda: self._record_call(provider),
            # API-Football 会用 HTTP 200 返回错误体，不能把错误体写入缓存
            cache_validate=lambda payload: not (
                provider == "api_football" and payload.get("errors")),
            network_gate=_network_gate,
        )

        if result.from_cache:
            self.cache_hits += 1
            self._memory[memory_key] = result.payload
            return result.payload

        if not result.ok:
            error = result.error
            if error is not None and error.status in (401, 403):
                if provider == "football_data" and error.status == 403:
                    # 403 多为「套餐不包含该联赛」，只禁用该联赛，不牵连其他联赛
                    m = re.search(r"/competitions/([A-Z0-9]+)/", path)
                    if m:
                        code = m.group(1)
                        self._denied_competitions.add(code)
                        self._record_restricted(code)
                        log(f"[WARN] football_data 套餐不含联赛 {code}"
                            "（HTTP 403），本轮跳过该联赛")
                        return None
                if provider == "football_data":
                    self.fd_disabled = True
                else:
                    self.api_disabled = True
                log(f"[WARN] {provider} 无权限/额度不足(HTTP {error.status})，"
                    "该数据源本轮停用")
                return None
            if error is not None and error.kind == "rate_limit":
                log(f"[WARN] {provider} 被限流(HTTP 429)，重试已达上限，本轮跳过")
            elif error is not None and error.kind == "skipped":
                return None
            self.stats["api_errors"] += 1
            log(f"[WARN] {provider} 请求失败，跳过: "
                f"{error.message if error else '返回非 JSON'}")
            return None

        payload = result.payload
        if result.headers:
            self._capture_quota(provider, result.headers)
        errors = payload.get("errors")
        if provider == "api_football" and errors:
            # API-Football 会用 HTTP 200 返回错误体；不能当成“确认无此队”写入负缓存
            text = errors if isinstance(errors, str) else json.dumps(
                errors, ensure_ascii=False)
            self.stats["api_errors"] += 1
            if not self._api_error_logged:
                log(f"[WARN] API-Football 返回错误：{text[:120]}"
                    "（本轮不缓存该结果，问题未解决前该源不可用）")
                self._api_error_logged = True
            if any(word in text.lower() for word in ("token", "key", "account", "suspended")):
                self.api_disabled = True
            return None
        self._memory[memory_key] = payload
        return payload

    def _capture_quota(self, provider: str, headers):
        """记录接口返回的额度信息，报告中只展示数值，不展示密钥"""
        try:
            for key in headers.keys():
                lower = key.lower()
                if "ratelimit" in lower or "requests-available" in lower or \
                        "requestcounter" in lower:
                    self.quota_info[key] = headers.get(key, "")
        except Exception:  # noqa: BLE001 某些 header 对象不可迭代
            pass

    # ---------- 选取计划（未覆盖优先） ----------
    def _cached_only(self, provider: str, path: str, params: Dict,
                     kind: str) -> Optional[dict]:
        """只查内存/磁盘缓存，绝不发网络请求；URL 拼接必须与 _request 完全一致"""
        base = FOOTBALL_DATA_BASE if provider == "football_data" else API_FOOTBALL_BASE
        url = f"{base}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        memory_key = f"{provider}|{url}"
        if memory_key in self._memory:
            return self._memory[memory_key]
        cached = self._read_cache(self._cache_path(provider, kind, url))
        if cached is not None:
            self._memory[memory_key] = cached
        return cached

    def _cache_cover(self, provider: str, meta: dict, home_alias: dict,
                     away_alias: dict, match) -> str:
        """评估一场比赛的缓存覆盖度（不打网络）：
        full=战绩+交锋都已在缓存；form_only=仅交锋待抓；partial=一队战绩在缓存；
        none=全新；unmappable=索引在缓存但数据源无此队（永久放弃，不占预算）"""
        if provider != "football_data":
            return "none"
        code = meta.get("football_data")
        if not code:
            return "none"
        index = self._cached_only("football_data", f"/competitions/{code}/teams",
                                  {}, "team_index")
        if index is None:
            return "none"
        teams = (index or {}).get("teams") or []
        names = [(t.get("name", ""), t.get("id")) for t in teams]
        names += [(t.get("shortName", ""), t.get("id")) for t in teams]
        home_id = self.mapper.match_payload_team(home_alias["aliases"], names)
        away_id = self.mapper.match_payload_team(away_alias["aliases"], names)
        if not home_id or not away_id:
            return "unmappable"
        params = {"status": "FINISHED", "limit": REAL_STATS_FORM_MATCHES}
        h_form = self._cached_only("football_data", f"/teams/{int(home_id)}/matches",
                                   dict(params), "team_matches")
        a_form = self._cached_only("football_data", f"/teams/{int(away_id)}/matches",
                                   dict(params), "team_matches")
        forms = int(h_form is not None) + int(a_form is not None)
        if forms == 0:
            return "none"
        if forms == 1:
            return "partial"
        before = _safe_date(getattr(match, "match_date", ""))
        fixtures = self._cached_only(
            "football_data", "/matches",
            {"competitions": code, "dateFrom": _shift_date(before, -2),
             "dateTo": _shift_date(before, 1)}, "fixtures")
        if fixtures is None:
            return "form_only"
        fixture = _find_fixture(fixtures, int(home_id), int(away_id))
        if not fixture:
            return "full"  # 没有可查的交锋对象，战绩齐全即视为已覆盖
        h2h = self._cached_only("football_data", f"/matches/{fixture}/head2head",
                                {"limit": REAL_STATS_H2H_MATCHES}, "h2h")
        return "full" if h2h is not None else "form_only"

    def _index_cached(self, code: str) -> bool:
        """联赛球队索引是否已在内存/磁盘缓存（命中则本轮零索引调用）"""
        return self._cached_only(
            "football_data", f"/competitions/{code}/teams", {}, "team_index") is not None

    def plan(self, matches) -> None:
        """赛前规划：缓存齐全的场次免费直出；网络预算优先给未覆盖场次。

        排序：联赛索引已缓存（无需索引调用）> 本轮尚无成功联赛 > 覆盖度 > 原序；
        预算同时受「场次上限」和「预估调用数」约束，避免选满一半就没额度。
        同一联赛的球队索引在同一轮内只计一次成本，并由 _request 内存缓存复用。"""
        if not self.available or self._plan_active:
            return
        candidates = []
        for idx, match in enumerate(matches):
            num = getattr(match, "match_num", "") or getattr(match, "match_id", "")
            meta = self.mapper.league_meta(match.league)
            reason = self.known_skip_reason(match)
            if reason:
                self._plan[num] = "skip"
                self._plan_reason[num] = reason
                continue
            provider = self._provider_for(meta)
            if provider == "football_data" and meta.get("football_data") in self._denied_competitions:
                self._plan[num] = "skip"
                self._plan_reason[num] = "套餐不含该联赛"
                continue
            if not provider:
                self._plan[num] = "skip"
                self._plan_reason[num] = "联赛无可用数据源"
                continue
            home_alias = self.mapper.resolve(match.league, match.home_team)
            away_alias = self.mapper.resolve(match.league, match.away_team)
            if not home_alias or not away_alias:
                if provider == "football_data" and bool(home_alias) != bool(away_alias):
                    # 恰好一侧未映射：运行时用同联赛赛程反推对手并自动补别名
                    candidates.append((1, "none", idx, match))
                    continue
                self._plan[num] = "skip"
                self._plan_reason[num] = "别名未映射"
                continue
            try:
                cover = self._cache_cover(provider, meta, home_alias, away_alias, match)
                index_cached = (provider == "football_data" and
                                self._index_cached(meta.get("football_data") or ""))
            except Exception:  # noqa: BLE001 规划失败按全新处理，不阻断主流程
                cover, index_cached = "none", False
            if cover == "full":
                self._plan[num] = "cache"
            elif cover == "unmappable":
                self._plan[num] = "skip"
                self._plan_reason[num] = "数据源中无此队"
            else:
                candidates.append((0 if index_cached else 1, cover, idx, match))

        covered_leagues = {
            getattr(m, "league", "") for m in matches
            if self._plan.get(getattr(m, "match_num", "") or getattr(m, "match_id", "")) == "cache"
        }
        rank = {"none": 0, "partial": 1, "form_only": 2}

        def _priority(item):
            index_cached_rank, cover, idx, match = item
            league_fresh = 0 if match.league not in covered_leagues else 1
            return (index_cached_rank, league_fresh, rank.get(cover, 3), idx)

        candidates.sort(key=_priority)

        match_cap = max(0, int(REAL_STATS_MAX_MATCHES_PER_RUN))
        if not self._network_allowed():
            call_cap = 0
        else:
            call_cap = min(REAL_STATS_MAX_CALLS_PER_RUN, self.daily_left)
            if self.api_key:
                call_cap = min(call_cap, self.api_daily_left)
        cost_by_cover = {"none": 4, "partial": 3, "form_only": 2}
        selected = 0
        spent_calls = 0
        index_counted = set()
        for index_cached_rank, cover, idx, match in candidates:
            num = getattr(match, "match_num", "") or getattr(match, "match_id", "")
            estimate = cost_by_cover.get(cover, 4)
            if index_cached_rank and match.league not in index_counted:
                estimate += 1
            if selected >= match_cap or spent_calls + estimate > call_cap:
                self._plan[num] = "skip"
                self._plan_reason[num] = ("今日额度已满" if call_cap == 0
                                          else "超本轮调用预算")
                continue
            self._plan[num] = "network"
            self._plan_reason[num] = f"网络新抓({cover})"
            selected += 1
            spent_calls += estimate
            index_counted.add(match.league)
        self._plan_active = True

        n_cache = sum(1 for v in self._plan.values() if v == "cache")
        n_skip = sum(1 for v in self._plan.values() if v == "skip")
        log(f"[INFO] 真实数据选取计划：缓存直出 {n_cache} 场，网络新抓 {selected} 场"
            f"（场次上限 {match_cap}，预估调用 {spent_calls}/{call_cap}），跳过 {n_skip} 场")
        net_list = []
        for m in matches:
            num = getattr(m, "match_num", "") or getattr(m, "match_id", "")
            if self._plan.get(num) == "network":
                net_list.append(f"{num} {m.home_team}vs{m.away_team}")
        if net_list:
            log("[INFO] 网络新抓场次: " + "，".join(net_list))

    def transport_for(self, match) -> str:
        """本场真实数据来源：cache=全部来自缓存，network=本轮有网络请求"""
        num = getattr(match, "match_num", "") or getattr(match, "match_id", "")
        return self._transport.get(num, "")

    def _should_degrade(self) -> bool:
        """剩余额度接近上限时降级：只保留近期战绩，放弃交锋这类次要请求"""
        left = min(self.run_calls_left, self.daily_left)
        if self.api_key:
            left = min(left, self.api_daily_left)
        if left < REAL_STATS_DEGRADE_CALLS_LEFT:
            if not self._degraded:
                log(f"[WARN] 剩余额度 {left} 次低于降级阈值 "
                    f"{REAL_STATS_DEGRADE_CALLS_LEFT}，本轮只抓近期战绩、跳过历史交锋")
                self._degraded = True
            return True
        return False

    # ---------- 映射 ----------
    def _provider_for(self, meta: dict) -> Optional[str]:
        """选源顺序：football-data（未受限）→ API-Football 兜底"""
        code = meta.get("football_data")
        fd_ok = bool(code and self.fd_token and not self.fd_disabled)
        if fd_ok:
            entry = self._unav_competitions.get(code)
            if (entry and self._entry_active(entry)) or code in self._denied_competitions:
                fd_ok = False
        if fd_ok:
            return "football_data"
        if self._api_ready(meta):
            return "api_football"
        return None

    def _fd_team_index(self, code: str) -> Optional[List[dict]]:
        payload = self._request("football_data", f"/competitions/{code}/teams", {},
                                kind="team_index")
        teams = (payload or {}).get("teams")
        return teams if isinstance(teams, list) else None

    def _api_team_id(self, aliases: List[str]) -> Optional[int]:
        """API-Football 队名 -> 球队 ID；命中与确认未命中都写入内存缓存。

        - 别名级负结果缓存：接口返回了有效响应但该别名无匹配时记录 None，
          下一场同队不再重复搜索，节省 /teams?search 免费额度；
        - 网络失败/额度不足（payload 为 None）不写负缓存，保留重试机会；
        - 整队级缓存：同一组别名只要确认过结果（含未命中）就直接复用。
        """
        normalized = {normalize_name(alias) for alias in aliases if alias}
        team_key = "api_team_id|" + "|".join(sorted(normalized))
        if team_key in self._memory:
            return self._memory[team_key]

        request_failed = False
        for alias in aliases:
            key = f"api_team|{normalize_name(alias)}"
            if key in self._memory:
                value = self._memory[key]
                if value:
                    self._memory[team_key] = value
                    return value
                continue
            payload = self._request("api_football", "/teams",
                                    {"search": alias}, kind="team_search")
            if payload is None:
                request_failed = True
                continue
            teams = payload.get("response")
            if not isinstance(teams, list):
                request_failed = True
                continue
            candidates = []
            for item in teams:
                team = (item or {}).get("team") or {}
                if team.get("id") and team.get("name"):
                    candidates.append((team["name"], team["id"]))
            hit = self.mapper.match_payload_team(aliases, candidates) if candidates else None
            if hit:
                self._memory[key] = int(hit)
                self._memory[team_key] = int(hit)
                return int(hit)
            # 有效响应但无匹配：负结果缓存，避免重复消耗额度
            self._memory[key] = None

        if not request_failed:
            self._memory[team_key] = None
        return None

    def _resolve_team(self, meta: dict, league: str, team_cn: str,
                      provider: str) -> Optional[dict]:
        alias = self.mapper.resolve(league, team_cn)
        if not alias:
            return None
        if provider == "football_data":
            code = meta.get("football_data")
            if not code:
                return None
            teams = self._fd_team_index(code)
            if not teams:
                return None
            names = [(team.get("name", ""), team.get("id")) for team in teams]
            names += [(team.get("shortName", ""), team.get("id")) for team in teams]
            hit = self.mapper.match_payload_team(alias["aliases"], names)
            return {"id": int(hit)} if hit else None
        team_id = self._api_team_id(alias["aliases"])
        return {"id": team_id} if team_id else None

    def _learn_opponent_alias(self, match, meta: dict, home_alias: Optional[dict],
                              away_alias: Optional[dict]) -> bool:
        """一侧球队未收录时，用同联赛同日赛程反推对手英文名并写回别名表。

        仅在 football-data 返回的赛程里「同一天、已知球队在预期一侧、唯一命中」
        时学习；任何不确定情况均放弃，绝不猜测或伪造映射。
        """
        code = meta.get("football_data")
        if not code:
            return False
        known_is_home = bool(home_alias)
        known_alias = home_alias or away_alias
        if not known_alias:
            return False
        teams = self._fd_team_index(code)
        if not teams:
            return False
        names = [(team.get("name", ""), team.get("id")) for team in teams]
        names += [(team.get("shortName", ""), team.get("id")) for team in teams]
        known_id = self.mapper.match_payload_team(known_alias["aliases"], names)
        if not known_id:
            return False
        date = _safe_date(getattr(match, "match_date", ""))
        if not date:
            return False
        payload = self._request(
            "football_data", "/matches",
            {"competitions": code, "dateFrom": date, "dateTo": date},
            kind="fixtures")
        found = parse_fd_opponent(payload, int(known_id), known_is_home, date)
        if not found:
            return False
        name, opponent_id = found
        unknown_cn = match.away_team if known_is_home else match.home_team
        learned = self.mapper.learn(
            match.league, unknown_cn, [name], source="football_data",
            source_id=opponent_id,
            evidence={"match_date": date,
                      "known_team": match.home_team if known_is_home else match.away_team,
                      "known_side": "home" if known_is_home else "away"})
        if learned:
            self.stats["learned_aliases"] += 1
            log(f"[INFO] 自动学习别名：{match.league} {unknown_cn} -> "
                f"{name} (id {opponent_id})")
        return learned

    # ---------- 对外能力 ----------
    def ensure_match(self, match) -> Optional[dict]:
        """解析双方球队并抓取近期战绩；结果按 match_num 缓存"""
        num = getattr(match, "match_num", "") or getattr(match, "match_id", "")
        if num in self._match_cache:
            return self._match_cache[num]
        if not self.available:
            self._match_cache[num] = None
            return None

        self.stats["matches_considered"] += 1
        planned = self._plan.get(num)
        if planned == "skip":
            self.stats["unmapped_matches"] += 1
            reason = self._plan_reason.get(num, "")
            log(f"[INFO] 计划跳过 {num} {match.home_team} vs "
                f"{match.away_team}（{reason}）")
            self._match_cache[num] = None
            return None
        if planned is None:
            if self._plan_active:
                # 计划外场次（异常兜底）：不打网络，直接跳过
                self._match_cache[num] = None
                return None
            # 未启用计划（兼容旧调用方）：沿用顺序预算
            if self.stats["matches_considered"] > REAL_STATS_MAX_MATCHES_PER_RUN:
                self.stats["budget_skipped_matches"] += 1
                if not self._budget_logged:
                    log(f"[WARN] 单轮真实数据场次达到上限 "
                        f"{REAL_STATS_MAX_MATCHES_PER_RUN} 场，其余场次跳过（可用缓存/下次运行补）")
                    self._budget_logged = True
                self._match_cache[num] = None
                return None

        transport_before = self.calls
        meta = self.mapper.league_meta(match.league)
        known = self.known_skip_reason(match)
        if known:
            self.stats["unmapped_matches"] += 1
            log(f"[INFO] 已知无数据源，跳过 {num} {match.home_team} vs "
                f"{match.away_team}（{known}）")
            self._match_cache[num] = None
            return None
        provider = self._provider_for(meta)
        if provider == "football_data" and meta.get("football_data") in self._denied_competitions:
            self.stats["unmapped_matches"] += 1
            log(f"[INFO] 联赛 {match.league} 不在数据源套餐内，跳过 {num}")
            self._match_cache[num] = None
            return None
        if not provider:
            self.stats["unmapped_matches"] += 1
            log(f"[INFO] 联赛 {match.league} 未覆盖或无可用数据源，跳过 {num}")
            self._match_cache[num] = None
            return None

        home_alias = self.mapper.resolve(match.league, match.home_team)
        away_alias = self.mapper.resolve(match.league, match.away_team)
        if provider == "football_data" and bool(home_alias) != bool(away_alias):
            self._learn_opponent_alias(match, meta, home_alias, away_alias)

        home = self._resolve_team(meta, match.league, match.home_team, provider)
        away = self._resolve_team(meta, match.league, match.away_team, provider)
        if provider == "football_data" and (not home or not away) and self._api_ready(meta):
            # football-data 索引缺队（如升班马）时整场切换到 API-Football
            api_home = self._resolve_team(meta, match.league, match.home_team, "api_football")
            api_away = self._resolve_team(meta, match.league, match.away_team, "api_football")
            if api_home and api_away:
                log(f"[INFO] {num} 球队不在 football-data 索引，改用 API-Football 兜底")
                home, away, provider = api_home, api_away, "api_football"
        if not home or not away:
            self.stats["unmapped_matches"] += 1
            missing = []
            if not home:
                missing.append(match.home_team)
            if not away:
                missing.append(match.away_team)
            log(f"[WARN] 球队映射失败，放弃 {num} {match.home_team} vs "
                f"{match.away_team}（未映射: {'/'.join(missing)}）")
            self._match_cache[num] = None
            return None

        self.stats["mapped_matches"] += 1
        try:
            # 过期条目重试成功后自动移出已知缺口清单
            self._clear_unavailable_on_success(match)
        except Exception:  # noqa: BLE001 清单维护失败不影响分析
            pass
        before = _safe_date(getattr(match, "match_date", ""))
        result = {"provider": provider, "home_id": home["id"],
                  "away_id": away["id"], "home": None, "away": None}

        for side, team_id in (("home", home["id"]), ("away", away["id"])):
            parsed = None
            side_provider = provider
            if provider == "football_data":
                payload = self._request(
                    "football_data", f"/teams/{team_id}/matches",
                    {"status": "FINISHED", "limit": REAL_STATS_FORM_MATCHES},
                    kind="team_matches")
                parsed = parse_fd_team_matches(payload, team_id, before,
                                               REAL_STATS_FORM_MATCHES)
                if parsed is None and self.api_key and not self.api_disabled:
                    aliases = self.mapper.resolve(match.league,
                                                  getattr(match, "home_team" if side == "home" else "away_team"))["aliases"]
                    api_id = self._api_team_id(aliases)
                    if api_id:
                        api_payload = self._request(
                            "api_football", "/fixtures",
                            {"team": api_id, "last": REAL_STATS_FORM_MATCHES},
                            kind="team_matches")
                        parsed = parse_api_fixtures(api_payload, api_id, before,
                                                    REAL_STATS_FORM_MATCHES)
                        side_provider = "api_football"
            else:
                payload = self._request(
                    "api_football", "/fixtures",
                    {"team": team_id, "last": REAL_STATS_FORM_MATCHES},
                    kind="team_matches")
                parsed = parse_api_fixtures(payload, team_id, before,
                                            REAL_STATS_FORM_MATCHES)
            if parsed and parsed.get("recent_form"):
                parsed["source"] = side_provider
                result[side] = parsed
                self.stats["form_ok"] += 1

        if self.calls > transport_before:
            self._transport[num] = "network"
            self.stats["network_served"] += 1
        else:
            self._transport[num] = "cache"
            self.stats["cache_served"] += 1
        self._match_cache[num] = result
        return result

    def fetch_h2h(self, match) -> Optional[H2HRecord]:
        """按需抓取历史交锋；失败返回 None，由分析层跳过该维度"""
        if not self.available:
            return None
        num = getattr(match, "match_num", "") or getattr(match, "match_id", "")
        key = f"h2h|{num}"
        if key in self._memory:
            return self._memory[key]

        info = self.ensure_match(match)
        if not info:
            return None
        transport_before = self.calls
        meta = self.mapper.league_meta(match.league)
        provider = info.get("provider")
        before = _safe_date(getattr(match, "match_date", ""))
        parsed = None
        if self._should_degrade():
            self._memory[key] = None
            return None

        if provider == "football_data":
            payload = self._request(
                "football_data", "/matches",
                {"competitions": meta.get("football_data"),
                 "dateFrom": _shift_date(before, -2), "dateTo": _shift_date(before, 1)},
                kind="fixtures")
            fixture = _find_fixture(payload, info["home_id"], info["away_id"])
            if fixture:
                detail = self._request(
                    "football_data", f"/matches/{fixture}/head2head",
                    {"limit": REAL_STATS_H2H_MATCHES}, kind="h2h")
                parsed = parse_fd_h2h(detail, info["home_id"], before,
                                      REAL_STATS_H2H_MATCHES)
            if parsed is None and self.api_key and not self.api_disabled:
                home_alias = self.mapper.resolve(match.league, match.home_team)
                away_alias = self.mapper.resolve(match.league, match.away_team)
                if home_alias and away_alias:
                    home_api = self._api_team_id(home_alias["aliases"])
                    away_api = self._api_team_id(away_alias["aliases"])
                    if home_api and away_api:
                        api_payload = self._request(
                            "api_football", "/fixtures/headtohead",
                            {"h2h": f"{home_api}-{away_api}",
                             "last": REAL_STATS_H2H_MATCHES}, kind="h2h")
                        parsed = parse_api_h2h(api_payload, home_api, before,
                                               REAL_STATS_H2H_MATCHES)
                        if parsed:
                            provider = "api_football"
        else:
            payload = self._request(
                "api_football", "/fixtures/headtohead",
                {"h2h": f"{info['home_id']}-{info['away_id']}",
                 "last": REAL_STATS_H2H_MATCHES}, kind="h2h")
            parsed = parse_api_h2h(payload, info["home_id"], before,
                                   REAL_STATS_H2H_MATCHES)

        if not parsed:
            self._memory[key] = None
            return None
        record = H2HRecord(
            home_team=match.home_team, away_team=match.away_team,
            total_matches=parsed["total_matches"],
            home_wins=parsed["home_wins"], draws=parsed["draws"],
            away_wins=parsed["away_wins"],
            recent_results=parsed["recent_results"],
            source=provider,
        )
        self.stats["h2h_ok"] += 1
        if self.calls > transport_before:
            self._transport[num] = "network"
        self._memory[key] = record
        return record

    def summary_lines(self) -> List[str]:
        if not self.available:
            return ["真实战绩/交锋：未配置 Key，两路维度整体跳过"]
        quota = ""
        if self.quota_info:
            pieces = [f"{key}={value}" for key, value in self.quota_info.items()]
            quota = "；接口额度头: " + "，".join(pieces)
        lines = [
            f"真实战绩/交锋：映射成功 {self.stats['mapped_matches']} 场，"
            f"映射失败 {self.stats['unmapped_matches']} 场，"
            f"超上限跳过 {self.stats['budget_skipped_matches']} 场"
            + (f"；自动学习别名 {self.stats['learned_aliases']} 个"
               if self.stats.get("learned_aliases") else ""),
            f"真实数据：近期战绩成功 {self.stats['form_ok']} 队，"
            f"历史交锋成功 {self.stats['h2h_ok']} 场；"
            f"API 调用 {self.calls} 次，缓存命中 {self.cache_hits} 次；"
            f"错误 {self.stats['api_errors']} 次{quota}",
            f"本轮来源：网络新抓 {self.stats['network_served']} 场，"
            f"缓存直出 {self.stats['cache_served']} 场",
            f"配额：本轮调用 {self.calls}/{REAL_STATS_MAX_CALLS_PER_RUN} 次，"
            f"今日累计 {self.daily_calls}/{REAL_STATS_DAILY_CALL_CAP} 次"
            f"（剩余 {self.daily_left}）"
            + (f"；API-Football 今日 {self.api_daily_calls}/{API_FOOTBALL_DAILY_CAP} 次"
               f"（剩余 {self.api_daily_left}）" if self.api_key else "")
            + ("；已触发降级（跳过交锋）" if self._degraded else ""),
        ]
        return lines


def _shift_date(date_text: str, days: int) -> str:
    from datetime import datetime, timedelta
    try:
        base = datetime.strptime(date_text, "%Y-%m-%d")
    except ValueError:
        return date_text
    return (base + timedelta(days=days)).strftime("%Y-%m-%d")


def _find_fixture(payload: dict, home_id: int, away_id: int) -> Optional[int]:
    matches = (payload or {}).get("matches")
    if not isinstance(matches, list):
        return None
    for item in matches:
        home = ((item.get("homeTeam") or {}).get("id"))
        away = ((item.get("awayTeam") or {}).get("id"))
        if home == home_id and away == away_id:
            return item.get("id")
    return None
