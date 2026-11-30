"""按北京比赛日输出独立泊松—贝叶斯比分与概率参考，不联网、不参与投注。"""
import argparse
import json
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from football_analyzer.analyzers.poisson_bayes import PoissonBayesConfig, PoissonBayesModel
from football_analyzer.offline_data import load_offline_matches

CHINA_TZ = timezone(timedelta(hours=8))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="独立泊松—贝叶斯参考（UTC+8 比赛日）")
    parser.add_argument("--date", required=True, help="北京比赛日，格式 YYYY-MM-DD")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--half-life-days", type=float, default=180.0)
    parser.add_argument("--team-prior-strength", type=float, default=8.0)
    parser.add_argument("--min-league-matches", type=int, default=20)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        match_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    except ValueError:
        parser.error("--date 必须为 YYYY-MM-DD")
    try:
        model_config = PoissonBayesConfig(
            half_life_days=args.half_life_days,
            team_prior_strength=args.team_prior_strength,
            min_league_matches=args.min_league_matches,
        )
    except ValueError as error:
        parser.error(str(error))
    cutoff = datetime.combine(match_date, time.min, CHINA_TZ).astimezone(timezone.utc)
    dataset = load_offline_matches(args.root.resolve())
    model = PoissonBayesModel(model_config).fit(dataset.matches, cutoff)
    targets = [match for match in dataset.matches
               if match.kickoff.astimezone(CHINA_TZ).date() == match_date]
    references = []
    for match in targets:
        reference = model.predict(match)
        references.append({
            "match_id": reference.match_id,
            "competition": reference.competition,
            "kickoff": reference.kickoff.isoformat(),
            "home_team": reference.home_team,
            "away_team": reference.away_team,
            "status": reference.status,
            "reason": reference.reason,
            "home_lambda": reference.home_lambda,
            "away_lambda": reference.away_lambda,
            "probabilities": dict(reference.probabilities),
            "score_picks": [{"label": item.label, "probability": item.probability}
                            for item in reference.score_picks],
            "league_matches": reference.league_matches,
            "home_matches": reference.home_matches,
            "away_matches": reference.away_matches,
        })
    result = {
        "match_date": match_date.isoformat(),
        "timezone": "UTC+8",
        "as_of": cutoff.isoformat(),
        "reference_only": True,
        "integrated_into_recommendation": False,
        "dataset": dict(dataset.stats),
        "matches": references,
        "score_note": "比分最多展示概率最高 12 项；其他桶为任一队进球数大于 10 的合并概率，未进入前 12 时不展示。",
        "note": "概率为模型估计，不是历史命中率；不占资金、不参与串关、不影响现有推荐。",
    }
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
