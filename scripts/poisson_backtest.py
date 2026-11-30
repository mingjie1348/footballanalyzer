"""泊松—贝叶斯时间滚动样本外回测；只读本地缓存，不联网。"""
import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from football_analyzer.analyzers.match_analyzer import MatchAnalyzer
from football_analyzer.analyzers.poisson_bayes import (
    HistoricalMatch, PoissonBayesConfig, PoissonBayesModel, PoissonReference,
)
from football_analyzer.offline_data import (
    OfflineDataset, SnapshotDataset, load_offline_matches, load_snapshot_odds,
)

OUTCOMES = ("h", "d", "a")


@dataclass(frozen=True)
class BacktestConfig:
    warmup_days: int = 42
    step_days: int = 7
    window_days: int = 30
    min_paired_sample: int = 200
    min_window_sample: int = 50
    min_windows: int = 3
    min_brier_improvement: float = 0.005
    min_logloss_improvement: float = 0.01
    min_window_improvement_ratio: float = 0.8

    def __post_init__(self):
        thresholds = (self.min_brier_improvement, self.min_logloss_improvement,
                      self.min_window_improvement_ratio)
        if any(not math.isfinite(value) for value in thresholds):
            raise ValueError("backtest thresholds must be finite")
        if self.warmup_days < 0 or self.step_days < 1 or self.window_days < 1:
            raise ValueError("warmup_days cannot be negative; step/window days must be positive")
        if self.min_paired_sample < 1 or self.min_window_sample < 1 or self.min_windows < 1:
            raise ValueError("minimum sample sizes must be positive")
        if not 0 <= self.min_window_improvement_ratio <= 1:
            raise ValueError("window improvement ratio must be between 0 and 1")
        if self.min_brier_improvement < 0 or self.min_logloss_improvement < 0:
            raise ValueError("improvement thresholds cannot be negative")


@dataclass(frozen=True)
class Forecast:
    match: HistoricalMatch
    reference: PoissonReference
    market: Optional[Mapping[str, float]]


def _metrics(rows: Sequence[Forecast], key: str) -> Dict:
    usable = []
    for row in rows:
        probabilities = row.reference.probabilities if key == "model" else row.market
        if not probabilities or row.match.result not in OUTCOMES:
            continue
        values = [float(probabilities[outcome]) for outcome in OUTCOMES]
        if any(not 0.0 < value < 1.0 for value in values) or abs(sum(values) - 1.0) > 1e-6:
            continue
        usable.append((row, probabilities))
    if not usable:
        return {"count": 0}

    brier = logloss = 0.0
    hits = 0
    calibration = [{"count": 0, "predicted_sum": 0.0, "hit_sum": 0}
                   for _ in range(5)]
    for row, probabilities in usable:
        outcome = row.match.result
        brier += sum((probabilities[item] - (1.0 if item == outcome else 0.0)) ** 2
                     for item in OUTCOMES)
        logloss -= math.log(max(probabilities[outcome], 1e-15))
        pick = max(OUTCOMES, key=lambda item: probabilities[item])
        hit = int(pick == outcome)
        hits += hit
        selected = probabilities[pick]
        bucket = calibration[min(4, int(selected * 5))]
        bucket["count"] += 1
        bucket["predicted_sum"] += selected
        bucket["hit_sum"] += hit
    count = len(usable)
    bins = []
    for index, bucket in enumerate(calibration):
        if not bucket["count"]:
            continue
        bins.append({
            "range": [index / 5.0, (index + 1) / 5.0],
            "count": bucket["count"],
            "mean_predicted": bucket["predicted_sum"] / bucket["count"],
            "observed_hit_rate": bucket["hit_sum"] / bucket["count"],
        })
    return {
        "count": count,
        "brier": brier / count,
        "log_loss": logloss / count,
        "accuracy": hits / count,
        "selection_calibration": bins,
    }


def _flat_stake(rows: Sequence[Forecast], key: str, market_odds: Mapping[str, Mapping[str, float]]
                ) -> Dict:
    profit = 0.0
    count = 0
    for row in rows:
        probabilities = row.reference.probabilities if key == "model" else row.market
        odds = market_odds.get(row.match.match_id)
        if not probabilities or not odds or row.match.result not in OUTCOMES:
            continue
        pick = max(OUTCOMES, key=lambda item: probabilities[item])
        profit += float(odds[pick]) - 1.0 if pick == row.match.result else -1.0
        count += 1
    return {
        "count": count,
        "strategy": "每场等额 1 单位投注最高概率选项，不含串关",
        "profit_units": profit,
        "roi": profit / count if count else None,
    }


def _score_metrics(rows: Sequence[Forecast]) -> Dict:
    labels = [row.reference.score_picks for row in rows if row.reference.status == "ok"]
    if not labels:
        return {"count": 0}
    hits = 0
    top5_hits = 0
    for row in rows:
        if row.reference.status != "ok":
            continue
        actual = f"{row.match.home_goals}:{row.match.away_goals}"
        top = [item.label for item in row.reference.score_picks]
        hits += int(bool(top) and top[0] == actual)
        top5_hits += int(actual in top[:5])
    count = len(labels)
    return {"count": count, "top_score_hit_rate": hits / count,
            "top5_score_coverage": top5_hits / count}


def _paired_comparison(rows: Sequence[Forecast], market_odds: Mapping[str, Mapping[str, float]]
                       ) -> Dict:
    paired = [row for row in rows if row.market]
    model = _metrics(paired, "model")
    market = _metrics(paired, "market")
    return {
        "count": len(paired),
        "model": model,
        "market_odds_baseline": market,
        "delta_model_minus_market": {
            "brier": model["brier"] - market["brier"] if model["count"] and market["count"] else None,
            "log_loss": (model["log_loss"] - market["log_loss"]
                         if model["count"] and market["count"] else None),
            "accuracy": (model["accuracy"] - market["accuracy"]
                         if model["count"] and market["count"] else None),
        },
        "model_flat_stake": _flat_stake(paired, "model", market_odds),
        "market_flat_stake": _flat_stake(paired, "market", market_odds),
    }


def _window_comparisons(rows: Sequence[Forecast], config: BacktestConfig,
                        market_odds: Mapping[str, Mapping[str, float]]) -> List[Dict]:
    paired = sorted((row for row in rows if row.market), key=lambda row: row.match.kickoff)
    if not paired:
        return []
    start = paired[0].match.kickoff
    last = paired[-1].match.kickoff
    windows = []
    while start <= last:
        end = start + timedelta(days=config.window_days)
        current = [row for row in paired if start <= row.match.kickoff < end]
        if len(current) >= config.min_window_sample:
            comparison = _paired_comparison(current, market_odds)
            delta = comparison["delta_model_minus_market"]
            improved = (delta["brier"] is not None and delta["log_loss"] is not None
                        and delta["brier"] <= -config.min_brier_improvement
                        and delta["log_loss"] <= -config.min_logloss_improvement)
            comparison.update({
                "start": start.isoformat(), "end": end.isoformat(),
                "eligible": True, "improved": improved,
            })
            windows.append(comparison)
        start = end
    return windows


def run_backtest(dataset: OfflineDataset, snapshots: SnapshotDataset,
                 model_config: Optional[PoissonBayesConfig] = None,
                 config: Optional[BacktestConfig] = None) -> Dict:
    model_config = model_config or PoissonBayesConfig()
    config = config or BacktestConfig()
    completed = sorted((match for match in dataset.matches if match.completed),
                       key=lambda match: (match.kickoff, match.match_id))
    market_odds = {match_id: snapshot.odds for match_id, snapshot in snapshots.odds_by_match.items()}
    if not completed:
        return {
            "dataset": dict(dataset.stats), "snapshots": dict(snapshots.stats),
            "stability": {
                "stable_improvement": False,
                "reasons": ["无有效完赛数据，无法回测"],
                "conclusion": "无有效完赛数据，无法确认稳定提升，不接入现有推荐",
            },
            "integration": "独立参考；未修改推荐权重、四注票、混合过关或排序",
        }

    first_evaluation = completed[0].kickoff + timedelta(days=config.warmup_days)
    evaluation = [match for match in completed if match.kickoff >= first_evaluation]
    forecasts: List[Forecast] = []
    excluded: Counter = Counter()
    fitted_models = 0
    if evaluation:
        cutoff = evaluation[0].kickoff
        last = evaluation[-1].kickoff
        index = 0
        while cutoff <= last:
            end = cutoff + timedelta(days=config.step_days)
            model = PoissonBayesModel(model_config).fit(dataset.matches, cutoff)
            fitted_models += 1
            while index < len(evaluation) and evaluation[index].kickoff < end:
                match = evaluation[index]
                reference = model.predict(match)
                if reference.status != "ok":
                    excluded[reference.status] += 1
                else:
                    market = MatchAnalyzer._normalized_probs(market_odds.get(match.match_id, {}))
                    forecasts.append(Forecast(match, reference, market))
                index += 1
            cutoff = end

    comparison = _paired_comparison(forecasts, market_odds)
    windows = _window_comparisons(forecasts, config, market_odds)
    improved_windows = sum(window["improved"] for window in windows)
    ratio = improved_windows / len(windows) if windows else 0.0
    delta = comparison["delta_model_minus_market"]
    overall_improved = (delta["brier"] is not None and delta["log_loss"] is not None
                        and delta["brier"] <= -config.min_brier_improvement
                        and delta["log_loss"] <= -config.min_logloss_improvement)
    reasons = []
    if comparison["count"] < config.min_paired_sample:
        reasons.append(f"配对赔率样本 {comparison['count']} < {config.min_paired_sample}")
    if len(windows) < config.min_windows:
        reasons.append(f"有效滚动窗口 {len(windows)} < {config.min_windows}")
    if not overall_improved:
        reasons.append("总体 Brier 与对数损失未同时达到预设改善幅度")
    if windows and ratio < config.min_window_improvement_ratio:
        reasons.append(f"改善窗口占比 {ratio:.1%} 低于门槛")
    stable = not reasons
    conclusion = ("滚动样本外指标达到预设稳定性门槛，可进入人工复核；"
                  "这不保证未来收益，也不会自动接入推荐。" if stable else
                  "尚未确认样本外稳定提升，不接入现有推荐：" + "；".join(reasons))
    result = {
        "method": "时间滚动样本外；每次拟合仅使用 kickoff < cutoff 的完赛，目标赛果与赔率不进入模型",
        "dataset": dict(dataset.stats),
        "snapshots": dict(snapshots.stats),
        "config": {"model": asdict(model_config), "backtest": asdict(config)},
        "evaluation": {
            "first_kickoff": evaluation[0].kickoff.isoformat() if evaluation else None,
            "last_kickoff": evaluation[-1].kickoff.isoformat() if evaluation else None,
            "completed_matches": len(evaluation),
            "fitted_models": fitted_models,
            "successful_predictions": len(forecasts),
            "excluded": dict(excluded),
        },
        "metrics": {
            "note": "Brier/对数损失越低越好；等额 ROI 仅为描述性模拟，不含显著性检验或收益保证",
            "model_all_available_outcomes": _metrics(forecasts, "model"),
            "score_reference": _score_metrics(forecasts),
            "paired_market_comparison": comparison,
            "rolling_windows": windows,
        },
        "stability": {
            "stable_improvement": stable,
            "eligible_windows": len(windows),
            "improved_windows": improved_windows,
            "improvement_ratio": ratio if windows else None,
            "reasons": reasons,
            "conclusion": conclusion,
        },
        "integration": "独立参考；未修改推荐权重、四注票、混合过关或排序",
    }
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="泊松—贝叶斯离线时间滚动回测")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--half-life-days", type=float, default=180.0)
    parser.add_argument("--team-prior-strength", type=float, default=8.0)
    parser.add_argument("--min-league-matches", type=int, default=20)
    parser.add_argument("--warmup-days", type=int, default=42)
    parser.add_argument("--step-days", type=int, default=7)
    parser.add_argument("--window-days", type=int, default=30)
    parser.add_argument("--min-paired-sample", type=int, default=200)
    parser.add_argument("--min-window-sample", type=int, default=50)
    parser.add_argument("--min-windows", type=int, default=3)
    parser.add_argument("--min-brier-improvement", type=float, default=0.005)
    parser.add_argument("--min-logloss-improvement", type=float, default=0.01)
    parser.add_argument("--min-window-improvement-ratio", type=float, default=0.8)
    parser.add_argument("--require-stable", action="store_true", help="未达稳定门槛时返回退出码 2")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        model_config = PoissonBayesConfig(
            half_life_days=args.half_life_days,
            team_prior_strength=args.team_prior_strength,
            min_league_matches=args.min_league_matches,
        )
        backtest_config = BacktestConfig(
            warmup_days=args.warmup_days, step_days=args.step_days,
            window_days=args.window_days,
            min_paired_sample=args.min_paired_sample,
            min_window_sample=args.min_window_sample,
            min_windows=args.min_windows,
            min_brier_improvement=args.min_brier_improvement,
            min_logloss_improvement=args.min_logloss_improvement,
            min_window_improvement_ratio=args.min_window_improvement_ratio,
        )
    except ValueError as error:
        parser.error(str(error))
    root = args.root.resolve()
    dataset = load_offline_matches(root)
    snapshots = load_snapshot_odds(root, dataset.matches)
    result = run_backtest(dataset, snapshots, model_config, backtest_config)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 2 if args.require_stable and not result["stability"]["stable_improvement"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
