"""天气数据抓取 (Open-Meteo, 免费无需API Key)

按主队所在城市 + 开赛时段查询逐小时预报；城市或开赛时间无法确认时返回
None，由分析层跳过天气维度，不使用“当前天气”或默认城市冒充比赛天气。
"""
import json
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Dict, Optional, Tuple

from ..models import WeatherInfo
from ..config import (
    OPEN_METEO_API, REQUEST_TIMEOUT, REQUEST_RETRIES, REQUEST_RETRY_BACKOFF,
    TEAM_CITIES,
)
from ..infra import HttpClient

# 竞彩展示的比赛时间按北京时间；直接按该时区请求，避免场地时区换算偏差
FORECAST_TIMEZONE = "Asia/Shanghai"


def log(msg):
    print(msg, flush=True)


class WeatherFetcher:
    """天气数据抓取器（按城市/日期缓存逐小时预报）"""

    def __init__(self):
        self.city_coords = {
            # 挪超
            "Oslo": (59.91, 10.75),
            "Bergen": (60.39, 5.32),
            "Stavanger": (58.97, 5.73),
            "Trondheim": (63.43, 10.39),
            "Molde": (62.73, 7.16),
            "Bodo": (67.28, 14.40),
            "Lillestrom": (59.95, 11.05),
            "Sarpsborg": (59.28, 11.11),
            "Tromso": (69.65, 18.96),
            "Hamar": (60.79, 11.08),
            "Kristiansund": (63.11, 7.73),
            "Haugesund": (59.41, 5.27),
            "Skien": (59.21, 9.61),
            "Drammen": (59.74, 10.20),
            "Sandefjord": (59.13, 10.22),
            "Fredrikstad": (59.22, 10.94),
            # 芬超
            "Helsinki": (60.17, 24.94),
            "Turku": (60.45, 22.27),
            "Lahti": (60.98, 25.66),
            "Valkeakoski": (61.26, 24.03),
            "Tampere": (61.50, 23.79),
            "Seinajoki": (62.79, 22.84),
            "Vaasa": (63.10, 21.61),
            "Mariehamn": (60.10, 19.94),
            "Kuopio": (62.89, 27.68),
            "Kotka": (60.47, 26.94),
            "Pietarsaari": (63.67, 22.70),
            # 瑞超
            "Stockholm": (59.33, 18.07),
            "Gothenburg": (57.71, 11.97),
            "Malmo": (55.61, 13.00),
            "Norrkoping": (58.59, 16.19),
            "Boras": (57.72, 12.94),
            "Hallevik": (56.18, 14.78),
            "Uppsala": (59.86, 17.64),
            "Degerfors": (59.24, 14.43),
            "Varnamo": (57.19, 14.04),
            "Vaxjo": (56.88, 14.80),
            "Halmstad": (56.67, 12.86),
            # 韩职
            "Seoul": (37.57, 126.98),
            "Busan": (35.18, 129.08),
            "Incheon": (37.46, 126.70),
            "Ulsan": (35.54, 129.31),
            "Jeonju": (35.82, 127.15),
            "Pohang": (36.02, 129.34),
            "Chuncheon": (37.88, 127.73),
            "Daegu": (35.87, 128.60),
            "Gwangju": (35.16, 126.85),
            "Suwon": (37.26, 127.03),
            "Jeju": (33.50, 126.53),
            "Daejeon": (36.35, 127.38),
            "Gimcheon": (36.13, 128.11),
            # 英超
            "London": (51.51, -0.13),
            "Manchester": (53.48, -2.24),
            "Liverpool": (53.41, -2.98),
            "Birmingham": (52.49, -1.89),
            "Brighton": (50.82, -0.14),
            "Bournemouth": (50.72, -1.88),
            "Leeds": (53.80, -1.55),
            "Newcastle": (54.98, -1.61),
            "Nottingham": (52.95, -1.15),
            "Sheffield": (53.38, -1.47),
            "Burnley": (53.79, -2.24),
            "Luton": (51.88, -0.42),
            # 西甲
            "Barcelona": (41.39, 2.17),
            "Madrid": (40.42, -3.70),
            "Seville": (37.39, -5.98),
            "A Coruna": (43.36, -8.41),
            "Bilbao": (43.26, -2.93),
            "Vitoria": (42.85, -2.67),
            "Pamplona": (42.81, -1.64),
            "Elche": (38.27, -0.70),
            "Valencia": (39.47, -0.38),
            "Vigo": (42.24, -8.72),
            "Granada": (37.18, -3.60),
            "Palma": (39.57, 2.65),
            "Las Palmas": (28.12, -15.44),
            "Cadiz": (36.53, -6.29),
            "Villarreal": (39.94, -0.10),
            # 德甲
            "Munich": (48.14, 11.58),
            "Dortmund": (51.51, 7.47),
            "Leverkusen": (51.05, 7.02),
            "Leipzig": (51.34, 12.37),
            "Stuttgart": (48.78, 9.18),
            "Frankfurt": (50.11, 8.68),
            "Monchengladbach": (51.19, 6.44),
            "Sinsheim": (49.27, 8.88),
            "Bremen": (53.08, 8.80),
            "Gelsenkirchen": (51.52, 7.09),
            "Augsburg": (48.37, 10.90),
            "Freiburg": (47.99, 7.85),
            "Berlin": (52.52, 13.40),
            "Cologne": (50.94, 6.96),
            "Hamburg": (53.55, 9.99),
            "Hanover": (52.37, 9.73),
            "Paderborn": (51.72, 8.75),
            "Kiel": (54.32, 10.14),
            # 意甲
            "Milan": (45.46, 9.19),
            "Turin": (45.07, 7.69),
            "Naples": (40.85, 14.27),
            "Rome": (41.90, 12.50),
            "Bergamo": (45.70, 9.67),
            "Sassuolo": (44.55, 10.79),
            "Florence": (43.77, 11.25),
            "Bologna": (44.49, 11.34),
            "Udine": (46.07, 13.24),
            "Genoa": (44.41, 8.93),
            "Venice": (45.44, 12.32),
            "Cagliari": (39.22, 9.12),
            "Lecce": (40.35, 18.17),
            "Frosinone": (41.64, 13.35),
            "Monza": (45.58, 9.27),
            "Parma": (44.80, 10.33),
            "Empoli": (43.72, 10.95),
            "Como": (45.81, 9.09),
            # 法甲
            "Paris": (48.86, 2.35),
            "Marseille": (43.30, 5.37),
            "Monaco": (43.74, 7.42),
            "Lyon": (45.76, 4.84),
            "Lille": (50.63, 3.06),
            "Nice": (43.71, 7.26),
            "Rennes": (48.12, -1.68),
            "Strasbourg": (48.57, 7.75),
            "Lens": (50.43, 2.83),
            "Nantes": (47.22, -1.55),
            "Reims": (49.26, 4.03),
            "Toulouse": (43.60, 1.44),
            "Saint-Etienne": (45.44, 4.39),
            "Clermont": (45.78, 3.08),
            "Le Havre": (49.49, 0.11),
            "Saint-Ouen": (48.91, 2.33),
            "Nancy": (48.69, 6.18),
        }
        self._hourly_cache: Dict[Tuple[str, str], Optional[dict]] = {}
        self._weather_cache: Dict[Tuple[str, str], Optional[WeatherInfo]] = {}
        self.http = HttpClient(
            "open_meteo", retries=REQUEST_RETRIES, backoff=REQUEST_RETRY_BACKOFF,
            timeout=REQUEST_TIMEOUT, max_backoff=REQUEST_RETRY_BACKOFF * 2,
        )

    @staticmethod
    def city_for_match(match) -> Optional[str]:
        """按主队确定比赛城市；未收录的联赛/球队返回 None（不猜城市）

        先在当前联赛精确查找；欧冠/欧联等跨联赛杯赛再按球队名跨联赛查找，
        只有唯一城市时才采用（同名球队跨联赛且城市不同则放弃）。
        """
        league = str(getattr(match, "league", "") or "").strip()
        home = str(getattr(match, "home_team", "") or "").strip()
        if not league or not home:
            return None
        direct = TEAM_CITIES.get(league, {}).get(home)
        if direct:
            return direct
        cities = {
            city
            for teams in TEAM_CITIES.values()
            for team_name, city in teams.items()
            if team_name == home
        }
        return cities.pop() if len(cities) == 1 else None

    @staticmethod
    def kickoff_of(match) -> Optional[datetime]:
        """由比赛日期与北京时间解析开赛时刻；无法解析返回 None"""
        date_text = str(getattr(match, "match_date", "") or "")[:10]
        time_text = str(getattr(match, "match_time", "") or "")[:5]
        try:
            return datetime.strptime(f"{date_text} {time_text}", "%Y-%m-%d %H:%M")
        except ValueError:
            return None

    def fetch_for_match(self, match) -> Optional[WeatherInfo]:
        """按主队城市 + 开赛时段查询天气；缺城市/缺开赛时间则跳过"""
        city = self.city_for_match(match)
        if not city:
            return None
        kickoff = self.kickoff_of(match)
        if kickoff is None:
            log(f"[WARN] {match.home_team} 开赛时间无法解析，跳过天气维度")
            return None
        return self.fetch_weather(city, kickoff)

    def fetch_weather(self, city: str, kickoff: datetime) -> Optional[WeatherInfo]:
        """获取指定城市在开赛时刻的天气（失败返回 None，不伪造默认天气）"""
        cache_key = (city, kickoff.strftime("%Y-%m-%dT%H"))
        if cache_key in self._weather_cache:
            return self._weather_cache[cache_key]

        if city not in self.city_coords:
            log(f"[WARN] 未找到城市 {city} 的坐标信息，跳过天气维度")
            self._weather_cache[cache_key] = None
            return None

        hourly = self._get_hourly(city, kickoff.strftime("%Y-%m-%d"))
        if not hourly:
            self._weather_cache[cache_key] = None
            return None

        times = hourly.get("time") or []
        target = kickoff.strftime("%Y-%m-%dT%H:00")
        if target not in times:
            log(f"[WARN] {city} {target} 不在预报范围内，跳过天气维度")
            self._weather_cache[cache_key] = None
            return None
        index = times.index(target)

        try:
            temp = float(hourly["temperature_2m"][index])
            wind = float(hourly["wind_speed_10m"][index])
            precip = float(hourly["precipitation"][index])
            code = int(hourly["weather_code"][index])
        except (KeyError, IndexError, TypeError, ValueError):
            log(f"[WARN] 获取 {city} 开赛天气失败: 数据字段格式异常")
            self._weather_cache[cache_key] = None
            return None

        if (not all(math.isfinite(value) for value in (temp, wind, precip)) or
                wind < 0 or precip < 0):
            log(f"[WARN] 获取 {city} 开赛天气失败: 数值超出合法范围")
            self._weather_cache[cache_key] = None
            return None

        condition = self._code_to_condition(code)
        info = WeatherInfo(
            city=city, temperature=temp, wind_speed=wind,
            precipitation=precip, condition=condition,
            impact=self._assess_impact(temp, wind, precip, condition),
        )
        self._weather_cache[cache_key] = info
        return info

    def _get_hourly(self, city: str, date_text: str) -> Optional[dict]:
        """按城市+日期抓取逐小时预报；同一城市同一天只请求一次"""
        cache_key = (city, date_text)
        if cache_key in self._hourly_cache:
            return self._hourly_cache[cache_key]

        lat, lon = self.city_coords[city]
        query = urllib.parse.urlencode({
            "latitude": lat,
            "longitude": lon,
            "hourly": "temperature_2m,precipitation,wind_speed_10m,weather_code",
            "timezone": FORECAST_TIMEZONE,
            "start_date": date_text,
            "end_date": date_text,
        })
        url = f"{OPEN_METEO_API}?{query}"
        result = self.http.get_json(
            url, kind="hourly", headers={"User-Agent": "Mozilla/5.0"})

        data = result.payload if result.ok else None
        last_error = result.error
        hourly = data.get("hourly") if isinstance(data, dict) else None
        if not isinstance(hourly, dict) or not hourly.get("time"):
            log(f"[WARN] 获取 {city} {date_text} 逐小时预报失败: "
                f"{last_error.message if last_error else '返回数据缺少 hourly 字段'}")
            self._hourly_cache[cache_key] = None
            return None
        self._hourly_cache[cache_key] = hourly
        return hourly

    def _code_to_condition(self, code: int) -> str:
        if code == 0: return "晴朗"
        elif code in [1, 2, 3]: return "多云"
        elif code in [45, 48]: return "雾"
        elif code in [51, 53, 55, 56, 57]: return "毛毛雨"
        elif code in [61, 63, 65, 66, 67]: return "雨"
        elif code in [71, 73, 75, 77]: return "雪"
        elif code in [80, 81, 82]: return "阵雨"
        elif code in [85, 86]: return "阵雪"
        elif code in [95, 96, 99]: return "雷暴"
        return "未知"

    def _assess_impact(self, temp, wind, precip, condition):
        impacts = []
        if temp > 30: impacts.append("高温可能导致球员疲劳")
        elif temp < 5: impacts.append("低温可能影响球员发挥")
        if wind > 40: impacts.append("大风严重影响传球和射门")
        elif wind > 25: impacts.append("较强风力可能影响长传")
        if precip > 10: impacts.append("大雨导致场地湿滑，利好防守")
        elif precip > 2: impacts.append("小雨可能影响控球")
        if "雷暴" in condition: impacts.append("雷暴可能导致比赛中断")
        if "雪" in condition: impacts.append("雪天影响视线和控球")
        return "; ".join(impacts) if impacts else "天气良好，无明显影响"
