"""数据基础边界回归：缓存、回放、预算、身份与赛果校验。"""
import contextlib
import io
import json
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = PROJECT_ROOT / "scripts"
for path in (PROJECT_ROOT, SCRIPTS_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import data_quality
import mapping_coverage
from football_analyzer.config import (
    API_FOOTBALL_DAILY_CAP,
    API_FOOTBALL_BASE,
    FOOTBALL_DATA_BASE,
    FOOTBALL_DATA_TOKEN_ENV,
    API_FOOTBALL_KEY_ENV,
    REAL_STATS_DAILY_CALL_CAP,
    RESULTS_SOURCE_NAME,
)
from football_analyzer.data_fetchers.real_stats import (
    RealStatsFetcher, _fd_fixture_rows, _find_fixture, _fd_team_candidates,
    parse_api_fixtures, parse_api_h2h, parse_fd_h2h, parse_fd_team_matches,
)
from football_analyzer.data_fetchers.team_mapping import TeamMapper
from football_analyzer.data_fetchers.weather import WeatherFetcher
from football_analyzer.infra.http import (
    ERROR_FIXTURE_MISSING, ERROR_PARSE, ERROR_SKIPPED, HttpClient, HttpError,
    HttpResponse, RequestStats,
)
from football_analyzer.infra.storage import atomic_write_json
from football_analyzer.models import Match
from football_analyzer.offline_data import (
    _parse_source_match, load_offline_matches, load_snapshot_odds,
)
from football_analyzer.results import (
    apply_result_fields, backfill_directory, failure, parse_score, success,
)
from football_analyzer.scoring import goal_count, parse_score_payload
from football_analyzer.snapshots import (
    append_records, record_from_match, result_of,
)


def _ledger_worker(path, provider, count):
    fetcher = object.__new__(RealStatsFetcher)
    fetcher._ledger_path = Path(path)
    fetcher.daily_calls = 0
    fetcher.api_daily_calls = 0
    fetcher.calls = 0
    for _ in range(count):
        fetcher._record_call(provider)
    return fetcher.daily_calls


def _alias_worker(alias_path, learned_path, team_cn):
    mapper = TeamMapper(alias_path, learned_path)
    return mapper.learn("英超", team_cn, ["Shared FC"], "football_data", 99)


class _Transport:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def fetch(self, url, headers=None, timeout=None, opener=None):
        self.calls.append(url)
        if self.error:
            raise self.error
        return HttpResponse(200, json.dumps(self.payload).encode("utf-8"))


def _source_match(match_id=1, kickoff="2026-11-01T12:00:00Z",
                  updated="2026-11-01T13:00:00Z", status="FINISHED",
                  home_goals=2, away_goals=1, home_id=10, away_id=20,
                  competition="PL"):
    score = None
    if status == "FINISHED":
        score = {"duration": "REGULAR", "regularTime": {
            "home": home_goals, "away": away_goals,
        }}
    return {
        "id": match_id,
        "competition": {"code": competition},
        "utcDate": kickoff,
        "status": status,
        "lastUpdated": updated,
        "homeTeam": {"id": home_id, "name": "Alpha FC"},
        "awayTeam": {"id": away_id, "name": "Beta FC"},
        "score": score,
        "odds": {"homeWin": 1.8, "draw": 3.5, "awayWin": 4.2},
    }


def _api_source_match(status="FT", home_id=10, away_id=20,
                      home_goals=2, away_goals=1):
    return {
        "fixture": {"id": 1, "date": "2026-11-01T12:00:00Z",
                    "status": {"short": status}},
        "league": {"id": 39, "season": 2026},
        "teams": {"home": {"id": home_id, "name": "Alpha"},
                  "away": {"id": away_id, "name": "Beta"}},
        "goals": {"home": home_goals, "away": away_goals},
    }


def _write_source(root, records, name="a.json"):
    path = Path(root) / "cache" / "results" / "football_data" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"matches": records}), encoding="utf-8")
    return path


def _aliases(root):
    path = Path(root) / "data" / "team_aliases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "leagues": {"英超": {"football_data": "PL", "api_football": 39}},
        "teams": {"英超": {
            "主队": ["Alpha FC"],
            "客队": ["Beta FC"],
        }},
    }, ensure_ascii=False), encoding="utf-8")
    return path


def _snapshot_record(**overrides):
    record = {
        "fixture_id": "match:1",
        "record_id": "observation-1",
        "run_time": "2026-11-01T10:00:00",
        "match_date": "2026-11-01",
        "match_num": "周日001",
        "match_time": "20:00:00",
        "league": "英超",
        "home_team": "主队",
        "away_team": "客队",
        "jc_odds": {"h": 1.8, "d": 3.5, "a": 4.2},
        "result": "h",
        "score": "2:1",
        "result_source": RESULTS_SOURCE_NAME,
        "result_updated_at": "2026-11-01T14:00:00",
        "result_note": "",
    }
    record.update(overrides)
    return record


def _write_snapshot(root, records, name="2026-11-01.jsonl"):
    path = Path(root) / "snapshots" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n"
                            for item in records), encoding="utf-8")
    return path


class AliasPersistenceTests(unittest.TestCase):
    def test_stale_instances_merge_new_learned_teams(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alias_path = _aliases(root)
            learned_path = root / "data" / "team_aliases_learned.json"
            first = TeamMapper(str(alias_path), str(learned_path))
            second = TeamMapper(str(alias_path), str(learned_path))
            self.assertTrue(first.learn("英超", "球队甲", ["Gamma FC"],
                                        "football_data", 1))
            self.assertTrue(second.learn("英超", "球队乙", ["Delta FC"],
                                         "football_data", 2))
            payload = json.loads(learned_path.read_text(encoding="utf-8"))
            self.assertEqual(set(payload["teams"]["英超"]), {"球队甲", "球队乙"})

    def test_concurrent_colliding_aliases_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alias_path = _aliases(root)
            learned_path = root / "data" / "team_aliases_learned.json"
            ctx = multiprocessing.get_context("spawn")
            workers = [ctx.Process(target=_alias_worker,
                                   args=(str(alias_path), str(learned_path), team))
                       for team in ("球队甲", "球队乙")]
            for worker in workers:
                worker.start()
            try:
                for worker in workers:
                    worker.join(30)
                self.assertTrue(all(not worker.is_alive() for worker in workers))
                self.assertEqual([worker.exitcode for worker in workers], [0, 0])
            finally:
                for worker in workers:
                    if worker.is_alive():
                        worker.terminate()
                        worker.join()
            payload = json.loads(learned_path.read_text(encoding="utf-8"))
            self.assertEqual(len(payload["teams"]["英超"]), 1)


class HttpClientIntegrityTests(unittest.TestCase):
    def test_live_validator_failure_does_not_cache_or_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = _Transport({"errors": "expired"})
            client = HttpClient("test", retries=1, transport=transport,
                                record_dir=str(Path(tmp) / "records"))
            result = client.get_json("https://example.invalid/data", kind="fixture",
                                     cache_path=Path(tmp) / "cache.json",
                                     cache_validate=lambda value: value.get("count") == 1)
            self.assertFalse(result.ok)
            self.assertEqual(result.error.kind, ERROR_PARSE)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(list(Path(tmp).rglob("*.json")), [])
            self.assertEqual(list((Path(tmp) / "records").glob("*.json")), [])

    def test_replay_rejects_incomplete_or_invalid_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = _Transport(error=RuntimeError("network must not run"))
            client = HttpClient("test", retries=1, transport=transport,
                                replay_dir=tmp)
            url = "https://example.invalid/data"
            base = {
                "source": "test", "kind": "fixture", "url": url,
                "status": 200, "recorded_at": "2026-11-01T10:00:00Z",
                "body": {"count": 1},
            }
            variants = [
                ("source", "other"), ("kind", "other"), ("url", "https://other.invalid"),
                ("recorded_at", "not-a-time"), ("recorded_at", ""),
                ("status", True), ("status", 200.5), ("status", 500),
            ]
            path = client._record_path("fixture", url, Path(tmp))
            path.parent.mkdir(parents=True, exist_ok=True)
            for key, value in variants:
                with self.subTest(key=key, value=value):
                    entry = dict(base)
                    entry[key] = value
                    path.write_text(json.dumps(entry), encoding="utf-8")
                    result = client.get_json(url, kind="fixture")
                    self.assertFalse(result.ok)
                    self.assertEqual(result.error.kind, ERROR_FIXTURE_MISSING)
            self.assertEqual(transport.calls, [])

    def test_expired_cache_is_refetched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(json.dumps({"count": 1}), encoding="utf-8")
            old = time.time() - 120
            os.utime(path, (old, old))
            transport = _Transport({"count": 2})
            client = HttpClient("test", retries=1, transport=transport)
            result = client.get_json("https://example.invalid/data", kind="fixture",
                                     ttl=10, cache_path=path)
            self.assertTrue(result.ok)
            self.assertFalse(result.from_cache)
            self.assertEqual(result.payload["count"], 2)
            self.assertEqual(len(transport.calls), 1)

    def test_before_attempt_skip_returns_error_without_transport_call(self):
        def skip():
            raise HttpError(ERROR_SKIPPED, "budget reserved elsewhere")

        transport = _Transport({"count": 1})
        client = HttpClient("test", retries=3, transport=transport)
        result = client.get_json("https://example.invalid/data", kind="fixture",
                                 before_attempt=skip)
        self.assertFalse(result.ok)
        self.assertEqual(result.error.kind, ERROR_SKIPPED)
        self.assertEqual(transport.calls, [])


class BudgetLedgerTests(unittest.TestCase):
    def _fetcher(self, path):
        fetcher = object.__new__(RealStatsFetcher)
        fetcher._ledger_path = Path(path)
        fetcher.daily_calls = 0
        fetcher.api_daily_calls = 0
        fetcher.calls = 0
        return fetcher

    def test_ledger_counts_are_strict(self):
        invalid = [True, 1.5, -1, "1.5", "-1", None, {}, float("inf")]
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = self._fetcher(Path(tmp) / "ledger.json")
            for value in invalid:
                with self.subTest(value=value):
                    fetcher._ledger_path.write_text(json.dumps({
                        "date": time.strftime("%Y-%m-%d"),
                        "calls": value,
                        "api_football_calls": 0,
                    }), encoding="utf-8")
                    self.assertEqual(fetcher._read_ledger(), (0, 0))

    def test_concurrent_processes_do_not_lose_budget_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ctx = multiprocessing.get_context("spawn")
            workers = [ctx.Process(target=_ledger_worker,
                                   args=(str(path), "football_data" if i % 2 == 0
                                         else "api_football", 10))
                       for i in range(4)]
            for worker in workers:
                worker.start()
            try:
                for worker in workers:
                    worker.join(30)
                self.assertTrue(all(not worker.is_alive() for worker in workers))
                self.assertEqual([worker.exitcode for worker in workers], [0, 0, 0, 0])
            finally:
                for worker in workers:
                    if worker.is_alive():
                        worker.terminate()
                        worker.join()
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["calls"], 40)
            self.assertEqual(payload["api_football_calls"], 20)

    def test_ledger_write_failure_fails_closed_and_restores_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = self._fetcher(Path(tmp) / "ledger.json")
            with mock.patch("football_analyzer.data_fetchers.real_stats.atomic_write_json",
                            side_effect=OSError("disk full")):
                with self.assertRaises(HttpError) as raised:
                    fetcher._record_call("football_data")
            self.assertEqual(raised.exception.kind, ERROR_SKIPPED)
            self.assertEqual(fetcher.calls, 0)
            self.assertEqual(fetcher.daily_calls, 0)
            self.assertEqual(fetcher.api_daily_calls, 0)

    def test_daily_and_provider_caps_are_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = self._fetcher(Path(tmp) / "ledger.json")
            fetcher._ledger_path.write_text(json.dumps({
                "date": time.strftime("%Y-%m-%d"),
                "calls": REAL_STATS_DAILY_CALL_CAP,
                "api_football_calls": API_FOOTBALL_DAILY_CAP,
            }), encoding="utf-8")
            with self.assertRaises(HttpError) as raised:
                fetcher._record_call("api_football")
            self.assertEqual(raised.exception.kind, ERROR_SKIPPED)


class RealStatsSourceTests(unittest.TestCase):
    def test_replay_without_key_selects_provider_and_avoids_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay = root / "replay"
            with mock.patch.dict(os.environ, {
                FOOTBALL_DATA_TOKEN_ENV: "", API_FOOTBALL_KEY_ENV: "",
                "FA_ADAPTER_REPLAY_DIR": str(replay),
                "FA_ADAPTER_RECORD_DIR": "",
            }):
                fetcher = RealStatsFetcher()
                fetcher.http.stats = RequestStats()
                fetcher.cache_root = root / "cache"
                fetcher._ledger_path = root / "ledger.json"
                fetcher._unavailable_path = root / "unavailable.json"
                self.assertTrue(fetcher.available)
                meta = {"football_data": "PL", "api_football": 39}
                self.assertEqual(fetcher._provider_for(meta), "football_data")
                url = FOOTBALL_DATA_BASE + "/competitions/PL/teams"
                path = fetcher.http._record_path("football_data/team_index", url, replay)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({
                    "source": "real_stats", "kind": "football_data/team_index",
                    "url": url, "status": 200,
                    "recorded_at": "2026-11-01T10:00:00Z",
                    "body": {"teams": [{"id": 42, "name": "Arsenal"}]},
                }), encoding="utf-8")
                fetcher.http.transport = _Transport(error=RuntimeError("no network"))
                payload = fetcher._request("football_data",
                                           "/competitions/PL/teams", {},
                                           "team_index")
                self.assertEqual(payload["teams"][0]["id"], 42)
                self.assertEqual(fetcher.http.transport.calls, [])
                self.assertEqual(fetcher.calls, 0)

    def test_api_team_search_is_scoped_to_league_and_season(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = RealStatsFetcher()
            fetcher.cache_root = Path(tmp)
            fetcher._ledger_path = Path(tmp) / "ledger.json"
            fetcher._unavailable_path = Path(tmp) / "unavailable.json"
            calls = []

            def request(provider, path, params, kind, ttl=None):
                calls.append(dict(params))
                season = params["season"]
                return {"response": [
                    {"team": {"id": 1, "name": "Arsenal"},
                     "league": {"id": 1, "season": season}},
                    {"team": {"id": season, "name": "Arsenal"},
                     "league": {"id": 39, "season": season}},
                ]}

            fetcher._request = request
            meta = {"api_football": 39}
            self.assertEqual(fetcher._api_team_id(["Arsenal"], meta,
                                                  "2026-11-01"), 2026)
            self.assertEqual(fetcher._api_team_id(["Arsenal"], meta,
                                                  "2027-08-01"), 2027)
            self.assertEqual(calls[0]["league"], 39)
            self.assertEqual(calls[0]["season"], 2026)
            self.assertEqual(calls[1]["season"], 2027)
            self.assertIsNone(fetcher._api_team_id(["Arsenal"], meta, ""))
            self.assertEqual(len(calls), 2)

    def test_malformed_nested_source_objects_are_ignored(self):
        fd_payload = {"matches": [
            _source_match(),
            "bad",
            {**_source_match(match_id=2), "homeTeam": "bad"},
        ]}
        self.assertEqual(parse_fd_team_matches(
            fd_payload, 10, "2026-11-02", 5)["recent_form"], ["W"])
        self.assertEqual(parse_fd_h2h(
            fd_payload, 10, "2026-11-02", 5)["total_matches"], 1)
        self.assertEqual(len(_fd_fixture_rows(fd_payload, "PL")), 1)
        missing_competition = _source_match(match_id=3)
        missing_competition["competition"] = "PL"
        self.assertEqual(_fd_fixture_rows(
            {"matches": [missing_competition]}, "PL"), [])

        api_payload = {"response": [
            _api_source_match(),
            "bad",
            {"fixture": "bad"},
            {**_api_source_match(), "teams": "bad", "goals": []},
        ]}
        self.assertEqual(parse_api_fixtures(
            api_payload, 10, "2026-11-02", 5)["recent_form"], ["W"])
        self.assertEqual(parse_api_h2h(
            api_payload, 10, "2026-11-02", 5)["total_matches"], 1)

    def test_opponent_learning_rejects_fixture_without_league_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mapper = TeamMapper(str(_aliases(root)),
                                str(root / "data" / "team_aliases_learned.json"))
            fetcher = object.__new__(RealStatsFetcher)
            fetcher.mapper = mapper
            fetcher.stats = {"learned_aliases": 0}
            fetcher._fd_team_index = lambda code: [
                {"id": 10, "name": "Alpha"},
            ]
            fetcher._request = lambda *args, **kwargs: {"matches": [{
                "id": 1,
                "utcDate": "2026-11-01T12:00:00Z",
                "homeTeam": {"id": 10, "name": "Alpha"},
                "awayTeam": {"id": 20, "name": "Beta"},
            }]}
            match = SimpleNamespace(
                league="英超", home_team="主队", away_team="新客队",
                match_date="2026-11-01", match_time="20:00",
            )
            self.assertFalse(fetcher._learn_opponent_alias(
                match, {"football_data": "PL"},
                mapper.resolve("英超", "主队"), None, "football_data"))
            self.assertIsNone(mapper.resolve("英超", "新客队"))

    def test_source_parsers_reject_non_integer_team_ids(self):
        for value in (True, 1.0, 1.5, -1, "1.0", ""):
            with self.subTest(value=value):
                fd_payload = {"matches": [
                    _source_match(home_id=value, away_id=20),
                ]}
                self.assertEqual(parse_fd_team_matches(
                    fd_payload, 1, "2026-11-02", 5)["recent_form"], [])
                self.assertIsNone(parse_fd_h2h(
                    fd_payload, 1, "2026-11-02", 5))
                api_payload = {"response": [
                    _api_source_match(home_id=value, away_id=20),
                ]}
                self.assertEqual(parse_api_fixtures(
                    api_payload, 1, "2026-11-02", 5)["recent_form"], [])
                self.assertIsNone(parse_api_h2h(
                    api_payload, 1, "2026-11-02", 5))

    def test_api_extra_time_goals_are_not_used_as_regular_time(self):
        for status in ("AET", "PEN"):
            with self.subTest(status=status):
                payload = {"response": [_api_source_match(status=status)]}
                self.assertEqual(parse_api_fixtures(
                    payload, 10, "2026-11-02", 5)["recent_form"], [])
                self.assertIsNone(parse_api_h2h(
                    payload, 10, "2026-11-02", 5))

    def test_team_candidates_and_search_require_positive_ids(self):
        self.assertEqual(_fd_team_candidates([
            {"id": 1, "name": "Alpha", "shortName": "A"},
            {"id": True, "name": "Boolean"},
            {"id": 2.0, "name": "Float"},
            {"id": -1, "name": "Negative"},
            "bad",
        ]), [("Alpha", 1), ("A", 1)])
        fetcher = object.__new__(RealStatsFetcher)
        fetcher._memory = {}
        fetcher.mapper = TeamMapper()
        fetcher._request = lambda *args, **kwargs: {"response": [
            "bad",
            {"team": "bad", "league": {"id": 39, "season": 2026}},
            {"team": {"id": True, "name": "Arsenal"},
             "league": {"id": 39, "season": 2026}},
            {"team": {"id": 42, "name": "Arsenal"},
             "league": {"id": 39, "season": 2026}},
        ]}
        self.assertEqual(fetcher._api_team_id(
            ["Arsenal"], {"api_football": 39}, "2026-11-01"), 42)
        fetcher._memory = {}
        self.assertIsNone(fetcher._api_team_id(
            ["Arsenal"], {"api_football": True}, "2026-11-01"))

    def test_fixture_lookup_requires_one_valid_match_id(self):
        first = _source_match(match_id=1)
        payload = {"matches": [first, dict(first), "bad"]}
        self.assertEqual(_find_fixture(payload, 10, 20), 1)
        payload["matches"].append(_source_match(match_id=2))
        self.assertIsNone(_find_fixture(payload, 10, 20))

    def test_unavailable_updates_from_stale_instances_are_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unavailable.json"
            first = RealStatsFetcher()
            second = RealStatsFetcher()
            for fetcher in (first, second):
                fetcher._unavailable_path = path
                fetcher._raw_unavailable = {}
                fetcher._unav_leagues = {}
                fetcher._unav_competitions = {}
                fetcher._unav_teams = {}
                fetcher._unavailable_base = {
                    "leagues_without_source": {},
                    "competition_restricted": {},
                    "teams_missing": {},
                }
            first._unav_competitions["PL"] = {
                "competition": "PL",
                "reason": "missing", "checked_at": "2026-11-01T00:00:00",
            }
            first._save_unavailable()
            second._unav_competitions["FL2"] = {
                "competition": "FL2",
                "reason": "missing", "checked_at": "2026-11-01T00:00:00",
            }
            second._save_unavailable()
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual({item["competition"]
                              for item in payload["competition_restricted"]},
                             {"PL", "FL2"})


class ScoringIntegrityTests(unittest.TestCase):
    def test_goal_count_rejects_non_integer_values(self):
        for value in (-1, 1.5, True, False, None, "-1", "1.5",
                      "nan", float("inf"), {}, []):
            with self.subTest(value=value):
                self.assertIsNone(goal_count(value))
        self.assertEqual(goal_count(0), 0)
        self.assertEqual(goal_count(" 2 "), 2)

    def test_score_payload_uses_regular_time_for_extra_time(self):
        self.assertEqual(parse_score_payload({
            "duration": "EXTRA_TIME",
            "regularTime": {"home": 1, "away": 1},
            "fullTime": {"home": 2, "away": 3},
        }), ("d", "1:1"))
        self.assertEqual(parse_score({"duration": "REGULAR",
                                      "fullTime": {"home": 2, "away": 1}}),
                         ("h", "2:1"))
        self.assertIsNone(parse_score({"duration": "REGULAR",
                                       "fullTime": {"home": True, "away": 1}}))

    def test_invalid_api_fixture_goals_do_not_become_form(self):
        item = {
            "fixture": {"id": 1, "date": "2026-11-01T12:00:00Z",
                        "status": {"short": "FT"}},
            "league": {"id": 39, "season": 2026},
            "teams": {"home": {"id": 10, "name": "Alpha"},
                      "away": {"id": 20, "name": "Beta"}},
            "goals": {"home": True, "away": 1},
        }
        parsed = parse_api_fixtures({"response": [item]}, 10, "2026-11-02", 5)
        self.assertEqual(parsed["recent_form"], [])
        self.assertEqual(parsed["goals_scored"], 0)

    def test_source_id_parser_is_strict(self):
        for value in (True, 1.5, -1, "1.5", ""):
            with self.subTest(value=value):
                record = _source_match(match_id=value)
                match, _ = _parse_source_match(record)
                self.assertIsNone(match)


class SnapshotResultTests(unittest.TestCase):
    def test_result_of_requires_source_time_and_score_consistency(self):
        self.assertEqual(result_of(_snapshot_record()), ("h", "2:1"))
        variants = [
            ("result_source", "stub"),
            ("result_updated_at", "not-a-time"),
            ("score", "0:1"),
            ("score", "2.5:1"),
            ("result", "x"),
        ]
        for key, value in variants:
            with self.subTest(key=key, value=value):
                record = _snapshot_record(**{key: value})
                self.assertEqual(result_of(record), (None, ""))

    def test_failed_apply_preserves_existing_result(self):
        record = _snapshot_record()
        updated = apply_result_fields(record, failure("source_unavailable"))
        self.assertEqual(updated["result"], "h")
        self.assertEqual(updated["score"], "2:1")
        self.assertEqual(updated["result_note"], "source_unavailable")

    def test_authoritative_apply_corrects_existing_result(self):
        record = _snapshot_record(result="h", score="2:0")
        updated = apply_result_fields(record, success("a", "0:2"))
        self.assertEqual(result_of(updated), ("a", "0:2"))

    def test_force_failure_preserves_existing_result(self):
        class FailedFetcher:
            requests = 0
            cache_hits = 0
            network_errors = 0

            def evaluate_fixture(self, date, league, home, away):
                return failure("not_finished")

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_snapshot(tmp, [_snapshot_record()])
            stats = backfill_directory(str(Path(tmp) / "snapshots"),
                                       force=True, fetcher=FailedFetcher())
            self.assertEqual(stats["preserved_records"], 1)
            record = json.loads(path.read_text(encoding="utf-8").strip())
            self.assertEqual(result_of(record), ("h", "2:1"))

    def test_force_success_corrects_inconsistent_result(self):
        class CorrectedFetcher:
            requests = 0
            cache_hits = 0
            network_errors = 0

            def evaluate_fixture(self, date, league, home, away):
                return success("a", "0:2")

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_snapshot(tmp, [_snapshot_record()])
            stats = backfill_directory(str(Path(tmp) / "snapshots"),
                                       force=True, fetcher=CorrectedFetcher())
            self.assertEqual(stats["corrected_records"], 1)
            record = json.loads(path.read_text(encoding="utf-8").strip())
            self.assertEqual(result_of(record), ("a", "0:2"))


class OfflineIdentityTests(unittest.TestCase):
    def test_schedule_change_uses_latest_updated_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_source(tmp, [_source_match(
                kickoff="2026-11-01T12:00:00Z", updated="2026-11-01T13:00:00Z")],
                "a.json")
            _write_source(tmp, [_source_match(
                kickoff="2026-11-01T14:00:00Z", updated="2026-11-01T15:00:00Z")],
                "b.json")
            dataset = load_offline_matches(tmp)
            self.assertEqual(dataset.stats["unique_matches"], 1)
            self.assertEqual(dataset.stats["schedule_changes"], 1)
            self.assertEqual(dataset.stats["identity_conflicts"], 0)
            self.assertEqual(dataset.stats["score_conflicts"], 0)
            self.assertEqual(dataset.matches[0].kickoff.hour, 14)

    def test_source_identity_conflict_discards_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_source(tmp, [_source_match(),
                                _source_match(away_id=30)])
            dataset = load_offline_matches(tmp)
            self.assertEqual(dataset.stats["identity_conflicts"], 1)
            self.assertEqual(dataset.matches, ())

    def test_completed_score_conflict_discards_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_source(tmp, [_source_match(home_goals=2, away_goals=1),
                                _source_match(home_goals=2, away_goals=0)])
            dataset = load_offline_matches(tmp)
            self.assertEqual(dataset.stats["score_conflicts"], 1)
            self.assertEqual(dataset.matches, ())

    def test_finished_invalid_score_and_malformed_identity_are_invalid_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            malformed = _source_match(match_id=2)
            malformed["competition"] = "PL"
            invalid_score = _source_match(match_id=3)
            invalid_score["score"]["regularTime"]["home"] = True
            _write_source(tmp, [malformed, invalid_score])
            dataset = load_offline_matches(tmp)
            self.assertEqual(dataset.stats["invalid_records"], 2)
            self.assertEqual(dataset.matches, ())

    def test_fixture_id_is_stable_and_record_id_distinguishes_observations(self):
        match = Match("1", "周日001", "英超", "主队", "客队", "[1]", "[2]",
                      "2026-11-01", "20:00:00", "Selling",
                      had_odds={"h": 1.8, "d": 3.5, "a": 4.2})
        first = record_from_match(match, "2026-11-01T10:00:00")
        match.had_odds["h"] = 1.7
        second = record_from_match(match, "2026-11-01T11:00:00")
        first["record_id"] = "first"
        second["record_id"] = "second"
        self.assertEqual(first["fixture_id"], second["fixture_id"])
        self.assertNotEqual(first["record_id"], second["record_id"])
        with tempfile.TemporaryDirectory() as tmp:
            written, skipped = append_records([first, second, first], tmp)
            self.assertEqual((written, skipped), (2, 1))
            records = [json.loads(line) for line in
                       (Path(tmp) / "2026-11-01.jsonl").read_text(
                           encoding="utf-8").splitlines()]
            self.assertEqual({item["fixture_id"] for item in records}, {"match:1"})

    def test_snapshot_identity_conflict_rejects_entire_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_source(tmp, [_source_match()])
            _aliases(tmp)
            _write_snapshot(tmp, [
                _snapshot_record(record_id="first"),
                _snapshot_record(record_id="second", home_team="另一队"),
            ])
            dataset = load_snapshot_odds(
                tmp, load_offline_matches(tmp).matches, TeamMapper(
                    str(Path(tmp) / "data" / "team_aliases.json"),
                    str(Path(tmp) / "data" / "team_aliases_learned.json")))
            self.assertEqual(dataset.stats["identity_conflicts"], 1)
            self.assertEqual(dataset.stats["matched"], 0)
            self.assertEqual(dataset.odds_by_match, {})


class WeatherIntegrityTests(unittest.TestCase):
    def test_invalid_hourly_values_are_rejected(self):
        class HourlyFetcher(WeatherFetcher):
            values = {}

            def _get_hourly(self, city, date_text):
                return self.values

        variants = [
            (float("nan"), 3.0, 0.0),
            (12.0, float("inf"), 0.0),
            (12.0, -1.0, 0.0),
            (12.0, 3.0, -0.1),
            (float("inf"), 3.0, 0.0),
        ]
        for temperature, wind, precipitation in variants:
            with self.subTest(temperature=temperature, wind=wind,
                              precipitation=precipitation):
                HourlyFetcher.values = {
                    "hourly": {
                        "time": ["2026-11-01T20:00"],
                        "temperature_2m": [temperature],
                        "wind_speed_10m": [wind],
                        "precipitation": [precipitation],
                        "weather_code": [0],
                    },
                }
                match = Match("1", "周日001", "英超", "阿森纳", "切尔西",
                              "", "", "2026-11-01", "20:00", "Selling")
                self.assertIsNone(HourlyFetcher().fetch_for_match(match))


class OfflineScriptTests(unittest.TestCase):
    def test_mapping_coverage_defaults_to_local_snapshots(self):
        record = _snapshot_record()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(mapping_coverage, "SportteryFetcher",
                                   side_effect=AssertionError("network not allowed")):
                with mock.patch.object(mapping_coverage, "load_records",
                                       return_value=[record, record]):
                    matches = mapping_coverage.fetch_matches(network=False,
                                                             snapshot_dir=tmp)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].home_team, "主队")

    def test_quality_report_alias_counts_ignore_normalized_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            _aliases(tmp)
            report = data_quality.audit(tmp)
            self.assertEqual(report["aliases"]["static_team_entries"], 2)
            self.assertEqual(report["aliases"]["static_aliases"], 2)
            self.assertEqual(report["aliases"]["normalized_alias_collision_groups"], 0)

    def test_quality_report_exit_thresholds_and_result_cross_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _aliases(root)
            _write_source(root, [_source_match()])
            path = _write_snapshot(root, [_snapshot_record()])
            report_path = root / "report.json"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = data_quality.main(["--root", str(root),
                                          "--json", str(report_path),
                                          "--fail-on", "errors"])
            self.assertEqual(code, 0)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertTrue(report["ok"])
            self.assertEqual(report["result_cross_check"]["matched"], 1)
            self.assertEqual(report["result_cross_check"].get("result_conflicts", 0), 0)

            bad = _snapshot_record(score="0:1")
            _write_snapshot(root, [bad])
            with contextlib.redirect_stdout(output):
                self.assertEqual(data_quality.main(["--root", str(root),
                                                    "--fail-on", "none"]), 0)
                self.assertEqual(data_quality.main(["--root", str(root),
                                                    "--fail-on", "errors"]), 1)
            report = data_quality.audit(root)
            self.assertEqual(report["snapshots"]["invalid_result_records"], 1)
            self.assertFalse(report["ok"])

            no_odds = _snapshot_record()
            no_odds.pop("jc_odds")
            _write_snapshot(root, [no_odds])
            with contextlib.redirect_stdout(output):
                self.assertEqual(data_quality.main(["--root", str(root),
                                                    "--fail-on", "errors"]), 0)
                self.assertEqual(data_quality.main(["--root", str(root),
                                                    "--fail-on", "warnings"]), 1)

    def test_atomic_json_write_leaves_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "value.json"
            atomic_write_json(path, {"ok": True})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual([item.name for item in path.parent.iterdir()], [path.name])


if __name__ == "__main__":
    unittest.main()
