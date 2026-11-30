"""离线足球缓存与赛前快照的严格解析，不联网、不做模糊队名猜测。"""
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from .analyzers.poisson_bayes import HistoricalMatch
from .data_fetchers.team_mapping import TeamMapper, normalize_name
from .results import parse_score
from .scoring import goal_count

CHINA_TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class OfflineDataset:
    matches: Tuple[HistoricalMatch, ...]
    stats: Mapping[str, int]


@dataclass(frozen=True)
class SnapshotOdds:
    run_time: datetime
    odds: Mapping[str, float]


@dataclass(frozen=True)
class SnapshotDataset:
    odds_by_match: Mapping[str, SnapshotOdds]
    stats: Mapping[str, int]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _kickoff(value) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return _utc(parsed)


def _local_time(value) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CHINA_TZ)
    return parsed.astimezone(timezone.utc)


def _positive_id(value) -> str:
    number = goal_count(value)
    return str(number) if number is not None and number > 0 else ""


def _bookmaker_odds(value) -> Optional[Dict[str, float]]:
    if not isinstance(value, dict):
        return None
    result = {}
    for key, source_key in (("h", "homeWin"), ("d", "draw"), ("a", "awayWin")):
        try:
            price = float(value[source_key])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(price) or price <= 1.0:
            return None
        result[key] = price
    return result


def _parse_source_match(item: Dict) -> Tuple[Optional[HistoricalMatch], str]:
    if not isinstance(item, dict):
        return None, ""
    competition_data = item.get("competition")
    home_data = item.get("homeTeam")
    away_data = item.get("awayTeam")
    if not all(isinstance(value, dict) for value in
               (competition_data, home_data, away_data)):
        return None, str(item.get("lastUpdated") or "")
    competition = str(competition_data.get("code") or "").strip()
    match_id = _positive_id(item.get("id"))
    kickoff = _kickoff(item.get("utcDate"))
    home_id = _positive_id(home_data.get("id"))
    away_id = _positive_id(away_data.get("id"))
    if not competition or not match_id or kickoff is None or not home_id or not away_id:
        return None, str(item.get("lastUpdated") or "")
    home_team = str(home_data.get("name") or home_data.get("shortName") or "")
    away_team = str(away_data.get("name") or away_data.get("shortName") or "")
    parsed_score = parse_score(item.get("score"))
    home_goals = away_goals = None
    if str(item.get("status") or "").upper() == "FINISHED":
        if parsed_score is None:
            return None, str(item.get("lastUpdated") or "")
        home_text, away_text = parsed_score[1].split(":")
        home_goals, away_goals = int(home_text), int(away_text)
    match = HistoricalMatch(
        match_id=match_id, competition=competition, kickoff=kickoff,
        home_team_id=home_id, away_team_id=away_id,
        home_team=home_team, away_team=away_team,
        home_goals=home_goals, away_goals=away_goals,
        odds=_bookmaker_odds(item.get("odds")),
    )
    return match, str(item.get("lastUpdated") or "")


def _source_paths(root: Path) -> Iterable[Path]:
    result_root = root / "cache" / "results" / "football_data"
    if result_root.exists():
        yield from sorted(result_root.rglob("*.json"))
    stats_root = root / "cache" / "real_stats" / "football_data"
    for name in ("fixtures", "team_matches"):
        directory = stats_root / name
        if directory.exists():
            yield from sorted(directory.rglob("*.json"))


def load_offline_matches(root: Path) -> OfflineDataset:
    root = Path(root)
    selected: Dict[str, Tuple[HistoricalMatch, str]] = {}
    conflicted = set()
    seen = set()
    schedule_changed = set()
    stats = {"files": 0, "records": 0, "invalid_files": 0, "invalid_records": 0,
             "duplicates": 0, "conflicts": 0, "identity_conflicts": 0,
             "score_conflicts": 0, "schedule_changes": 0}
    for path in _source_paths(root):
        stats["files"] += 1
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stats["invalid_files"] += 1
            continue
        if isinstance(payload, dict):
            records = payload.get("matches")
        elif isinstance(payload, list):
            records = payload
        else:
            records = None
        if not isinstance(records, list):
            stats["invalid_files"] += 1
            continue
        for item in records:
            stats["records"] += 1
            match, updated = _parse_source_match(item)
            if match is None:
                stats["invalid_records"] += 1
                continue
            if match.match_id in seen:
                stats["duplicates"] += 1
            seen.add(match.match_id)
            if match.match_id in conflicted:
                continue
            previous = selected.get(match.match_id)
            if previous is None:
                selected[match.match_id] = (match, updated)
                continue
            old_match, old_updated = previous
            identity = (old_match.competition, old_match.home_team_id,
                        old_match.away_team_id)
            new_identity = (match.competition, match.home_team_id,
                            match.away_team_id)
            if identity != new_identity:
                stats["conflicts"] += 1
                stats["identity_conflicts"] += 1
                conflicted.add(match.match_id)
                schedule_changed.discard(match.match_id)
                selected.pop(match.match_id, None)
                continue
            if old_match.kickoff != match.kickoff:
                schedule_changed.add(match.match_id)
            if (old_match.completed and match.completed and
                    (old_match.home_goals, old_match.away_goals) !=
                    (match.home_goals, match.away_goals)):
                stats["conflicts"] += 1
                stats["score_conflicts"] += 1
                conflicted.add(match.match_id)
                schedule_changed.discard(match.match_id)
                selected.pop(match.match_id, None)
                continue
            if (match.completed, updated) >= (old_match.completed, old_updated):
                selected[match.match_id] = (match, updated)

    matches = tuple(sorted((item[0] for item in selected.values()),
                           key=lambda item: (item.kickoff, item.match_id)))
    stats["unique_matches"] = len(matches)
    stats["completed_matches"] = sum(match.completed for match in matches)
    stats["schedule_changes"] = len(schedule_changed)
    return OfflineDataset(matches, stats)


def _valid_snapshot_odds(value) -> Optional[Dict[str, float]]:
    if not isinstance(value, dict):
        return None
    result = {}
    for key in ("h", "d", "a"):
        try:
            price = float(value[key])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(price) or price <= 1.0:
            return None
        result[key] = price
    return result


def _snapshot_key(record: Mapping) -> str:
    fixture_id = str(record.get("fixture_id") or "").strip()
    if fixture_id:
        return "fixture_id:" + fixture_id
    match_id = str(record.get("match_id") or "").strip()
    if match_id:
        return "match:" + match_id
    fixture = "|".join(str(record.get(key) or "") for key in
                       ("match_date", "match_num", "league", "home_team", "away_team"))
    if fixture.strip("|"):
        return "fixture:" + fixture
    return "record:" + str(record.get("record_id") or "")


def _team_index(matches: Iterable[HistoricalMatch]
                ) -> Dict[str, Dict[str, set]]:
    index: Dict[str, Dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for match in matches:
        index[match.competition][match.home_team_id].add(normalize_name(match.home_team))
        index[match.competition][match.away_team_id].add(normalize_name(match.away_team))
    return index


def _resolve_source_team(mapper: TeamMapper, league: str, team_cn: str,
                         competition: str, index: Mapping[str, Mapping[str, set]]
                         ) -> Tuple[Optional[str], str]:
    alias = mapper.resolve(league, team_cn)
    if not alias:
        return None, "no_team_alias"
    targets = {normalize_name(value) for value in alias.get("aliases", [])} - {""}
    candidates = {team_id for team_id, names in index.get(competition, {}).items()
                  if names & targets}
    if not candidates:
        return None, "team_not_found"
    if len(candidates) > 1:
        return None, "ambiguous_team"
    return next(iter(candidates)), ""


def load_snapshot_odds(root: Path, source_matches: Iterable[HistoricalMatch],
                       mapper: Optional[TeamMapper] = None) -> SnapshotDataset:
    root = Path(root)
    mapper = mapper or TeamMapper()
    matches = tuple(source_matches)
    index = _team_index(matches)
    fixtures: Dict[Tuple[str, str, str, str], List[HistoricalMatch]] = defaultdict(list)
    for match in matches:
        date = match.kickoff.astimezone(CHINA_TZ).date().isoformat()
        fixtures[(match.competition, date, match.home_team_id,
                  match.away_team_id)].append(match)

    stats = {"files": 0, "records": 0, "invalid_lines": 0, "duplicates": 0,
             "identity_conflicts": 0, "no_odds": 0, "no_league": 0,
             "no_team_alias": 0, "team_not_found": 0, "ambiguous_team": 0,
             "fixture_not_found": 0, "ambiguous_fixture": 0, "invalid_run_time": 0,
             "post_kickoff_snapshot": 0, "matched": 0}
    grouped: Dict[str, List[Tuple[datetime, Mapping]]] = defaultdict(list)
    for path in sorted((root / "snapshots").glob("*.jsonl")):
        stats["files"] += 1
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            stats["invalid_lines"] += 1
            continue
        for line in lines:
            if not line.strip():
                continue
            stats["records"] += 1
            try:
                record = json.loads(line)
            except ValueError:
                stats["invalid_lines"] += 1
                continue
            if not isinstance(record, dict):
                stats["invalid_lines"] += 1
                continue
            run_time = _local_time(record.get("run_time"))
            if run_time is None:
                stats["invalid_run_time"] += 1
                continue
            grouped[_snapshot_key(record)].append((run_time, record))

    chosen: Dict[str, SnapshotOdds] = {}
    for records in grouped.values():
        if len(records) > 1:
            stats["duplicates"] += len(records) - 1
        identities = {
            tuple(str(record.get(key) or "") for key in
                  ("match_date", "match_num", "league", "home_team", "away_team"))
            for _, record in records
        }
        if len(identities) > 1:
            stats["identity_conflicts"] += 1
            continue
        usable = []
        for run_time, record in sorted(records, key=lambda item: item[0]):
            odds = _valid_snapshot_odds(record.get("jc_odds"))
            if odds:
                usable.append((run_time, record, odds))
        if not usable:
            stats["no_odds"] += 1
            continue
        run_time, record, odds = usable[0]
        meta = mapper.league_meta(str(record.get("league") or ""))
        competition = str(meta.get("football_data") or "")
        if not competition:
            stats["no_league"] += 1
            continue
        home_id, reason = _resolve_source_team(
            mapper, str(record.get("league") or ""), str(record.get("home_team") or ""),
            competition, index)
        if reason:
            stats[reason] += 1
            continue
        away_id, reason = _resolve_source_team(
            mapper, str(record.get("league") or ""), str(record.get("away_team") or ""),
            competition, index)
        if reason:
            stats[reason] += 1
            continue
        date = str(record.get("match_date") or "")
        candidates = fixtures.get((competition, date, home_id, away_id), [])
        if not candidates:
            stats["fixture_not_found"] += 1
            continue
        if len(candidates) > 1:
            stats["ambiguous_fixture"] += 1
            continue
        match = candidates[0]
        if run_time >= match.kickoff:
            stats["post_kickoff_snapshot"] += 1
            continue
        previous = chosen.get(match.match_id)
        if previous is None or run_time < previous.run_time:
            chosen[match.match_id] = SnapshotOdds(run_time, odds)

    stats["matched"] = len(chosen)
    stats["unique_records"] = len(grouped)
    return SnapshotDataset(chosen, stats)
