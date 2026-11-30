"""P0 黄金基线：固定 fixture 离线跑一轮，输出规范化 JSON，并与基线逐项比对。

生成基线：
    python scripts/golden_baseline.py --out tests/golden/baseline_round.json

改前/改后比对：
    python scripts/golden_baseline.py --compare tests/golden/baseline_round.json

只做分析 + 策略 + 比分/混合过关参考，不联网、不需要 Key；基线数值全部由程序生成。
"""
import argparse
import contextlib
import hashlib
import io
import json
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from football_analyzer.config import ANALYSIS_WEIGHTS_PROFILE
from football_analyzer.analyzers.match_analyzer import MatchAnalyzer
from football_analyzer.analyzers.strategy import StrategyGenerator
from football_analyzer.fixture_mode import (
    apply_offline_mode, load_round_fixture,
)

DEFAULT_FIXTURE = PROJECT / "tests" / "fixtures" / "round_2026-11-05"
TOLERANCE = 1e-9


def _fixture_hash(fixture_dir: Path) -> str:
    payload = (fixture_dir / "round.json").read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(payload).hexdigest()


def _num(value):
    return round(float(value), 12)


def build_current(fixture_dir: Path, budget: float = 100.0) -> dict:
    matches, _ = load_round_fixture(fixture_dir)
    analyzer = MatchAnalyzer()
    apply_offline_mode(analyzer)
    with contextlib.redirect_stdout(io.StringIO()):
        analyzed = analyzer.analyze_all_matches(matches, prior_map={})
        strategy = StrategyGenerator(total_budget=budget).generate_strategy(analyzed)

    match_rows = []
    for match in analyzed:
        details = match.analysis_details or {}
        match_rows.append({
            "match_id": match.match_id,
            "match_date": match.match_date,
            "match_num": match.match_num,
            "league": match.league,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "analysis_score": _num(match.analysis_score),
            "confidence": _num(match.confidence),
            "recommendation": match.recommendation,
            "pick_type": details.get("pick_type"),
            "pick_odds": _num(details.get("pick_odds") or 0),
            "scores": {key: _num(value) for key, value in (details.get("scores") or {}).items()},
            "directions": {
                group: {key: _num(value) for key, value in values.items()}
                for group, values in (details.get("directions") or {}).items()
                if isinstance(values, dict)
            },
        })

    ticket_rows = []
    for ticket in strategy.tickets:
        ticket_rows.append({
            "ticket_id": ticket.ticket_id,
            "name": ticket.name,
            "reference": bool(ticket.reference),
            "investment": _num(ticket.investment),
            "total_odds": _num(ticket.total_odds),
            "win_probability": _num(ticket.win_probability),
            "expected_return": _num(ticket.expected_return),
            "legs": [
                {
                    "match_id": leg.match.match_id,
                    "match_num": leg.match.match_num,
                    "pick": leg.pick,
                    "pick_desc": leg.pick_desc,
                    "odds": _num(leg.odds),
                    "odds_type": leg.odds_type,
                    "probability": _num(leg.probability),
                    "confidence": _num(leg.confidence),
                }
                for leg in ticket.legs
            ],
        })

    score_rows = []
    for pick in strategy.score_picks:
        score_rows.append({
            "match_id": pick.match_id,
            "match_num": pick.match_num,
            "match_date": pick.match_date,
            "status": pick.status,
            "missing_reason": pick.missing_reason,
            "option_count": pick.option_count,
            "expected_count": pick.expected_count,
            "options": [
                {
                    "rank": option.rank,
                    "label": option.label,
                    "odds": _num(option.odds),
                    "probability": _num(option.probability),
                }
                for option in pick.options
            ],
        })

    mixed = strategy.mixed_parlay
    mixed_row = None if mixed is None else {
        "status": mixed.status,
        "total_odds": _num(mixed.total_odds),
        "win_probability": _num(mixed.win_probability),
        "nominal_return": _num(mixed.nominal_return),
        "max_legs_by_rule": mixed.max_legs_by_rule,
        "note": mixed.note,
        "legs": [
            {
                "match_id": leg.match.match_id,
                "match_num": leg.match.match_num,
                "market": leg.market,
                "market_label": leg.market_label,
                "pick": leg.pick,
                "pick_desc": leg.pick_desc,
                "odds": _num(leg.odds),
                "probability": _num(leg.probability),
            }
            for leg in mixed.legs
        ],
    }

    try:
        fixture_name = fixture_dir.resolve().relative_to(PROJECT.resolve()).as_posix()
    except ValueError:
        fixture_name = str(fixture_dir.resolve())
    return {
        "meta": {
            "fixture": fixture_name,
            "fixture_sha256": _fixture_hash(fixture_dir),
            "weight_profile": ANALYSIS_WEIGHTS_PROFILE,
            "budget": budget,
        },
        "matches": match_rows,
        "tickets": ticket_rows,
        "score_picks": score_rows,
        "mixed_parlay": mixed_row,
    }


class Differ:
    def __init__(self):
        self.failures = []
        self.checks = 0

    def exact(self, path, expected, actual):
        self.checks += 1
        if expected != actual:
            self.failures.append(f"{path}: 期望 {expected!r}，实际 {actual!r}")

    def close(self, path, expected, actual):
        self.checks += 1
        try:
            if abs(float(expected) - float(actual)) > TOLERANCE:
                self.failures.append(
                    f"{path}: 期望 {expected!r}，实际 {actual!r}，差 {abs(expected - actual):.3e}")
        except (TypeError, ValueError):
            self.failures.append(f"{path}: 非数值对比失败 期望 {expected!r} 实际 {actual!r}")


def _key(row, primary="match_id"):
    return row.get(primary) or f"{row.get('match_date')}|{row.get('match_num')}"


def _diff_rows(diff: Differ, prefix: str, expected, actual, numeric_keys, exact_keys,
               key_func=_key):
    expected_map = {key_func(row): row for row in expected}
    actual_map = {key_func(row): row for row in actual}
    diff.exact(f"{prefix}.count", len(expected), len(actual))
    for key in sorted(set(expected_map) | set(actual_map)):
        if key not in expected_map:
            diff.failures.append(f"{prefix}[{key}]: 新出现")
            continue
        if key not in actual_map:
            diff.failures.append(f"{prefix}[{key}]: 缺失")
            continue
        exp, act = expected_map[key], actual_map[key]
        for field in exact_keys:
            diff.exact(f"{prefix}[{key}].{field}", exp.get(field), act.get(field))
        for field in numeric_keys:
            if field in exp or field in act:
                diff.close(f"{prefix}[{key}].{field}", exp.get(field), act.get(field))
        for group in ("scores", "directions"):
            if group not in exp and group not in act:
                continue
            exp_group = exp.get(group) or {}
            act_group = act.get(group) or {}
            diff.exact(f"{prefix}[{key}].{group}.keys", sorted(exp_group), sorted(act_group))
            for name in sorted(set(exp_group) & set(act_group)):
                if isinstance(exp_group[name], dict):
                    for sub in sorted(set(exp_group[name]) | set(act_group[name])):
                        diff.close(
                            f"{prefix}[{key}].{group}.{name}.{sub}",
                            exp_group[name].get(sub), act_group[name].get(sub))
                else:
                    diff.close(f"{prefix}[{key}].{group}.{name}",
                               exp_group[name], act_group[name])


def compare(expected: dict, actual: dict) -> Differ:
    diff = Differ()
    diff.exact("meta.fixture_sha256", expected["meta"].get("fixture_sha256"),
               actual["meta"].get("fixture_sha256"))
    _diff_rows(diff, "matches", expected["matches"], actual["matches"],
               exact_keys=("recommendation", "pick_type"),
               numeric_keys=("analysis_score", "confidence", "pick_odds"))
    exp_tickets = {int(row["ticket_id"]): row for row in expected["tickets"]}
    act_tickets = {int(row["ticket_id"]): row for row in actual["tickets"]}
    diff.exact("tickets.count", len(exp_tickets), len(act_tickets))
    for ticket_id in sorted(set(exp_tickets) | set(act_tickets)):
        if ticket_id not in exp_tickets or ticket_id not in act_tickets:
            diff.failures.append(f"tickets[{ticket_id}]: 缺失或新出现")
            continue
        exp, act = exp_tickets[ticket_id], act_tickets[ticket_id]
        for field in ("name", "reference"):
            diff.exact(f"tickets[{ticket_id}].{field}", exp.get(field), act.get(field))
        for field in ("investment", "total_odds", "win_probability", "expected_return"):
            diff.close(f"tickets[{ticket_id}].{field}", exp.get(field), act.get(field))
        exp_legs, act_legs = exp.get("legs") or [], act.get("legs") or []
        diff.exact(f"tickets[{ticket_id}].legs.count", len(exp_legs), len(act_legs))
        for index, (exp_leg, act_leg) in enumerate(zip(exp_legs, act_legs)):
            for field in ("match_id", "match_num", "pick", "pick_desc", "odds_type"):
                diff.exact(f"tickets[{ticket_id}].legs[{index}].{field}",
                           exp_leg.get(field), act_leg.get(field))
            for field in ("odds", "probability", "confidence"):
                diff.close(f"tickets[{ticket_id}].legs[{index}].{field}",
                           exp_leg.get(field), act_leg.get(field))

    expected_map = {_key(row): row for row in expected["score_picks"]}
    actual_map = {_key(row): row for row in actual["score_picks"]}
    diff.exact("score_picks.count", len(expected["score_picks"]), len(actual["score_picks"]))
    for key in sorted(set(expected_map) | set(actual_map)):
        if key not in expected_map:
            diff.failures.append(f"score_picks[{key}]: 新出现")
            continue
        if key not in actual_map:
            diff.failures.append(f"score_picks[{key}]: 缺失")
            continue
        exp, act = expected_map[key], actual_map[key]
        for field in ("status", "missing_reason", "option_count", "expected_count"):
            diff.exact(f"score_picks[{key}].{field}", exp.get(field), act.get(field))
        diff.exact(f"score_picks[{key}].options.count",
                   len(exp.get("options") or []), len(act.get("options") or []))
        for index, (exp_opt, act_opt) in enumerate(
                zip(exp.get("options") or [], act.get("options") or [])):
            for field in ("rank", "label"):
                diff.exact(f"score_picks[{key}].options[{index}].{field}",
                           exp_opt.get(field), act_opt.get(field))
            for field in ("odds", "probability"):
                diff.close(f"score_picks[{key}].options[{index}].{field}",
                           exp_opt.get(field), act_opt.get(field))
    exp_mixed = expected.get("mixed_parlay")
    act_mixed = actual.get("mixed_parlay")
    diff.exact("mixed_parlay.present", exp_mixed is not None, act_mixed is not None)
    if exp_mixed is not None and act_mixed is not None:
        for field in ("status", "max_legs_by_rule", "note"):
            diff.exact(f"mixed_parlay.{field}", exp_mixed.get(field), act_mixed.get(field))
        for field in ("total_odds", "win_probability", "nominal_return"):
            diff.close(f"mixed_parlay.{field}", exp_mixed.get(field), act_mixed.get(field))
        exp_legs, act_legs = exp_mixed.get("legs") or [], act_mixed.get("legs") or []
        diff.exact("mixed_parlay.legs.count", len(exp_legs), len(act_legs))
        for index, (exp_leg, act_leg) in enumerate(zip(exp_legs, act_legs)):
            for field in ("match_id", "match_num", "market", "market_label", "pick", "pick_desc"):
                diff.exact(f"mixed_parlay.legs[{index}].{field}",
                           exp_leg.get(field), act_leg.get(field))
            for field in ("odds", "probability"):
                diff.close(f"mixed_parlay.legs[{index}].{field}",
                           exp_leg.get(field), act_leg.get(field))
    return diff


def main(argv=None):
    parser = argparse.ArgumentParser(description="P0 黄金基线生成/比对")
    parser.add_argument("--fixture-dir", default=str(DEFAULT_FIXTURE))
    parser.add_argument("--out", help="写入基线 JSON 的路径")
    parser.add_argument("--compare", help="与已有基线 JSON 逐项比对")
    parser.add_argument("--budget", type=float, default=100.0)
    args = parser.parse_args(argv)

    fixture_dir = Path(args.fixture_dir)
    if not fixture_dir.is_absolute():
        fixture_dir = PROJECT / fixture_dir
    current = build_current(fixture_dir, budget=args.budget)

    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = PROJECT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        print(f"[OK] 基线已写入 {out_path}")

    if args.compare:
        compare_path = Path(args.compare)
        if not compare_path.is_absolute():
            compare_path = PROJECT / compare_path
        expected = json.loads(compare_path.read_text(encoding="utf-8"))
        diff = compare(expected, current)
        if diff.failures:
            print(f"[FAIL] {len(diff.failures)} 项不一致 / 共 {diff.checks} 项检查")
            for line in diff.failures[:40]:
                print("  - " + line)
            if len(diff.failures) > 40:
                print(f"  ... 其余 {len(diff.failures) - 40} 项省略")
            return 1
        print(f"[PASS] 全部 {diff.checks} 项检查一致（数值容差 {TOLERANCE}）")

    if not args.out and not args.compare:
        print(json.dumps(current, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
