"""竞彩比分玩法（正确比分）参考板块。

原则：
- 概率只来自竞彩官方比分玩法（crs）真实赔率的去水归一化
  p_i = (1/odds_i) / Σ(1/odds_j)，不使用胜平负概率拆分、泊松推断、
  固定值或随机数；
- 接口没有比分赔率 / 有效选项不足 2 项时，该场不生成推荐，并记录可追溯原因；
- 只做展示：不占资金、不参与串关，对四注票（2/3/4串1 + 参考5串1）无任何影响；
- 结算按常规时间（90 分钟含伤停补时）比分，加时/点球不计入
  （由 results.py 的赛果口径保证）。
"""
import math
import re
from typing import Dict, List

from .config import (
    SCORE_PICK_EXPECTED_OPTIONS, SCORE_PICK_MATCHES, SCORE_PICK_TOP_N,
)
from .models import ScoreOption, ScorePick

# 比分玩法“其他”选项的接口键名 -> 展示标签
OTHER_KEYS = {"s1sh": "胜其他", "s1sd": "平其他", "s1sa": "负其他"}
OTHER_LABELS = tuple(OTHER_KEYS.values())
EXACT_KEY_RE = re.compile(r"^s(\d\d)s(\d\d)$")

# 竞彩比分玩法覆盖的 28 个精确比分（另有胜/平/负其他 3 项，共 31 项）：
#   主队 0–5 球 × 客队 0–2 球；客队 3–5 球 × 主队 0–2 球；外加 3:3。
# 该集合只用于判断“胜其他/平其他/负其他”是否成立，不参与概率计算。
EXACT_SCORES = frozenset(
    [f"{home}:{away}" for home in range(6) for away in range(3)]
    + [f"{home}:{away}" for home in range(3) for away in range(3, 6)]
    + ["3:3"]
)


def parse_crs(raw) -> Dict[str, float]:
    """解析竞彩比分赔率；键转换为 'X:Y' / '胜其他/平其他/负其他'。

    接口原始键形如 s00s00…s05s02、s1sh/s1sd/s1sa，另有 sXXXf 辅助字段与
    元数据（goalLine/updateDate 等），非选项键直接跳过；赔率必须 >1 且有限。
    已转换过的标签键（含 ":" 或“其他”）也可重复解析，保证幂等。
    """
    if not isinstance(raw, dict):
        return {}
    odds: Dict[str, float] = {}
    for key, value in raw.items():
        text = str(key or "")
        if text in OTHER_KEYS:
            label = OTHER_KEYS[text]
        elif text in OTHER_LABELS:
            label = text
        elif text.count(":") == 1 and all(part.isdigit() for part in text.split(":")):
            label = text
        else:
            matched = EXACT_KEY_RE.match(text)
            if not matched:
                continue
            label = f"{int(matched.group(1))}:{int(matched.group(2))}"
        try:
            price = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 1.0:
            continue
        odds[label] = price
    return odds


def normalized_score_options(odds: Dict[str, float]) -> List[ScoreOption]:
    """按比分赔率去水归一化，返回全部选项（去水概率降序，逐项编号）。

    选项不全时按实际返回的选项归一化（分母只含实际选项），并在 ScorePick
    的 option_count / expected_count 中说明，不补默认赔率。
    """
    inverse = {label: 1.0 / price for label, price in odds.items() if price > 1.0}
    total = sum(inverse.values())
    if total <= 0:
        return []
    ordered = sorted(inverse.items(), key=lambda item: (-item[1], item[0]))
    return [
        ScoreOption(rank=index, label=label, odds=float(odds[label]),
                    probability=value / total)
        for index, (label, value) in enumerate(ordered, start=1)
    ]


def build_score_picks(matches, limit: int = SCORE_PICK_MATCHES,
                      top_n: int = SCORE_PICK_TOP_N) -> List[ScorePick]:
    """从已通过强分歧过滤、按综合置信度排序的场次里取前 limit 场。

    每场只保留去水概率最高的 top_n 项（Top1–Top3）；无比分赔率或有效选项
    不足 2 项时标记 missing 并写明原因，绝不填充。
    """
    picks: List[ScorePick] = []
    for match in list(matches)[:max(0, int(limit))]:
        odds = parse_crs(getattr(match, "crs_odds", None) or {})
        pick = ScorePick(
            match_id=getattr(match, "match_id", "") or "",
            match_num=getattr(match, "match_num", "") or "",
            league=getattr(match, "league", "") or "",
            home_team=getattr(match, "home_team", "") or "",
            away_team=getattr(match, "away_team", "") or "",
            match_date=getattr(match, "match_date", "") or "",
            match_time=getattr(match, "match_time", "") or "",
            option_count=len(odds),
            expected_count=SCORE_PICK_EXPECTED_OPTIONS,
        )
        options = normalized_score_options(odds)
        if not odds:
            pick.status = "missing"
            pick.missing_reason = "比分赔率未获取"
        elif len(options) < 2:
            pick.status = "missing"
            pick.missing_reason = f"比分赔率有效选项不足（仅 {len(odds)} 项）"
        else:
            pick.options = options[:max(1, int(top_n))]
        picks.append(pick)
    return picks


def settle_score_option(label: str, home_goals: int, away_goals: int) -> bool:
    """按常规时间比分判断某个比分选项是否命中。

    “胜其他/平其他/负其他”= 对应赛果且比分不在 28 个精确比分集合内。
    """
    score = f"{int(home_goals)}:{int(away_goals)}"
    if label == "胜其他":
        return home_goals > away_goals and score not in EXACT_SCORES
    if label == "平其他":
        return home_goals == away_goals and score not in EXACT_SCORES
    if label == "负其他":
        return home_goals < away_goals and score not in EXACT_SCORES
    return label == score
