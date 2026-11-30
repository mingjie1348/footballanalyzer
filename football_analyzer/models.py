"""
数据模型定义
"""
from dataclasses import dataclass, field
from typing import List, Dict, Optional
from datetime import datetime


@dataclass
class EuroOdds:
    """第二路欧赔（用于交叉校验）"""
    source: str
    home: float
    draw: float
    away: float
    fetched_at: str = ""


@dataclass
class Match:
    """比赛信息"""
    match_id: str
    match_num: str  # 如: 周六103
    league: str  # 如: 世界杯, 挪超
    home_team: str
    away_team: str
    home_rank: str  # 如: [世界杯1]
    away_rank: str
    match_date: str  # YYYY-MM-DD
    match_time: str  # HH:MM:SS
    status: str  # Selling, Closed, etc.

    # 赔率数据
    had_odds: Dict[str, float] = field(default_factory=dict)  # 胜平负: {h, d, a}
    hhad_odds: Dict[str, float] = field(default_factory=dict)  # 让球胜平负: {h, d, a, line}
    # 让球盘口线（主队视角，带符号的原始值，如 "-1" 表示主队让 1 球、" +1" 表示主队受让 1 球）；
    # 与 hhad_odds["line"] 同源，单独留字段便于落盘与展示，缺数据时为空字符串
    hhad_line: str = ""
    # 盘口线缺失原因（仅缺线时写）：missing_in_response / invalid_odds / no_goal_line；
    # 有盘口线时为空字符串，旧记录缺该字段时读取端按“未知”处理
    hhad_missing: str = ""
    # 竞彩比分玩法（crs）：{"0:0"…"5:2", "胜其他","平其他","负其他"} -> 十进制赔率；
    # 空字典表示接口未返回比分赔率，不生成比分推荐（不推断、不填充）
    crs_odds: Dict[str, float] = field(default_factory=dict)
    external_odds: Optional[EuroOdds] = None  # 第二路欧赔（可缺失）

    # 分析数据
    analysis_score: float = 0.0  # 综合评分
    confidence: float = 0.0  # 综合置信度（排序分，非概率）
    recommendation: str = ""  # 推荐选项
    analysis_details: Dict = field(default_factory=dict)  # 详细分析


@dataclass
class TeamStats:
    """球队统计"""
    team_name: str
    league: str
    rank: int
    recent_form: List[str] = field(default_factory=list)  # 近5场: ['W', 'D', 'L']
    goals_scored: int = 0
    goals_conceded: int = 0
    home_record: Dict = field(default_factory=dict)  # {wins, draws, losses, gf, ga}
    away_record: Dict = field(default_factory=dict)
    injuries: List[str] = field(default_factory=list)
    suspensions: List[str] = field(default_factory=list)
    source: str = ""  # 真实数据来源，空表示未使用真实数据


@dataclass
class H2HRecord:
    """历史交锋记录"""
    home_team: str
    away_team: str
    total_matches: int = 0
    home_wins: int = 0
    draws: int = 0
    away_wins: int = 0
    recent_results: List[Dict] = field(default_factory=list)  # [{date, score, winner}]
    source: str = ""  # 真实数据来源，空表示未使用真实数据


@dataclass
class WeatherInfo:
    """天气信息"""
    city: str
    temperature: float  # 摄氏度
    wind_speed: float  # km/h
    precipitation: float  # mm
    condition: str  # 天气状况
    impact: str = ""  # 对比赛的影响评估


@dataclass
class TicketLeg:
    """彩票腿（单场比赛选择）"""
    match: Match
    pick: str  # 选择: 'h', 'd', 'a'
    pick_desc: str  # 描述: '主胜', '平局', '客胜'
    odds: float
    odds_type: str  # 'had' or 'hhad'
    confidence: float = 0.0
    probability: float = 0.0  # 单腿去水概率（归一化市场概率），非历史命中率


@dataclass
class Ticket:
    """彩票"""
    ticket_id: int
    name: str  # 保本票, 中赔票, 高倍票
    risk_level: str  # 低风险, 中风险, 高风险
    legs: List[TicketLeg] = field(default_factory=list)
    investment: float = 0.0  # 投入金额
    total_odds: float = 1.0  # 组合赔率
    expected_return: float = 0.0  # 预期回报（参考票为按总预算名义测算）
    strategy_desc: str = ""  # 策略描述
    win_probability: float = 0.0  # 单腿概率连乘（模型估计），非历史命中率
    reference: bool = False  # 参考票：不投入资金


@dataclass
class ScoreOption:
    """比分玩法的一个选项（去水概率降序排名）"""
    rank: int  # 1 = 模型首选
    label: str  # "1:0" / "胜其他" 等
    odds: float
    probability: float  # 比分赔率去水归一化概率，非胜平负概率拆分


@dataclass
class ScorePick:
    """一场比赛的比分参考；仅展示，不占资金、不参与串关"""
    match_id: str = ""
    match_num: str = ""
    league: str = ""
    home_team: str = ""
    away_team: str = ""
    match_date: str = ""
    match_time: str = ""
    options: List[ScoreOption] = field(default_factory=list)  # 按去水概率降序
    option_count: int = 0  # 接口实际返回的可归一化选项数
    expected_count: int = 31  # 标准选项数，用于说明接口是否不全
    status: str = "ok"  # ok / missing
    missing_reason: str = ""  # 比分赔率未获取 / 选项不足


@dataclass
class MixedLeg:
    """混合过关参考组合的一条腿（同一场只出现一次、只选一个玩法）"""
    match: Match
    market: str  # had / hhad / crs
    market_label: str  # 胜平负 / 让球胜平负 -1 / 比分
    pick: str  # h/d/a；比分玩法为空
    pick_desc: str  # 主胜/平局/客胜；比分为比分标签
    odds: float
    probability: float  # 该玩法去水归一化后的单腿概率
    reason: str = ""  # 高概率腿 / 比分低赔 / 高赔博冷 等


@dataclass
class MixedParlay:
    """混合过关参考组合：投入 0 元，不占资金、不参与三注"""
    legs: List[MixedLeg] = field(default_factory=list)
    total_odds: float = 1.0
    win_probability: float = 0.0  # 各腿概率连乘（近似，非历史命中率）
    nominal_return: float = 0.0  # 按总预算测算的名义回报，仅参考
    status: str = "ok"  # ok / insufficient
    note: str = ""
    max_legs_by_rule: int = 4  # 含比分玩法时的官方关数上限


@dataclass
class BettingStrategy:
    """投注策略"""
    total_budget: float = 100.0
    tickets: List[Ticket] = field(default_factory=list)
    best_case_return: float = 0.0
    safe_case_return: float = 0.0
    worst_case_return: float = 0.0
    excluded_matches: List[Dict] = field(default_factory=list)  # 被强分歧回避的场次
    notes: List[str] = field(default_factory=list)  # 降级/回避提示
    # 比分参考：独立板块，不占资金、不进串关，对四注票数值无任何影响
    score_picks: List[ScorePick] = field(default_factory=list)
    score_notes: List[str] = field(default_factory=list)
    # 混合过关参考组合：独立板块，投入 0 元，对三注数值无任何影响
    mixed_parlay: Optional[MixedParlay] = None


@dataclass
class AnalysisReport:
    """分析报告"""
    report_date: str
    matches: List[Match] = field(default_factory=list)
    strategy: BettingStrategy = field(default_factory=lambda: BettingStrategy())
    scenarios: List[Dict] = field(default_factory=list)  # 情景分析
    notes: List[str] = field(default_factory=list)  # 重要提示
