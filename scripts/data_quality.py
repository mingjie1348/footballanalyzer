#!/usr/bin/env python3
"""只读离线数据质量审计；不联网、不消耗额度、不修改源缓存。"""
import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from football_analyzer.config import (  # noqa: E402
    REAL_STATS_LEARNED_ALIAS_FILE, REAL_STATS_TEAM_ALIAS_FILE,
)
from football_analyzer.data_fetchers.team_mapping import TeamMapper, normalize_name  # noqa: E402
from football_analyzer.infra.storage import atomic_write_json  # noqa: E402
from football_analyzer.offline_data import (  # noqa: E402
    CHINA_TZ, load_offline_matches, load_snapshot_odds,
)
from football_analyzer.scoring import outcome_for  # noqa: E402
from football_analyzer.snapshots import load_records, result_of  # noqa: E402


def _fixture_key(record):
    fixture_id = str(record.get("fixture_id") or "").strip()
    match_id = str(record.get("match_id") or "").strip()
    if fixture_id:
        return "fixture_id:" + fixture_id
    if match_id:
        return "match:" + match_id
    return "fixture:" + "|".join(str(record.get(key) or "") for key in
                                 ("match_date", "match_num", "league",
                                  "home_team", "away_team"))


def _read_json(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _alias_report(mapper, learned_payload):
    alias_groups = defaultdict(set)
    team_count = alias_count = 0
    for league, teams in mapper.teams.items():
        for team, entry in teams.items():
            if team.startswith("__norm__"):
                continue
            aliases = entry.get("aliases", []) if isinstance(entry, dict) else []
            team_count += 1
            for alias in aliases:
                normalized = normalize_name(str(alias))
                if not normalized:
                    continue
                alias_count += 1
                alias_groups[(league, normalized)].add(team)
    collisions = {key: sorted(value) for key, value in alias_groups.items()
                  if len(value) > 1}
    learned_teams = learned_payload.get("teams")
    evidence = learned_payload.get("evidence")
    return {
        "league_indexes": len(mapper.leagues),
        "static_team_entries": team_count,
        "static_aliases": alias_count,
        "normalized_alias_collision_groups": len(collisions),
        "collision_samples": [
            {"league": league, "normalized": normalized, "teams": teams}
            for (league, normalized), teams in sorted(collisions.items())[:20]
        ],
        "learned_team_entries": sum(len(teams) for teams in learned_teams.values())
        if isinstance(learned_teams, dict) else 0,
        "learned_evidence_entries": len(evidence) if isinstance(evidence, dict) else 0,
    }


def _source_team_id(mapper, league, team_cn, competition, matches):
    alias = mapper.resolve(league, team_cn)
    if not alias:
        return None
    targets = {normalize_name(value) for value in alias.get("aliases", [])} - {""}
    candidates = set()
    for match in matches:
        if match.competition != competition:
            continue
        if normalize_name(match.home_team) in targets:
            candidates.add(match.home_team_id)
        if normalize_name(match.away_team) in targets:
            candidates.add(match.away_team_id)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _cross_check_results(groups, source_matches, mapper):
    stats = Counter()
    for records in groups.values():
        valid = [result_of(record) for record in records]
        valid = [item for item in valid if item[0]]
        if not valid:
            continue
        if len(set(valid)) > 1:
            stats["internal_result_conflicts"] += 1
        record = next(item for item in records if result_of(item)[0])
        league = str(record.get("league") or "")
        meta = mapper.league_meta(league)
        competition = str((meta or {}).get("football_data") or "")
        if not competition:
            stats["no_league"] += 1
            continue
        home_id = _source_team_id(mapper, league, str(record.get("home_team") or ""),
                                 competition, source_matches)
        away_id = _source_team_id(mapper, league, str(record.get("away_team") or ""),
                                 competition, source_matches)
        if not home_id or not away_id:
            stats["team_unresolved"] += 1
            continue
        date = str(record.get("match_date") or "")
        candidates = [match for match in source_matches
                      if match.competition == competition and
                      match.kickoff.astimezone(CHINA_TZ).date().isoformat() == date and
                      match.home_team_id == home_id and match.away_team_id == away_id]
        if not candidates:
            stats["fixture_not_found"] += 1
            continue
        if len(candidates) > 1:
            stats["ambiguous_fixture"] += 1
            continue
        source = candidates[0]
        if not source.completed:
            stats["source_not_finished"] += 1
            continue
        expected = (outcome_for(source.home_goals, source.away_goals),
                    f"{source.home_goals}:{source.away_goals}")
        stats["matched"] += 1
        if valid[0] != expected:
            stats["result_conflicts"] += 1
    return dict(stats)


def audit(root: Path) -> dict:
    root = Path(root)
    mapper = TeamMapper(str(root / REAL_STATS_TEAM_ALIAS_FILE),
                        str(root / REAL_STATS_LEARNED_ALIAS_FILE))
    source = load_offline_matches(root)
    snapshots = load_snapshot_odds(root, source.matches, mapper)
    records = load_records(str(root / "snapshots"))
    groups = defaultdict(list)
    invalid_results = 0
    filled_records = 0
    for record in records:
        groups[_fixture_key(record)].append(record)
        if record.get("result") or record.get("score"):
            filled_records += 1
            if result_of(record)[0] is None:
                invalid_results += 1

    completed_by_competition = Counter(
        match.competition for match in source.matches if match.completed)
    learned_payload = _read_json(root / REAL_STATS_LEARNED_ALIAS_FILE)
    report = {
        "mode": "offline_read_only",
        "source_cache": {
            **dict(source.stats),
            "completed_by_competition": dict(sorted(completed_by_competition.items())),
        },
        "snapshots": {
            **dict(snapshots.stats),
            "raw_records": len(records),
            "unique_fixtures": len(groups),
            "schema_versions": dict(sorted(Counter(
                str(record.get("schema_version")) for record in records
            ).items())),
            "filled_records": filled_records,
            "invalid_result_records": invalid_results,
        },
        "result_cross_check": _cross_check_results(groups, source.matches, mapper),
        "aliases": _alias_report(mapper, learned_payload),
        "issues": [],
        "ok": True,
    }

    issues = {}

    def add(code, severity, count):
        if count:
            issues[code] = {"code": code, "severity": severity, "count": int(count)}

    for code in ("invalid_files", "invalid_records", "identity_conflicts", "score_conflicts"):
        add("source_" + code, "error", source.stats.get(code, 0))
    add("snapshot_invalid_lines", "error", snapshots.stats.get("invalid_lines", 0))
    add("snapshot_identity_conflicts", "error", snapshots.stats.get("identity_conflicts", 0))
    add("snapshot_invalid_results", "error", invalid_results)
    add("snapshot_internal_result_conflicts", "error",
        report["result_cross_check"].get("internal_result_conflicts", 0))
    add("source_result_conflicts", "error",
        report["result_cross_check"].get("result_conflicts", 0))
    for code in ("no_odds", "no_league", "no_team_alias", "team_not_found",
                 "ambiguous_team", "fixture_not_found", "ambiguous_fixture",
                 "invalid_run_time", "post_kickoff_snapshot"):
        add("snapshot_" + code, "warning", snapshots.stats.get(code, 0))
    for code in ("no_league", "team_unresolved", "fixture_not_found", "ambiguous_fixture"):
        add("result_cross_check_" + code, "warning",
            report["result_cross_check"].get(code, 0))
    report["issues"] = list(issues.values())
    report["ok"] = not any(item["severity"] == "error" for item in issues.values())
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="只读离线足球数据质量审计")
    parser.add_argument("--root", default=str(PROJECT_ROOT), help="项目根目录")
    parser.add_argument("--json", help="将完整报告写入 JSON 文件")
    parser.add_argument("--fail-on", choices=("none", "errors", "warnings"), default="errors",
                        help="退出码门槛：默认存在 error 时返回 1")
    args = parser.parse_args(argv)
    report = audit(Path(args.root))
    if args.json:
        atomic_write_json(args.json, report, indent=2)
    print(f"源缓存：{report['source_cache']['unique_matches']} 场唯一比赛，"
          f"{report['source_cache']['completed_matches']} 场完赛，"
          f"改期 {report['source_cache']['schedule_changes']} 场，"
          f"身份冲突 {report['source_cache']['identity_conflicts']} 场")
    print(f"快照：{report['snapshots']['raw_records']} 条记录，"
          f"{report['snapshots']['unique_fixtures']} 个唯一场次，"
          f"有效开赛前赔率 {report['snapshots']['matched']} 场")
    print(f"赛果交叉核对：匹配 {report['result_cross_check'].get('matched', 0)} 场，"
          f"冲突 {report['result_cross_check'].get('result_conflicts', 0)} 场，"
          f"非法赛果记录 {report['snapshots']['invalid_result_records']} 条")
    for issue in report["issues"]:
        print(f"[{issue['severity'].upper()}] {issue['code']}: {issue['count']}")
    if args.fail_on == "errors" and not report["ok"]:
        return 1
    if args.fail_on == "warnings" and report["issues"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
