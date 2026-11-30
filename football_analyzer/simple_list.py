"""投注简单列表：终端与 HTML 报告共用的纯文本票面。

只读取策略结果，不参与任何推荐/权重逻辑；同一份文本两处输出，保证口径一致。
三注正选（2/3/4串1，场次不重合）+ 参考 5串1（取前5场，可重叠）；
每腿格式 日期 场次编号 主队 vs 客队 选项 @赔率 单腿去水概率
票面胜率为各腿单腿去水概率连乘的模型估计值，不是历史命中率。
"""
from typing import List

REQUIRED_LEGS = {1: 2, 2: 3, 3: 4, 4: 5}
TICKET_LABELS = {1: "①稳健票", 2: "②平衡票", 3: "③激进票", 4: "④参考票"}
MIXED_PARLAY_TITLE = "混合过关参考组合（投入 0 元 · 不占资金）"


def _ticket_note(ticket, notes: List[str]) -> str:
    for note in notes or []:
        if ticket.name in note:
            return str(note)
    return ""


def handicap_line(leg) -> str:
    """让球腿的盘口线：优先 Match.hhad_line，旧对象回退 hhad_odds.line；缺失返回空"""
    match = getattr(leg, "match", None)
    if match is None:
        return ""
    for raw in (getattr(match, "hhad_line", ""),
                (getattr(match, "hhad_odds", None) or {}).get("line")):
        if raw not in (None, ""):
            text = str(raw).strip()
            if text:
                return text
    return ""


def pick_text(leg) -> str:
    """腿选项文本；让球腿显式带上盘口线，如“让球主胜 -1”，缺线时不猜"""
    if getattr(leg, "odds_type", "had") != "hhad":
        return str(leg.pick_desc)
    line = handicap_line(leg)
    return f"让球{leg.pick_desc} {line}".rstrip()


def _header(ticket) -> str:
    label = TICKET_LABELS.get(ticket.ticket_id, f"第{ticket.ticket_id}票")
    legs = len(ticket.legs)
    if legs:
        legs_text = f"{legs}串1"
        odds_text = f"{ticket.total_odds:.2f}"
        win_text = f"{ticket.win_probability:.1%}"
    else:
        # 腿数不足的票：显示应有串数并标注未生成，避免出现“0串1 / 0.00 / 0.0%”
        required = REQUIRED_LEGS.get(ticket.ticket_id)
        legs_text = f"{required}串1（未生成）" if required else "未生成"
        odds_text = win_text = "—"
    common = (f"{label} {ticket.name}｜{legs_text}"
              f"｜组合赔率 {odds_text}"
              f"｜单腿概率连乘（模型估计） {win_text}")
    if getattr(ticket, "reference", False):
        if not legs:
            return common + "｜投入 0元（仅供推荐、不投入资金）"
        return (common + "｜投入 0元（仅供推荐、不投入资金）"
                f"｜潜在回报 {ticket.expected_return:.0f}元（按预算名义测算）")
    if not legs:
        return common + "｜投入 0元"
    return common + f"｜投入 {ticket.investment:.0f}元｜预计回报 {ticket.expected_return:.0f}元"


def build_simple_list(strategy) -> List[str]:
    """把三注 + 参考 5串1 渲染成可直接复制的纯文本行；空票写明原因"""
    notes = getattr(strategy, "notes", None) or []
    tickets = getattr(strategy, "tickets", None) or []
    if not tickets:
        lines = ["无可用比赛：未生成任何投注组合"]
        lines.extend(f"说明: {note}" for note in notes)
        return lines

    lines: List[str] = []
    for ticket in tickets:
        lines.append(_header(ticket))
        if not ticket.legs:
            reason = _ticket_note(ticket, notes) or ticket.strategy_desc
            lines.append(f"说明: {reason}")
            lines.append("")
            continue

        for index, leg in enumerate(ticket.legs, 1):
            match = leg.match
            lines.append(
                f"  {index}) {match.match_date or '日期未知'} {match.match_num} "
                f"{match.home_team} vs {match.away_team} {pick_text(leg)} "
                f"@{leg.odds:.2f}｜单腿去水概率 {leg.probability:.2%}"
            )
        lines.append("")

    # 比分参考：独立板块，位置在四注票之后；不占资金、不参与串关
    score_picks = getattr(strategy, "score_picks", None) or []
    if score_picks:
        lines.append("【比分参考】不计入资金、不参与串关、仅作参考")
        for pick in score_picks:
            if getattr(pick, "status", "") != "ok":
                lines.append(
                    f"  {pick.match_num} {pick.home_team} vs {pick.away_team}："
                    f"{pick.missing_reason or '比分赔率未获取'}，不生成比分推荐")
                continue
            count_text = f"比分赔率 {pick.option_count} 项"
            if getattr(pick, "expected_count", 0) and pick.option_count != pick.expected_count:
                count_text += f"（标准 {pick.expected_count} 项，按实际返回归一化）"
            lines.append(
                f"  {pick.match_num} {pick.home_team} vs {pick.away_team}｜{count_text}")
            for option in getattr(pick, "options", None) or []:
                lines.append(
                    f"    {option.rank}) {option.label} @{option.odds:.2f}"
                    f"｜去水概率 {option.probability:.2%}")
        lines.append("说明: 比分参考按比分赔率去水概率降序排列"
                     "（p=(1/赔率)/Σ(1/赔率)），概率只来自比分玩法真实赔率，"
                     "不用胜平负概率拆分；不占资金、不进串关。")
        lines.append("")

    lines.append("说明: 综合置信度 = 方向支持度加权 × 联赛稳定性 × 分歧惩罚，"
                 "仅用于排序，不是概率；单腿去水概率 = 所选市场三项赔率归一化后的概率。")
    lines.append("说明: 票面胜率为各腿单腿去水概率连乘的模型估计值，非历史命中率；"
                 "快照库已支持赛果回填，未回填场次视为未知、不计入命中率统计。")
    lines.append("说明: 三注正选场次不重合，各注结果相互独立；参考 5串1 取排序前 5 场，"
                 "与正选可能重叠，仅供观察、不投入资金。")
    return lines


def build_mixed_parlay_text(strategy) -> List[str]:
    """混合过关参考组合的纯文本行：终端与 HTML 共用，保证逐字一致"""
    parlay = getattr(strategy, "mixed_parlay", None)
    if parlay is None:
        return []
    if not getattr(parlay, "legs", None):
        note = getattr(parlay, "note", "") or "可用腿数不足，不生成参考组合"
        return [f"状态: {note}"]

    legs = parlay.legs
    lines: List[str] = [
        f"组合: {len(legs)}串1｜组合赔率 {parlay.total_odds:.2f}"
        f"｜组合隐含命中概率 {parlay.win_probability:.2%}"
        f"（各腿概率连乘，近似，非历史命中率）"
        f"｜名义回报 {parlay.nominal_return:.0f}元（按总预算测算，仅参考）"
    ]
    for index, leg in enumerate(legs, 1):
        match = leg.match
        lines.append(
            f"  {index}) {match.match_date or '日期未知'} {match.match_num} "
            f"{match.home_team} vs {match.away_team} [{leg.market_label}] "
            f"{leg.pick_desc} @{leg.odds:.2f}｜单腿去水概率 "
            f"{leg.probability:.2%}｜{leg.reason}"
        )
    if getattr(parlay, "note", ""):
        lines.append(f"说明: {parlay.note}")
    return lines
