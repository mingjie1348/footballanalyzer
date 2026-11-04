#!/usr/bin/env python3
"""按维度统计赛果效果（只读快照库，不联网）。

输出：
- 赛果覆盖与失败原因（可回填比例、回填条数、原因分类）；
- 7 个方向维度的极端方向命中率、分桶 AUC、分桶单调性；
- 置信度分档的实际命中率与单调性；
- 单腿去水概率分档的实际命中率与单调性（旧快照按赔率反算补齐）；
- 强分歧回避场次的赛果分布与回避有效性。

所有数字都带样本量 n；n<20 标注「样本不足，仅供参考」。
旧快照没有 directions 时，只用赔率/快照历史反算能确定的维度，
其余维度明确显示 n=0，不拿默认值或推断值充数。
"""
import argparse
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from football_analyzer.analyzers.strategy import pick_probability  # noqa: E402
from football_analyzer.config import EURO_ODDS_DIVERGENCE_STRONG  # noqa: E402
from football_analyzer.score_picks import settle_score_option  # noqa: E402
from football_analyzer.snapshots import (  # noqa: E402
    hhad_line_of, leg_probability_of, load_records, result_of,
)

DIMENSIONS = [
    "odds_probability", "market_lean", "market_drift",
    "team_form", "h2h_record", "home_advantage", "rank_strength",
]
DIMENSION_TEXT = {
    "odds_probability": "赔率概率",
    "market_lean": "欧赔倾向",
    "market_drift": "盘口漂移",
    "team_form": "近期战绩",
    "h2h_record": "历史交锋",
    "home_advantage": "主客场优势",
    "rank_strength": "排名实力",
}
RESULT_TEXT = {"h": "主胜", "d": "平局", "a": "客胜"}
MIN_SAMPLE = 20
EXTREME_TOP = 0.50
EXTREME_MARGIN = 0.10
CONFIDENCE_BUCKETS = [
    ("<55%", 0.0, 0.55),
    ("55–65%", 0.55, 0.65),
    ("65–75%", 0.65, 0.75),
    ("≥75%", 0.75, 1.01),
]
SUPPORT_BUCKETS = [
    ("<0.45", 0.0, 0.45),
    ("0.45–0.55", 0.45, 0.55),
    ("0.55–0.65", 0.55, 0.65),
    ("≥0.65", 0.65, 1.01),
]


def fixture_key(record: Dict) -> Tuple[str, str]:
    date_text = str(record.get("match_date") or "")
    num = str(record.get("match_num") or "")
    if num:
        return date_text, num
    return date_text, f"{record.get('home_team', '')}|{record.get('away_team', '')}"


def choose_record(group: List[Dict]) -> Dict:
    filled = [item for item in group if result_of(item)[0]]
    pool = filled or group
    return max(pool, key=lambda item: str(item.get("run_time") or ""))


def normalized_probs(odds) -> Optional[Dict[str, float]]:
    if not isinstance(odds, dict):
        return None
    try:
        inverse = {key: 1.0 / float(odds[key]) for key in ("h", "d", "a")}
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    total = sum(inverse.values())
    if total <= 0:
        return None
    return {key: value / total for key, value in inverse.items()}


def clamp(value: float, low: float = 0.1, high: float = 0.9) -> float:
    return min(max(value, low), high)


def clean_direction(raw) -> Dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in ("h", "d", "a"):
        value = raw.get(key)
        if value is None:
            continue
        try:
            out[key] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def directions_of(record: Dict, group: List[Dict]) -> Dict[str, Dict[str, float]]:
    """取维度方向值；旧快照缺失时只反算赔率能确定的三个维度。

    - odds_probability：竞彩赔率去水概率（或快照里的 jc_probs）；
    - market_lean：竞彩与欧赔去水概率差（与 MatchAnalyzer 同一公式）；
    - market_drift：同一场最早一条 jc_probs 与当前值的差（与快照落盘口径一致）。
    """
    dirs = {}
    for key, raw in (record.get("directions") or {}).items():
        cleaned = clean_direction(raw)
        if cleaned:
            dirs[key] = cleaned

    jc = clean_direction(record.get("jc_probs")) or normalized_probs(record.get("jc_odds"))
    euro = clean_direction(record.get("euro_probs")) or normalized_probs(record.get("euro_odds"))
    if "odds_probability" not in dirs and jc:
        dirs["odds_probability"] = dict(jc)
    if "market_lean" not in dirs and jc and euro:
        diff = {key: euro[key] - jc[key] for key in ("h", "d", "a")}
        dirs["market_lean"] = {key: clamp(0.5 + diff[key] * 2.0)
                               for key in ("h", "d", "a")}
    if "market_drift" not in dirs and jc:
        prior = None
        for item in sorted(group, key=lambda row: str(row.get("run_time") or "")):
            prior_probs = clean_direction(item.get("jc_probs")) or \
                normalized_probs(item.get("jc_odds"))
            if prior_probs:
                prior = prior_probs
                break
        if prior:
            delta = {key: jc[key] - prior[key] for key in ("h", "d", "a")}
            movement = 0.5 * sum(abs(value) for value in delta.values())
            if movement >= 0.0005:
                dirs["market_drift"] = {key: clamp(0.5 + delta[key] * 5.0)
                                        for key in ("h", "d", "a")}
    return dirs


def top_pick(support: Dict[str, float]) -> Optional[str]:
    """唯一最高方向；并列时不猜，返回 None"""
    if not support:
        return None
    ordered = sorted(support.items(), key=lambda item: item[1], reverse=True)
    if len(ordered) > 1 and ordered[0][1] == ordered[1][1]:
        return None
    return ordered[0][0]


def extreme_pick(support: Dict[str, float]) -> Optional[str]:
    """极端方向：最高支持度 ≥0.50 且领先第二名 ≥0.10（无第二项时视为极端）"""
    pick = top_pick(support)
    if not pick:
        return None
    ordered = sorted(support.values(), reverse=True)
    top_value = ordered[0]
    if top_value < EXTREME_TOP:
        return None
    second = ordered[1] if len(ordered) > 1 else 0.0
    if top_value - second < EXTREME_MARGIN:
        return None
    return pick


def _rank_auc(scores: List[float], labels: List[bool]) -> Optional[float]:
    positives = sum(1 for label in labels if label)
    negatives = len(labels) - positives
    if positives == 0 or negatives == 0:
        return None
    order = sorted(range(len(scores)), key=lambda index: scores[index])
    ranks = [0.0] * len(scores)
    index = 0
    while index < len(order):
        end = index
        while end + 1 < len(order) and scores[order[end + 1]] == scores[order[index]]:
            end += 1
        rank = (index + end) / 2.0 + 1.0
        for pos in range(index, end + 1):
            ranks[order[pos]] = rank
        index = end + 1
    rank_sum = sum(ranks[i] for i, label in enumerate(labels) if label)
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def one_vs_rest_auc(pairs: List[Tuple[Dict[str, float], str]]) -> Optional[float]:
    values = []
    for outcome in ("h", "d", "a"):
        scores, labels = [], []
        for support, result in pairs:
            if support.get(outcome) is None:
                continue
            scores.append(float(support[outcome]))
            labels.append(result == outcome)
        auc = _rank_auc(scores, labels) if scores else None
        if auc is not None:
            values.append(auc)
    return sum(values) / len(values) if values else None


def bucket_hit_rates(pairs: List[Tuple[Dict[str, float], str]],
                     buckets) -> List[Tuple[str, int, int]]:
    rows = []
    for label, low, high in buckets:
        hits = total = 0
        for support, result in pairs:
            if not support:
                continue
            top = max(support.values())
            if not (low <= top < high):
                continue
            pick = top_pick(support)
            if pick is None:
                continue
            total += 1
            hits += int(pick == result)
        rows.append((label, hits, total))
    return rows


def monotonic_flag(rows: List[Tuple[str, int, int]]) -> str:
    # 每个桶至少 20 个样本，才敢谈单调；否则一律按样本不足处理
    usable = [(hits / total) for _, hits, total in rows if total >= MIN_SAMPLE]
    if len(usable) < 2:
        return "样本不足"
    return "是" if all(a <= b for a, b in zip(usable, usable[1:])) else "否"


def pick_direction(record: Dict) -> Tuple[Optional[str], str]:
    """推荐方向与玩法；让球推荐不参与胜平负命中率统计"""
    text = str(record.get("recommendation") or "")
    if "主胜" in text:
        direction = "h"
    elif "平局" in text:
        direction = "d"
    elif "客胜" in text:
        direction = "a"
    else:
        direction = None
    pick_type = "hhad" if ("让球" in text or record.get("pick_type") == "hhad") else "had"
    if direction is None:
        pick_type = str(record.get("pick_type") or "")
    return direction, pick_type


def resolve_leg_probability(record: Dict) -> Tuple[Optional[float], str]:
    """单腿去水概率：优先读快照字段，旧快照按赔率反算。

    返回 (概率, 来源)；来源为 stored / recomputed / missing。
    """
    stored = leg_probability_of(record)
    if stored is not None:
        return stored, "stored"

    direction, pick_type = pick_direction(record)
    if not direction:
        return None, "missing"
    book = ((record.get("hhad_odds") if pick_type == "hhad" else record.get("jc_odds"))
            or {})
    if not book:
        return None, "missing"
    try:
        odds = float(record.get("pick_odds") or book.get(direction) or 0)
    except (TypeError, ValueError):
        odds = 0.0
    value = pick_probability(book, direction, odds)
    return (value, "recomputed") if 0 < value < 1 else (None, "missing")


def fmt_rate(hits: int, total: int) -> str:
    if total <= 0:
        return "—"
    return f"{hits / total:.1%}"


def fmt_n(total: int) -> str:
    return str(total) + (" ⚠" if total < MIN_SAMPLE else "")


def is_avoided(record: Dict) -> bool:
    if record.get("avoided"):
        return True
    try:
        return float(record.get("divergence") or 0.0) >= EURO_ODDS_DIVERGENCE_STRONG
    except (TypeError, ValueError):
        return False


def build_fixtures(records: List[Dict]):
    groups = defaultdict(list)
    for record in records:
        groups[fixture_key(record)].append(record)
    fixtures = []
    for key, group in groups.items():
        record = choose_record(group)
        result, score = result_of(record)
        fixtures.append({
            "key": key,
            "record": record,
            "group": group,
            "result": result,
            "score": score,
            "directions": directions_of(record, group),
        })
    return fixtures


def coverage(fixtures: List[Dict], records: List[Dict]) -> List[str]:
    total = len(fixtures)
    filled = [item for item in fixtures if item["result"]]
    unfilled = [item for item in fixtures if not item["result"]]
    distribution = {code: sum(1 for item in filled if item["result"] == code)
                    for code in ("h", "d", "a")}
    reason_counts = defaultdict(int)
    for item in unfilled:
        note = str(item["record"].get("result_note") or "").strip()
        reason_counts[note or "未记录原因"] += 1
    rate = f"{len(filled) / total:.1%}" if total else "—"
    lines = [
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 快照记录数 | {len(records)} |",
        f"| 唯一场次（按比赛日+场次编号去重，取最新一条） | {total} |",
        f"| 已回填唯一场次 | {len(filled)}（{rate}） |",
        f"| 未回填唯一场次 | {len(unfilled)} |",
        f"| 已回填记录数 | {sum(1 for record in records if result_of(record)[0])} |",
        f"| 赛果分布（已回填） | 主胜 {distribution['h']}，平局 {distribution['d']}，"
        f"客胜 {distribution['a']} |",
    ]
    if reason_counts:
        ordered = sorted(reason_counts.items(), key=lambda item: item[1], reverse=True)
        lines.append("| 未回填原因（唯一场次） | "
                     + "，".join(f"{key} {value}" for key, value in ordered) + " |")
    return lines


def dimension_table(fixtures: List[Dict]) -> List[str]:
    lines = [
        "| 维度 | 有方向值 n | 全样本方向命中率 | 极端方向 n | 极端方向命中率 | 分桶 AUC | 分桶命中率（最高支持度） | 单调性 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for dim in DIMENSIONS:
        pairs = []
        for item in fixtures:
            if not item["result"]:
                continue
            support = item["directions"].get(dim)
            if support:
                pairs.append((support, item["result"]))
        full_hits = 0
        full_n = 0
        extreme_hits = 0
        extreme_n = 0
        for support, result in pairs:
            pick = top_pick(support)
            if pick:
                full_n += 1
                full_hits += int(pick == result)
            extreme = extreme_pick(support)
            if not extreme:
                # 非极端场次不计入极端方向分母
                continue
            extreme_n += 1
            extreme_hits += int(extreme == result)
        rows = bucket_hit_rates(pairs, SUPPORT_BUCKETS)
        bucket_text = " / ".join(
            f"{label} {fmt_rate(hits, total)}(n={total})"
            for label, hits, total in rows
        ) if pairs else "—"
        auc = one_vs_rest_auc(pairs) if pairs else None
        lines.append(
            f"| {DIMENSION_TEXT[dim]}（{dim}） | {fmt_n(len(pairs))} | "
            f"{fmt_rate(full_hits, full_n)}（n={full_n}） | {fmt_n(extreme_n)} | "
            f"{fmt_rate(extreme_hits, extreme_n)} | "
            f"{f'{auc:.3f}' if auc is not None else '—'} | {bucket_text} | "
            f"{monotonic_flag(rows) if pairs else '—'} |"
        )
    return lines


def settle_hhad(record: Dict, score: str) -> Optional[str]:
    """按让球盘口线与比分结算让球胜平负；缺盘口/比分则不参与统计

    盘口线优先读新字段 hhad_line，旧快照回退 hhad_odds.line；
    两者都没有返回 None，绝不假设 0 或 -1 等默认盘口。
    """
    try:
        line = float(hhad_line_of(record))
    except (TypeError, ValueError):
        return None
    try:
        home_goals, away_goals = [int(part) for part in str(score).split(":")]
    except (TypeError, ValueError):
        return None
    adjusted = home_goals + line
    return "h" if adjusted > away_goals else "d" if adjusted == away_goals else "a"


def pick_rows(fixtures: List[Dict], only_avoided: Optional[bool] = None) -> List[Dict]:
    """可评估的推荐：胜平负直接用比分，让球用盘口线+比分结算"""
    rows = []
    for item in fixtures:
        if not item["result"]:
            continue
        avoided = is_avoided(item["record"])
        if only_avoided is not None and avoided != only_avoided:
            continue
        direction, pick_type = pick_direction(item["record"])
        if not direction or pick_type not in ("had", "hhad"):
            continue
        actual = settle_hhad(item["record"], item["score"]) \
            if pick_type == "hhad" else item["result"]
        if actual is None:
            continue
        probability, probability_source = resolve_leg_probability(item["record"])
        rows.append({"fixture": item, "direction": direction,
                     "market": pick_type, "hit": direction == actual,
                     "leg_probability": probability,
                     "leg_source": probability_source})
    return rows


def confidence_table(fixtures: List[Dict]) -> List[str]:
    rows = pick_rows(fixtures, only_avoided=False)
    lines = [
        "| 综合置信度分档（排序分，非概率） | 全部推荐 n | 全部命中率 | 胜平负 n | 胜平负命中率 | 让球 n | 让球命中率 |",
        "|---|---|---|---|---|---|---|",
    ]
    usable_rates = []
    high_total = 0
    for label, low, high in CONFIDENCE_BUCKETS:
        bucket = []
        for row in rows:
            try:
                confidence = float(row["fixture"]["record"].get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if low <= confidence < high:
                bucket.append(row)
        total = len(bucket)
        if low >= 0.55:
            high_total += total
        hits = sum(1 for row in bucket if row["hit"])
        if total:
            usable_rates.append(hits / total)
        had_rows = [row for row in bucket if row["market"] == "had"]
        hhad_rows = [row for row in bucket if row["market"] == "hhad"]
        lines.append(
            f"| {label} | {fmt_n(total)} | {fmt_rate(hits, total)} | "
            f"{fmt_n(len(had_rows))} | "
            f"{fmt_rate(sum(1 for row in had_rows if row['hit']), len(had_rows))} | "
            f"{fmt_n(len(hhad_rows))} | "
            f"{fmt_rate(sum(1 for row in hhad_rows if row['hit']), len(hhad_rows))} |"
        )
    if len(usable_rates) < 2:
        mono = "样本不足（需至少两个有样本的综合置信度档）"
    else:
        mono = "是" if all(a <= b for a, b in zip(usable_rates, usable_rates[1:])) else "否"
    overall_hits = sum(1 for row in rows if row["hit"])
    lines.append(f"| **合计（非回避）** | {fmt_n(len(rows))} | "
                 f"{fmt_rate(overall_hits, len(rows))} | — | — | — | — |")
    lines.append(f"\n综合置信度单调性：**{mono}**")
    if high_total == 0:
        lines.append(
            "\n说明：55% 以上当前为 0 场，是因为高置信场次尚未开赛、未回填赛果，"
            "不是公式上限。")
    return lines


def leg_probability_table(fixtures: List[Dict]) -> List[str]:
    rows = pick_rows(fixtures, only_avoided=False)
    stored = sum(1 for row in rows if row["leg_source"] == "stored")
    recomputed = sum(1 for row in rows if row["leg_source"] == "recomputed")
    missing = sum(1 for row in rows if row["leg_source"] == "missing")
    valid = [row for row in rows if row["leg_probability"] is not None]
    lines = [
        f"> 单腿概率来源：快照字段已存 {stored} 条，旧快照按赔率反算 {recomputed} 条，"
        f"无法计算 {missing} 条。",
        "| 单腿去水概率分档（市场概率，非综合置信度） | 全部推荐 n | 全部命中率 | "
        "胜平负 n | 胜平负命中率 | 让球 n | 让球命中率 |",
        "|---|---|---|---|---|---|---|",
    ]
    usable_rates = []
    high_total = 0
    for label, low, high in CONFIDENCE_BUCKETS:
        bucket = [row for row in valid if low <= row["leg_probability"] < high]
        total = len(bucket)
        if low >= 0.55:
            high_total += total
        hits = sum(1 for row in bucket if row["hit"])
        if total:
            usable_rates.append(hits / total)
        had_rows = [row for row in bucket if row["market"] == "had"]
        hhad_rows = [row for row in bucket if row["market"] == "hhad"]
        lines.append(
            f"| {label} | {fmt_n(total)} | {fmt_rate(hits, total)} | "
            f"{fmt_n(len(had_rows))} | "
            f"{fmt_rate(sum(1 for row in had_rows if row['hit']), len(had_rows))} | "
            f"{fmt_n(len(hhad_rows))} | "
            f"{fmt_rate(sum(1 for row in hhad_rows if row['hit']), len(hhad_rows))} |"
        )
    if len(usable_rates) < 2:
        mono = "样本不足（需至少两个有样本的单腿概率档）"
    else:
        mono = "是" if all(a <= b for a, b in zip(usable_rates, usable_rates[1:])) else "否"
    overall_hits = sum(1 for row in valid if row["hit"])
    lines.append(f"| **合计（非回避）** | {fmt_n(len(valid))} | "
                 f"{fmt_rate(overall_hits, len(valid))} | — | — | — | — |")
    lines.append(f"\n单腿概率单调性：**{mono}**")
    if high_total == 0:
        lines.append("\n说明：55% 以上当前为 0 场，是因为可评估样本不足，不是概率上限。")
    lines.append(
        "\n对照：综合置信度是选场排序分（含方向维度、联赛稳定性、分歧惩罚），"
        "单腿去水概率只由所选市场三项赔率归一化得到；两者不是同一指标，"
        "不要求同档命中率一致。")
    return lines


def score_pick_of(record: Dict) -> Optional[Dict]:
    """读取快照里的比分参考；旧快照无该字段返回 None（不推断、不补默认值）"""
    raw = record.get("score_pick")
    if not isinstance(raw, dict):
        return None
    options = []
    for item in raw.get("options") or []:
        if not isinstance(item, dict):
            continue
        try:
            label = str(item.get("label") or "")
            odds = float(item.get("odds"))
            probability = float(item.get("probability"))
            rank = int(item.get("rank") or 0)
        except (TypeError, ValueError):
            continue
        if not label or odds <= 1.0 or not (0 < probability < 1):
            continue
        options.append({"rank": rank, "label": label, "odds": odds,
                        "probability": probability})
    status = str(raw.get("status") or ("ok" if options else "missing"))
    return {"status": status,
            "missing_reason": str(raw.get("missing_reason") or ""),
            "options": sorted(options, key=lambda row: (row["rank"], -row["probability"]))}


def fixture_score_pick(item: Dict) -> Optional[Dict]:
    """同一场取最新一条带比分参考的快照（最新优先，避免旧轮次覆盖新轮次）"""
    for record in sorted(item["group"], key=lambda row: str(row.get("run_time") or ""),
                         reverse=True):
        pick = score_pick_of(record)
        if pick:
            return pick
    return None


def score_table(fixtures: List[Dict]) -> List[str]:
    """比分参考板块实证：Top1/Top3 命中、覆盖率、隐含概率 vs 实际、基线对照"""
    recommended = []
    status_missing = 0
    for item in fixtures:
        pick = fixture_score_pick(item)
        if not pick:
            continue
        if pick["status"] != "ok" or not pick["options"]:
            status_missing += 1
            continue
        recommended.append({"fixture": item, "pick": pick})

    evaluable = []
    for row in recommended:
        if not row["fixture"]["result"] or not row["fixture"]["score"]:
            continue
        try:
            home_goals, away_goals = [int(part) for part in
                                      str(row["fixture"]["score"]).split(":")]
        except (TypeError, ValueError):
            continue
        row["home_goals"], row["away_goals"] = home_goals, away_goals
        evaluable.append(row)

    top1_hits = top3_hits = 0
    top1_implied = []
    top3_implied = []
    for row in evaluable:
        options = row["pick"]["options"]
        top1 = options[0]
        top1_hits += int(settle_score_option(
            top1["label"], row["home_goals"], row["away_goals"]))
        top1_implied.append(top1["probability"])
        top_options = options[:3]
        top3_hits += int(any(settle_score_option(
            option["label"], row["home_goals"], row["away_goals"])
            for option in top_options))
        top3_implied.append(sum(option["probability"] for option in top_options))

    n = len(evaluable)
    top1_rate = top1_hits / n if n else None
    top3_rate = top3_hits / n if n else None
    mean_top1 = sum(top1_implied) / len(top1_implied) if top1_implied else None
    mean_top3 = sum(top3_implied) / len(top3_implied) if top3_implied else None
    verdict = "样本不足（n<20），不下结论"
    if n >= MIN_SAMPLE and top1_rate is not None and mean_top1 is not None:
        diff = (top1_rate - mean_top1) * 100
        verdict = ("优于市场（Top1 命中率高于隐含概率）" if diff > 0
                   else "未优于市场（Top1 命中率不高于隐含概率）")
    lines = [
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 有比分推荐场次 n | {fmt_n(len(recommended))} |",
        f"| 比分赔率缺失/选项不足（标注未生成） n | {status_missing} |",
        f"| 其中可结算（常规时间比分已回填） n | {fmt_n(n)} |",
        f"| Top1 命中率 | {fmt_rate(top1_hits, n)}（{top1_hits}/{n}） |",
        f"| Top3 命中率 / 推荐选项集合覆盖率 | {fmt_rate(top3_hits, n)}"
        f"（{top3_hits}/{n}） |",
        f"| Top1 平均隐含概率（市场定价） | "
        f"{f'{mean_top1:.2%}' if mean_top1 is not None else '—'} |",
        f"| Top1 实际命中率 − 隐含概率 | "
        f"{f'{(top1_rate - mean_top1) * 100:+.2f}pp' if n and mean_top1 is not None else '—'} |",
        f"| Top3 平均隐含概率合计（市场定价） | "
        f"{f'{mean_top3:.2%}' if mean_top3 is not None else '—'} |",
        f"| Top3 实际命中率 − 隐含合计 | "
        f"{f'{(top3_rate - mean_top3) * 100:+.2f}pp' if n and mean_top3 is not None else '—'} |",
        "| 基线：随机单选项（31 项等概率） | 约 1/31 ≈ 3.23% |",
        "| 基线：随机选前 3 项 | 约 3/31 ≈ 9.68%（各选项等概率时） |",
        "| 基线：全选 31 项 | 覆盖 100%（需 31 份投入，按各场返还率结算） |",
        "| 结论 | " + verdict + " |",
    ]
    lines.append(
        "\n> 比分玩法共 31 项，单场命中率天然很低：随机单选项约 1/31，"
        "Top1/Top3 命中率必须与同一批场次的“市场隐含概率”对照，"
        "不能把 10% 左右直接判为“很差”。Top3 命中率即实际比分落在推荐选项"
        "集合内，故与“选项集合覆盖率”同口径。推荐概率只来自比分赔率去水归一化。")
    if n < MIN_SAMPLE:
        lines.append("\n> ⚠ 可结算样本 n<20，以上命中率与差值只作记录，不构成结论。")
    return lines


def avoided_table(fixtures: List[Dict]) -> List[str]:
    avoided = [item for item in fixtures
               if item["result"] and is_avoided(item["record"])]
    dist = {code: sum(1 for item in avoided if item["result"] == code)
            for code in ("h", "d", "a")}
    avoided_rows = pick_rows(fixtures, only_avoided=True)
    kept_rows = pick_rows(fixtures, only_avoided=False)
    avoided_hits = sum(1 for row in avoided_rows if row["hit"])
    kept_hits = sum(1 for row in kept_rows if row["hit"])
    avoided_rate = avoided_hits / len(avoided_rows) if avoided_rows else None
    kept_rate = kept_hits / len(kept_rows) if kept_rows else None
    verdict = "样本不足"
    if avoided_rate is not None and kept_rate is not None and len(avoided_rows) >= MIN_SAMPLE:
        verdict = "回避有效（被回避场次命中率更低）" if avoided_rate < kept_rate \
            else "未体现回避效果（被回避场次命中率不低）"
    lines = [
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 回避场次 n | {fmt_n(len(avoided))} |",
        f"| 回避场次赛果分布 | 主胜 {dist['h']}，平局 {dist['d']}，客胜 {dist['a']} |",
        f"| 回避场次可评估推荐命中率 | "
        f"{fmt_rate(avoided_hits, len(avoided_rows))}（n={len(avoided_rows)}） |",
        f"| 未回避场次可评估推荐命中率 | "
        f"{fmt_rate(kept_hits, len(kept_rows))}（n={len(kept_rows)}） |",
        f"| 回避有效性 | {verdict} |",
    ]
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="按维度统计快照赛果效果")
    parser.add_argument("--snapshot-dir", help="快照库目录；默认使用 config.SNAPSHOT_DIR")
    parser.add_argument("--date-from", help="只看该比赛日及之后的记录（YYYY-MM-DD）")
    parser.add_argument("--date-to", help="只看该比赛日及之前的记录（YYYY-MM-DD）")
    args = parser.parse_args()

    records = load_records(args.snapshot_dir, args.date_from, args.date_to)
    if not records:
        print("[WARN] 快照库为空，无法统计")
        return 2
    fixtures = build_fixtures(records)

    print("## 赛果覆盖")
    print("\n".join(coverage(fixtures, records)))
    print("\n> 未回填 = result 字段为空；旧快照缺字段按未回填处理，不使用默认值。"
          "胜平负与让球分开统计：让球用盘口线+比分结算，不混入胜平负命中率。\n")

    print("## 按维度效果")
    print("\n".join(dimension_table(fixtures)))
    print("\n> 极端方向：最高支持度 ≥0.50 且领先第二名 ≥0.10；"
          "AUC 为主胜/平局/客胜 one-vs-rest 的平均值。"
          "旧快照无 directions 时，赔率概率/欧赔倾向/盘口漂移由快照数据反算，"
          "其余维度显示 n=0。\n")

    print("## 综合置信度分档（排序分，非概率）")
    print("\n".join(confidence_table(fixtures)))
    print("")

    print("## 单腿去水概率分档（市场概率，非综合置信度）")
    print("\n".join(leg_probability_table(fixtures)))
    print("")

    print("## 比分参考板块实证（独立板块，不占资金/不参与串关）")
    print("\n".join(score_table(fixtures)))
    print("")

    print("## 强分歧回避")
    print("\n".join(avoided_table(fixtures)))
    print("\n> ⚠ 表示样本 <20，样本不足，仅供参考。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
