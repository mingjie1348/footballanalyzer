"""独立泊松—贝叶斯参考模型，不参与现有推荐、排序或资金分配。"""
import math
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Tuple


@dataclass(frozen=True)
class HistoricalMatch:
    match_id: str
    competition: str
    kickoff: datetime
    home_team_id: str
    away_team_id: str
    home_team: str
    away_team: str
    home_goals: Optional[int] = None
    away_goals: Optional[int] = None
    odds: Optional[Mapping[str, float]] = None

    @property
    def completed(self) -> bool:
        return self.home_goals is not None and self.away_goals is not None

    @property
    def result(self) -> Optional[str]:
        if not self.completed:
            return None
        home, away = int(self.home_goals), int(self.away_goals)
        return "h" if home > away else "d" if home == away else "a"


@dataclass(frozen=True)
class ScoreProbability:
    label: str
    probability: float


@dataclass(frozen=True)
class PoissonReference:
    match_id: str
    competition: str
    kickoff: datetime
    home_team_id: str
    away_team_id: str
    home_team: str
    away_team: str
    as_of: datetime
    status: str
    reason: str = ""
    home_lambda: Optional[float] = None
    away_lambda: Optional[float] = None
    probabilities: Mapping[str, float] = field(default_factory=dict)
    score_picks: Tuple[ScoreProbability, ...] = ()
    league_matches: int = 0
    home_matches: int = 0
    away_matches: int = 0


@dataclass(frozen=True)
class PoissonBayesConfig:
    half_life_days: float = 180.0
    team_prior_strength: float = 8.0
    home_advantage_prior: float = 0.15
    home_advantage_prior_strength: float = 40.0
    min_league_matches: int = 20
    max_iterations: int = 80
    convergence_tolerance: float = 1e-7
    max_display_score: int = 10

    def __post_init__(self):
        numeric = (self.half_life_days, self.team_prior_strength,
                   self.home_advantage_prior, self.home_advantage_prior_strength,
                   self.convergence_tolerance)
        if any(not math.isfinite(value) for value in numeric):
            raise ValueError("model parameters must be finite")
        if self.half_life_days <= 0 or self.team_prior_strength <= 0:
            raise ValueError("half_life_days and team_prior_strength must be positive")
        if self.home_advantage_prior <= -1:
            raise ValueError("home_advantage_prior must be greater than -1")
        if self.home_advantage_prior_strength < 0:
            raise ValueError("home_advantage_prior_strength cannot be negative")
        if self.min_league_matches < 1 or self.max_iterations < 1:
            raise ValueError("min_league_matches and max_iterations must be positive")
        if self.convergence_tolerance <= 0:
            raise ValueError("convergence_tolerance must be positive")
        if not 0 <= self.max_display_score <= 30:
            raise ValueError("max_display_score must be between 0 and 30")


@dataclass
class _LeagueFit:
    baseline: float
    home_advantage: float
    attack: Dict[str, float]
    defense: Dict[str, float]
    matches: int
    effective_matches: float
    team_matches: Dict[str, int]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _clip_delta(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


def _poisson_pmf(rate: float, maximum: int) -> List[float]:
    values = [math.exp(-rate)]
    for goals in range(1, maximum + 1):
        values.append(values[-1] * rate / goals)
    return values


class PoissonBayesModel:
    def __init__(self, config: Optional[PoissonBayesConfig] = None):
        self.config = config or PoissonBayesConfig()
        self.cutoff: Optional[datetime] = None
        self._leagues: Dict[str, _LeagueFit] = {}

    def fit(self, matches: Iterable[HistoricalMatch], cutoff: datetime) -> "PoissonBayesModel":
        as_of = _utc(cutoff)
        grouped: Dict[str, List[Tuple[HistoricalMatch, float]]] = defaultdict(list)
        for match in matches:
            kickoff = _utc(match.kickoff)
            if kickoff >= as_of or not match.completed:
                continue
            home, away = int(match.home_goals), int(match.away_goals)
            if home < 0 or away < 0:
                continue
            age_days = max(0.0, (as_of - kickoff).total_seconds() / 86400.0)
            weight = 2.0 ** (-age_days / self.config.half_life_days)
            grouped[match.competition].append((match, weight))

        self.cutoff = as_of
        self._leagues = {
            competition: self._fit_league(rows)
            for competition, rows in grouped.items()
            if len(rows) >= self.config.min_league_matches
        }
        return self

    def _fit_league(self, rows: List[Tuple[HistoricalMatch, float]]) -> _LeagueFit:
        weights = [weight for _, weight in rows]
        total_weight = sum(weights)
        total_goals = sum(weight * (int(match.home_goals) + int(match.away_goals))
                          for match, weight in rows)
        baseline = math.log(max(0.01, total_goals / (2.0 * total_weight)))
        home_advantage = math.log1p(self.config.home_advantage_prior)
        prior_home = math.log1p(self.config.home_advantage_prior)
        attack: Dict[str, float] = defaultdict(float)
        defense: Dict[str, float] = defaultdict(float)
        team_matches: Dict[str, int] = defaultdict(int)
        appearances: Dict[str, List[Tuple[HistoricalMatch, float, float, int, str]]] = defaultdict(list)
        for match, weight in rows:
            team_matches[match.home_team_id] += 1
            team_matches[match.away_team_id] += 1
            appearances[match.home_team_id].append(
                (match, weight, 1.0, int(match.home_goals), match.away_team_id))
            appearances[match.away_team_id].append(
                (match, weight, -1.0, int(match.away_goals), match.home_team_id))

        for _ in range(self.config.max_iterations):
            largest_change = 0.0
            gradient = 0.0
            hessian = 0.0
            for match, weight in rows:
                for sign, team, opponent, goals in (
                    (1.0, match.home_team_id, match.away_team_id, int(match.home_goals)),
                    (-1.0, match.away_team_id, match.home_team_id, int(match.away_goals)),
                ):
                    mean = math.exp(baseline + sign * home_advantage
                                    + attack[team] - defense[opponent])
                    gradient += weight * (goals - mean)
                    hessian += weight * mean
            baseline += _clip_delta(gradient / hessian, 0.25)

            gradient = 0.0
            hessian = self.config.home_advantage_prior_strength
            for match, weight in rows:
                for sign, team, opponent, goals in (
                    (1.0, match.home_team_id, match.away_team_id, int(match.home_goals)),
                    (-1.0, match.away_team_id, match.home_team_id, int(match.away_goals)),
                ):
                    mean = math.exp(baseline + sign * home_advantage
                                    + attack[team] - defense[opponent])
                    gradient += weight * sign * (goals - mean)
                    hessian += weight * mean
            gradient -= self.config.home_advantage_prior_strength * (home_advantage - prior_home)
            home_advantage += _clip_delta(gradient / hessian, 0.25)
            home_advantage = max(-0.75, min(0.75, home_advantage))

            for team in sorted(team_matches):
                team_rows = appearances[team]
                gradient = -self.config.team_prior_strength * attack[team]
                hessian = self.config.team_prior_strength
                for _, weight, sign, goals, opponent in team_rows:
                    mean = math.exp(baseline + sign * home_advantage
                                    + attack[team] - defense[opponent])
                    gradient += weight * (goals - mean)
                    hessian += weight * mean
                change = _clip_delta(gradient / hessian, 0.5)
                attack[team] += change
                largest_change = max(largest_change, abs(change))

                gradient = -self.config.team_prior_strength * defense[team]
                hessian = self.config.team_prior_strength
                for match, weight, sign, _, opponent in team_rows:
                    conceded = int(match.away_goals) if sign > 0 else int(match.home_goals)
                    mean = math.exp(baseline + sign * home_advantage
                                    + attack[opponent] - defense[team])
                    gradient += weight * (mean - conceded)
                    hessian += weight * mean
                change = _clip_delta(gradient / hessian, 0.5)
                defense[team] += change
                largest_change = max(largest_change, abs(change))

            if largest_change < self.config.convergence_tolerance:
                break

        squared_weights = sum(weight * weight for weight in weights)
        effective = total_weight * total_weight / squared_weights if squared_weights else 0.0
        return _LeagueFit(baseline, home_advantage, dict(attack), dict(defense),
                          len(rows), effective, dict(team_matches))

    def predict(self, match: HistoricalMatch) -> PoissonReference:
        reference = PoissonReference(
            match_id=match.match_id, competition=match.competition,
            kickoff=_utc(match.kickoff), home_team_id=match.home_team_id,
            away_team_id=match.away_team_id, home_team=match.home_team,
            away_team=match.away_team, as_of=self.cutoff or datetime.min.replace(tzinfo=timezone.utc),
            status="not_fitted", reason="模型尚未拟合",
        )
        if self.cutoff is None:
            return reference
        if reference.kickoff < self.cutoff:
            return replace(reference, status="invalid_prediction_time",
                           reason="目标比赛开球早于模型截止时间")
        league = self._leagues.get(match.competition)
        if league is None:
            return replace(reference, status="insufficient_data",
                           reason=(f"该联赛截止时点前的有效完赛不足 "
                                   f"{self.config.min_league_matches} 场"))

        home_attack = league.attack.get(match.home_team_id, 0.0)
        home_defense = league.defense.get(match.home_team_id, 0.0)
        away_attack = league.attack.get(match.away_team_id, 0.0)
        away_defense = league.defense.get(match.away_team_id, 0.0)
        home_rate = self._bounded_rate(math.exp(
            league.baseline + league.home_advantage + home_attack - away_defense))
        away_rate = self._bounded_rate(math.exp(
            league.baseline - league.home_advantage + away_attack - home_defense))
        probabilities, score_picks = self._outcomes(home_rate, away_rate)
        return PoissonReference(
            match_id=match.match_id, competition=match.competition,
            kickoff=reference.kickoff, home_team_id=match.home_team_id,
            away_team_id=match.away_team_id, home_team=match.home_team,
            away_team=match.away_team, as_of=reference.as_of, status="ok",
            home_lambda=home_rate, away_lambda=away_rate,
            probabilities=probabilities, score_picks=score_picks,
            league_matches=league.matches,
            home_matches=league.team_matches.get(match.home_team_id, 0),
            away_matches=league.team_matches.get(match.away_team_id, 0),
        )

    @staticmethod
    def _bounded_rate(value: float) -> float:
        return max(0.05, min(6.0, value))

    def _outcomes(self, home_rate: float, away_rate: float
                  ) -> Tuple[Dict[str, float], Tuple[ScoreProbability, ...]]:
        maximum = 60
        home_pmf = _poisson_pmf(home_rate, maximum)
        away_pmf = _poisson_pmf(away_rate, maximum)
        home_win = draw = away_win = 0.0
        for home_goals, home_probability in enumerate(home_pmf):
            for away_goals, away_probability in enumerate(away_pmf):
                probability = home_probability * away_probability
                if home_goals > away_goals:
                    home_win += probability
                elif home_goals < away_goals:
                    away_win += probability
                else:
                    draw += probability
        total = home_win + draw + away_win
        probabilities = {
            "h": home_win / total, "d": draw / total, "a": away_win / total,
            "over_2_5": 1.0 - sum(home_pmf[i] * away_pmf[j]
                                  for i in range(3) for j in range(3 - i)),
            "under_2_5": sum(home_pmf[i] * away_pmf[j]
                             for i in range(3) for j in range(3 - i)),
            "btts_yes": (1.0 - home_pmf[0]) * (1.0 - away_pmf[0]),
            "btts_no": 1.0 - (1.0 - home_pmf[0]) * (1.0 - away_pmf[0]),
        }
        cells = [(ScoreProbability(f"{home}:{away}", home_pmf[home] * away_pmf[away]),
                  home, away)
                 for home in range(self.config.max_display_score + 1)
                 for away in range(self.config.max_display_score + 1)]
        retained = sum(item[0].probability for item in cells)
        if retained < 1.0:
            cells.append((ScoreProbability("其他", max(0.0, 1.0 - retained)), -1, -1))
        cells.sort(key=lambda item: (-item[0].probability, item[1], item[2]))
        return probabilities, tuple(item[0] for item in cells[:12])
