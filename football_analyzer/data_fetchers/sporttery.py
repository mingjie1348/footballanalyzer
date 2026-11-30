"""
竞彩官网数据抓取
"""
import urllib.request
import json
import http.cookiejar
import math
import time
from typing import List
from datetime import datetime
from ..models import Match
from ..score_picks import parse_crs
from ..config import (
    SPORTTERY_API, SPORTTERY_MAIN, SPORTTERY_POOL_CODES,
    SPORTTERY_CHANNEL, REQUEST_HEADERS, REQUEST_TIMEOUT,
    REQUEST_RETRIES, REQUEST_RETRY_BACKOFF,
)
from ..infra import HttpClient


def log(msg):
    print(msg, flush=True)


class SportteryFetcher:
    """竞彩官网数据抓取器"""

    def __init__(self, init_session: bool = True):
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj)
        )
        self.http = HttpClient(
            "sporttery", retries=REQUEST_RETRIES, backoff=REQUEST_RETRY_BACKOFF,
            timeout=REQUEST_TIMEOUT, max_backoff=REQUEST_RETRY_BACKOFF * 2,
        )
        if init_session:
            self._init_session()

    def _init_session(self):
        """初始化会话，获取cookies（失败不阻断后续请求）"""
        # 回放模式不产生真实网络请求，也不需要会话；直接跳过
        if self.http.replay_dir is not None:
            return
        result = self.http.get_text(
            SPORTTERY_MAIN, kind="session", headers=REQUEST_HEADERS,
            opener=self.opener)
        if result.ok:
            log("[OK] 竞彩官网会话初始化成功")
        else:
            log(f"[WARN] 竞彩官网会话初始化失败（已重试{result.attempts}次）: "
                f"{result.error.message if result.error else '未知错误'}")

    def _read_json(self, url, headers):
        """带重试的JSON请求；全部失败时抛出异常"""
        result = self.http.get_json(
            url, kind="matches", headers=headers, opener=self.opener)
        if result.ok:
            return result.payload
        raise RuntimeError(
            f"重试{result.attempts}次仍失败: "
            f"{result.error.message if result.error else '未知错误'}")

    def fetch_matches(self) -> List[Match]:
        """获取所有可购买的竞彩比赛"""
        try:
            url = f"{SPORTTERY_API}?poolCode={SPORTTERY_POOL_CODES}&channel={SPORTTERY_CHANNEL}"
            headers = {
                **REQUEST_HEADERS,
                "Referer": SPORTTERY_MAIN,
            }
            data = self._read_json(url, headers)
        except Exception as e:
            log(f"[ERROR] 抓取竞彩数据失败: {e}")
            return []

        try:
            if not data.get("success"):
                error_msg = data.get('errorMessage', '')
                log(f"[ERROR] API返回错误: {error_msg}")
                return []

            value = data.get("value") or {}
            match_list = value.get("matchInfoList") or []
            if not isinstance(match_list, list):
                log("[ERROR] API返回的 matchInfoList 结构异常")
                return []

            matches = []
            for day_data in match_list:
                if not isinstance(day_data, dict):
                    continue
                sub_matches = day_data.get("subMatchList") or []
                if not isinstance(sub_matches, list):
                    continue
                for m in sub_matches:
                    if not isinstance(m, dict):
                        continue
                    match = self._parse_match(m)
                    if match:
                        matches.append(match)

            count = len(matches)
            log(f"[OK] 获取到 {count} 场比赛")
            return matches
        except Exception as e:
            log(f"[ERROR] 解析竞彩数据失败: {e}")
            return []

    @staticmethod
    def _parse_line(raw) -> str:
        """归一化让球盘口线（主队视角，保留符号，如 '-1' / '+2'）。

        竞彩 hhad.goalLine 的符号约定：主队让球为负、主队受让为正；
        这里只做文本归一化，不换算数值、不补默认值。
        """
        if raw in (None, ""):
            return ""
        text = str(raw).strip().replace("−", "-").replace("＋", "+")
        try:
            value = float(text)
        except ValueError:
            return ""
        if not math.isfinite(value):
            return ""
        if value == 0:
            return "0"
        sign = "-" if value < 0 else "+"
        text = f"{abs(value):g}"
        return f"{sign}{text}"

    @staticmethod
    def _parse_odds(raw, with_line: bool = False) -> dict:
        """解析一组赔率；任一关键赔率缺失/非法时返回空字典"""
        if not isinstance(raw, dict):
            return {}
        odds = {}
        for key in ("h", "d", "a"):
            try:
                value = float(raw.get(key))
            except (TypeError, ValueError):
                return {}
            if not math.isfinite(value) or value <= 1.0:  # 十进制赔率必须大于1
                return {}
            odds[key] = value
        if with_line:
            odds["line"] = SportteryFetcher._parse_line(raw.get("goalLine"))
        return odds

    def _parse_match(self, m: dict) -> Match:
        """解析单场比赛数据"""
        try:
            had_odds = self._parse_odds(m.get("had"))
            raw_hhad = m.get("hhad") or {}
            hhad_odds = self._parse_odds(raw_hhad, with_line=True)
            # 盘口线单独留字段：快照落盘 / 展示 / 结算统一从这里取，缺数据保持空字符串
            hhad_line = self._parse_line(raw_hhad.get("goalLine"))
            # 缺线原因：整块缺失 / 赔率非法 / 有赔率但没盘口线；有盘口线时置空
            if not raw_hhad:
                hhad_missing = "missing_in_response"
            elif not hhad_odds:
                hhad_missing = "invalid_odds"
            elif not hhad_line:
                hhad_missing = "no_goal_line"
            else:
                hhad_missing = ""
            # 比分玩法赔率：缺失时置空并保留该场（比分推荐会单独标注原因），
            # 不影响胜平负/让球分析与四注票
            crs_odds = parse_crs(m.get("crs"))

            # 两个市场都没有有效赔率时跳过，避免后续分析报错
            if not had_odds and not hhad_odds:
                log(f"[WARN] 跳过无有效赔率的比赛: {m.get('matchNumStr', '')} "
                    f"{m.get('homeTeamAbbName', '')} vs {m.get('awayTeamAbbName', '')}")
                return None

            match = Match(
                match_id=str(m.get("matchId") or m.get("matchNum") or m.get("matchNumStr", "")),
                match_num=m.get("matchNumStr", ""),
                league=m.get("leagueAbbName", ""),
                home_team=m.get("homeTeamAbbName", ""),
                away_team=m.get("awayTeamAbbName", ""),
                home_rank=m.get("homeRank", ""),
                away_rank=m.get("awayRank", ""),
                match_date=m.get("matchDate", ""),
                match_time=m.get("matchTime", ""),
                status=m.get("matchStatus", ""),
                had_odds=had_odds,
                hhad_odds=hhad_odds,
                hhad_line=hhad_line,
                hhad_missing=hhad_missing,
                crs_odds=crs_odds,
            )
            return match

        except Exception as e:
            log(f"[WARN] 解析比赛数据失败: {e}")
            return None

    def filter_purchasable_matches(self, matches: List[Match]) -> List[Match]:
        """过滤出当前可购买的比赛"""
        now = datetime.now()
        purchasable = []
        unparsed = 0

        for m in matches:
            if (m.status or "").strip().lower() != "selling":
                continue
            match_dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    match_dt = datetime.strptime(f"{m.match_date} {m.match_time}", fmt)
                    break
                except ValueError:
                    continue
            if match_dt is None:
                # 时间格式异常时保留比赛，避免因数据格式变化漏掉整轮赛事
                unparsed += 1
                purchasable.append(m)
                continue
            if match_dt > now or (now - match_dt).total_seconds() < 1800:
                purchasable.append(m)

        count = len(purchasable)
        log(f"[OK] 过滤后剩余 {count} 场可购买比赛")
        if unparsed:
            log(f"[WARN] {unparsed} 场比赛时间格式无法解析，已按可购买保留")
        return purchasable
