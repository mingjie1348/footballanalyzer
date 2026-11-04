"""
第二路欧赔抓取与赛事匹配

数据源: 中国足彩网(https://live.zgzcw.com/) 列表页内的“平均欧赔”。
- 无需登录/密钥，仅抓取公开页面，按日期低频请求（最多 5 页，页间间隔见配置）。
- 与 sporttery 抓取完全解耦：本模块只接收 Match 列表，返回以 match_id 为键的 EuroOdds。
- 任何请求/解析/匹配失败都只降级为空结果，不抛出异常，主流程继续使用竞彩赔率。
"""
import html
import math
import re
import time
import urllib.request
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional

from ..config import (
    EURO_ODDS_BASE_URL, EURO_ODDS_SOURCE_NAME, EURO_ODDS_MAX_DATES,
    EURO_ODDS_PAGE_DELAY, REQUEST_TIMEOUT, REQUEST_RETRIES, REQUEST_RETRY_BACKOFF,
)
from ..infra import HttpClient
from ..models import EuroOdds, Match


def log(msg):
    print(msg, flush=True)


class EuroOddsFetcher:
    """公开平均欧赔抓取器（第二路交叉校验源）"""

    _ROW_RE = re.compile(r'<tr class="matchTr" matchid="(\d+)">(.*?)</tr>', re.S)
    _DATE_RE = re.compile(r'<td class="matchDate"[^>]*date="([^"]+)"')
    _LEAGUE_RE = re.compile(r'<td class="matchType"><a[^>]*>.*?<span[^>]*>([^<]+)</span>', re.S)
    _HOME_RE = re.compile(r'<span class="sptr">.*?<a[^>]*>([^<]+)</a>', re.S)
    _AWAY_RE = re.compile(r'<span class="sptl">.*?<a[^>]*>([^<]+)</a>', re.S)
    _ODDS_RE = re.compile(r'<div class="oupei">(.*?)</div>', re.S)
    _SPAN_RE = re.compile(r'<span>([0-9.]+)</span>')

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": EURO_ODDS_BASE_URL,
        }
        self.http = HttpClient(
            "euro_odds", retries=REQUEST_RETRIES, backoff=REQUEST_RETRY_BACKOFF,
            timeout=REQUEST_TIMEOUT, max_backoff=REQUEST_RETRY_BACKOFF * 2,
        )

    def fetch_for_matches(self, matches: List[Match]) -> Dict[str, EuroOdds]:
        """为可分析比赛匹配第二路欧赔；失败时返回空字典"""
        candidates = [m for m in matches if self._has_valid_had(m)]
        if not candidates:
            log("[WARN] 无可用的竞彩胜平负赔率，跳过欧赔交叉校验")
            return {}

        dates = sorted({m.match_date for m in candidates if m.match_date})
        if not dates:
            log("[WARN] 比赛缺少日期，无法抓取欧赔交叉源")
            return {}
        if len(dates) > EURO_ODDS_MAX_DATES:
            log(f"[WARN] 比赛跨 {len(dates)} 个日期，超过上限 {EURO_ODDS_MAX_DATES}，"
                f"仅抓取前 {EURO_ODDS_MAX_DATES} 天")
            dates = dates[:EURO_ODDS_MAX_DATES]

        rows = {}
        for i, date in enumerate(dates):
            page_rows = self._fetch_date(date)
            for row in page_rows:
                rows.setdefault(row["id"], row)
            if i < len(dates) - 1:
                time.sleep(EURO_ODDS_PAGE_DELAY)

        if not rows:
            log("[WARN] 欧赔交叉源未返回可用数据，自动退回仅使用竞彩赔率")
            return {}

        by_datetime = defaultdict(list)
        for row in rows.values():
            by_datetime[row["datetime"]].append(row)

        fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        result: Dict[str, EuroOdds] = {}
        for match in candidates:
            row = self._best_row(match, by_datetime.get(self._match_datetime(match), []))
            if not row:
                continue
            key = match.match_id or match.match_num
            result[key] = EuroOdds(
                source=EURO_ODDS_SOURCE_NAME,
                home=row["odds"][0],
                draw=row["odds"][1],
                away=row["odds"][2],
                fetched_at=fetched_at,
            )

        log(f"[OK] 欧赔交叉源匹配 {len(result)}/{len(candidates)} 场"
            f"（{EURO_ODDS_SOURCE_NAME}，抓取 {len(dates)} 个日期页）")
        return result

    @staticmethod
    def _match_datetime(match: Match) -> str:
        date = (match.match_date or "").strip()
        mtime = (match.match_time or "").strip()
        if not mtime:
            return date
        if len(mtime) == 5:
            mtime += ":00"
        return f"{date} {mtime}"

    @staticmethod
    def _has_valid_had(match: Match) -> bool:
        if not match.had_odds:
            return False
        for key in ("h", "d", "a"):
            try:
                value = float(match.had_odds.get(key))
            except (TypeError, ValueError):
                return False
            if not math.isfinite(value) or value <= 1.0:
                return False
        return True

    def _fetch_date(self, date: str) -> List[dict]:
        today = datetime.now().strftime("%Y-%m-%d")
        url = EURO_ODDS_BASE_URL if date == today else f"{EURO_ODDS_BASE_URL}?date={date}"
        text = self._get(url)
        if text is None:
            return []
        rows = self._parse_rows(text)
        if not rows:
            log(f"[WARN] 欧赔交叉源 {date} 页面未解析到赔率数据")
        return rows

    def _get(self, url: str) -> Optional[str]:
        result = self.http.get_text(url, kind="list_page", headers=self.headers)
        if result.ok:
            return result.text
        log(f"[WARN] 欧赔交叉源请求失败（已重试{result.attempts}次）: "
            f"{result.error.message if result.error else '未知错误'}")
        return None

    def _parse_rows(self, text: str) -> List[dict]:
        rows = []
        for match_id, body in self._ROW_RE.findall(text):
            date = self._DATE_RE.search(body)
            league = self._LEAGUE_RE.search(body)
            home = self._HOME_RE.search(body)
            away = self._AWAY_RE.search(body)
            odds_block = self._ODDS_RE.search(body)
            if not (date and home and away and odds_block):
                continue
            try:
                odds = [float(x) for x in self._SPAN_RE.findall(odds_block.group(1))[:3]]
            except (TypeError, ValueError):
                continue
            if len(odds) != 3 or any(not math.isfinite(o) or o <= 1.0 for o in odds):
                continue
            rows.append({
                "id": match_id,
                "datetime": date.group(1).strip(),
                "league": html.unescape(league.group(1).strip()) if league else "",
                "home": html.unescape(home.group(1).strip()),
                "away": html.unescape(away.group(1).strip()),
                "odds": odds,
            })
        return rows

    def _best_row(self, match: Match, candidates: List[dict]) -> Optional[dict]:
        if not candidates:
            return None

        scored = []
        for row in candidates:
            team_score = (self._name_similarity(match.home_team, row["home"]) +
                          self._name_similarity(match.away_team, row["away"]))
            league_score = self._name_similarity(match.league, row["league"])
            odds_score = -self._market_distance(match.had_odds, row["odds"])
            scored.append((team_score, league_score, odds_score, row))
        scored.sort(key=lambda item: item[:3], reverse=True)

        best, second = scored[0], (scored[1] if len(scored) > 1 else None)
        # 队名相似度太低说明很可能不是同一场，宁可不匹配
        if best[0] < 0.8:
            return None
        # 多候选且队名/联赛都无法区分时，放弃匹配，避免把别场赔率串进来
        if second and best[0] - second[0] < 0.3 and best[1] - second[1] < 0.2:
            return None
        return best[3]

    @staticmethod
    def _normalize_name(name: str) -> str:
        text = re.sub(r"[^\u4e00-\u9fff]", "", name or "")
        for word in ("足球俱乐部", "俱乐部", "足球"):
            text = text.replace(word, "")
        return text

    @classmethod
    def _name_similarity(cls, left: str, right: str) -> float:
        a, b = cls._normalize_name(left), cls._normalize_name(right)
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        if a in b or b in a:
            return 0.9
        return len(set(a) & set(b)) / len(set(a) | set(b))

    @staticmethod
    def _market_distance(jc_odds: Dict[str, float], external: List[float]) -> float:
        """两路赔率去水概率的最大方向差；仅用于同名候选的排序"""
        try:
            jc = [float(jc_odds[key]) for key in ("h", "d", "a")]
        except (KeyError, TypeError, ValueError):
            return 1.0
        if any(o <= 1.0 or not math.isfinite(o) for o in jc + external):
            return 1.0
        jc_probs = EuroOddsFetcher._probs(jc)
        ext_probs = EuroOddsFetcher._probs(external)
        return max(abs(a - b) for a, b in zip(jc_probs, ext_probs))

    @staticmethod
    def _probs(odds: List[float]) -> List[float]:
        inverse = [1.0 / o for o in odds]
        total = sum(inverse)
        return [x / total for x in inverse]
