"""泊松—贝叶斯独立参考与离线滚动回测测试。"""
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

import poisson_reference
from football_analyzer.analyzers.poisson_bayes import (
    HistoricalMatch, PoissonBayesConfig, PoissonBayesModel,
)
from football_analyzer.data_fetchers.team_mapping import TeamMapper
from football_analyzer.offline_data import (
    OfflineDataset, SnapshotDataset, SnapshotOdds, load_offline_matches,
    load_snapshot_odds,
)
from poisson_backtest import BacktestConfig, main as backtest_main, run_backtest


def match(match_id, kickoff, home_id="home", away_id="away", home_goals=1,
          away_goals=1, competition="PL", odds=None):
    return HistoricalMatch(
        match_id=str(match_id), competition=competition, kickoff=kickoff,
        home_team_id=home_id, away_team_id=away_id,
        home_team=f"{home_id} FC", away_team=f"{away_id} FC",
        home_goals=home_goals, away_goals=away_goals, odds=odds,
    )


def history(count=30):
    start = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    teams = ("a", "b", "c", "d")
    rows = []
    for index in range(count):
        home = teams[index % 4]
        away = teams[(index % 4 + 1) % 4]
        rows.append(match(index + 1, start + timedelta(days=index), home, away,
                          home_goals=1 + index % 3, away_goals=1 + (index + 1) % 2))
    return rows


class PoissonBayesModelTest(unittest.TestCase):
    def setUp(self):
        self.rows = history()
        self.cutoff = datetime(2026, 2, 1, tzinfo=timezone.utc)
        self.model = PoissonBayesModel().fit(self.rows, self.cutoff)

    def test_probabilities_are_normalized_and_scores_sorted(self):
        reference = self.model.predict(match("target", self.cutoff + timedelta(hours=1),
                                             "a", "b", None, None))
        self.assertEqual(reference.status, "ok")
        self.assertAlmostEqual(sum(reference.probabilities[key] for key in ("h", "d", "a")), 1.0)
        self.assertAlmostEqual(reference.probabilities["over_2_5"]
                               + reference.probabilities["under_2_5"], 1.0)
        self.assertAlmostEqual(reference.probabilities["btts_yes"]
                               + reference.probabilities["btts_no"], 1.0)
        probabilities = [item.probability for item in reference.score_picks]
        self.assertEqual(probabilities, sorted(probabilities, reverse=True))
        self.assertTrue(all(0 <= value <= 1 for value in probabilities))

    def test_goal_rates_move_market_probabilities_monotonically(self):
        low_home, low_scores = self.model._outcomes(0.8, 1.2)
        high_home, high_scores = self.model._outcomes(2.0, 1.2)
        self.assertGreater(high_home["h"], low_home["h"])
        self.assertGreater(high_home["over_2_5"], low_home["over_2_5"])
        self.assertEqual(low_scores[0].label, "0:1")
        self.assertIn(high_scores[0].label, {"1:1", "2:1"})

    def test_future_and_target_results_cannot_enter_fit(self):
        target = match("target", self.cutoff + timedelta(hours=1), "a", "b", 9, 0)
        expected = self.model.predict(target)
        polluted = PoissonBayesModel().fit(
            self.rows + [target, match("future", self.cutoff + timedelta(days=1),
                                       "c", "d", 20, 0)], self.cutoff)
        actual = polluted.predict(target)
        self.assertEqual(expected.home_lambda, actual.home_lambda)
        self.assertEqual(expected.away_lambda, actual.away_lambda)
        self.assertEqual(expected.probabilities, actual.probabilities)

    def test_prediction_before_cutoff_is_rejected(self):
        reference = self.model.predict(self.rows[0])
        self.assertEqual(reference.status, "invalid_prediction_time")

    def test_unknown_team_uses_shrunk_league_prior(self):
        reference = self.model.predict(match("new", self.cutoff + timedelta(hours=1),
                                             "new", "b", None, None))
        self.assertEqual(reference.status, "ok")
        self.assertEqual(reference.home_matches, 0)
        self.assertGreater(reference.home_lambda, 0)

    def test_strong_prior_limits_one_match_outlier(self):
        rows = self.rows + [match("outlier", self.cutoff - timedelta(days=1),
                                  "outlier", "b", 12, 0)]
        differences = []
        for strength in (1.0, 50.0):
            model = PoissonBayesModel(PoissonBayesConfig(team_prior_strength=strength)).fit(
                rows, self.cutoff)
            unknown = model.predict(match("unknown", self.cutoff + timedelta(hours=1),
                                          "unseen", "b", None, None))
            outlier = model.predict(match("outlier-target", self.cutoff + timedelta(hours=1),
                                          "outlier", "b", None, None))
            differences.append(abs(outlier.home_lambda - unknown.home_lambda))
        self.assertLess(differences[1], differences[0])

    def test_insufficient_league_history_has_no_probabilities(self):
        model = PoissonBayesModel().fit(self.rows[:5], self.cutoff)
        reference = model.predict(match("target", self.cutoff + timedelta(hours=1),
                                        "a", "b", None, None))
        self.assertEqual(reference.status, "insufficient_data")
        self.assertFalse(reference.probabilities)

    def test_non_finite_model_parameters_are_rejected(self):
        with self.assertRaises(ValueError):
            PoissonBayesConfig(half_life_days=float("nan"))
        with self.assertRaises(ValueError):
            PoissonBayesConfig(team_prior_strength=float("inf"))


class OfflineDataTest(unittest.TestCase):
    def test_source_cache_deduplicates_and_keeps_completed_score(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "cache" / "results" / "football_data" / "a.json"
            second = root / "cache" / "real_stats" / "football_data" / "fixtures" / "b.json"
            first.parent.mkdir(parents=True)
            second.parent.mkdir(parents=True)
            item = {
                "id": 10, "utcDate": "2026-01-01T12:00:00Z", "status": "TIMED",
                "competition": {"code": "PL"},
                "homeTeam": {"id": 1, "name": "Alpha FC"},
                "awayTeam": {"id": 2, "name": "Beta FC"},
                "score": {"duration": "REGULAR", "fullTime": {"home": None, "away": None}},
            }
            first.write_text(json.dumps({"matches": [item]}), encoding="utf-8")
            finished = dict(item, status="FINISHED", lastUpdated="2026-01-02T00:00:00Z",
                            score={"duration": "REGULAR", "fullTime": {"home": 2, "away": 1}})
            second.write_text(json.dumps({"matches": [finished]}), encoding="utf-8")
            dataset = load_offline_matches(root)
            self.assertEqual(dataset.stats["unique_matches"], 1)
            self.assertEqual(dataset.stats["duplicates"], 1)
            self.assertEqual(dataset.matches[0].result, "h")
            self.assertEqual(dataset.matches[0].home_goals, 2)

    def test_conflicting_source_identity_is_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "cache" / "results" / "football_data" / "a.json"
            path.parent.mkdir(parents=True)
            base = {
                "id": 10, "utcDate": "2026-01-01T12:00:00Z", "status": "FINISHED",
                "competition": {"code": "PL"},
                "homeTeam": {"id": 1, "name": "Alpha FC"},
                "awayTeam": {"id": 2, "name": "Beta FC"},
                "score": {"duration": "REGULAR", "fullTime": {"home": 2, "away": 1}},
            }
            conflict = dict(base, awayTeam={"id": 3, "name": "Gamma FC"})
            path.write_text(json.dumps({"matches": [base, conflict]}), encoding="utf-8")
            dataset = load_offline_matches(root)
            self.assertEqual(dataset.stats["conflicts"], 1)
            self.assertEqual(dataset.stats["unique_matches"], 0)

    def test_snapshots_choose_earliest_pre_kickoff_odds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            aliases = root / "aliases.json"
            learned = root / "learned.json"
            aliases.write_text(json.dumps({
                "leagues": {"英超": {"football_data": "PL"}},
                "teams": {"英超": {"主队": ["Alpha FC"], "客队": ["Beta FC"]}},
            }), encoding="utf-8")
            source = replace(match(10, datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
                                   "1", "2", 2, 1),
                             home_team="Alpha FC", away_team="Beta FC")
            records = [
                {"match_date": "2026-01-01", "match_num": "001", "league": "英超",
                 "home_team": "主队", "away_team": "客队", "run_time": "2026-01-01T10:00:00",
                 "jc_odds": {"h": 2.0, "d": 3.0, "a": 4.0}},
                {"match_date": "2026-01-01", "match_num": "001", "league": "英超",
                 "home_team": "主队", "away_team": "客队", "run_time": "2026-01-01T11:00:00",
                 "jc_odds": {"h": 1.5, "d": 3.5, "a": 5.0}},
            ]
            snapshot_dir = root / "snapshots"
            snapshot_dir.mkdir()
            (snapshot_dir / "2026-01-01.jsonl").write_text(
                "\n".join(json.dumps(record) for record in records), encoding="utf-8")
            mapper = TeamMapper(str(aliases), str(learned))
            dataset = load_snapshot_odds(root, [source], mapper)
            self.assertEqual(dataset.stats["duplicates"], 1)
            self.assertEqual(dataset.stats["matched"], 1)
            self.assertEqual(dataset.odds_by_match["10"].odds["h"], 2.0)

    def test_post_kickoff_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            aliases = root / "aliases.json"
            aliases.write_text(json.dumps({
                "leagues": {"英超": {"football_data": "PL"}},
                "teams": {"英超": {"主队": ["Alpha FC"], "客队": ["Beta FC"]}},
            }), encoding="utf-8")
            source = replace(match(10, datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
                                   "1", "2", 2, 1),
                             home_team="Alpha FC", away_team="Beta FC")
            record = {"match_date": "2026-01-01", "match_num": "001", "league": "英超",
                      "home_team": "主队", "away_team": "客队", "run_time": "2026-01-01T21:00:00",
                      "jc_odds": {"h": 2.0, "d": 3.0, "a": 4.0}}
            snapshot_dir = root / "snapshots"
            snapshot_dir.mkdir()
            (snapshot_dir / "a.jsonl").write_text(json.dumps(record), encoding="utf-8")
            dataset = load_snapshot_odds(root, [source], TeamMapper(str(aliases), str(root / "none")))
            self.assertEqual(dataset.stats["post_kickoff_snapshot"], 1)
            self.assertFalse(dataset.odds_by_match)

    def test_ambiguous_source_team_name_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            aliases = root / "aliases.json"
            aliases.write_text(json.dumps({
                "leagues": {"英超": {"football_data": "PL"}},
                "teams": {"英超": {"主队": ["Alpha FC"], "客队": ["Beta FC"]}},
            }), encoding="utf-8")
            first = replace(match(10, datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
                                  "1", "2", 2, 1),
                            home_team="Alpha FC", away_team="Beta FC")
            second = replace(match(11, datetime(2026, 1, 2, 12, tzinfo=timezone.utc),
                                   "3", "4", 1, 1),
                             home_team="Alpha FC", away_team="Beta FC")
            record = {"match_date": "2026-01-01", "match_num": "001", "league": "英超",
                      "home_team": "主队", "away_team": "客队", "run_time": "2026-01-01T10:00:00",
                      "jc_odds": {"h": 2.0, "d": 3.0, "a": 4.0}}
            snapshot_dir = root / "snapshots"
            snapshot_dir.mkdir()
            (snapshot_dir / "a.jsonl").write_text(json.dumps(record), encoding="utf-8")
            dataset = load_snapshot_odds(root, [first, second],
                                         TeamMapper(str(aliases), str(root / "none")))
            self.assertEqual(dataset.stats["ambiguous_team"], 1)
            self.assertFalse(dataset.odds_by_match)


class RollingBacktestTest(unittest.TestCase):
    def test_stability_gate_can_pass_on_large_simulated_edge(self):
        start = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        rows = []
        odds = {}
        for index in range(40):
            item = match(index + 1, start + timedelta(days=index), "weak", "strong", 0, 3)
            rows.append(item)
            odds[item.match_id] = SnapshotOdds(item.kickoff - timedelta(hours=1),
                                               {"h": 1.01, "d": 10.0, "a": 10.0})
        dataset = OfflineDataset(tuple(rows), {"completed_matches": 40})
        snapshots = SnapshotDataset(odds, {"matched": 40})
        result = run_backtest(
            dataset, snapshots, PoissonBayesConfig(min_league_matches=5),
            BacktestConfig(warmup_days=5, step_days=5, window_days=15,
                           min_paired_sample=20, min_window_sample=10, min_windows=2),
        )
        self.assertTrue(result["stability"]["stable_improvement"])
        comparison = result["metrics"]["paired_market_comparison"]
        self.assertGreater(comparison["count"], 0)
        self.assertLess(comparison["delta_model_minus_market"]["brier"], 0)

    def test_small_sample_refuses_stable_improvement(self):
        start = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        rows = tuple(match(index + 1, start + timedelta(days=index), "a", "b", 1, 1)
                     for index in range(10))
        dataset = OfflineDataset(rows, {"completed_matches": 10})
        snapshots = SnapshotDataset({}, {"matched": 0})
        result = run_backtest(dataset, snapshots, PoissonBayesConfig(min_league_matches=5),
                              BacktestConfig(warmup_days=0))
        self.assertFalse(result["stability"]["stable_improvement"])
        self.assertTrue(result["stability"]["reasons"])
        self.assertEqual(result["metrics"]["paired_market_comparison"]["count"], 0)

    def test_non_finite_backtest_thresholds_are_rejected(self):
        with self.assertRaises(ValueError):
            BacktestConfig(min_brier_improvement=float("nan"))
        with self.assertRaises(ValueError):
            BacktestConfig(min_window_improvement_ratio=float("inf"))

    def test_require_stable_returns_two_for_empty_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "backtest.json"
            code = backtest_main(["--root", str(root), "--output", str(output),
                                  "--require-stable"])
            self.assertEqual(code, 2)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertFalse(result["stability"]["stable_improvement"])

    def test_reference_script_marks_output_as_not_integrated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "cache" / "results" / "football_data" / "a.json"
            path.parent.mkdir(parents=True)
            items = []
            for index, date in enumerate(("2026-01-01T12:00:00Z", "2026-01-02T12:00:00Z")):
                items.append({
                    "id": index + 1, "utcDate": date, "status": "FINISHED",
                    "competition": {"code": "PL"},
                    "homeTeam": {"id": 1, "name": "Alpha FC"},
                    "awayTeam": {"id": 2, "name": "Beta FC"},
                    "score": {"duration": "REGULAR", "fullTime": {"home": 8, "away": 0}},
                })
            path.write_text(json.dumps({"matches": items}), encoding="utf-8")
            output = root / "reference.json"
            code = poisson_reference.main([
                "--root", str(root), "--date", "2026-01-02", "--min-league-matches", "1",
                "--output", str(output),
            ])
            self.assertEqual(code, 0)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertFalse(result["integrated_into_recommendation"])
            self.assertTrue(result["reference_only"])
            self.assertEqual(len(result["matches"]), 1)
            self.assertEqual(result["matches"][0]["status"], "ok")
            self.assertNotIn("result", result["matches"][0])


if __name__ == "__main__":
    unittest.main()
