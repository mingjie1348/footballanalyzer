"""混合过关参考组合。

规则依据（中国竞彩网帮助中心《混合过关详解》《自由过关详解》）：
- 只有同一运动项目内的不同比赛、不同玩法可以混合串关；
- 同一场比赛只能选择 1 个玩法，同场多个玩法不能串在一票；
- 过关至少 2 场；含比分（上限 4 关）时整票关数上限按“木桶原则”取最低者，
  因此本组合最多 4 腿。

本模块只生成展示用参考组合：投入 0 元，不占资金、不参与三注选腿。
所有概率均来自对应玩法真实赔率的全选项去水归一化；赔率缺失时跳过该玩法。
"""
import math
from typing import List, Optional, Tuple

from .config import (
    BETTING_CONFIG,
    MIXED_PARLAY_LEG_ODDS_MAX,
    MIXED_PARLAY_LEG_ODDS_MIN,
    MIXED_PARLAY_MAX_LEGS,
    MIXED_PARLAY_MIN_LEGS,
    MIXED_PARLAY_TOTAL_ODDS_MAX,
    MIXED_PARLAY_TOTAL_ODDS_MIN,
    SCORE_PICK_EXPECTED_OPTIONS,
)
from .models import Match, MixedLeg, MixedParlay
from .score_picks import normalized_score_options, parse_crs

_PICK_DESC = {"h": "主胜", "d": "平局", "a": "客胜"}
_MARKET_PRIORITY = {"had": 2, "hhad": 1, "crs": 0}
_CRS_LOW_ODDS = 8.0  # 比分腿低赔/高赔的分界，仅用于理由标签


def _handicap_line(match: Match) -> str:
    for raw in (getattr(match, "hhad_line", ""),
                (getattr(match, "hhad_odds", None) or {}).get("line")):
        if raw not in (None, ""):
            text = str(raw).strip().replace("−", "-").replace("＋", "+")
            try:
                value = float(text)
            except ValueError:
                continue
            if math.isfinite(value):
                return text
    return ""


def _reason(market: str, odds: float, probability: float) -> str:
    if market == "crs":
        return "比分低赔" if odds <= _CRS_LOW_ODDS else "比分高赔"
    if probability >= 0.50:
        return "高概率腿"
    if odds >= 3.00:
        return "高赔博冷"
    return "均衡腿"


def _book_leg(match: Match, book, market: str, label: str) -> Optional[MixedLeg]:
    """胜平负 / 让球胜平负：三选一取去水概率最高者"""
    try:
        prices = {key: float(book[key]) for key in ("h", "d", "a")}
    except (KeyError, TypeError, ValueError):
        return None
    if any(not math.isfinite(price) or price <= 1.0 for price in prices.values()):
        return None
    inverse = {key: 1.0 / price for key, price in prices.items()}
    total = sum(inverse.values())
    if total <= 0:
        return None
    pick, probability = "h", -1.0
    for key in ("h", "d", "a"):
        value = inverse[key] / total
        if value > probability:
            pick, probability = key, value
    return MixedLeg(
        match=match,
        market=market,
        market_label=label,
        pick=pick,
        pick_desc=_PICK_DESC[pick],
        odds=prices[pick],
        probability=probability,
        reason=_reason(market, prices[pick], probability),
    )


def _candidates(match: Match) -> List[MixedLeg]:
    """单场候选腿：每场按玩法最多各 1 条，赔率须落在单腿区间内"""
    candidates: List[MixedLeg] = []
    had = _book_leg(match, getattr(match, "had_odds", None) or {}, "had", "胜平负")
    if had:
        candidates.append(had)
    line = _handicap_line(match)
    if line:
        hhad = _book_leg(
            match,
            getattr(match, "hhad_odds", None) or {},
            "hhad",
            f"让球胜平负 {line}",
        )
        if hhad:
            candidates.append(hhad)
    options = normalized_score_options(
        parse_crs(getattr(match, "crs_odds", None) or {})
    )
    if len(options) == SCORE_PICK_EXPECTED_OPTIONS:
        top = options[0]
        candidates.append(
            MixedLeg(
                match=match,
                market="crs",
                market_label="比分",
                pick="",
                pick_desc=top.label,
                odds=float(top.odds),
                probability=float(top.probability),
                reason=_reason("crs", float(top.odds), float(top.probability)),
            )
        )
    return [
        leg for leg in candidates
        if MIXED_PARLAY_LEG_ODDS_MIN <= leg.odds <= MIXED_PARLAY_LEG_ODDS_MAX
    ]


def _total_odds(legs: List[MixedLeg]) -> float:
    value = 1.0
    for leg in legs:
        value *= leg.odds
    return value


def _combo_probability(legs: List[MixedLeg]) -> float:
    value = 1.0
    for leg in legs:
        value *= leg.probability
    return value


def _best_leg(candidates: List[MixedLeg]) -> MixedLeg:
    return max(
        candidates,
        key=lambda leg: (leg.probability, _MARKET_PRIORITY.get(leg.market, -1)),
    )


def _raise_total(selected: List[Tuple[Match, MixedLeg, List[MixedLeg]]]) -> bool:
    """组合赔率低于下限时，用同场更高赔率候选替换；有改进返回 True"""
    current = _total_odds([item[1] for item in selected])
    best: Optional[Tuple[float, int, MixedLeg]] = None
    for index, (_, leg, candidates) in enumerate(selected):
        for alt in candidates:
            if alt.odds <= leg.odds:
                continue
            new_total = current / leg.odds * alt.odds
            if new_total > MIXED_PARLAY_TOTAL_ODDS_MAX:
                continue
            if best is None or new_total > best[0]:
                best = (new_total, index, alt)
    if best is None:
        return False
    _, index, alt = best
    match, _, candidates = selected[index]
    selected[index] = (match, alt, candidates)
    return True


def _lower_total(selected: List[Tuple[Match, MixedLeg, List[MixedLeg]]]) -> bool:
    """组合赔率高于上限时，优先同场换低赔候选；否则丢弃最高赔率腿"""
    current = _total_odds([item[1] for item in selected])
    best: Optional[Tuple[float, int, MixedLeg]] = None
    for index, (_, leg, candidates) in enumerate(selected):
        for alt in candidates:
            if alt.odds >= leg.odds:
                continue
            new_total = current / leg.odds * alt.odds
            if new_total < MIXED_PARLAY_TOTAL_ODDS_MIN:
                continue
            if best is None or new_total > best[0]:
                best = (new_total, index, alt)
    if best is not None:
        _, index, alt = best
        match, _, candidates = selected[index]
        selected[index] = (match, alt, candidates)
        return True
    if len(selected) > 2:
        worst = max(range(len(selected)), key=lambda i: selected[i][1].odds)
        selected.pop(worst)
        return True
    return False


def build_mixed_parlay(matches, total_budget: Optional[float] = None) -> MixedParlay:
    """按去水概率与赔率区间生成参考组合；不做任何资金分配"""
    budget = float(BETTING_CONFIG["total_budget"] if total_budget is None else total_budget)
    if not math.isfinite(budget) or budget < 0:
        raise ValueError("混合过关参考的名义预算必须为有限非负数")
    entries: List[Tuple[Match, MixedLeg, List[MixedLeg]]] = []
    seen = set()
    for match in matches or []:
        key = getattr(match, "match_id", None) or getattr(match, "match_num", None)
        if key is None:
            key = (
                getattr(match, "match_date", ""),
                getattr(match, "home_team", ""),
                getattr(match, "away_team", ""),
            )
        if key in seen:
            continue
        seen.add(key)
        candidates = _candidates(match)
        if not candidates:
            continue
        entries.append((match, _best_leg(candidates), candidates))

    rule_note = (
        "竞彩混合过关同一场仅可选 1 个玩法；含比分玩法时官方最高 4 关；"
        "本组合投入 0 元，不占资金、不参与三注。"
    )
    if len(entries) < 2:
        return MixedParlay(
            legs=[],
            status="insufficient",
            note=f"可用腿数 {len(entries)} < 竞彩混合过关最少 2 场，不生成参考组合。{rule_note}",
            max_legs_by_rule=MIXED_PARLAY_MAX_LEGS,
        )

    target = min(MIXED_PARLAY_MAX_LEGS, len(entries))
    selected = entries[:target]
    while _total_odds([item[1] for item in selected]) < MIXED_PARLAY_TOTAL_ODDS_MIN:
        if not _raise_total(selected):
            break
    while _total_odds([item[1] for item in selected]) > MIXED_PARLAY_TOTAL_ODDS_MAX:
        if not _lower_total(selected):
            break

    legs = [item[1] for item in selected]
    total_odds = _total_odds(legs)
    probability = _combo_probability(legs)
    notes: List[str] = []
    if len(legs) < MIXED_PARLAY_MIN_LEGS:
        notes.append(
            f"可用腿数仅 {len(legs)}，低于建议的 {MIXED_PARLAY_MIN_LEGS}–"
            f"{MIXED_PARLAY_MAX_LEGS} 腿，按实际 {len(legs)}串1 展示"
        )
    if len(entries) < MIXED_PARLAY_MAX_LEGS:
        notes.append(
            f"仅 {len(entries)} 场有可归一化赔率（不足 {MIXED_PARLAY_MAX_LEGS} 场），"
            f"缺赔率的玩法已自动跳过"
        )
    if total_odds < MIXED_PARLAY_TOTAL_ODDS_MIN:
        notes.append(
            f"组合赔率 {total_odds:.2f} 低于下限 {MIXED_PARLAY_TOTAL_ODDS_MIN:.2f}，按实际列出（仅参考）"
        )
    elif total_odds > MIXED_PARLAY_TOTAL_ODDS_MAX:
        notes.append(
            f"组合赔率 {total_odds:.2f} 高于上限 {MIXED_PARLAY_TOTAL_ODDS_MAX:.2f}，按实际列出（仅参考）"
        )
    notes.append(rule_note)
    return MixedParlay(
        legs=legs,
        total_odds=total_odds,
        win_probability=probability,
        nominal_return=budget * total_odds,
        status="ok" if len(legs) >= 2 else "insufficient",
        note="；".join(notes),
        max_legs_by_rule=MIXED_PARLAY_MAX_LEGS,
    )
