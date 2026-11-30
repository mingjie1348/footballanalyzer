"""
投注策略生成器 - 三注正选 + 一注参考 5串1

选场规则：剔除强分歧后，按综合置信度从高到低排序，三注正选依次取不重合的场次：
  稳健 2串1（前 2 场）、平衡 3串1（接下来 3 场）、激进 4串1（再接下来 4 场），
  另出一注参考 5串1（取排序前 5 场，不分配资金，仅在报告中列出赔率/单腿概率连乘/名义回报）。
三注正选场次不重合；参考票与正选可能重叠，仅作观察。
任一注剩余场次不足该注所需腿数时，该注不下注（不降级成更短串关），
并在报告与日志写明“需要 N 场、剩余 M 场”。各注胜率为模型估计的连乘值，
不是历史命中率。
"""
import math
from typing import Dict, List

from ..models import Match, Ticket, TicketLeg, BettingStrategy
from ..config import (
    STRONG_DIVERGENCE_AVOID, EURO_ODDS_DIVERGENCE_STRONG, BETTING_CONFIG,
    DEFAULT_LEAGUE_STABILITY, SCORE_PICK_MATCHES, SCORE_PICK_TOP_N,
)
from ..simple_list import build_simple_list, build_mixed_parlay_text, MIXED_PARLAY_TITLE
from ..score_picks import build_score_picks
from ..mixed_parlay import build_mixed_parlay


def log(msg):
    print(msg, flush=True)


def print_simple_list(strategy):
    """终端打印与报告一致的投注简单列表"""
    log("")
    log("=" * 60)
    log("  投注简单列表（可直接照着下注）")
    log("=" * 60)
    for line in build_simple_list(strategy):
        log(line)
    mixed_lines = build_mixed_parlay_text(strategy)
    if mixed_lines:
        log("")
        log(MIXED_PARLAY_TITLE)
        for line in mixed_lines:
            log(line)


def pick_probability(book, pick, odds):
    """单腿去水概率：所选市场去水归一化后的方向概率（非历史命中率）。

    赔率缺失/非法时退回原始隐含概率 1/赔率，仍为可解释的单腿估计。
    """
    try:
        inverse = {key: 1.0 / float(book[key]) for key in ("h", "d", "a")}
        total = sum(inverse.values())
        if pick in inverse and total > 0:
            value = inverse[pick] / total
            if 0 < value < 1:
                return value
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        pass
    return (1.0 / odds) if odds > 1 else 0.0


class StrategyGenerator:
    def __init__(self, total_budget: float = BETTING_CONFIG["total_budget"]):
        if not math.isfinite(total_budget) or total_budget < 1:
            raise ValueError("投资金额必须为有限数字且至少为 1 元")
        # 金额按元取整：有可下注正选票时，尾差计入金额最大的一注
        self.total_budget = int(total_budget + 0.5)
        self.tickets_cfg = BETTING_CONFIG["tickets"]
        self.reference_legs = BETTING_CONFIG["reference_legs"]
        self._weights = {cfg["legs"]: cfg["weight"] for cfg in self.tickets_cfg}

    def generate_strategy(self, matches):
        if not matches:
            log("[WARN] 没有可分析的比赛")
            strategy = BettingStrategy(total_budget=self.total_budget)
            print_simple_list(strategy)
            return strategy

        # 仅让球盘可选的比赛（无竞彩胜平负赔率）同样可以进入推荐
        valid = [
            m for m in matches
            if m.recommendation and m.recommendation != "无推荐"
            and (m.had_odds or m.hhad_odds)
        ]

        # 强分歧回避：达到强分歧阈值的比赛不进入投注，但仍保留在分析结果与报告中
        excluded = []
        if STRONG_DIVERGENCE_AVOID:
            kept = []
            for m in valid:
                divergence = self._strong_divergence(m)
                if divergence is None:
                    kept.append(m)
                    continue
                excluded.append({
                    "match_num": m.match_num,
                    "league": m.league,
                    "home_team": m.home_team,
                    "away_team": m.away_team,
                    "divergence": divergence,
                    "reason": (f"欧赔交叉校验强分歧 {divergence:.1%} "
                               f"≥ {EURO_ODDS_DIVERGENCE_STRONG:.1%}"),
                })
                log(f"[WARN] 强分歧回避: {m.match_num} {m.home_team} vs {m.away_team} "
                    f"分歧 {divergence:.1%} ≥ {EURO_ODDS_DIVERGENCE_STRONG:.1%}，已从推荐中剔除")
            if excluded:
                log(f"[INFO] 强分歧回避共剔除 {len(excluded)} 场，剩余可用 {len(kept)} 场")
            valid = kept

        valid.sort(key=lambda m: m.confidence, reverse=True)

        if not valid:
            log("[WARN] 没有有效的分析比赛")
            strategy = BettingStrategy(total_budget=self.total_budget)
            strategy.excluded_matches = excluded
            if excluded:
                note = f"全部 {len(excluded)} 场有效比赛均因强分歧被回避，未生成投注组合"
                strategy.notes.append(note)
                log(f"[WARN] {note}")
            print_simple_list(strategy)
            return strategy

        positive_legs = sum(self._weights)
        max_legs = max(self.reference_legs, positive_legs)
        log(f"[INFO] 有效比赛: {len(valid)}场，三注正选按综合置信度依次取不重合场次"
            f"（共需 {positive_legs} 场），参考{self.reference_legs}串1 取前 "
            f"{self.reference_legs} 场")
        picked = self._build_legs(valid, max_legs)
        available = len(picked)

        tickets: List[Ticket] = []
        notes: List[str] = []
        offset = 0
        for index, cfg in enumerate(self.tickets_cfg, start=1):
            need = cfg["legs"]
            remaining = max(0, available - offset)
            legs = picked[offset:offset + need] if remaining >= need else []
            ticket = Ticket(
                ticket_id=index, name=cfg["name"], risk_level=cfg["risk_level"],
                legs=legs,
            )
            if ticket.legs:
                offset += need
                ticket.strategy_desc = (
                    f"{need} 场全部命中即中奖；三注正选场次不重合，结果相互独立")
            else:
                ticket.strategy_desc = (
                    f"需要 {need} 场、剩余 {remaining} 场，未生成 {need}串1（不降级）")
                note = (f"{cfg['name']}串关场次不足：需要 {need} 场、"
                        f"剩余 {remaining} 场（总可用 {available} 场），"
                        f"未生成 {need}串1 投注（不降级）")
                notes.append(note)
                log(f"[WARN] {note}")
            tickets.append(ticket)

        # 参考 5串1：不分配资金，按总预算名义测算潜在回报
        reference = Ticket(
            ticket_id=len(self.tickets_cfg) + 1,
            name=f"参考{self.reference_legs}串1",
            risk_level="参考",
            legs=(picked[:self.reference_legs]
                  if available >= self.reference_legs else []),
            investment=0.0,
            reference=True,
        )
        if reference.legs:
            reference.strategy_desc = (
                "仅供推荐、不投入资金；取排序前 5 场，与正选票可能重叠，"
                "潜在回报按总预算名义测算")
        else:
            reference.strategy_desc = (
                f"需要 {self.reference_legs} 场、实际 {available} 场，"
                f"未生成参考{self.reference_legs}串1（不降级）")
            note = (f"参考{self.reference_legs}串1场次不足：需要 {self.reference_legs} 场、"
                    f"实际 {available} 场，未生成参考{self.reference_legs}串1")
            notes.append(note)
            log(f"[WARN] {note}")
        tickets.append(reference)

        # 资金拆分：仅在腿数足够的正选票之间按原权重重新归一化，
        # 保证实际投入合计等于总预算（若全部正选票都不足则不下注）
        self._assign_investments(tickets)

        for ticket in tickets:
            self._calc(ticket)

        strategy = BettingStrategy(total_budget=self.total_budget,
                                   tickets=tickets,
                                   excluded_matches=excluded)
        strategy.notes.extend(notes)

        positives = [t for t in tickets if not t.reference and t.legs]
        strategy.best_case_return = sum(t.expected_return for t in positives)
        safest = min(positives, key=lambda t: len(t.legs)) if positives else None
        strategy.safe_case_return = safest.expected_return if safest else 0.0
        strategy.worst_case_return = 0.0

        if positives:
            note = "三注正选场次不重合，各注结果相互独立"
            if reference.legs:
                note += "；参考 5串1 取排序前 5 场，与正选可能重叠，不投入资金、不参与联合概率"
            strategy.notes.append(note)
            log(f"[INFO] {note}")

        if not positives:
            note = "三注正选均因场次不足未生成，本轮不下注（参考 5串1 不投入资金）"
            strategy.notes.append(note)
            log(f"[WARN] {note}")

        # 比分参考：四注票全部计算完成后单独生成，不占资金、不进串关；
        # 只读取已经过强分歧过滤并按综合置信度排序的 valid，不反向影响票面
        strategy.score_picks = build_score_picks(valid, limit=SCORE_PICK_MATCHES)
        for pick in strategy.score_picks:
            if pick.status != "ok":
                note = (f"比分参考：{pick.match_num} {pick.home_team} vs "
                        f"{pick.away_team} {pick.missing_reason}，不生成比分推荐")
                strategy.score_notes.append(note)
                log(f"[WARN] {note}")
                continue
            if pick.option_count != pick.expected_count:
                note = (f"比分参考：{pick.match_num} 接口返回 {pick.option_count} 项"
                        f"（标准 {pick.expected_count} 项），按实际返回归一化")
                strategy.score_notes.append(note)
                log(f"[INFO] {note}")
            top = "、".join(
                f"{option.label} @{option.odds:.2f}（去水 {option.probability:.2%}）"
                for option in pick.options
            )
            log(f"[INFO] 比分参考（不计入资金、不参与串关）: {pick.match_num} "
                f"{pick.home_team} vs {pick.away_team} -> {top}")
        if strategy.score_picks:
            log(f"[INFO] 比分参考共 {len(strategy.score_picks)} 场"
                f"（每场取去水概率最高的 Top{SCORE_PICK_TOP_N}）")

        # 混合过关参考：独立板块，投入 0 元；只读取过滤后的 valid，不影响三注
        strategy.mixed_parlay = build_mixed_parlay(valid, self.total_budget)
        if strategy.mixed_parlay.status == "ok":
            legs_text = "、".join(
                f"{leg.match.match_num} {leg.pick_desc} @{leg.odds:.2f}"
                for leg in strategy.mixed_parlay.legs
            )
            log(f"[INFO] 混合过关参考（投入 0 元）: "
                f"{len(strategy.mixed_parlay.legs)}串1 | 组合赔率 "
                f"{strategy.mixed_parlay.total_odds:.2f} | 隐含概率 "
                f"{strategy.mixed_parlay.win_probability:.2%} | {legs_text}")
        else:
            log(f"[WARN] 混合过关参考未生成: {strategy.mixed_parlay.note}")

        print_simple_list(strategy)
        return strategy

    @staticmethod
    def _strong_divergence(match):
        """强分歧判定沿用分析层的 divergence 与 EURO_ODDS_DIVERGENCE_STRONG"""
        info = (match.analysis_details or {}).get("market_divergence") or {}
        try:
            divergence = float(info.get("divergence", 0.0))
        except (TypeError, ValueError):
            return None
        return divergence if divergence >= EURO_ODDS_DIVERGENCE_STRONG else None

    def _build_legs(self, matches: List[Match], limit: int) -> List[TicketLeg]:
        """按综合置信度取前 limit 场，跳过重复场次与无法取赔率的比赛"""
        legs: List[TicketLeg] = []
        used = set()
        for match in matches:
            key = self._match_key(match)
            if key in used:
                continue
            leg = self._leg(match)
            if not leg:
                continue
            legs.append(leg)
            used.add(key)
            if len(legs) >= limit:
                break
        return legs

    @staticmethod
    def _match_key(match):
        """比赛唯一标识，match_id 缺失时退回编号，避免去重失效"""
        return match.match_id or match.match_num

    def _leg(self, match):
        if not match.recommendation:
            return None
        odds = match.analysis_details.get("pick_odds", 0)
        if odds <= 0:
            return None
        rec = match.recommendation
        pick_desc = "主胜" if "主胜" in rec else "平局" if "平局" in rec else "客胜" if "客胜" in rec else rec
        pick = "h" if "主胜" in rec else "d" if "平局" in rec else "a"
        pick_type = match.analysis_details.get("pick_type", "had")
        book = match.hhad_odds if pick_type == "hhad" else match.had_odds
        return TicketLeg(
            match=match, pick=pick, pick_desc=pick_desc, odds=odds,
            odds_type=pick_type, confidence=match.confidence,
            probability=pick_probability(book, pick, odds),
        )

    def _assign_investments(self, tickets: List[Ticket]):
        """按 60/30/10 拆分；有票可下注时重新归一化，保证合计=总预算"""
        usable = [t for t in tickets if not t.reference and t.legs]
        if not usable:
            return
        weights = [self._weights.get(len(t.legs), 0.0) for t in usable]
        if sum(weights) <= 0:
            weights = [1.0] * len(usable)
        raw = [self.total_budget * w / sum(weights) for w in weights]
        amounts = [int(value + 0.5) for value in raw]
        diff = self.total_budget - sum(amounts)
        if diff:
            target = max(range(len(raw)), key=lambda i: raw[i])
            amounts[target] += diff
        for ticket, amount in zip(usable, amounts):
            ticket.investment = float(max(0, amount))
        log("[INFO] 资金拆分: " + " | ".join(
            f"{t.name} {t.investment:.0f}元" for t in usable)
            + f"（合计 {sum(t.investment for t in usable):.0f}元，总预算 {self.total_budget}元）")

    def _total_odds(self, legs):
        total = 1.0
        for leg in legs:
            total *= leg.odds
        return total

    @staticmethod
    def _win_probability(legs):
        total = 1.0
        for leg in legs:
            total *= max(0.0, leg.probability)
        return total

    def _calc(self, ticket):
        if not ticket.legs:
            ticket.total_odds = 1.0
            ticket.win_probability = 0.0
            ticket.expected_return = 0.0
            return
        ticket.total_odds = round(self._total_odds(ticket.legs), 2)
        ticket.win_probability = self._win_probability(ticket.legs)
        if ticket.reference:
            # 参考票不投入资金：潜在回报按总预算名义测算，仅用于观察高串关
            ticket.expected_return = round(self.total_budget * ticket.total_odds, 0)
        else:
            ticket.expected_return = round(ticket.investment * ticket.total_odds, 0)

        desc_parts = []
        for leg in ticket.legs:
            stab = leg.match.analysis_details.get("league_stability", DEFAULT_LEAGUE_STABILITY)
            stab_tag = "" if stab >= 0.70 else f"[{stab:.0%}]"
            match_date = leg.match.match_date or "日期未知"
            pick_desc = ("让球" if leg.odds_type == "hhad" else "") + leg.pick_desc
            desc_parts.append(
                f"{match_date} {leg.match.match_num} {leg.match.home_team} vs "
                f"{leg.match.away_team} {pick_desc} @{leg.odds:.2f}"
                f"（单腿去水概率 {leg.probability:.2%}）{stab_tag}"
            )
        desc = " + ".join(desc_parts)

        if ticket.reference:
            log(f"  参考票（不投入）: {ticket.name} | {len(ticket.legs)}串1 | "
                f"{ticket.total_odds:.2f}倍 | 单腿概率连乘（模型估计） {ticket.win_probability:.1%} | "
                f"名义回报{ticket.expected_return:.0f}元（按预算测算，实际投入0元）")
        else:
            profit = ticket.expected_return - ticket.investment
            log(f"  {ticket.name}: {len(ticket.legs)}串1 | 投入{ticket.investment:.0f}元 | "
                f"{ticket.total_odds:.2f}倍 | 单腿概率连乘（模型估计） {ticket.win_probability:.1%} | "
                f"回报{ticket.expected_return:.0f}元 | 净收益{profit:+.0f}元")
        log(f"    选择: {desc}")
