"""严格的常规时间比分解析，供数据源、快照与结算共同使用。"""
import re
from typing import Dict, Optional, Tuple

_RESULT_CODES = ("h", "d", "a")
_SCORE_RE = re.compile(r"^([0-9]+):([0-9]+)$")


def goal_count(value) -> Optional[int]:
    """只接受非负整数或十进制整数字符串，拒绝布尔值和浮点数。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        count = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        try:
            count = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return count if count >= 0 else None


def outcome_for(home_goals: int, away_goals: int) -> str:
    return "h" if home_goals > away_goals else "d" if home_goals == away_goals else "a"


def parse_score_text(value) -> Optional[Tuple[str, str]]:
    if not isinstance(value, str):
        return None
    matched = _SCORE_RE.fullmatch(value.strip())
    if not matched:
        return None
    home = goal_count(matched.group(1))
    away = goal_count(matched.group(2))
    if home is None or away is None:
        return None
    return outcome_for(home, away), f"{home}:{away}"


def parse_score_payload(score: Dict) -> Optional[Tuple[str, str]]:
    """加时/点球只取常规时间；其余来源优先常规时间，再取全场。"""
    if not isinstance(score, dict):
        return None
    duration = str(score.get("duration") or "REGULAR").strip().upper()
    keys = ("regularTime",) if duration in ("EXTRA_TIME", "PENALTY_SHOOTOUT") \
        else ("regularTime", "fullTime")
    for key in keys:
        part = score.get(key)
        if not isinstance(part, dict):
            continue
        home = goal_count(part.get("home"))
        away = goal_count(part.get("away"))
        if home is None or away is None:
            continue
        return outcome_for(home, away), f"{home}:{away}"
    return None


def valid_result(value) -> bool:
    return value in _RESULT_CODES
