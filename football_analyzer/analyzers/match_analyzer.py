"""
比赛多维度分析引擎
"""
import math
from typing import Dict, Optional
from ..models import Match
from ..data_fetchers.team_stats import TeamStatsFetcher, UNKNOWN_RANK
from ..data_fetchers.weather import WeatherFetcher
from ..config import (
    ANALYSIS_WEIGHTS, LEAGUE_STABILITY, DEFAULT_LEAGUE_STABILITY,
    EURO_ODDS_DIVERGENCE_NOTICE, EURO_ODDS_DIVERGENCE_STRONG,
    EURO_ODDS_PENALTY_FACTOR, EURO_ODDS_PENALTY_FLOOR,
)


def log(msg):
    print(msg, flush=True)


class MatchAnalyzer:
    def __init__(self):
        self.team_fetcher = TeamStatsFetcher()
        self.weather_fetcher = WeatherFetcher()

    def get_league_stability(self, league: str) -> float:
        """获取联赛稳定性系数"""
        name = str(league or "").strip()
        if not name:
            # 空联赛名不能参与模糊匹配（否则空串会命中第一个联赛）
            return DEFAULT_LEAGUE_STABILITY
        # 精确匹配
        if name in LEAGUE_STABILITY:
            return LEAGUE_STABILITY[name]
        # 模糊匹配 (如 "韩职" 匹配 "韩职联")
        for key, val in LEAGUE_STABILITY.items():
            if key in name or name in key:
                return val
        return DEFAULT_LEAGUE_STABILITY

    def analyze_match(self, match: Match, prior_record: Optional[Dict] = None) -> Match:
        stability = self.get_league_stability(match.league)
        log(f"分析: {match.home_team} vs {match.away_team} [{match.league}] 稳定性:{stability:.0%}")

        home_stats = self.team_fetcher.get_team_stats(match, is_home=True)
        away_stats = self.team_fetcher.get_team_stats(match, is_home=False)
        h2h = self.team_fetcher.get_h2h_record(match)
        weather = self.weather_fetcher.fetch_for_match(match)

        # 两路赔率交叉校验只计算一次，既供新增市场维度使用，也用于综合置信度惩罚
        market_divergence = self._market_cross_check(match)

        certainty_dims, direction_dims, market_features = self._calculate_scores(
            match, home_stats, away_stats, h2h, weather,
            market_divergence, prior_record,
        )
        certainty_score = self._weighted_mean(certainty_dims)
        if certainty_score is None:
            certainty_score = 0.5

        # 用联赛稳定性修正总分 (不稳定联赛降低综合置信度)
        adjusted_score = certainty_score * stability

        recommendation, confidence, pick_odds, pick_type = self._make_recommendation(
            match, direction_dims, stability
        )

        # 第二路欧赔交叉校验：只影响综合置信度和报告标注，不进入维度权重
        if market_divergence:
            penalty = max(
                EURO_ODDS_PENALTY_FLOOR,
                1.0 - market_divergence["divergence"] * EURO_ODDS_PENALTY_FACTOR,
            )
            market_divergence["confidence_penalty"] = round(penalty, 4)
            confidence = min(confidence * penalty, 0.95)

        match.analysis_score = adjusted_score
        match.confidence = confidence
        match.recommendation = recommendation
        match.analysis_details = {
            "scores": certainty_dims,
            "directions": direction_dims,
            "home_stats": home_stats,
            "away_stats": away_stats,
            "h2h": h2h,
            "weather": weather,
            "pick_odds": pick_odds,
            "pick_type": pick_type,
            "league_stability": stability,
            "raw_score": certainty_score,
            "market_divergence": market_divergence,
            "market_features": market_features,
            "sources": {
                "team_form": home_stats.source or away_stats.source,
                "h2h": h2h.source,
                "transport": self.team_fetcher.transport_for(match),
                "no_source": self.team_fetcher.no_source_reason(match),
            },
        }
        return match

    def _market_cross_check(self, match: Match):
        """比较竞彩与第二路欧赔的去水概率/返还率，返回分歧度信息"""
        external = getattr(match, "external_odds", None)
        if not external:
            return None
        jc_probs = self._normalized_probs(match.had_odds)
        external_probs = self._normalized_probs({
            "h": getattr(external, "home", 0),
            "d": getattr(external, "draw", 0),
            "a": getattr(external, "away", 0),
        })
        if not jc_probs or not external_probs:
            return None

        diffs = {
            key: abs(jc_probs[key] - external_probs[key])
            for key in ("h", "d", "a")
        }
        divergence = max(diffs.values())
        if divergence >= EURO_ODDS_DIVERGENCE_STRONG:
            flag = "数据分歧(强)"
        elif divergence >= EURO_ODDS_DIVERGENCE_NOTICE:
            flag = "数据分歧"
        else:
            flag = ""

        jc_return = self._return_rate(match.had_odds)
        external_return = self._return_rate({
            "h": getattr(external, "home", 0),
            "d": getattr(external, "draw", 0),
            "a": getattr(external, "away", 0),
        })
        return {
            "source": getattr(external, "source", "第二路欧赔"),
            "fetched_at": getattr(external, "fetched_at", ""),
            "jc_probs": jc_probs,
            "external_probs": external_probs,
            "abs_diff": diffs,
            "divergence": divergence,
            "jc_return_rate": jc_return,
            "external_return_rate": external_return,
            "return_rate_gap": abs(jc_return - external_return),
            "flag": flag,
        }

    @staticmethod
    def _return_rate(odds: Dict[str, float]):
        """博彩公司返还率 = 1 / Σ(1/赔率)"""
        if MatchAnalyzer._normalized_probs(odds) is None:
            return 0.0
        try:
            inverse_sum = sum(1.0 / float(odds[key]) for key in ("h", "d", "a"))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return 0.0
        return 1.0 / inverse_sum if inverse_sum > 0 else 0.0

    def _calculate_scores(self, match, home_stats, away_stats, h2h, weather,
                          market_divergence=None, prior_record=None):
        """
        返回 (certainty_dims, direction_dims, market_features)

        certainty_dims: 每个维度对"这场比赛有多可预测"的贡献，用于排序/展示
        direction_dims: 每个维度对主胜/平/客胜三个方向的支持度，用于推荐
        无真实数据的维度不写入字典，加权时按可用维度重新归一化，
        避免用 0.5 默认值造成系统性偏移。

        新增市场维度只使用真实赔率与快照库数据：
        - market_lean: 欧赔相对竞彩的方向性概率差（不是分歧度绝对值）
        - market_efficiency: 两路返还率水平与差值（仅影响排序，不判方向）
        - market_drift: 同一场比赛在快照库多个时点的概率变化（有历史才计算）
        """
        certainty: Dict[str, float] = {}
        direction: Dict[str, Dict[str, float]] = {}
        features: Dict[str, object] = {}

        had_probs = self._normalized_probs(match.had_odds)
        if had_probs:
            certainty["odds_probability"] = max(had_probs.values())
            direction["odds_probability"] = had_probs

        if market_divergence:
            jc_probs = market_divergence.get("jc_probs") or {}
            euro_probs = market_divergence.get("external_probs") or {}
            if jc_probs and euro_probs:
                diff = {key: euro_probs[key] - jc_probs[key] for key in ("h", "d", "a")}
                direction["market_lean"] = {
                    key: self._clamp(0.5 + diff[key] * 2.0) for key in ("h", "d", "a")
                }
                features["lean"] = {key: round(diff[key], 4) for key in ("h", "d", "a")}
                features["lean_favors"] = max(diff, key=lambda key: abs(diff[key]))

            jc_return = market_divergence.get("jc_return_rate") or 0.0
            euro_return = market_divergence.get("external_return_rate") or 0.0
            if jc_return > 0 and euro_return > 0:
                level = (jc_return + euro_return) / 2.0
                gap = abs(jc_return - euro_return)
                quality = self._clamp((level - 0.80) / 0.15)
                efficiency = self._clamp(quality - min(gap * 2.0, 0.5), 0.05, 0.95)
                certainty["market_efficiency"] = efficiency
                features["jc_return"] = round(jc_return, 4)
                features["euro_return"] = round(euro_return, 4)
                features["return_gap"] = round(gap, 4)
                features["efficiency"] = round(efficiency, 4)

        if prior_record and had_probs:
            prior_probs = prior_record.get("jc_probs") or {}
            try:
                delta = {key: had_probs[key] - float(prior_probs[key]) for key in ("h", "d", "a")}
            except (KeyError, TypeError, ValueError):
                delta = None
            if delta:
                movement = 0.5 * sum(abs(value) for value in delta.values())
                if movement >= 0.0005:  # 0.05 个百分点以上才视为有效漂移
                    direction["market_drift"] = {
                        key: self._clamp(0.5 + delta[key] * 5.0) for key in ("h", "d", "a")
                    }
                    features["drift"] = {key: round(delta[key], 4) for key in ("h", "d", "a")}
                    features["drift_total"] = round(movement, 4)
                    features["drift_prior_time"] = prior_record.get("run_time", "")

        home_form = self._form_score(home_stats.recent_form)
        away_form = self._form_score(away_stats.recent_form)
        if home_form is not None or away_form is not None:
            available_forms = [f for f in (home_form, away_form) if f is not None]
            certainty["team_form"] = max(available_forms)
            direction["team_form"] = {
                "h": home_form, "d": 0.5 if available_forms else None, "a": away_form,
            }

        if h2h.total_matches > 0:
            home_rate = h2h.home_wins / h2h.total_matches
            draw_rate = h2h.draws / h2h.total_matches
            away_rate = h2h.away_wins / h2h.total_matches
            certainty["h2h_record"] = max(home_rate, away_rate)
            direction["h2h_record"] = {"h": home_rate, "d": draw_rate, "a": away_rate}

        home_record_rate = self._win_rate(home_stats.home_record)
        away_record_rate = self._win_rate(away_stats.away_record)
        if home_record_rate is not None or away_record_rate is not None:
            available_rates = [r for r in (home_record_rate, away_record_rate) if r is not None]
            certainty["home_advantage"] = max(available_rates)
            direction["home_advantage"] = {
                "h": home_record_rate, "d": 0.5 if available_rates else None,
                "a": away_record_rate,
            }

        home_rank = home_stats.rank if home_stats.rank != UNKNOWN_RANK else None
        away_rank = away_stats.rank if away_stats.rank != UNKNOWN_RANK else None
        if home_rank is not None and away_rank is not None:
            # 与前程一致: 排名差越大，主队/客队优势越明显；缺失排名时不计算
            home_edge = min(max(0.5 + (away_rank - home_rank) * 0.05, 0.1), 0.9)
            certainty["rank_strength"] = max(home_edge, 1.0 - home_edge)
            direction["rank_strength"] = {"h": home_edge, "d": 0.5, "a": 1.0 - home_edge}

        if weather is not None:
            # 天气只影响可预测性，不直接判方向：恶劣天气降低确定性
            certainty["weather_impact"] = 0.35 if weather.precipitation > 5 else 0.5

        return certainty, direction, features

    @staticmethod
    def _clamp(value: float, low: float = 0.1, high: float = 0.9) -> float:
        """把方向支持度限制在合理区间，避免极端赔率放大"""
        return min(max(value, low), high)

    @staticmethod
    def _normalized_probs(odds: Dict[str, float]) -> Optional[Dict[str, float]]:
        """赔率转去水概率（按三项隐含概率比例归一化，去除博彩公司抽水）"""
        if not odds:
            return None
        try:
            prices = {key: float(odds[key]) for key in ("h", "d", "a")}
        except (KeyError, TypeError, ValueError):
            return None
        if any(not math.isfinite(value) or value <= 1.0 for value in prices.values()):
            return None
        inverse = {key: 1.0 / value for key, value in prices.items()}
        total = sum(inverse.values())
        if total <= 0:
            return None
        return {key: value / total for key, value in inverse.items()}

    @staticmethod
    def _win_rate(record: Dict) -> Optional[float]:
        """从主/客场战绩中计算胜率，无数据返回 None"""
        if not record:
            return None
        try:
            played = sum(int(record.get(k, 0) or 0) for k in ("wins", "draws", "losses"))
            wins = int(record.get("wins", 0) or 0)
        except (TypeError, ValueError):
            return None
        if played <= 0:
            return None
        return min(max(wins / played, 0.0), 1.0)

    @staticmethod
    def _weighted_mean(dims: Dict, direction: Optional[str] = None) -> Optional[float]:
        """按 ANALYSIS_WEIGHTS 对可用维度做加权平均（缺失维度自动重新归一化）"""
        total = 0.0
        weight = 0.0
        for key, value in dims.items():
            w = ANALYSIS_WEIGHTS.get(key, 0.0)
            if w <= 0:
                continue
            v = value if direction is None else value.get(direction)
            if v is None:
                continue
            total += w * v
            weight += w
        return total / weight if weight > 0 else None

    def _option_score(self, direction_dims, direction: str, option_prob: Optional[float]) -> Optional[float]:
        """单个选项的支持度: 自身市场概率 + 其他方向维度（共用权重并重新归一化）"""
        total = 0.0
        weight = 0.0

        w_odds = ANALYSIS_WEIGHTS.get("odds_probability", 0.0)
        if option_prob is not None and w_odds > 0:
            total += w_odds * option_prob
            weight += w_odds

        for key, values in direction_dims.items():
            if key == "odds_probability":
                continue
            w = ANALYSIS_WEIGHTS.get(key, 0.0)
            if w <= 0:
                continue
            v = values.get(direction)
            if v is None:
                continue
            total += w * v
            weight += w

        return total / weight if weight > 0 else None

    @staticmethod
    def _handicap_line(match: Match):
        """读取竞彩让球数；无让球数或格式异常返回 None"""
        raw = getattr(match, "hhad_line", "") or \
            (getattr(match, "hhad_odds", None) or {}).get("line")
        if raw in (None, ""):
            return None
        text = str(raw).strip().replace("−", "-").replace("＋", "+")
        try:
            value = float(text)
        except ValueError:
            return None
        return value if math.isfinite(value) else None

    def _handicap_direction_dims(self, match: Match, direction_dims):
        """让球方向支持度：只使用让球盘与让球线修正后的排名实力。

        胜平负的球队状态/交锋/两路倾向衡量的是 90 分钟赛果，不能直接搬到
        “让球主胜/让球平局/让球客胜”上，因此这里不复用 1X2 方向支持度，
        避免让球选项被胜平负口径带偏。
        """
        dims = {}
        rank = (direction_dims or {}).get("rank_strength")
        if rank and rank.get("h") is not None:
            home_edge = rank["h"]
            line = self._handicap_line(match)
            if line is not None:
                # 主队让球（line 为负）时门槛更高，受让（line 为正）时更容易
                home_edge = self._clamp(home_edge + line * 0.12)
            dims["rank_strength"] = {
                "h": home_edge, "d": 0.5, "a": 1.0 - home_edge,
            }
        return dims

    def _make_recommendation(self, match: Match, direction_dims, stability: float):
        """在胜平负与让球胜平负中选出支持度最高的选项。

        仅让球盘可选（无竞彩胜平负赔率）时也生成让球推荐，不再直接判“无推荐”。
        """
        had_probs = self._normalized_probs(match.had_odds)
        hhad_probs = self._normalized_probs(match.hhad_odds)
        if not had_probs and not hhad_probs:
            return "无推荐", 0.0, 0.0, "had"

        options = []  # (描述, 赔率, 类型, 方向, 该方向市场概率, 方向支持度)
        if had_probs and match.had_odds:
            options.extend([
                ("主胜", match.had_odds["h"], "had", "h", had_probs["h"], direction_dims),
                ("平局", match.had_odds["d"], "had", "d", had_probs["d"], direction_dims),
                ("客胜", match.had_odds["a"], "had", "a", had_probs["a"], direction_dims),
            ])
        hhad_line = self._handicap_line(match)
        if hhad_probs and match.hhad_odds and hhad_line is not None:
            hhad_dims = self._handicap_direction_dims(match, direction_dims)
            options.extend([
                ("让球主胜", match.hhad_odds["h"], "hhad", "h", hhad_probs["h"], hhad_dims),
                ("让球平局", match.hhad_odds["d"], "hhad", "d", hhad_probs["d"], hhad_dims),
                ("让球客胜", match.hhad_odds["a"], "hhad", "a", hhad_probs["a"], hhad_dims),
            ])

        best = None
        best_score = -1.0
        for desc, odds, otype, direction, prob, dims in options:
            score = self._option_score(dims, direction, prob)
            if score is None:
                continue
            if score > best_score:
                best_score = score
                best = (desc, odds, otype)

        if not best:
            return "无推荐", 0.0, 0.0, "had"

        confidence = min(best_score * stability, 0.95)
        return best[0], confidence, best[1], best[2]

    def _form_score(self, form):
        """近期状态评分；无数据返回 None（不再用 0.5 默认值）"""
        if not form:
            return None
        weights = [1.5, 1.2, 1.0, 0.8, 0.5]
        score = 0.0
        max_score = 0.0
        for i, result in enumerate(form[:5]):
            w = weights[i]
            if result == "W":
                score += w
            elif result == "D":
                score += 0.5 * w
            max_score += w
        return score / max_score if max_score > 0 else None

    def analyze_all_matches(self, matches, prior_map=None):
        analyzed = []
        prior_map = prior_map or {}
        # 未覆盖优先：先规划本轮真实数据预算分配，再逐场分析
        try:
            self.team_fetcher.plan(matches)
        except Exception as e:  # noqa: BLE001 规划失败退回顺序模式，不阻断分析
            log(f"[WARN] 真实数据选取计划失败，退回顺序模式: {e}")
        for match in matches:
            try:
                # 优先按 (比赛日, 场次编号) 或唯一 match_id 取基准，避免跨周同编号串场
                prior_record = prior_map.get((match.match_date, match.match_num))
                if prior_record is None and match.match_id:
                    prior_record = prior_map.get(match.match_id)
                analyzed.append(self.analyze_match(match, prior_record))
            except Exception as e:
                log(f"[ERROR] 分析 {match.home_team} vs {match.away_team} 失败: {e}")
                analyzed.append(match)
        analyzed.sort(key=lambda m: m.analysis_score, reverse=True)
        return analyzed
