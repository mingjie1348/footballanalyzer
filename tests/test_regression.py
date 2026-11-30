"""离线回归测试（标准库 unittest，不联网、不需要 Key）。

运行：python -m unittest discover -s tests -v
"""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
SCRIPT_DIR = PROJECT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from dimension_stats import resolve_leg_probability, settle_hhad
from football_analyzer.analyzers.match_analyzer import MatchAnalyzer
from football_analyzer.analyzers.strategy import StrategyGenerator, pick_probability
from football_analyzer.config import (
    ACTIVE_WEIGHT_PROFILE, BETTING_ALLOCATION_TEXT, BETTING_CONFIG,
    DEFAULT_LEAGUE_STABILITY, RESULTS_SOURCE_NAME, SNAPSHOT_SCHEMA_VERSION,
    TEAM_CITIES,
)
from football_analyzer.lineage import compute_engine_version, lineage_of
from football_analyzer.data_fetchers.real_stats import (
    RealStatsFetcher, _api_season, parse_api_opponent, parse_fd_opponent,
    unique_api_fixture, unique_fd_fixture,
)
from football_analyzer.data_fetchers.sporttery import SportteryFetcher
from football_analyzer.data_fetchers.team_mapping import TeamMapper
from football_analyzer.data_fetchers.weather import WeatherFetcher
from football_analyzer.models import (
    BettingStrategy, Match, MixedParlay, ScoreOption, ScorePick, Ticket, TicketLeg,
)
from football_analyzer.mixed_parlay import build_mixed_parlay
from football_analyzer.score_picks import (
    EXACT_SCORES, build_score_picks, normalized_score_options, parse_crs,
    settle_score_option,
)
from football_analyzer.simple_list import build_simple_list
from football_analyzer.snapshots import (
    crs_odds_of, hhad_line_of, hhad_missing_of, leg_probability_of, record_from_match,
)


def make_match(num, confidence, odds=1.80, stability=0.80, recommendation="主胜"):
    return Match(
        match_id=f"id-{num}", match_num=num, league="英超",
        home_team=f"主队{num}", away_team=f"客队{num}",
        home_rank="英超1", away_rank="英超5",
        match_date="2026-11-01", match_time="21:00", status="Selling",
        had_odds={"h": odds, "d": 3.5, "a": 4.2},
        hhad_odds={"h": odds, "d": 3.5, "a": 4.2, "line": "-1"},
        confidence=confidence, recommendation=recommendation,
        analysis_details={
            "league_stability": stability,
            "pick_odds": odds,
            "pick_type": "had",
        },
    )


def _locked_append_worker(snapshot_dir, worker_id, count):
    from football_analyzer.snapshots import append_records
    records = [
        {
            "record_id": f"lock-{worker_id}-{index}",
            "match_date": "2026-11-01",
            "match_num": f"并发{worker_id}-{index}",
            "home_team": f"主队{worker_id}-{index}",
            "away_team": f"客队{worker_id}-{index}",
        }
        for index in range(count)
    ]
    append_records(records, snapshot_dir=snapshot_dir)


class OddsTest(unittest.TestCase):
    def test_parse_odds_rejects_invalid(self):
        self.assertEqual(SportteryFetcher._parse_odds({"h": 0.9, "d": 3, "a": 4}), {})
        self.assertEqual(SportteryFetcher._parse_odds({"h": float("nan"), "d": 3, "a": 4}), {})
        self.assertEqual(SportteryFetcher._parse_odds({"h": float("inf"), "d": 3, "a": 4}), {})
        self.assertEqual(SportteryFetcher._parse_odds({"h": "x", "d": 3, "a": 4}), {})
        self.assertEqual(
            SportteryFetcher._parse_odds({"h": 1.5, "d": 3, "a": 4}, with_line=True),
            {"h": 1.5, "d": 3.0, "a": 4.0, "line": ""},
        )

    def test_normalized_probs_sum_to_one(self):
        probs = MatchAnalyzer._normalized_probs({"h": 1.6, "d": 3.8, "a": 5.2})
        self.assertAlmostEqual(sum(probs.values()), 1.0)

    def test_normalized_probs_reject_invalid_prices(self):
        for bad in (0.9, -2.0, float("nan"), float("inf"), "x"):
            with self.subTest(bad=bad):
                odds = {"h": bad, "d": 3.0, "a": 4.0}
                self.assertIsNone(MatchAnalyzer._normalized_probs(odds))
                self.assertEqual(MatchAnalyzer._return_rate(odds), 0.0)

    def test_empty_league_stability_default(self):
        self.assertEqual(MatchAnalyzer().get_league_stability(""), DEFAULT_LEAGUE_STABILITY)
        mapper = TeamMapper(str(PROJECT / "data" / "team_aliases.json"))
        self.assertIsNone(mapper.resolve("", "阿森纳"))


class StrategyTest(unittest.TestCase):
    @staticmethod
    def _product(values):
        total = 1.0
        for value in values:
            total *= value
        return total

    def test_three_tickets_budget_split(self):
        # 三注正选 60/30/10 + 一注参考 5串1，参考票不投入资金
        matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9) for i in range(9)]
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        self.assertEqual(len(strategy.tickets), 4)
        positives = [t for t in strategy.tickets if not t.reference]
        self.assertEqual([len(t.legs) for t in positives], [2, 3, 4])
        self.assertEqual([t.investment for t in positives], [60.0, 30.0, 10.0])
        self.assertEqual(BETTING_ALLOCATION_TEXT, "60% / 30% / 10%")
        self.assertEqual(sum(t.investment for t in positives), 100.0)
        self.assertEqual([leg.match.match_num for leg in positives[0].legs],
                         ["周六100", "周六101"])
        self.assertEqual([leg.match.match_num for leg in positives[1].legs],
                         ["周六102", "周六103", "周六104"])
        self.assertEqual([leg.match.match_num for leg in positives[2].legs],
                         ["周六105", "周六106", "周六107", "周六108"])
        positive_keys = [leg.match.match_num for t in positives for leg in t.legs]
        self.assertEqual(len(positive_keys), len(set(positive_keys)))

        reference = strategy.tickets[-1]
        self.assertTrue(reference.reference)
        self.assertEqual(len(reference.legs), 5)
        self.assertEqual([leg.match.match_num for leg in reference.legs],
                         ["周六100", "周六101", "周六102", "周六103", "周六104"])
        self.assertEqual(reference.investment, 0.0)
        self.assertEqual(reference.expected_return,
                         round(100 * 1.9 ** 5, 0))
        self.assertEqual(reference.total_odds, round(1.9 ** 5, 2))

    def test_win_probability_is_product_of_legs(self):
        # 单腿概率连乘 = 各腿单腿去水概率连乘；单腿去水概率 = 去水归一化方向概率
        matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9) for i in range(8)]
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        for ticket in strategy.tickets:
            if not ticket.legs:
                self.assertEqual(ticket.win_probability, 0.0)
                continue
            self.assertAlmostEqual(ticket.win_probability,
                                   self._product([leg.probability for leg in ticket.legs]))
            for leg in ticket.legs:
                self.assertAlmostEqual(leg.probability,
                                       (1 / 1.9) / (1 / 1.9 + 1 / 3.5 + 1 / 4.2))
                self.assertTrue(0 < leg.probability < 1)

    def test_reference_5x1_no_bet_when_pool_short(self):
        # 4 场时：2串1 可下注，3/4串1 剩余不足；参考 5串1 不足 5 腿，不生成、不投入
        matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9) for i in range(4)]
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        positives = [t for t in strategy.tickets if not t.reference]
        self.assertEqual([len(t.legs) for t in positives], [2, 0, 0])
        reference = strategy.tickets[-1]
        self.assertTrue(reference.reference)
        self.assertEqual(reference.legs, [])
        self.assertEqual(reference.investment, 0)
        self.assertEqual(reference.expected_return, 0)
        self.assertTrue(any("需要 5 场" in note for note in strategy.notes))
        text = "\n".join(build_simple_list(strategy))
        self.assertIn("5串1（未生成）", text)
        self.assertNotIn("0串1", text)

    def test_insufficient_pool_no_shortening(self):
        # 只有 2 场：仅 2串1 可下注，3/4/5串1 不降级、不下注
        matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9) for i in range(2)]
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        self.assertEqual(len(strategy.tickets), 4)
        self.assertEqual(len(strategy.tickets[0].legs), 2)
        self.assertEqual(strategy.tickets[0].investment, 100.0)
        for ticket in strategy.tickets[1:]:
            self.assertEqual(ticket.legs, [])
            self.assertEqual(ticket.investment, 0)
        self.assertTrue(any("需要 3 场" in note and "剩余 0 场" in note
                            for note in strategy.notes))

    def test_budget_rounding_sums_to_total(self):
        # 金额按元取整，尾差计入金额最大的一注，合计等于总预算
        matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9) for i in range(8)]
        strategy = StrategyGenerator(total_budget=33).generate_strategy(matches)
        positives = [t for t in strategy.tickets if not t.reference]
        self.assertEqual(sum(t.investment for t in positives), 33.0)
        self.assertEqual(StrategyGenerator(total_budget=100.5).total_budget, 101)

    def test_invalid_budget_rejected_before_fetching(self):
        from football_analyzer.main import main as run_main
        for value in ("nan", "inf", "0", "0.5"):
            with self.subTest(value=value):
                self.assertEqual(run_main(["--budget", value, "--no-open"]), 2)
        for value in (0, 0.5, float("nan"), float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    StrategyGenerator(total_budget=value)

    def test_strong_divergence_excluded(self):
        # 4 场里 1 场强分歧被剔除，剩 3 场：仅2串1可下注，3/4/5串1剩余不足
        matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9) for i in range(4)]
        matches[0].analysis_details["market_divergence"] = {"divergence": 0.08}
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        self.assertEqual(len(strategy.excluded_matches), 1)
        self.assertEqual([leg.match.match_num for leg in strategy.tickets[0].legs],
                         ["周六101", "周六102"])
        self.assertEqual(strategy.tickets[1].legs, [])
        self.assertEqual(strategy.tickets[2].legs, [])
        self.assertEqual(strategy.tickets[3].legs, [])
        self.assertTrue(any("需要 3 场" in note and "剩余 1 场" in note
                            for note in strategy.notes))
        mixed_keys = {leg.match.match_id for leg in strategy.mixed_parlay.legs}
        self.assertNotIn(matches[0].match_id, mixed_keys)


class MixedParlayTest(unittest.TestCase):
    def test_reference_is_unique_bounded_and_independent(self):
        matches = [make_match(f"周六{200 + i}", 0.9 - i * 0.02, 2.0) for i in range(9)]
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        parlay = strategy.mixed_parlay
        self.assertEqual(parlay.status, "ok")
        self.assertEqual(len(parlay.legs), 4)
        keys = [leg.match.match_id for leg in parlay.legs]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(parlay.nominal_return, 100 * parlay.total_odds)
        probability = 1.0
        odds = 1.0
        for leg in parlay.legs:
            probability *= leg.probability
            odds *= leg.odds
        self.assertAlmostEqual(parlay.win_probability, probability)
        self.assertAlmostEqual(parlay.total_odds, odds)
        self.assertIn("投入 0 元", parlay.note)

    def test_invalid_books_and_missing_handicap_line_are_skipped(self):
        match = make_match("周六301", 0.8)
        match.had_odds = {"h": float("nan"), "d": 3.5, "a": 4.2}
        match.hhad_odds = {"h": float("inf"), "d": 3.5, "a": 4.2}
        match.hhad_line = ""
        match.crs_odds = {"0:0": 6.0}
        parlay = build_mixed_parlay([match], 100)
        self.assertEqual(parlay.status, "insufficient")
        self.assertEqual(parlay.legs, [])

    def test_duplicates_are_removed_without_dropping_unidentified_matches(self):
        first = make_match("周六302", 0.8)
        duplicate = make_match("周六302", 0.7)
        second = make_match("周六303", 0.6)
        second.match_id = ""
        second.match_num = ""
        parlay = build_mixed_parlay([first, duplicate, second], 100)
        self.assertEqual(parlay.status, "ok")
        self.assertEqual(len(parlay.legs), 2)
        self.assertNotEqual(parlay.legs[0].match, parlay.legs[1].match)

    def test_low_total_uses_higher_odds_candidate(self):
        matches = []
        for index in range(3):
            match = make_match(f"周六{310 + index}", 0.8)
            match.had_odds = {"h": 3.0, "d": 3.0, "a": 3.0}
            match.hhad_odds = {"h": 1.6, "d": 3.0, "a": 3.0, "line": "-1"}
            matches.append(match)
        parlay = build_mixed_parlay(matches, 100)
        self.assertGreaterEqual(parlay.total_odds, 8.0)
        self.assertTrue(any(leg.market == "had" for leg in parlay.legs))

    def test_high_total_uses_lower_odds_candidate(self):
        matches = []
        for index in range(4):
            match = make_match(f"周六{320 + index}", 0.8)
            match.had_odds = {"h": 4.0, "d": 4.0, "a": 4.0}
            match.hhad_odds = {"h": 2.0, "d": 2.0, "a": 2.0, "line": "-1"}
            matches.append(match)
        parlay = build_mixed_parlay(matches, 100)
        self.assertLessEqual(parlay.total_odds, 60.0)
        self.assertTrue(any(leg.market == "hhad" for leg in parlay.legs))

    def test_incomplete_score_board_is_not_used_as_a_leg(self):
        matches = [make_match(f"周六{325 + index}", 0.8) for index in range(2)]
        for match in matches:
            match.had_odds = {}
            match.hhad_odds = {}
            match.crs_odds = {"0:0": 6.0, "0:1": 7.0}
        self.assertEqual(build_mixed_parlay(matches, 100).status, "insufficient")
        for match in matches:
            match.crs_odds = crs_payload()
        parlay = build_mixed_parlay(matches, 100)
        self.assertEqual(parlay.status, "ok")
        self.assertTrue(all(leg.market == "crs" for leg in parlay.legs))

    def test_invalid_handicap_line_is_not_used_as_a_leg(self):
        matches = [make_match(f"周六{326 + index}", 0.8) for index in range(2)]
        for match in matches:
            match.had_odds = {}
            match.hhad_odds = {"h": 1.8, "d": 3.5, "a": 4.2, "line": "nan"}
        parlay = build_mixed_parlay(matches, 100)
        self.assertEqual(parlay.status, "insufficient")
        self.assertEqual(parlay.legs, [])

    def test_missing_reference_does_not_change_tickets(self):
        from unittest.mock import patch
        matches = [make_match(f"周六{330 + i}", 0.9 - i * 0.02, 2.0) for i in range(9)]
        unavailable = MixedParlay(status="insufficient", note="测试：无可用腿")
        with patch("football_analyzer.analyzers.strategy.build_mixed_parlay",
                   return_value=unavailable):
            strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        self.assertIs(strategy.mixed_parlay, unavailable)
        self.assertEqual([t.investment for t in strategy.tickets[:3]], [60.0, 30.0, 10.0])
        self.assertEqual([len(t.legs) for t in strategy.tickets], [2, 3, 4, 5])


def crs_payload():
    """构造与竞彩接口同结构的 31 项比分赔率（28 精确比分 + 3 个“其他”）"""
    raw = {}
    for home in range(6):
        for away in range(3):
            raw[f"s{home:02d}s{away:02d}"] = str(9.0 + home * 2 + away)
    for home in range(3):
        for away in range(3, 6):
            raw[f"s{home:02d}s{away:02d}"] = str(9.0 + home + away)
    raw["s03s03"] = "7.50"
    raw.update({"s1sh": "18.0", "s1sd": "12.0", "s1sa": "20.0"})
    # 辅助字段/元数据必须被忽略，不能进入归一化
    raw.update({"s00s00f": "x", "goalLine": "", "updateDate": "2026-11-04"})
    return raw


class ScorePicksTest(unittest.TestCase):
    def test_parse_crs_maps_31_options(self):
        odds = parse_crs(crs_payload())
        self.assertEqual(len(odds), 31)
        self.assertAlmostEqual(odds["2:1"], 14.0)
        self.assertEqual(odds["胜其他"], 18.0)
        self.assertNotIn("s00s00", odds)
        self.assertNotIn("goalLine", odds)
        # 重新解析已转换标签的字典必须幂等
        self.assertEqual(parse_crs(odds), odds)

    def test_devig_probabilities_sum_to_one_and_sorted(self):
        options = normalized_score_options(parse_crs(crs_payload()))
        self.assertEqual(len(options), 31)
        self.assertAlmostEqual(sum(option.probability for option in options), 1.0)
        for left, right in zip(options, options[1:]):
            self.assertGreaterEqual(left.probability, right.probability)
        self.assertEqual([option.rank for option in options], list(range(1, 32)))

    def test_missing_crs_no_pick(self):
        match = make_match("周六001", 0.8)
        picks = build_score_picks([match], limit=2)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0].status, "missing")
        self.assertEqual(picks[0].missing_reason, "比分赔率未获取")
        self.assertEqual(picks[0].options, [])

    def test_build_top3(self):
        match = make_match("周六001", 0.8)
        match.crs_odds = parse_crs(crs_payload())
        pick = build_score_picks([match], limit=1)[0]
        self.assertEqual(pick.status, "ok")
        self.assertEqual(pick.option_count, 31)
        self.assertEqual(len(pick.options), 3)
        self.assertEqual([option.rank for option in pick.options], [1, 2, 3])

    def test_settle_regular_time_and_other(self):
        self.assertTrue(settle_score_option("2:1", 2, 1))
        self.assertFalse(settle_score_option("2:1", 1, 2))
        # 4:3 不在 28 个精确比分内 -> 胜其他
        self.assertTrue(settle_score_option("胜其他", 4, 3))
        self.assertFalse(settle_score_option("胜其他", 2, 0))
        self.assertTrue(settle_score_option("平其他", 4, 4))
        self.assertFalse(settle_score_option("平其他", 3, 3))
        # 0:4 是精确比分，不能算负其他；0:6 才是负其他
        self.assertFalse(settle_score_option("负其他", 0, 4))
        self.assertTrue(settle_score_option("负其他", 0, 6))
        self.assertEqual(len(EXACT_SCORES), 28)

    def test_extra_time_never_used_as_regular_time(self):
        from football_analyzer.results import parse_score
        self.assertEqual(parse_score({
            "duration": "EXTRA_TIME",
            "regularTime": {"home": 1, "away": 1},
            "fullTime": {"home": 2, "away": 1},
        }), ("d", "1:1"))
        # 点球大战且无 regularTime：不得用 fullTime 当常规时间
        self.assertIsNone(parse_score({
            "duration": "PENALTY_SHOOTOUT",
            "fullTime": {"home": 1, "away": 1},
        }))
        self.assertIsNone(parse_score({
            "duration": "EXTRA_TIME",
            "fullTime": {"home": 3, "away": 1},
        }))

    def test_score_board_does_not_change_tickets(self):
        def build(with_crs):
            matches = [make_match(f"周六{100 + i}", 0.9 - i * 0.02, 1.9)
                       for i in range(9)]
            if with_crs:
                for match in matches[:2]:
                    match.crs_odds = parse_crs(crs_payload())
            return StrategyGenerator(total_budget=100).generate_strategy(matches)

        base = build(False)
        scored = build(True)
        self.assertEqual(len(scored.score_picks), 2)
        self.assertTrue(all(pick.status == "ok" for pick in scored.score_picks))
        self.assertEqual([t.name for t in base.tickets], [t.name for t in scored.tickets])
        for left, right in zip(base.tickets, scored.tickets):
            self.assertEqual([leg.match.match_num for leg in left.legs],
                             [leg.match.match_num for leg in right.legs])
            self.assertEqual([leg.odds for leg in left.legs],
                             [leg.odds for leg in right.legs])
            self.assertEqual(left.investment, right.investment)
            self.assertEqual(left.total_odds, right.total_odds)
            self.assertEqual(left.expected_return, right.expected_return)
            self.assertAlmostEqual(left.win_probability, right.win_probability)
        self.assertEqual(base.best_case_return, scored.best_case_return)
        self.assertEqual(base.safe_case_return, scored.safe_case_return)
        text = "\n".join(build_simple_list(scored))
        self.assertIn("【比分参考】不计入资金、不参与串关、仅作参考", text)
        self.assertIn("去水概率", text)

    def test_record_writes_score_pick(self):
        match = make_match("周六001", 0.8)
        match.crs_odds = parse_crs(crs_payload())
        pick = build_score_picks([match], limit=1)[0]
        record = record_from_match(match, "2026-11-01T13:00:00",
                                   match_date_default="2026-11-01",
                                   score_pick=pick)
        payload = record["score_pick"]
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["option_count"], 31)
        self.assertEqual(payload["expected_count"], 31)
        self.assertEqual(len(payload["options"]), 3)
        self.assertEqual(payload["options"][0]["rank"], 1)
        self.assertEqual(payload["rank_basis"], "去水概率降序")
        # 未进入比分板块的比赛写 null，便于区分“未选场”和“缺失”
        self.assertIsNone(record_from_match(
            make_match("周六002", 0.7), "2026-11-01T13:00:00")["score_pick"])

    def test_record_writes_full_crs_odds(self):
        match = make_match("周六001", 0.8)
        match.crs_odds = parse_crs(crs_payload())
        record = record_from_match(match, "2026-11-01T13:00:00",
                                   match_date_default="2026-11-01")
        self.assertEqual(len(record["crs_odds"]), 31)
        self.assertEqual(record["crs_odds"]["0:0"], 9.0)
        self.assertEqual(record["crs_odds"]["胜其他"], 18.0)
        self.assertEqual(list(record["crs_odds"]), sorted(record["crs_odds"]))
        self.assertEqual(crs_odds_of(record), record["crs_odds"])
        # 旧记录没有 crs_odds：读取为空，不报错、不用推荐选项反推
        self.assertEqual(crs_odds_of({"score_pick": {"options": []}}), {})


class HandicapTest(unittest.TestCase):
    @staticmethod
    def _hhad_match(line="-1"):
        return Match(
            match_id="周一008", match_num="周一008", league="葡超",
            home_team="本菲卡", away_team="阿尔维卡", home_rank="", away_rank="",
            match_date="2026-11-01", match_time="03:15", status="Selling",
            had_odds={}, hhad_odds={"h": 1.9, "d": 3.2, "a": 3.6, "line": line},
        )

    def test_hhad_only_generates_recommendation(self):
        rec, conf, odds, pick_type = MatchAnalyzer()._make_recommendation(
            self._hhad_match(), {}, 0.80)
        self.assertEqual(pick_type, "hhad")
        self.assertIn(rec, ("让球主胜", "让球平局", "让球客胜"))
        self.assertGreater(conf, 0)
        self.assertGreater(odds, 0)

    def test_hhad_requires_finite_goal_line(self):
        analyzer = MatchAnalyzer()
        for line in (None, "", "x", "nan", "inf", "-inf"):
            with self.subTest(line=line):
                rec, conf, odds, pick_type = analyzer._make_recommendation(
                    self._hhad_match(line=line), {}, 0.80)
                self.assertEqual((rec, conf, odds, pick_type),
                                 ("无推荐", 0.0, 0.0, "had"))

    def test_handicap_does_not_reuse_1x2_direction(self):
        match = self._hhad_match()
        match.hhad_odds = {"h": 4.2, "d": 3.6, "a": 1.5, "line": "-1"}
        # 胜平负口径强烈看高主队，但让球盘独立判断，不能被带偏
        direction = {"team_form": {"h": 0.95, "d": 0.5, "a": 0.05}}
        rec, _, _, pick_type = MatchAnalyzer()._make_recommendation(
            match, direction, 0.80)
        self.assertEqual(pick_type, "hhad")
        self.assertEqual(rec, "让球客胜")
        dims = MatchAnalyzer()._handicap_direction_dims(match, direction)
        self.assertEqual(dims, {})

    def test_handicap_line_adjusts_rank_edge(self):
        analyzer = MatchAnalyzer()
        direction = {"rank_strength": {"h": 0.7, "d": 0.5, "a": 0.3}}
        dims = analyzer._handicap_direction_dims(
            self._hhad_match(line="-1"), direction)
        self.assertAlmostEqual(dims["rank_strength"]["h"], 0.58)

    def test_hhad_only_matches_enter_tickets(self):
        matches = []
        for i in range(8):
            match = self._hhad_match()
            match.match_num = f"周一{100 + i}"
            match.match_id = f"hhad-{i}"
            match.recommendation = "让球主胜"
            match.confidence = 0.8
            match.analysis_details = {
                "league_stability": 0.80, "pick_odds": 1.9, "pick_type": "hhad",
            }
            matches.append(match)
        strategy = StrategyGenerator(total_budget=100).generate_strategy(matches)
        positives = [t for t in strategy.tickets if not t.reference]
        self.assertEqual([len(t.legs) for t in positives], [2, 3, 0])
        self.assertTrue(all(leg.odds_type == "hhad"
                            for ticket in strategy.tickets for leg in ticket.legs))


class TeamMapperTest(unittest.TestCase):
    def setUp(self):
        self.mapper = TeamMapper(str(PROJECT / "data" / "team_aliases.json"))

    def test_cross_league_cup_lookup(self):
        self.assertEqual(self.mapper.resolve("欧冠", "阿森纳")["aliases"], ["Arsenal"])
        self.assertEqual(self.mapper.resolve("欧联", "本菲卡")["aliases"],
                         ["SL Benfica", "Benfica"])
        self.assertEqual(self.mapper.resolve("欧冠", "布鲁日")["aliases"],
                         ["Club Brugge", "Club Brugge KV"])

    def test_cross_league_ambiguity_rejected(self):
        # 蒙扎同时收录在意甲/意乙，跨联赛唯一性不成立时必须放弃
        self.assertIsNone(self.mapper.resolve("欧冠", "蒙扎"))

    def test_shorthand_unique_containment(self):
        # 竞彩常用简称：只有被表中唯一全称包含时才映射
        cases = {
            "加拉塔萨": "加拉塔萨雷",
            "斯拉维亚": "布拉格斯拉维亚",
            "埃因霍温": "PSV埃因霍温",
            "比利亚雷": "比利亚雷亚尔",
            "巴黎圣曼": "巴黎圣曼",
        }
        for shorthand, full in cases.items():
            record = self.mapper.resolve("欧冠", shorthand)
            self.assertIsNotNone(record, f"{shorthand} 未映射")
            self.assertEqual(record["cn"], full)
        # 巴黎圣曼 是竞彩简称条目，别名必须与巴黎圣日耳曼完全一致
        self.assertEqual(self.mapper.resolve("欧冠", "巴黎圣曼")["aliases"],
                         self.mapper.resolve("法甲", "巴黎圣日耳曼")["aliases"])

    def test_shorthand_ambiguity_rejected(self):
        # 「布拉格」同时被布拉格斯巴达/布拉格斯拉维亚包含，必须放弃
        self.assertIsNone(self.mapper.resolve("欧冠", "布拉格"))
        # 两字简称不做包含匹配（避免「曼谷」这类泛化前缀误配）
        self.assertIsNone(self.mapper.resolve("欧冠", "曼谷"))

    def test_official_suffix_normalized(self):
        from football_analyzer.data_fetchers.team_mapping import normalize_name
        self.assertEqual(normalize_name("Galatasaray SK"),
                         normalize_name("Galatasaray"))
        self.assertEqual(normalize_name("SK Slavia Praha"),
                         normalize_name("Slavia Praha"))
        self.assertEqual(normalize_name("ŠK Slovan Bratislava"),
                         normalize_name("Slovan Bratislava"))
        self.assertEqual(normalize_name("Beşiktaş JK"),
                         normalize_name("Beşiktaş"))

    def test_new_leagues_covered(self):
        self.assertEqual(self.mapper.resolve("中超", "上海海港")["aliases"],
                         ["Shanghai Port", "Shanghai SIPG"])
        self.assertEqual(self.mapper.resolve("澳超", "墨尔本城")["aliases"],
                         ["Melbourne City"])
        self.assertEqual(self.mapper.resolve("美职", "迈阿密国际")["aliases"],
                         ["Inter Miami", "Inter Miami CF"])

    def test_top_five_league_rosters_covered(self):
        # 五大联赛按数据源官方全名收录，升班马与带前缀/成立年份的队名都要能命中
        from football_analyzer.data_fetchers.team_mapping import normalize_name

        cases = {
            ("英超", "Brighton & Hove Albion FC"): "布莱顿",
            ("西甲", "CA Osasuna"): "奥萨苏纳",
            ("西甲", "Real Racing Club de Santander"): "桑坦德竞技",
            ("德甲", "1. FC Union Berlin"): "柏林联合",
            ("德甲", "SV 07 Elversberg"): "埃尔弗斯贝格",
            ("意甲", "SSC Napoli"): "那不勒斯",
            ("意甲", "FC Internazionale Milano"): "国际米兰",
            ("法甲", "Stade Rennais FC 1901"): "雷恩",
            ("法甲", "Le Mans FC"): "勒芒",
        }
        for (league, source_name), expected in cases.items():
            record = self.mapper.resolve(league, source_name)
            self.assertIsNotNone(record, f"{league} {source_name} 未映射")
            self.assertEqual(record["cn"], expected)

        for league in ("英超", "西甲", "德甲", "意甲", "法甲"):
            teams = [key for key in self.mapper.teams[league]
                     if not key.startswith("__norm__")]
            self.assertGreaterEqual(len(teams), 18, f"{league} 收录不足")
            # 同一联赛内不同球队不允许规范化别名互相覆盖
            seen = {}
            for team in teams:
                record = self.mapper.teams[league][team]
                self.assertEqual(record["normalized"],
                                 {normalize_name(a) for a in record["aliases"]} - {""})
                for norm in record["normalized"]:
                    owner = seen.setdefault(norm, record["cn"])
                    if owner == record["cn"]:
                        continue
                    # 同一支球队有多个中文名条目（如 云达不莱梅 / 不来梅）时别名集合一致
                    self.assertEqual(
                        self.mapper.teams[league][owner]["normalized"],
                        record["normalized"],
                        f"{league} 别名冲突: {norm}")


class NegativeCacheTest(unittest.TestCase):
    def test_confirmed_miss_cached(self):
        class _Miss(RealStatsFetcher):
            def __init__(self):
                super().__init__()
                self.search_calls = 0

            def _request(self, provider, path, params, kind, ttl=None):
                if path == "/teams":
                    self.search_calls += 1
                    return {"response": []}
                return None

        fetcher = _Miss()
        meta = {"api_football": 39}
        self.assertIsNone(fetcher._api_team_id(["Not A Club"], meta, "2026-11-01"))
        calls = fetcher.search_calls
        self.assertIsNone(fetcher._api_team_id(["Not A Club"], meta, "2026-11-01"))
        self.assertEqual(fetcher.search_calls, calls, "确认未命中应缓存，不能重复消耗额度")

    def test_network_failure_not_cached(self):
        class _Fail(RealStatsFetcher):
            def __init__(self):
                super().__init__()
                self.search_calls = 0

            def _request(self, provider, path, params, kind, ttl=None):
                self.search_calls += 1
                return None

        fetcher = _Fail()
        meta = {"api_football": 39}
        fetcher._api_team_id(["Any Club"], meta, "2026-11-01")
        self.assertIsNone(fetcher._api_team_id(["Any Club"], meta, "2026-11-01"))
        self.assertEqual(fetcher.search_calls, 2, "网络失败不写负缓存，保留重试机会")


class WeatherTest(unittest.TestCase):
    def test_kickoff_hour_and_home_city(self):
        class _Stub(WeatherFetcher):
            def _get_hourly(self, city, date_text):
                return {
                    "time": [f"{date_text}T20:00", f"{date_text}T21:00"],
                    "temperature_2m": [10, 9],
                    "wind_speed_10m": [12, 15],
                    "precipitation": [0.2, 0.5],
                    "weather_code": [3, 61],
                }

        match = Match(
            match_id="周日011", match_num="周日011", league="挪超",
            home_team="罗森博格", away_team="布兰", home_rank="", away_rank="",
            match_date="2026-11-01", match_time="21:00:00", status="Selling",
        )
        info = _Stub().fetch_for_match(match)
        self.assertEqual(info.city, "Trondheim")
        self.assertAlmostEqual(info.temperature, 9.0)
        self.assertEqual(info.condition, "雨")

    def test_unknown_city_and_time_skip(self):
        match = Match(
            match_id="周日012", match_num="周日012", league="挪超",
            home_team="未收录队", away_team="布兰", home_rank="", away_rank="",
            match_date="2026-11-01", match_time="21:00:00", status="Selling",
        )
        self.assertIsNone(WeatherFetcher().fetch_for_match(match))
        match.home_team = "罗森博格"
        match.match_time = ""
        self.assertIsNone(WeatherFetcher().fetch_for_match(match))


class SnapshotTest(unittest.TestCase):
    def test_record_keeps_hhad_and_pick_type(self):
        match = make_match("周六001", 0.7)
        match.had_odds = {}
        match.hhad_odds = {"h": 1.9, "d": 3.2, "a": 3.6, "line": "-1"}
        match.analysis_details["pick_type"] = "hhad"
        record = record_from_match(match, "2026-11-01T13:00:00",
                                   match_date_default="2026-11-01")
        self.assertEqual(record["pick_type"], "hhad")
        self.assertEqual(record["hhad_odds"]["line"], "-1")
        self.assertEqual(record["match_id"], "id-周六001")
        self.assertIsNone(record["jc_odds"])

    def test_record_writes_leg_probability(self):
        match = make_match("周六002", 0.6)
        record = record_from_match(match, "2026-11-01T13:00:00",
                                   match_date_default="2026-11-01")
        expected = pick_probability(match.had_odds, "h", 1.8)
        self.assertAlmostEqual(record["leg_probability"], round(expected, 6))
        self.assertAlmostEqual(leg_probability_of(record), round(expected, 6))

        # 让球推荐必须取让球盘三项赔率，而不是胜平负赔率
        match2 = make_match("周六003", 0.6, odds=1.9)
        match2.had_odds = {}
        match2.hhad_odds = {"h": 1.9, "d": 3.2, "a": 3.6, "line": "-1"}
        match2.analysis_details["pick_type"] = "hhad"
        record2 = record_from_match(match2, "2026-11-01T13:00:00",
                                    match_date_default="2026-11-01")
        expected2 = pick_probability(match2.hhad_odds, "h", 1.9)
        self.assertAlmostEqual(record2["leg_probability"], round(expected2, 6))

        no_pick = make_match("周六004", 0.6, recommendation="无推荐")
        record3 = record_from_match(no_pick, "2026-11-01T13:00:00",
                                    match_date_default="2026-11-01")
        self.assertIsNone(record3["leg_probability"])

        # 旧快照没有该字段或值非法时，读取方只当“未采集”
        self.assertIsNone(leg_probability_of({}))
        self.assertIsNone(leg_probability_of({"leg_probability": "x"}))

    def test_record_does_not_fallback_to_raw_implied_probability(self):
        invalid_books = [
            {"h": 1.8, "a": 4.2},
            {"h": float("nan"), "d": 3.5, "a": 4.2},
            {"h": float("inf"), "d": 3.5, "a": 4.2},
            {"h": 1.0, "d": 3.5, "a": 4.2},
        ]
        for book in invalid_books:
            with self.subTest(book=book):
                match = make_match("周六012", 0.6)
                match.had_odds = book
                record = record_from_match(match, "2026-11-01T13:00:00")
                self.assertIsNone(record["leg_probability"])
                self.assertIsNone(record["jc_odds"])
        match = make_match("周六013", 0.6)
        match.analysis_details["pick_odds"] = float("nan")
        self.assertIsNone(record_from_match(match, "2026-11-01T13:00:00")
                          ["leg_probability"])

    def test_malformed_snapshot_lines_are_skipped_safely(self):
        from football_analyzer.snapshots import append_records, load_records
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-11-01.jsonl"
            record = {"record_id": "kept", "match_date": "2026-11-01",
                      "match_num": "周六001"}
            path.write_text("[]\nnull\n\"text\"\nnot-json\n" +
                            json.dumps(record) + "\n", encoding="utf-8")
            self.assertEqual(load_records(tmp), [record])
            written, skipped = append_records([record], snapshot_dir=tmp)
            self.assertEqual((written, skipped), (0, 1))
            self.assertEqual(load_records(tmp), [record])

    def test_leg_probability_prefers_snapshot_then_recomputes(self):
        value, source = resolve_leg_probability({"leg_probability": 0.6})
        self.assertAlmostEqual(value, 0.6)
        self.assertEqual(source, "stored")

        old = {"recommendation": "主胜", "pick_type": None, "pick_odds": None,
               "jc_odds": {"h": 1.8, "d": 3.5, "a": 4.2}}
        value, source = resolve_leg_probability(old)
        self.assertAlmostEqual(value, pick_probability(old["jc_odds"], "h", 1.8))
        self.assertEqual(source, "recomputed")

        self.assertIsNone(resolve_leg_probability({"recommendation": "主胜"})[0])

    def test_snapshot_lineage_fields_are_recorded(self):
        match = make_match("周六005", 0.6)
        record = record_from_match(match, "2026-11-01T13:00:00",
                                   match_date_default="2026-11-01")
        self.assertEqual(record["schema_version"], SNAPSHOT_SCHEMA_VERSION)
        self.assertEqual(record["weight_profile"], ACTIVE_WEIGHT_PROFILE)
        self.assertEqual(record["engine_version"], compute_engine_version())
        # 同一份代码多次计算指纹必须一致
        self.assertEqual(compute_engine_version(), compute_engine_version())
        self.assertEqual(len(record["engine_version"]), 12)

    def test_old_snapshot_without_lineage_fields_still_reads(self):
        from football_analyzer.snapshots import load_records
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-10-31.jsonl"
            path.write_text(json.dumps({
                "match_date": "2026-10-31", "match_num": "周六001",
                "home_team": "切尔西", "away_team": "曼联",
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            records = load_records(tmp)
            self.assertEqual(len(records), 1)
            self.assertEqual(lineage_of(records[0]), {
                "schema_version": None,
                "weight_profile": None,
                "engine_version": None,
            })

    def test_report_file_and_snapshot_rerun_is_idempotent(self):
        from football_analyzer.snapshots import load_records, save_round
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.html"
            report.write_text("<html>ok</html>", encoding="utf-8")
            first = save_round(
                [make_match("周六006", 0.6)], BettingStrategy(total_budget=100),
                run_time="2026-11-01T13:00:00", match_date_default="2026-11-01",
                report_file=str(report), snapshot_dir=tmp,
            )
            self.assertEqual(first["written"], 1)
            records = load_records(tmp)
            self.assertEqual(records[0]["report_file"], str(report))
            # 同一输入第二次写入必须 0 新增
            second = save_round(
                [make_match("周六006", 0.6)], BettingStrategy(total_budget=100),
                run_time="2026-11-01T13:00:00", match_date_default="2026-11-01",
                report_file=str(report), snapshot_dir=tmp,
            )
            self.assertEqual(second["written"], 0)
            self.assertEqual(second["skipped"], 1)

    def test_locked_concurrent_append_keeps_all_records(self):
        import multiprocessing as mp
        from football_analyzer.snapshots import load_records
        with tempfile.TemporaryDirectory() as tmp:
            context = mp.get_context("spawn")
            workers = [
                context.Process(target=_locked_append_worker, args=(tmp, worker, 25))
                for worker in (1, 2)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=30)
                self.assertEqual(worker.exitcode, 0)
            records = load_records(tmp)
            ids = {record.get("record_id") for record in records}
            self.assertEqual(len(records), 50)
            self.assertEqual(len(ids), 50)

    def test_fixture_mode_full_round_is_offline(self):
        from unittest.mock import patch
        from football_analyzer.main import main as run_main
        from football_analyzer.snapshots import load_records
        fixture = PROJECT / "tests" / "fixtures" / "round_2026-11-05"
        self.assertTrue((fixture / "round.json").exists())
        with tempfile.TemporaryDirectory() as tmp:
            with patch("urllib.request.urlopen",
                       side_effect=AssertionError("fixture 模式不允许网络请求")):
                code = run_main([
                    "--fixture-dir", str(fixture), "--no-open",
                    "--output-dir", tmp, "--budget", "100",
                ])
            self.assertEqual(code, 0)
            reports = list(Path(tmp).glob("*.html"))
            self.assertEqual(len(reports), 1)
            records = load_records(str(Path(tmp) / "_fixture_snapshots"))
            self.assertGreaterEqual(len(records), 9)
            for record in records:
                self.assertEqual(record["schema_version"], SNAPSHOT_SCHEMA_VERSION)
                self.assertTrue(record["report_file"])
                self.assertIn("confidence", record)
                self.assertIn("score_pick", record)


class WeatherConfigTest(unittest.TestCase):
    def test_all_team_cities_have_coords(self):
        # TEAM_CITIES 与 city_coords 分两处维护，缺坐标会导致该场天气被静默跳过
        coords = WeatherFetcher().city_coords
        missing = sorted({
            city for teams in TEAM_CITIES.values() for city in teams.values()
            if city not in coords
        })
        self.assertEqual(missing, [], f"缺少城市坐标: {missing}")


class ReportParserTest(unittest.TestCase):
    def test_parse_odds_and_direction(self):
        from report_parser import direction_of, parse_odds
        self.assertEqual(parse_odds("1.80/3.60/4.20"),
                         {"h": 1.8, "d": 3.6, "a": 4.2})
        self.assertIsNone(parse_odds("0.90/3.60/4.20"))
        self.assertIsNone(parse_odds("1.80/3.60"))
        self.assertEqual(direction_of("让球主胜"), "h")
        self.assertEqual(direction_of("客胜"), "a")
        self.assertIsNone(direction_of("无推荐"))

    def test_handicap_row_keeps_pick_type(self):
        from report_parser import parse_report
        html = (
            '<html><body><p class="subtitle">2026-11-01</p><table><tr>'
            '<td data-label="场次">周日001</td>'
            '<td data-label="联赛"><span class="league-tag">英超</span></td>'
            '<td data-label="日期">2026-11-01<br><small>21:00</small></td>'
            '<td data-label="对阵"><div class="team-cell">'
            '<div>阿森纳<small>[英超1]</small></div>'
            '<div>vs 切尔西<small>[英超5]</small></div></div></td>'
            '<td class="odds-cell" data-label="主胜">1.80</td>'
            '<td class="odds-cell" data-label="平局">3.60</td>'
            '<td class="odds-cell" data-label="客胜">4.20</td>'
            '<td data-label="推荐"><span class="pick">让球主胜</span>'
            '<br><small>综合置信度（排序分，非胜率） 40%</small></td>'
            '</tr></table></body></html>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.html"
            path.write_text(html, encoding="utf-8")
            snapshot = parse_report(path, MatchAnalyzer())
        self.assertEqual(snapshot.total_rows, 1)
        self.assertEqual(len(snapshot.rows), 1)
        row = snapshot.rows[0]
        self.assertEqual(row.home_team, "阿森纳")
        self.assertEqual(row.away_team, "切尔西")
        self.assertEqual(row.analysis_details["pick_type"], "hhad")
        self.assertAlmostEqual(row.analysis_details["pick_odds"], 1.80)
        self.assertAlmostEqual(row.confidence, 0.4)

    def test_confidence_label_new_and_legacy(self):
        from report_parser import CONF_RE
        self.assertEqual(
            CONF_RE.search("综合置信度（排序分，非胜率） 40%").group(1), "40")
        self.assertEqual(CONF_RE.search("置信 40%").group(1), "40")


class SimpleListTest(unittest.TestCase):
    def test_empty_strategy_reason(self):
        lines = build_simple_list(BettingStrategy(total_budget=100))
        self.assertEqual(lines[0], "无可用比赛：未生成任何投注组合")

    def test_handicap_leg_prefix(self):
        match = make_match("周日001", 0.8)
        leg = TicketLeg(match=match, pick="h", pick_desc="主胜", odds=1.90,
                        odds_type="hhad")
        ticket = Ticket(ticket_id=1, name="保本回本票", risk_level="低风险",
                        legs=[leg], investment=60, total_odds=1.90,
                        expected_return=114)
        strategy = BettingStrategy(total_budget=100, tickets=[ticket])
        # 让球腿必须显示盘口线，避免结算时再靠猜
        self.assertIn("让球主胜 -1 @1.90", "\n".join(build_simple_list(strategy)))

    def test_handicap_leg_without_line_is_not_guessed(self):
        match = make_match("周日001", 0.8)
        match.hhad_odds = {}
        match.hhad_line = ""
        leg = TicketLeg(match=match, pick="h", pick_desc="主胜", odds=1.90,
                        odds_type="hhad")
        ticket = Ticket(ticket_id=1, name="保本回本票", risk_level="低风险",
                        legs=[leg], investment=60, total_odds=1.90,
                        expected_return=114)
        strategy = BettingStrategy(total_budget=100, tickets=[ticket])
        text = "\n".join(build_simple_list(strategy))
        self.assertIn("让球主胜 @1.90", text)
        self.assertNotIn("让球主胜 -1", text)


class ReportRoundTripTest(unittest.TestCase):
    def _generate(self, match, tmp):
        from football_analyzer.generators.html_report import HTMLReportGenerator
        from football_analyzer.models import AnalysisReport

        report = AnalysisReport(
            report_date="2026-11-01", matches=[match],
            strategy=BettingStrategy(total_budget=100), notes=[])
        path = Path(tmp) / "竞彩策略分析_20261101_120000.html"
        HTMLReportGenerator().generate_report(report, str(path))
        return path

    def test_hhad_column_round_trip(self):
        # 报告新增让球赔率列后，解析器必须能回填让球赔率与让球数
        from report_parser import parse_report

        match = Match(
            match_id="周一008", match_num="周一008", league="葡超",
            home_team="本菲卡", away_team="阿尔维卡", home_rank="", away_rank="",
            match_date="2026-11-01", match_time="03:15", status="Selling",
            had_odds={}, hhad_odds={"h": 2.10, "d": 3.40, "a": 3.00, "line": "-1"},
            recommendation="让球主胜", confidence=0.40,
            analysis_details={"pick_type": "hhad", "pick_odds": 2.10},
        )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = parse_report(self._generate(match, tmp), MatchAnalyzer())
        self.assertEqual(len(snapshot.rows), 1)
        row = snapshot.rows[0]
        self.assertEqual(row.had_odds, {})
        self.assertAlmostEqual(row.hhad_odds["h"], 2.10)
        self.assertEqual(row.hhad_odds["line"], "-1")
        self.assertEqual(row.hhad_line, "-1")
        self.assertAlmostEqual(row.analysis_details["pick_odds"], 2.10)

    def test_hhad_missing_reason_in_report(self):
        # 旧报告没有让球列时，回填出来必须记录缺失原因，不能只留空
        from report_parser import parse_report

        match = make_match("周一011", 0.4, recommendation="让球主胜")
        match.hhad_odds = {}
        match.hhad_line = ""
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = parse_report(self._generate(match, tmp), MatchAnalyzer())
        self.assertEqual(len(snapshot.rows), 1)
        self.assertEqual(snapshot.rows[0].hhad_missing, "missing_in_source")
        self.assertEqual(snapshot.rows[0].hhad_line, "")

    def test_no_positive_tickets_report_unallocated_budget(self):
        from football_analyzer.generators.html_report import HTMLReportGenerator
        with tempfile.TemporaryDirectory() as tmp:
            text = self._generate(make_match("周日002", 0.8), tmp).read_text(encoding="utf-8")
        self.assertIn("实际投入合计 ¥0", text)
        self.assertIn("总预算 ¥100 未分配", text)
        strategy = StrategyGenerator(total_budget=100).generate_strategy([])
        fund_text = HTMLReportGenerator()._fund(strategy)
        self.assertIn("实际投入合计 ¥0", fund_text)
        self.assertIn("总预算 ¥100 未分配", fund_text)

    def test_external_fields_escaped(self):
        # 上游数据若含 HTML 特殊字符，报告中必须转义，不能破坏结构
        match = make_match("周日001", 0.8)
        match.home_team = "测试<b>"
        match.league = "英超"
        with tempfile.TemporaryDirectory() as tmp:
            text = self._generate(match, tmp).read_text(encoding="utf-8")
        self.assertIn("测试&lt;b&gt;", text)
        self.assertNotIn("测试<b>", text)


class HandicapLineTest(unittest.TestCase):
    """让球盘口线：符号约定（取自真实响应）、落盘、结算与缺失不猜"""

    FIXTURE = (PROJECT / "tests" / "fixtures" / "adapter_responses" / "sporttery"
               / "matches" / "d391a30de8c251c1.json")

    @classmethod
    def _recorded_matches(cls):
        wrap = json.loads(cls.FIXTURE.read_text(encoding="utf-8"))
        body = wrap["body"]
        data = json.loads(body) if isinstance(body, str) else body
        return {
            item["matchNumStr"]: item
            for day in data["value"]["matchInfoList"]
            for item in day.get("subMatchList") or []
        }

    def test_goal_line_sign_from_real_response(self):
        matches = self._recorded_matches()
        fetcher = SportteryFetcher(init_session=False)
        # 雷恩 vs 奥林匹亚：接口 goalLine = "-1"，即主队让 1 球；
        # 让球后主胜赔率由 2.00 升到 4.10，说明 -1 是主队让球而非受让
        rennes = fetcher._parse_match(matches["周三003"])
        self.assertEqual(rennes.hhad_line, "-1")
        self.assertEqual(rennes.hhad_odds["line"], "-1")
        self.assertGreater(rennes.hhad_odds["h"], rennes.had_odds["h"])
        # 斯拉维亚 vs 阿森纳：接口 goalLine = "+2"，即主队受让 2 球；
        # 让球后主胜赔率由 12.00 降到 2.22，说明 +2 是主队受让
        slavia = fetcher._parse_match(matches["周三011"])
        self.assertEqual(slavia.hhad_line, "+2")
        self.assertLess(slavia.hhad_odds["h"], slavia.had_odds["h"])

    def test_goal_line_normalization(self):
        self.assertEqual(SportteryFetcher._parse_line(None), "")
        self.assertEqual(SportteryFetcher._parse_line("-1"), "-1")
        self.assertEqual(SportteryFetcher._parse_line("1"), "+1")
        self.assertEqual(SportteryFetcher._parse_line("+2"), "+2")
        self.assertEqual(SportteryFetcher._parse_line("0"), "0")
        for raw in ("x", "nan", "inf", "-inf"):
            with self.subTest(raw=raw):
                self.assertEqual(SportteryFetcher._parse_line(raw), "")

    def test_settlement_applies_line_to_home_goals(self):
        # 比分与盘口线取自快照中的真实完赛记录
        # 2026-11-01 拉齐奥 2:1，-1 → 1:1：让球平（符号若反了会算成主胜）
        self.assertEqual(settle_hhad({"hhad_line": "-1"}, "2:1"), "d")
        # 2026-11-03 本菲卡 1:0，-2 → -1:0：让球客胜
        self.assertEqual(settle_hhad({"hhad_line": "-2"}, "1:0"), "a")
        # 2026-11-04 LASK林茨 4:0，-1 → 3:0：让球主胜
        self.assertEqual(settle_hhad({"hhad_line": "-1"}, "4:0"), "h")
        # 2026-11-01 柏林联合 1:1，+1 → 2:1：让球主胜
        self.assertEqual(settle_hhad({"hhad_line": "+1"}, "1:1"), "h")

    def test_missing_line_is_not_settled(self):
        # 历史缺线场次就是这个形态：有推荐、有比分，但没有盘口线
        self.assertIsNone(settle_hhad({}, "2:0"))
        self.assertIsNone(
            settle_hhad({"hhad_odds": {"h": 2.0, "d": 3.4, "a": 3.0}}, "2:0"))
        self.assertIsNone(settle_hhad({"hhad_line": ""}, "2:0"))

    def test_old_snapshot_without_line_is_readable(self):
        # 旧记录没有 hhad_line：读取返回空串，不报错、不当成默认盘口
        old = {"record_id": "old", "match_num": "周六013",
               "hhad_odds": {"h": 2.10, "d": 3.40, "a": 3.00}}
        self.assertEqual(hhad_line_of(old), "")
        self.assertEqual(hhad_line_of({}), "")
        for raw in (float("nan"), float("inf"), "让一球"):
            self.assertEqual(hhad_line_of({"hhad_line": raw}), "")

    def test_invalid_line_is_not_written_to_snapshot(self):
        match = make_match("周一009", 0.4)
        match.hhad_odds = {"h": 1.9, "d": 3.2, "a": 3.6, "line": float("nan")}
        match.hhad_line = float("inf")
        record = record_from_match(match, run_time="2026-11-01T12:00:00")
        self.assertEqual(record["hhad_line"], "")
        self.assertNotIn("line", record["hhad_odds"])

    def test_record_writes_line_field(self):
        record = record_from_match(make_match("周一008", 0.4),
                                   run_time="2026-11-01T12:00:00")
        self.assertEqual(record["hhad_line"], "-1")
        self.assertEqual(record["hhad_odds"]["line"], "-1")
        match = make_match("周一009", 0.4)
        match.hhad_odds = {}
        match.hhad_line = ""
        empty = record_from_match(match, run_time="2026-11-01T12:00:00")
        self.assertEqual(empty["hhad_line"], "")

    @staticmethod
    def _live_match(hhad=None):
        item = {
            "matchId": "test-1", "matchNumStr": "周三001",
            "homeTeamAbbName": "主队", "awayTeamAbbName": "客队",
            "matchDate": "2026-11-05", "matchTime": "20:00",
            "matchStatus": "Selling",
            "had": {"h": 2.0, "d": 3.4, "a": 3.5},
        }
        if hhad is not None:
            item["hhad"] = hhad
        return item

    def test_missing_reason_for_absent_hhad_block(self):
        match = SportteryFetcher(init_session=False)._parse_match(self._live_match())
        self.assertEqual(match.hhad_line, "")
        self.assertEqual(match.hhad_missing, "missing_in_response")

    def test_missing_reason_for_invalid_hhad_odds(self):
        match = SportteryFetcher(init_session=False)._parse_match(
            self._live_match({"h": "x", "d": 3.4, "a": 3.0, "goalLine": "-1"}))
        self.assertEqual(match.hhad_line, "-1")
        self.assertEqual(match.hhad_missing, "invalid_odds")

    def test_missing_reason_for_absent_goal_line(self):
        match = SportteryFetcher(init_session=False)._parse_match(
            self._live_match({"h": 2.1, "d": 3.4, "a": 3.0}))
        self.assertEqual(match.hhad_line, "")
        self.assertEqual(match.hhad_missing, "no_goal_line")

    def test_no_missing_reason_when_line_present(self):
        match = SportteryFetcher(init_session=False)._parse_match(
            self._live_match({"h": 2.1, "d": 3.4, "a": 3.0, "goalLine": "-1"}))
        self.assertEqual(match.hhad_line, "-1")
        self.assertEqual(match.hhad_missing, "")

    def test_record_writes_missing_reason_and_old_record_reads(self):
        match = make_match("周一010", 0.4, recommendation="让球主胜")
        match.hhad_odds = {}
        match.hhad_line = ""
        match.hhad_missing = "missing_in_response"
        record = record_from_match(match, run_time="2026-11-01T12:00:00")
        self.assertEqual(record["hhad_missing"], "missing_in_response")
        # 旧记录没有该字段：读取按“未知”处理，不报错
        self.assertEqual(hhad_missing_of({"hhad_odds": {"line": "-1"}}), "")
        self.assertEqual(hhad_missing_of({}), "")


class AliasAutofillTest(unittest.TestCase):
    """自动别名映射：只落已验证结果，静态表优先，重名一律拒绝"""

    @staticmethod
    def _static(tmp):
        path = Path(tmp) / "static.json"
        path.write_text(json.dumps({
            "leagues": {"英超": {"football_data": "PL", "api_football": 39}},
            "teams": {"英超": {"阿森纳": ["Arsenal"], "切尔西": ["Chelsea"]}},
        }, ensure_ascii=False), encoding="utf-8")
        return path, Path(tmp) / "learned.json"

    def test_learn_persist_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            mapper = TeamMapper(str(static), str(learned))
            self.assertIsNone(mapper.resolve("英超", "诺丁汉森林"))
            self.assertTrue(mapper.learn("英超", "诺丁汉森林", ["Nottingham Forest"],
                                         "football_data", 65))
            self.assertEqual(mapper.resolve("英超", "诺丁汉森林")["aliases"],
                             ["Nottingham Forest"])
            self.assertIn("诺丁汉森林", mapper.learned_teams()["英超"])
            self.assertTrue(learned.exists())

            reloaded = TeamMapper(str(static), str(learned))
            self.assertIsNotNone(reloaded.resolve("英超", "诺丁汉森林"))

    def test_reject_existing_and_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            mapper = TeamMapper(str(static), str(learned))
            # 静态表已有映射：不覆盖、不重复登记
            self.assertFalse(mapper.learn("英超", "阿森纳", ["Arsenal"], "football_data", 65))
            self.assertEqual(mapper.resolve("英超", "阿森纳")["aliases"], ["Arsenal"])
            # 别名与同联赛其他球队规范化重名：拒绝，避免歧义
            self.assertFalse(mapper.learn("英超", "诺丁汉森林", ["Chelsea"],
                                          "football_data", 66))
            self.assertIsNone(mapper.resolve("英超", "诺丁汉森林"))
            # 联赛不可定位 / 别名缺失：拒绝
            self.assertFalse(mapper.learn("未知联赛", "某队", ["Some Team"], "x", 1))
            self.assertFalse(mapper.learn("英超", "某队", [], "x", 2))

    def test_learned_file_cannot_shadow_static(self):
        # 手写/旧版本的学习文件若与静态表冲突，加载时忽略，静态表始终优先
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            learned.write_text(json.dumps({
                "teams": {"英超": {"阿森纳": ["Arsenal FC"], "新队": ["Chelsea"]}},
            }, ensure_ascii=False), encoding="utf-8")
            mapper = TeamMapper(str(static), str(learned))
            self.assertEqual(mapper.resolve("英超", "阿森纳")["aliases"], ["Arsenal"])
            self.assertIsNone(mapper.resolve("英超", "新队"))

    def test_fetcher_learns_opponent_from_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            fetcher = RealStatsFetcher()
            fetcher.mapper = TeamMapper(str(static), str(learned))
            fetcher._fd_team_index = lambda code: [
                {"name": "Arsenal", "shortName": "Arsenal", "id": 65}]
            fetcher._request = lambda *args, **kwargs: {"matches": [{
                "competition": {"code": "PL"},
                "utcDate": "2026-11-01T13:00:00Z",
                "homeTeam": {"id": 65, "name": "Arsenal"},
                "awayTeam": {"id": 66, "name": "Nottingham Forest"},
            }]}
            match = make_match("周一001", 0.8)
            match.home_team, match.away_team = "阿森纳", "诺丁汉森林"
            self.assertTrue(fetcher._learn_opponent_alias(
                match, {"football_data": "PL"},
                fetcher.mapper.resolve("英超", "阿森纳"), None))
            self.assertEqual(fetcher.stats["learned_aliases"], 1)
            self.assertEqual(fetcher.mapper.resolve("英超", "诺丁汉森林")["aliases"],
                             ["Nottingham Forest"])


    def test_plan_allows_unknown_aliases_for_each_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            match = make_match("周一002", 0.8)
            match.home_team, match.away_team = "新主队", "新客队"
            for fd_token, api_key in (("test-fd", ""), ("", "test-api")):
                with self.subTest(provider="football_data" if fd_token else "api_football"):
                    fetcher = RealStatsFetcher()
                    fetcher.mapper = TeamMapper(str(static), str(learned))
                    fetcher.available = True
                    fetcher.fd_token, fetcher.api_key = fd_token, api_key
                    fetcher.calls = fetcher.daily_calls = fetcher.api_daily_calls = 0
                    fetcher.plan([match])
                    self.assertEqual(fetcher._plan[match.match_num], "network")

    def test_both_unknown_fd_fixture_learns_with_time_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            fetcher = RealStatsFetcher()
            fetcher.mapper = TeamMapper(str(static), str(learned))
            captured = {}

            def request(provider, path, params, kind, ttl=None):
                captured.update(params)
                return {"matches": [
                    {"id": 1, "competition": {"code": "PL"},
                     "utcDate": "2026-11-01T12:00:00Z",
                     "homeTeam": {"id": 101, "name": "Home Team"},
                     "awayTeam": {"id": 102, "name": "Other Club"}},
                    {"id": 2, "competition": {"code": "PL"},
                     "utcDate": "2026-11-01T13:00:00Z",
                     "homeTeam": {"id": 101, "name": "Home Team"},
                     "awayTeam": {"id": 103, "name": "Away Team"}},
                ]}

            fetcher._request = request
            match = make_match("周一003", 0.8)
            match.home_team, match.away_team = "新主队", "新客队"
            self.assertTrue(fetcher._learn_opponent_alias(
                match, {"football_data": "PL"}, None, None, "football_data"))
            self.assertEqual(captured["dateFrom"], "2026-10-31")
            self.assertEqual(captured["dateTo"], "2026-11-02")
            self.assertEqual(fetcher.stats["learned_aliases"], 2)
            self.assertEqual(fetcher.mapper.resolve("英超", "新主队")["aliases"],
                             ["Home Team"])
            self.assertEqual(fetcher.mapper.resolve("英超", "新客队")["aliases"],
                             ["Away Team"])
            evidence = json.loads(learned.read_text(encoding="utf-8"))["evidence"]
            self.assertEqual(evidence["英超|新客队"]["fixture_id"], 2)
            self.assertEqual(evidence["英超|新客队"]["source_id"], 103)
            self.assertEqual(evidence["英超|新客队"]["match_time"], "21:00")

    def test_api_opponent_learning_uses_league_season_and_beijing_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            fetcher = RealStatsFetcher()
            fetcher.mapper = TeamMapper(str(static), str(learned))
            captured = {}
            payload = {"response": [{
                "fixture": {"id": 9, "date": "2026-11-01T13:00:00+00:00"},
                "league": {"id": 39, "season": 2026},
                "teams": {"home": {"id": 65, "name": "Arsenal"},
                          "away": {"id": 77, "name": "New Club"}},
            }]}

            def request(provider, path, params, kind, ttl=None):
                captured.update(params)
                return payload

            fetcher._request = request
            fetcher._api_team_id = lambda aliases, meta=None, match_date="": 65
            match = make_match("周一004", 0.8)
            match.home_team, match.away_team = "阿森纳", "新俱乐部"
            self.assertTrue(fetcher._learn_opponent_alias(
                match, {"api_football": 39},
                fetcher.mapper.resolve("英超", "阿森纳"), None, "api_football"))
            self.assertEqual(captured, {"league": 39, "season": 2026,
                                        "date": "2026-11-01",
                                        "timezone": "Asia/Shanghai"})
            self.assertEqual(fetcher.mapper.resolve("英超", "新俱乐部")["aliases"],
                             ["New Club"])
            evidence = json.loads(learned.read_text(encoding="utf-8"))["evidence"]
            self.assertEqual(evidence["英超|新俱乐部"]["fixture_id"], 9)
            self.assertEqual(evidence["英超|新俱乐部"]["known_source_id"], 65)

    def test_api_both_unknown_learning_reuses_verified_team_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            static, learned = self._static(tmp)
            fetcher = RealStatsFetcher()
            fetcher.mapper = TeamMapper(str(static), str(learned))
            fetcher._request = lambda provider, path, params, kind, ttl=None: {
                "response": [{
                    "fixture": {"id": 10, "date": "2026-11-01T13:00:00+00:00"},
                    "league": {"id": 39, "season": 2026},
                    "teams": {"home": {"id": 201, "name": "New Home"},
                              "away": {"id": 202, "name": "New Away"}},
                }]
            }
            match = make_match("周一005", 0.8)
            match.home_team, match.away_team = "新主队", "新客队"
            self.assertTrue(fetcher._learn_opponent_alias(
                match, {"api_football": 39}, None, None, "api_football"))
            self.assertEqual(fetcher.stats["learned_aliases"], 2)
            self.assertEqual(fetcher._api_team_id(["New Home"], {"api_football": 39},
                                                  match.match_date), 201)
            self.assertEqual(fetcher._api_team_id(["New Away"], {"api_football": 39},
                                                  match.match_date), 202)

    def test_api_season_calendar_and_split(self):
        self.assertEqual(_api_season("2026-01-15", {"api_football": 39}), 2025)
        self.assertEqual(_api_season("2026-08-01", {"api_football": 39}), 2026)
        self.assertEqual(_api_season("2026-01-15", {"api_football": 98}), 2026)
        self.assertEqual(_api_season("bad", {"api_football": 39}), None)


class OpponentParseTest(unittest.TestCase):
    @staticmethod
    def _payload(*fixtures):
        return {"matches": [dict(
            competition={"code": "PL"},
            utcDate=f"2026-11-01T{hour}:00:00Z",
            homeTeam={"id": home, "name": home_name},
            awayTeam={"id": away, "name": away_name},
        ) for hour, home, away, home_name, away_name in fixtures]}

    def test_unique_opponent(self):
        payload = self._payload(("12", 65, 66, "Arsenal", "Nottingham Forest"))
        self.assertEqual(parse_fd_opponent(payload, 65, True, "2026-11-01"),
                         ("Nottingham Forest", 66))
        self.assertEqual(parse_fd_opponent(payload, 66, False, "2026-11-01"),
                         ("Arsenal", 65))

    def test_wrong_side_or_date_rejected(self):
        payload = self._payload(("12", 65, 66, "Arsenal", "Nottingham Forest"))
        # 已知球队实际在主场，却按客场推断 -> 放弃
        self.assertIsNone(parse_fd_opponent(payload, 65, False, "2026-11-01"))
        # 不是同一天 -> 放弃
        self.assertIsNone(parse_fd_opponent(payload, 65, True, "2026-11-02"))

    def test_ambiguous_rejected(self):
        payload = self._payload(
            ("12", 65, 66, "Arsenal", "Nottingham Forest"),
            ("13", 65, 67, "Arsenal", "Liverpool"),
        )
        self.assertIsNone(parse_fd_opponent(payload, 65, True, "2026-11-01"))
        self.assertIsNone(parse_fd_opponent({}, 65, True, "2026-11-01"))

    def test_beijing_date_crossing_and_kickoff_disambiguation(self):
        crossing = {"matches": [{
            "utcDate": "2026-11-01T18:00:00Z",
            "homeTeam": {"id": 65, "name": "Arsenal"},
            "awayTeam": {"id": 66, "name": "Nottingham Forest"},
        }]}
        self.assertEqual(parse_fd_opponent(crossing, 65, True, "2026-11-02", "02:00"),
                         ("Nottingham Forest", 66))
        self.assertIsNone(parse_fd_opponent(crossing, 65, True, "2026-11-01"))

        payload = self._payload(
            ("12", 65, 66, "Arsenal", "Nottingham Forest"),
            ("13", 65, 67, "Arsenal", "Liverpool"),
        )
        self.assertIsNone(parse_fd_opponent(payload, 65, True, "2026-11-01"))
        self.assertEqual(parse_fd_opponent(payload, 65, True, "2026-11-01", "20:00"),
                         ("Nottingham Forest", 66))
        self.assertEqual(parse_fd_opponent(payload, 65, True, "2026-11-01", "21:00"),
                         ("Liverpool", 67))

    def test_both_unknown_fd_requires_unique_kickoff(self):
        payload = self._payload(
            ("12", 65, 66, "Arsenal", "Nottingham Forest"),
            ("13", 68, 69, "Chelsea", "Liverpool"),
        )
        self.assertIsNone(unique_fd_fixture(payload, "2026-11-01"))
        row = unique_fd_fixture(payload, "2026-11-01", "21:00", "PL")
        self.assertEqual((row["home_id"], row["away_id"]), (68, 69))
        duplicate = self._payload(
            ("13", 68, 69, "Chelsea", "Liverpool"),
            ("13", 68, 69, "Chelsea", "Liverpool"),
        )
        self.assertIsNone(unique_fd_fixture(duplicate, "2026-11-01", "21:00"))

    @staticmethod
    def _api_payload(*fixtures):
        return {"response": [{
            "fixture": {"id": index + 1, "date": kickoff},
            "league": {"id": league, "season": 2026},
            "teams": {"home": {"id": home, "name": home_name},
                      "away": {"id": away, "name": away_name}},
        } for index, (kickoff, league, home, away, home_name, away_name)
            in enumerate(fixtures)]}

    def test_api_opponent_uses_beijing_day_side_and_league(self):
        payload = self._api_payload(
            ("2026-11-01T18:00:00+00:00", 39, 65, 66, "Arsenal", "New Club"),
            ("2026-11-01T18:00:00+00:00", 40, 65, 67, "Arsenal", "Other Club"),
        )
        self.assertEqual(parse_api_opponent(payload, 65, True, "2026-11-02",
                                            "02:00", 39), ("New Club", 66))
        self.assertIsNone(parse_api_opponent(payload, 65, False, "2026-11-02",
                                             "02:00", 39))
        self.assertIsNone(parse_api_opponent(payload, 65, True, "2026-11-02",
                                             "03:00", 39))

    def test_api_both_unknown_requires_unique_fixture(self):
        payload = self._api_payload(
            ("2026-11-01T13:00:00+00:00", 39, 65, 66, "Arsenal", "New Club"),
            ("2026-11-01T13:00:00+00:00", 40, 67, 68, "Other", "Club"),
        )
        row = unique_api_fixture(payload, "2026-11-01", "21:00", 39)
        self.assertEqual((row["home_id"], row["away_id"]), (65, 66))
        self.assertIsNone(unique_api_fixture(payload, "2026-11-01", "20:00", 39))
        self.assertIsNone(unique_api_fixture(payload, "2026-11-01", "", 39))


class ResultBackfillTest(unittest.TestCase):
    def test_snapshot_without_result_fields_reads_as_unfilled(self):
        from football_analyzer.snapshots import load_records, result_of
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-10-31.jsonl"
            path.write_text(json.dumps({
                "match_date": "2026-10-31", "match_num": "周六001",
                "home_team": "切尔西", "away_team": "曼联",
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            records = load_records(tmp)
            self.assertEqual(len(records), 1)
            # 旧记录缺 result/score：按“未回填”读取，不报错、不使用默认值
            self.assertEqual(result_of(records[0]), (None, ""))
            self.assertIsNone(records[0].get("result"))

    def test_score_prefers_regular_time(self):
        from football_analyzer.results import parse_score
        # 常规时间 1:1、加时后 2:1：竞彩胜平负按 90 分钟结算 -> 平局
        self.assertEqual(parse_score({
            "regularTime": {"home": 1, "away": 1},
            "fullTime": {"home": 2, "away": 1},
        }), ("d", "1:1"))
        self.assertEqual(parse_score({"fullTime": {"home": 2, "away": 0}}), ("h", "2:0"))
        self.assertIsNone(parse_score({}))
        self.assertIsNone(parse_score({"fullTime": {"home": None, "away": 1}}))

    def test_fixture_match_requires_unique_orientation(self):
        from football_analyzer.results import build_fixture_index, match_fixture
        payload = {"matches": [{
            "homeTeam": {"name": "Chelsea FC", "shortName": "Chelsea"},
            "awayTeam": {"name": "Manchester United FC", "shortName": "Man Utd"},
            "status": "FINISHED",
        }]}
        entries = build_fixture_index(payload)
        entry, status = match_fixture(entries, ["Chelsea"], ["Manchester United"])
        self.assertEqual(status, "same")
        self.assertIsNotNone(entry)
        _, status = match_fixture(entries, ["Manchester United"], ["Chelsea"])
        self.assertEqual(status, "reversed")
        self.assertIsNone(match_fixture(entries, ["Arsenal"], ["Chelsea"])[0])
        # 同一对阵出现多条：无法唯一确认，必须放弃
        entries.append(dict(entries[0]))
        self.assertEqual(match_fixture(entries, ["Chelsea"], ["Manchester United"])[1],
                         "ambiguous")

    def test_fixture_match_uses_beijing_match_day(self):
        from football_analyzer.results import build_fixture_index, match_fixture
        payload = {"matches": [
            {"homeTeam": {"name": "Chelsea"}, "awayTeam": {"name": "Manchester United"},
             "utcDate": "2026-10-30T18:00:00Z", "status": "FINISHED"},
            {"homeTeam": {"name": "Chelsea"}, "awayTeam": {"name": "Manchester United"},
             "utcDate": "2026-10-31T16:00:00Z", "status": "FINISHED"},
        ]}
        entries = build_fixture_index(payload)
        self.assertEqual([entry["date"] for entry in entries],
                         ["2026-10-31", "2026-11-01"])
        entry, status = match_fixture(entries, ["Chelsea"], ["Manchester United"],
                                      date_text="2026-10-31")
        self.assertEqual(status, "same")
        self.assertEqual(entry["item"]["utcDate"], "2026-10-30T18:00:00Z")
        self.assertEqual(match_fixture(entries, ["Chelsea"], ["Manchester United"],
                                       date_text="2026-10-30")[1], "not_found")
        self.assertEqual(build_fixture_index([]), [])

    def test_backfill_preserves_non_object_and_broken_lines(self):
        from football_analyzer.results import backfill_directory
        from football_analyzer.snapshots import load_records

        class StubFetcher:
            requests = cache_hits = network_errors = 0

            @staticmethod
            def evaluate_fixture(*_key):
                return {"result": "h", "score": "2:0", "result_source": RESULTS_SOURCE_NAME,
                        "result_updated_at": "2026-11-03T12:00:00", "result_note": ""}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-10-31.jsonl"
            record = {"match_date": "2026-10-31", "match_num": "周六001",
                      "league": "英超", "home_team": "切尔西", "away_team": "曼联"}
            path.write_text("[]\nnull\n\"text\"\nnot-json\n" +
                            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
            stats = backfill_directory(tmp, fetcher=StubFetcher())
            self.assertEqual(stats["records"], 1)
            self.assertEqual(stats["filled_records"], 1)
            self.assertEqual(load_records(tmp)[0]["result"], "h")
            text = path.read_text(encoding="utf-8")
            self.assertIn("[]\n", text)
            self.assertIn("not-json\n", text)

    def test_unavailable_result_never_written(self):
        from football_analyzer.results import ResultsFetcher, backfill_directory
        from football_analyzer.snapshots import load_records
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "snaps"
            snapshot.mkdir()
            path = snapshot / "2026-10-31.jsonl"
            path.write_text(json.dumps({
                "match_date": "2026-10-31", "match_num": "周六001", "league": "英超",
                "home_team": "切尔西", "away_team": "曼联",
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            fetcher = ResultsFetcher(cache_dir=str(Path(tmp) / "cache"))
            fetcher.available = False
            self.assertEqual(
                fetcher.evaluate_fixture("2026-10-31", "英超", "切尔西", "曼联")["result"], "")
            stats = backfill_directory(str(snapshot), fetcher=fetcher)
            records = load_records(str(snapshot))
            self.assertEqual(records[0].get("result"), "")
            self.assertEqual(records[0].get("score"), "")
            self.assertEqual(records[0].get("result_note"), "source_unavailable")
            self.assertEqual(stats["reasons"]["source_unavailable"], 1)
            # 不在免费赛果源覆盖范围的联赛：同样只记原因，不写赛果
            self.assertEqual(
                fetcher.evaluate_fixture("2026-10-31", "日职", "浦和红钻", "横滨水手")
                ["result_note"], "league_not_supported")

    def test_backfill_is_idempotent(self):
        from football_analyzer.results import backfill_directory
        from football_analyzer.snapshots import load_records

        class StubFetcher:
            requests = cache_hits = network_errors = 0

            @staticmethod
            def evaluate_fixture(*_key):
                return {"result": "h", "score": "2:0", "result_source": RESULTS_SOURCE_NAME,
                        "result_updated_at": "2026-11-03T12:00:00", "result_note": ""}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-10-31.jsonl"
            path.write_text(json.dumps({
                "match_date": "2026-10-31", "match_num": "周六001", "league": "英超",
                "home_team": "切尔西", "away_team": "曼联",
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            first = backfill_directory(tmp, fetcher=StubFetcher())
            self.assertEqual(first["filled_records"], 1)
            self.assertEqual(load_records(tmp)[0]["result"], "h")
            second = backfill_directory(tmp, fetcher=StubFetcher())
            self.assertEqual(second["filled_records"], 0)
            self.assertEqual(second["already_filled_records"], 1)
            self.assertEqual(second["written_files"], 0)

    def test_handicap_result_settled_from_line_and_score(self):
        from dimension_stats import settle_hhad
        self.assertEqual(settle_hhad({"hhad_odds": {"line": "-1"}}, "2:1"), "d")
        self.assertEqual(settle_hhad({"hhad_odds": {"line": "-1"}}, "3:1"), "h")
        self.assertEqual(settle_hhad({"hhad_odds": {"line": "+1"}}, "0:1"), "d")
        self.assertEqual(settle_hhad({"hhad_odds": {"line": "+1"}}, "0:2"), "a")
        self.assertIsNone(settle_hhad({}, "2:1"))
        self.assertIsNone(settle_hhad({"hhad_odds": {"line": ""}}, "2:1"))

    def test_plan_dates_never_queries_single_day(self):
        from football_analyzer.results import ResultsFetcher
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = ResultsFetcher(cache_dir=str(Path(tmp) / "cache"))
            fetcher.plan_dates(["2026-10-31", "2026-11-01", "2026-11-02", "2026-11-03"])
            self.assertEqual(fetcher._date_windows["2026-10-31"],
                             ("2026-10-31", "2026-11-03"))
            # 单日窗口必须补齐为 2 天，否则数据源返回 0 场
            fetcher.plan_dates(["2026-10-31"])
            self.assertEqual(fetcher._date_windows["2026-10-31"],
                             ("2026-10-31", "2026-11-01"))

    def test_record_from_match_reserves_result_fields(self):
        match = make_match("周一001", 0.8)
        match.analysis_details["directions"] = {"odds_probability": {"h": 0.6, "d": 0.25, "a": 0.15}}
        match.analysis_details["scores"] = {"odds_probability": 0.5}
        record = record_from_match(match, "2026-11-01T12:00:00",
                                   match_date_default="2026-11-01")
        for key in ("result", "score", "result_source", "result_updated_at", "result_note"):
            self.assertEqual(record[key], "")
        self.assertEqual(record["directions"],
                         {"odds_probability": {"h": 0.6, "d": 0.25, "a": 0.15}})
        self.assertEqual(record["scores"], {"odds_probability": 0.5})


class ScriptPathTest(unittest.TestCase):
    def test_scripts_find_reports_in_reports_dir(self):
        # 报告已迁移到 reports/，脚本默认路径必须跟着走，否则回填/模拟找不到文件
        import backfill_snapshots
        import divergence_threshold_sim

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "reports").mkdir()
            name = "竞彩策略分析_20261101_120000.html"
            (root / "reports" / name).write_text("x", encoding="utf-8")
            originals = [
                (module, module.PROJECT_ROOT, module.REPORT_DIR)
                for module in (backfill_snapshots, divergence_threshold_sim)
            ]
            try:
                for module, _, _ in originals:
                    module.PROJECT_ROOT = root
                    module.REPORT_DIR = "reports"
                found = [
                    [path.name for path in backfill_snapshots.collect_paths([])],
                    [path.name for path in divergence_threshold_sim.collect_html_paths([])],
                ]
            finally:
                for module, project_root, report_dir in originals:
                    module.PROJECT_ROOT = project_root
                    module.REPORT_DIR = report_dir
        self.assertEqual(found, [[name], [name]])


class _StubTransport:
    """测试用传输：按顺序抛出异常/返回固定响应，并记录真实调用次数。"""

    def __init__(self, items):
        self.items = list(items)
        self.calls = 0

    def fetch(self, url, headers=None, timeout=15, opener=None):
        from football_analyzer.infra.http import HttpResponse
        self.calls += 1
        item = self.items.pop(0) if self.items else RuntimeError("stub exhausted")
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, HttpResponse):
            return item
        return HttpResponse(200, json.dumps(item).encode("utf-8"))


class InfraHttpTest(unittest.TestCase):
    def test_retry_counts_and_cap(self):
        from football_analyzer.infra.http import HttpClient, RequestStats
        import urllib.error

        stats = RequestStats()
        transport = _StubTransport([urllib.error.URLError("boom"),
                                    urllib.error.URLError("boom"), {"ok": 1}])
        client = HttpClient("t", retries=3, stats=stats, transport=transport,
                            sleep=lambda _s: None)
        result = client.get_json("https://example.test/a", kind="k")
        self.assertTrue(result.ok)
        row = stats.get("t", "k")
        self.assertEqual(row["calls"], 3)
        self.assertEqual(row["retries"], 2)
        self.assertEqual(row["statuses"].get("ok"), 1)

        stats2 = RequestStats()
        transport2 = _StubTransport([urllib.error.URLError("boom")] * 10)
        client2 = HttpClient("t", retries=3, stats=stats2, transport=transport2,
                             sleep=lambda _s: None)
        failed = client2.get_json("https://example.test/b", kind="k")
        self.assertFalse(failed.ok)
        self.assertEqual(stats2.get("t", "k")["calls"], 3)  # 上限内结束，未无限重试
        self.assertEqual(stats2.get("t", "k")["retries"], 2)
        self.assertEqual(failed.error.kind, "network")

    def test_error_classification_429_and_timeout(self):
        from football_analyzer.infra.http import HttpClient, HttpResponse, RequestStats

        stats = RequestStats()
        sleeps = []
        transport = _StubTransport([HttpResponse(429, b"{}")] * 3)
        client = HttpClient("t", retries=3, stats=stats, transport=transport,
                            sleep=sleeps.append)
        result = client.get_json("https://example.test/429", kind="limited")
        self.assertEqual(result.error.kind, "rate_limit")
        self.assertEqual(result.error.status, 429)
        self.assertEqual(sleeps, [60.0, 60.0])
        self.assertEqual(stats.get("t", "limited")["calls"], 3)

        stats2 = RequestStats()
        transport2 = _StubTransport([TimeoutError("timeout")] * 3)
        client2 = HttpClient("t", retries=3, stats=stats2, transport=transport2,
                             sleep=lambda _s: None)
        timed_out = client2.get_json("https://example.test/slow", kind="timeout")
        self.assertEqual(timed_out.error.kind, "timeout")
        self.assertEqual(stats2.get("t", "timeout")["calls"], 3)

    def test_negative_cache_prevents_request(self):
        from football_analyzer.infra.http import HttpClient, HttpResponse, RequestStats

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "value.json"
            stats = RequestStats()
            transport = _StubTransport([HttpResponse(404, b"{}")] * 5)
            client = HttpClient("t", retries=2, stats=stats, transport=transport,
                                sleep=lambda _s: None, negative_ttl=60)
            first = client.get_json("https://example.test/miss", kind="k",
                                    cache_path=cache_path)
            self.assertEqual(first.error.status, 404)
            self.assertEqual(stats.get("t", "k")["calls"], 1)

            second_transport = _StubTransport([RuntimeError("不应再请求")])
            second = HttpClient("t", retries=2, stats=stats,
                                transport=second_transport, sleep=lambda _s: None,
                                negative_ttl=60)
            again = second.get_json("https://example.test/miss", kind="k",
                                    cache_path=cache_path)
            self.assertTrue(again.from_negative)
            self.assertEqual(second_transport.calls, 0)
            self.assertEqual(stats.get("t", "k")["negative_hits"], 1)

    def test_cached_payload_must_pass_validation(self):
        from football_analyzer.infra.http import HttpClient, RequestStats
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "value.json"
            cache_path.write_text(json.dumps({"errors": {"token": "expired"}}),
                                  encoding="utf-8")
            transport = _StubTransport([{"response": []}])
            client = HttpClient("t", retries=1, transport=transport,
                                sleep=lambda _s: None)
            result = client.get_json("https://example.test/validated", kind="k",
                                     cache_path=cache_path,
                                     cache_validate=lambda payload: not payload.get("errors"))
            self.assertTrue(result.ok)
            self.assertEqual(result.payload, {"response": []})
            self.assertFalse(result.from_cache)
            self.assertEqual(transport.calls, 1)
            self.assertEqual(json.loads(cache_path.read_text(encoding="utf-8")),
                             {"response": []})

    def test_missing_or_corrupt_replay_never_falls_back_to_network(self):
        from football_analyzer.infra.http import HttpClient, RequestStats
        with tempfile.TemporaryDirectory() as tmp:
            transport = _StubTransport([{"unexpected": True}])
            client = HttpClient("t", retries=1, replay_dir=tmp, transport=transport,
                                stats=RequestStats(), sleep=lambda _s: None)
            url = "https://example.test/missing"
            result = client.get_json(url, kind="k")
            self.assertEqual(result.error.kind, "fixture_missing")
            self.assertEqual(transport.calls, 0)
            self.assertEqual(client.stats.get("t", "k")["statuses"].get("fixture_missing"), 1)

            record_path = client._record_path("k", url, Path(tmp))
            record_path.parent.mkdir(parents=True)
            record_path.write_text("{broken", encoding="utf-8")
            result = client.get_json(url, kind="k")
            self.assertEqual(result.error.kind, "fixture_missing")
            self.assertEqual(transport.calls, 0)

    def test_invalid_replay_payload_is_rejected_without_network(self):
        from football_analyzer.infra.http import HttpClient, RequestStats
        with tempfile.TemporaryDirectory() as tmp:
            transport = _StubTransport([{"unexpected": True}])
            client = HttpClient("t", retries=1, replay_dir=tmp, transport=transport,
                                stats=RequestStats(), sleep=lambda _s: None)
            url = "https://example.test/invalid"
            record_path = client._record_path("k", url, Path(tmp))
            record_path.parent.mkdir(parents=True)
            record_path.write_text(json.dumps({
                "source": "t", "kind": "k", "url": url, "status": 200,
                "recorded_at": "2026-11-04T00:00:00", "body": {"errors": "expired"},
            }), encoding="utf-8")
            result = client.get_json(url, kind="k",
                                     cache_validate=lambda payload: not payload.get("errors"))
            self.assertEqual(result.error.kind, "parse")
            self.assertTrue(result.from_replay)
            self.assertEqual(transport.calls, 0)

    def test_record_then_replay_counts(self):
        from football_analyzer.infra.http import HttpClient, RequestStats

        with tempfile.TemporaryDirectory() as tmp:
            stats = RequestStats()
            client = HttpClient("rec", stats=stats,
                                transport=_StubTransport([{"value": 42}]),
                                sleep=lambda _s: None, record_dir=tmp)
            first = client.get_json("https://example.test/rec", kind="k")
            self.assertEqual(first.payload, {"value": 42})
            self.assertEqual(stats.get("rec", "k")["calls"], 1)

            replay_stats = RequestStats()
            replay = HttpClient("rec", stats=replay_stats, replay_dir=tmp,
                                transport=_StubTransport([RuntimeError("不应联网")]),
                                sleep=lambda _s: None)
            again = replay.get_json("https://example.test/rec", kind="k")
            self.assertEqual(again.payload, {"value": 42})
            self.assertTrue(again.from_replay)
            row = replay_stats.get("rec", "k")
            self.assertEqual(row["calls"], 1)
            self.assertEqual(row["replay_hits"], 1)
            self.assertEqual(row["retries"], 0)
            self.assertEqual(row["statuses"].get("replay_ok"), 1)


class AdapterReplayTest(unittest.TestCase):
    def test_results_adapter_replay_counts_and_cache_reuse(self):
        from unittest import mock
        from football_analyzer.config import (
            FOOTBALL_DATA_BASE, RESULTS_CACHE_DIR, RESULTS_COMPETITIONS,
            RESULTS_TOKEN_ENV,
        )
        from football_analyzer.infra.http import HttpClient, HttpResponse
        from football_analyzer.results import ResultsFetcher

        start, end = "2026-10-31", "2026-11-03"
        source_cache = (PROJECT / RESULTS_CACHE_DIR / "football_data" /
                        f"{start}_{end}.json")
        if not source_cache.exists():
            self.skipTest("缺少真实赛果磁盘缓存，无法录制适配器 fixture")
        payload = json.loads(source_cache.read_text(encoding="utf-8"))
        params = {"competitions": RESULTS_COMPETITIONS,
                  "dateFrom": start, "dateTo": end}
        url = f"{FOOTBALL_DATA_BASE}/matches?{urllib.parse.urlencode(params)}"
        key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]

        with tempfile.TemporaryDirectory() as tmp:
            replay_dir = Path(tmp) / "replay"
            entry_dir = replay_dir / "results" / "window"
            entry_dir.mkdir(parents=True)
            (entry_dir / f"{key}.json").write_text(json.dumps({
                "url": url, "source": "results", "kind": "window", "status": 200,
                "origin": "disk_cache", "recorded_at": "2026-11-04T00:00:00",
                "body": payload,
            }, ensure_ascii=False), encoding="utf-8")
            cache_dir = Path(tmp) / "cache"
            env = {RESULTS_TOKEN_ENV: "test-token",
                   "FA_ADAPTER_REPLAY_DIR": str(replay_dir)}
            with mock.patch.dict(os.environ, env, clear=False):
                fetcher = ResultsFetcher(cache_dir=str(cache_dir))
                fetcher.http.transport = _StubTransport([RuntimeError("不应联网")])
                got = fetcher._request_window(start, end)
                self.assertEqual(got, payload)
                row = fetcher.http.stats.get("results", "window")
                self.assertEqual(row["calls"], 1)
                self.assertEqual(row["replay_hits"], 1)
                self.assertEqual(row["retries"], 0)
                self.assertEqual(row["statuses"].get("replay_ok"), 1)

                # 回放同时写回原路径缓存；第二次运行直接缓存命中，不再发起请求
                fetcher2 = ResultsFetcher(cache_dir=str(cache_dir))
                fetcher2.http.transport = _StubTransport([RuntimeError("不应联网")])
                got2 = fetcher2._request_window(start, end)
                self.assertEqual(got2, payload)
                self.assertEqual(fetcher2.cache_hits, 1)
                self.assertEqual(fetcher2.requests, 0)

    def test_real_stats_cache_key_compatible(self):
        from football_analyzer.config import FOOTBALL_DATA_BASE
        from football_analyzer.data_fetchers.real_stats import RealStatsFetcher

        with tempfile.TemporaryDirectory() as tmp:
            fetcher = RealStatsFetcher()
            fetcher.available = True
            fetcher.cache_root = Path(tmp)
            url = f"{FOOTBALL_DATA_BASE}/competitions/PL/teams"
            key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
            cache_file = Path(tmp) / "football_data" / "team_index" / f"{key}.json"
            cache_file.parent.mkdir(parents=True)
            cache_file.write_text(json.dumps({"teams": [{"id": 1}]}),
                                  encoding="utf-8")
            fetcher.http.transport = _StubTransport([RuntimeError("不应联网")])
            got = fetcher._request("football_data", "/competitions/PL/teams",
                                   {}, "team_index")
            self.assertEqual(got, {"teams": [{"id": 1}]})
            self.assertEqual(fetcher.cache_hits, 1)
            self.assertEqual(fetcher.calls, 0)
            cache_file.write_text("[]", encoding="utf-8")
            self.assertIsNone(fetcher._read_cache(cache_file))

    def test_results_uses_infra_rate_limiter(self):
        import football_analyzer.results as results_module
        self.assertEqual(results_module.RateLimiter.__module__,
                         "football_analyzer.infra.http")


class DegradeTest(unittest.TestCase):
    def test_results_403_and_429_end_within_retry_cap(self):
        from unittest import mock
        import urllib.error
        from football_analyzer.config import RESULTS_TOKEN_ENV
        from football_analyzer.infra.http import HttpResponse
        from football_analyzer.results import ResultsFetcher

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {RESULTS_TOKEN_ENV: "t"}, clear=False):
            fetcher = ResultsFetcher(cache_dir=tmp)
            fetcher.http.transport = _StubTransport(
                [urllib.error.HTTPError("u", 403, "forbidden", None, None)])
            self.assertIsNone(fetcher._request_window("2026-10-31", "2026-11-03"))
            self.assertTrue(fetcher.forbidden)
            self.assertEqual(fetcher.requests, 1)  # 403 不重试

            limited = ResultsFetcher(cache_dir=tmp)
            limited.http.transport = _StubTransport([HttpResponse(429, b"{}")] * 3)
            limited.http.sleep = lambda _s: None
            limited.http.limiter = None  # 测试不等待真实限流退避
            self.assertIsNone(limited._request_window("2026-10-31", "2026-11-03"))
            self.assertEqual(limited.requests, 3)  # 上限 3 次内结束
            self.assertFalse(limited.forbidden)
            row = limited.http.stats.get("results", "window")
            self.assertEqual(row["statuses"].get("rate_limit"), 1)
            self.assertEqual(list(Path(tmp).rglob("*.json")), [])  # 不写伪造数据

    def test_provider_budgets_are_independent(self):
        from unittest import mock
        from football_analyzer.config import (
            API_FOOTBALL_DAILY_CAP, API_FOOTBALL_KEY_ENV, FOOTBALL_DATA_TOKEN_ENV,
        )
        env = {API_FOOTBALL_KEY_ENV: "api-test", FOOTBALL_DATA_TOKEN_ENV: "fd-test"}
        with mock.patch.dict(os.environ, env, clear=False):
            fetcher = RealStatsFetcher()
        fetcher.available = True
        fetcher.api_daily_calls = API_FOOTBALL_DAILY_CAP
        fetcher.daily_calls = 0
        fetcher.calls = 0
        fetcher._unav_leagues = {}
        fetcher._unav_competitions = {}
        fetcher._unav_teams = {}
        match = make_match("周六900", 0.8)
        alias = {"id": 1, "aliases": ["Test Team"]}
        with mock.patch.object(fetcher.mapper, "league_meta",
                               return_value={"football_data": "PL"}), \
                mock.patch.object(fetcher.mapper, "resolve", return_value=alias), \
                mock.patch.object(fetcher, "_cache_cover", return_value="none"), \
                mock.patch.object(fetcher, "_index_cached", return_value=True):
            fetcher.plan([match])
        self.assertEqual(fetcher._plan[match.match_num], "network")
        self.assertFalse(fetcher._should_degrade("football_data"))
        self.assertTrue(fetcher._should_degrade("api_football"))

    def test_exhausted_api_budget_does_not_consume_shared_plan(self):
        from unittest import mock
        from football_analyzer.config import (
            API_FOOTBALL_DAILY_CAP, API_FOOTBALL_KEY_ENV,
            FOOTBALL_DATA_TOKEN_ENV, REAL_STATS_DAILY_CALL_CAP,
        )
        env = {API_FOOTBALL_KEY_ENV: "api-test", FOOTBALL_DATA_TOKEN_ENV: "fd-test"}
        with mock.patch.dict(os.environ, env, clear=False):
            fetcher = RealStatsFetcher()
        fetcher.available = True
        fetcher.api_daily_calls = API_FOOTBALL_DAILY_CAP
        fetcher.daily_calls = REAL_STATS_DAILY_CALL_CAP - 5
        fetcher.calls = 0
        fetcher._unav_leagues = {}
        fetcher._unav_competitions = {}
        fetcher._unav_teams = {}
        api_match = make_match("周六901", 0.8)
        api_match.league = "日职"
        fd_match = make_match("周六902", 0.7)
        alias = {"id": 1, "aliases": ["Test Team"]}

        def _meta(league):
            return {"api_football": 1} if league == "日职" else {"football_data": "PL"}

        with mock.patch.object(fetcher.mapper, "league_meta", side_effect=_meta), \
                mock.patch.object(fetcher.mapper, "resolve", return_value=alias), \
                mock.patch.object(fetcher, "_cache_cover", return_value="none"), \
                mock.patch.object(fetcher, "_index_cached", return_value=False):
            fetcher.plan([api_match, fd_match])
        self.assertEqual(fetcher._plan[api_match.match_num], "skip")
        self.assertEqual(fetcher._plan_reason[api_match.match_num],
                         "API-Football 今日额度已满")
        self.assertEqual(fetcher._plan[fd_match.match_num], "network")

    def test_invalid_ledger_and_missing_gap_file_are_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = RealStatsFetcher()
            ledger = Path(tmp) / "ledger.json"
            fetcher._ledger_path = ledger
            for payload in ([], None, {"calls": float("inf")}):
                ledger.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(fetcher._load_ledger(), 0)
            ledger.write_text(json.dumps({"date": time.strftime("%Y-%m-%d"),
                                          "calls": 12, "api_football_calls": 3}),
                              encoding="utf-8")
            self.assertEqual(fetcher._load_ledger(), 12)
            self.assertEqual(fetcher.api_daily_calls, 3)

            fetcher._unavailable_path = Path(tmp) / "missing" / "gaps.json"
            fetcher._raw_unavailable = {}
            fetcher._unav_competitions = {}
            fetcher._record_restricted("PL")
            saved = json.loads(fetcher._unavailable_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["competition_restricted"][0]["competition"], "PL")
            self.assertTrue(saved["competition_restricted"][0]["revisit_after"])

    def test_no_key_means_zero_requests(self):
        from unittest import mock
        from football_analyzer.config import API_FOOTBALL_KEY_ENV, FOOTBALL_DATA_TOKEN_ENV
        from football_analyzer.data_fetchers.real_stats import RealStatsFetcher

        empty = {FOOTBALL_DATA_TOKEN_ENV: "", API_FOOTBALL_KEY_ENV: ""}
        with mock.patch.dict(os.environ, empty, clear=False):
            fetcher = RealStatsFetcher()
            self.assertFalse(fetcher.available)
            fetcher.http.transport = _StubTransport([RuntimeError("不应请求")])
            self.assertIsNone(fetcher._request(
                "football_data", "/competitions/PL/teams", {}, "team_index"))
            row = fetcher.http.stats.get("real_stats", "football_data/team_index")
            self.assertEqual(row["calls"], 0)




if __name__ == "__main__":
    unittest.main()
