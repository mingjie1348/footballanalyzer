#!/usr/bin/env python3
"""比分板块实证统计（只读快照库与历史报告，不联网）。

输出一份独立 HTML：
- 样本覆盖（有比分推荐、可结算、报告覆盖）；
- 推荐明细（Top1/Top3 选项、赔率、去水概率、赛果与命中）；
- Top1/Top3 命中率与同一批场次的市场隐含概率对照；
- 随机基线（单项 3.23%、前三项 9.68%、全选 31 项 100%）；
- 结算口径与结论边界（n<20 不下结论）。

没有已回填赛果的场次一律标注“待结算”，不推断、不补值。
运行：python scripts/score_stats.py [--out reports/比分板块_实证统计.html]
"""
import argparse
import html as html_lib
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for path in (PROJECT_ROOT, PROJECT_ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from dimension_stats import MIN_SAMPLE, build_fixtures, fixture_score_pick  # noqa: E402
from football_analyzer.score_picks import settle_score_option  # noqa: E402
from football_analyzer.snapshots import load_records, result_of  # noqa: E402

RANDOM_TOP1 = 1 / 31
RANDOM_TOP3 = 3 / 31


def e(value) -> str:
    return html_lib.escape(str(value))


def pct(value: Optional[float], digits: int = 2) -> str:
    return f"{value:.{digits}%}" if value is not None else "—"


def collect(fixtures: List[Dict]) -> Tuple[List[Dict], int]:
    """收集有比分推荐的场次；返回 (明细, 标注未生成场次数)"""
    rows, missing = [], 0
    for item in fixtures:
        pick = fixture_score_pick(item)
        if not pick:
            continue
        if pick["status"] != "ok" or not pick["options"]:
            missing += 1
            continue
        record = item["record"]
        result, score = result_of(record)
        home_goals = away_goals = None
        if score:
            try:
                home_goals, away_goals = [int(part) for part in str(score).split(":")]
            except (TypeError, ValueError):
                home_goals = away_goals = None
        options = pick["options"]
        top1 = options[0]
        top3 = options[:3]
        top1_hit = top3_hit = None
        if home_goals is not None:
            top1_hit = settle_score_option(top1["label"], home_goals, away_goals)
            top3_hit = any(settle_score_option(option["label"], home_goals, away_goals)
                           for option in top3)
        rows.append({
            "date": item["key"][0], "num": item["key"][1],
            "league": record.get("league", ""),
            "home": record.get("home_team", ""), "away": record.get("away_team", ""),
            "recommendation": record.get("recommendation", ""),
            "option_count": pick.get("option_count") or len(options),
            "expected_count": pick.get("expected_count"),
            "rank_basis": pick.get("rank_basis", ""),
            "top1": top1, "top3": top3,
            "top3_implied": sum(option["probability"] for option in top3),
            "result": result, "score": score,
            "top1_hit": top1_hit, "top3_hit": top3_hit,
        })
    rows.sort(key=lambda row: (row["date"], row["num"]))
    return rows, missing


def report_coverage(report_dir: Path) -> Tuple[int, int]:
    """历史报告数，以及含比分参考板块的报告数"""
    total = covered = 0
    for path in sorted(report_dir.glob("竞彩策略分析_*.html")):
        total += 1
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "比分赔率 31 项" in text:
            covered += 1
    return total, covered


def build_html(rows: List[Dict], missing: int, report_total: int,
               report_covered: int) -> str:
    settled = [row for row in rows if row["top1_hit"] is not None]
    n = len(settled)
    top1_hits = sum(1 for row in settled if row["top1_hit"])
    top3_hits = sum(1 for row in settled if row["top3_hit"])
    mean_top1 = (sum(row["top1"]["probability"] for row in settled) / n) if n else None
    mean_top3 = (sum(row["top3_implied"] for row in settled) / n) if n else None
    mean_top1_all = (sum(row["top1"]["probability"] for row in rows) / len(rows)) if rows else None
    mean_top3_all = (sum(row["top3_implied"] for row in rows) / len(rows)) if rows else None

    def option_cell(option: Dict) -> str:
        return (f"<b>{e(option['label'])}</b> @{option['odds']:.2f}"
                f"<br><small>{option['probability']:.2%}</small>")

    detail_rows = []
    for row in rows:
        state = "待结算" if row["top1_hit"] is None else ("Top1 命中" if row["top1_hit"] else "未中")
        css = "pending" if row["top1_hit"] is None else ("hit" if row["top1_hit"] else "miss")
        score = row["score"] or "—"
        detail_rows.append(
            "<tr>"
            f"<td>{e(row['date'])}<br><small>{e(row['num'])}</small></td>"
            f"<td>{e(row['league'])}</td>"
            f"<td>{e(row['home'])}<br>vs {e(row['away'])}</td>"
            f"<td>{e(row['recommendation'] or '—')}</td>"
            f"<td>{option_cell(row['top1'])}</td>"
            f"<td>{option_cell(row['top3'][1]) if len(row['top3']) > 1 else '—'}</td>"
            f"<td>{option_cell(row['top3'][2]) if len(row['top3']) > 2 else '—'}</td>"
            f"<td>{row['top3_implied']:.2%}</td>"
            f"<td>{e(score)}</td>"
            f"<td class='{css}'>{state}</td>"
            "</tr>")

    market_rows = []
    for label, actual, implied, random_base in (
        ("Top1（单一比分）", (top1_hits / n) if n else None, mean_top1, RANDOM_TOP1),
        ("Top3（前三个比分）", (top3_hits / n) if n else None, mean_top3, RANDOM_TOP3),
    ):
        if n:
            diff = actual - implied
            market_rows.append(
                f"<tr><td>{label}</td><td>{actual:.2%}（{int(actual * n)}/{n}）</td>"
                f"<td>{implied:.2%}</td><td>{diff * 100:+.2f}pp</td>"
                f"<td>{random_base:.2%}</td></tr>")
        else:
            market_rows.append(
                f"<tr><td>{label}</td><td>—（0/0）</td><td>{pct(mean_top1_all if label.startswith('Top1') else mean_top3_all)}（期望）</td>"
                f"<td>—</td><td>{random_base:.2%}</td></tr>")

    verdict = "样本不足（n<20），不下结论"
    if n >= MIN_SAMPLE and mean_top1 is not None:
        verdict = ("优于市场（Top1 命中率高于隐含概率）" if top1_hits / n > mean_top1
                   else "未优于市场（Top1 命中率不高于隐含概率）")

    cards = [
        ("有比分推荐场次", str(len(rows))),
        ("其中已结算", str(n)),
        ("Top1 命中率", f"{(top1_hits / n):.2%}（{top1_hits}/{n}）" if n else "—"),
        ("Top3 命中率", f"{(top3_hits / n):.2%}（{top3_hits}/{n}）" if n else "—"),
        ("平均 Top1 隐含概率", pct(mean_top1_all) + "（期望）"),
        ("平均 Top3 隐含合计", pct(mean_top3_all) + "（期望）"),
    ]
    card_html = "".join(
        f"<div class='card'><div class='k'>{e(k)}</div><div class='v'>{e(v)}</div></div>"
        for k, v in cards)

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>比分板块实证统计</title>
<style>
:root{{--bg:#0f1923;--card:#1a2733;--border:#263238;--text:#e0e0e0;--dim:#78909c;--green:#00e676;--red:#ff5252;--blue:#448aff;--yellow:#ffd740}}
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;background:var(--bg);color:var(--text);padding:20px;line-height:1.6}}
.container{{max-width:1100px;margin:0 auto}}
h1{{text-align:center;font-size:24px;margin-bottom:6px;background:linear-gradient(135deg,var(--green),var(--blue));-webkit-background-clip:text;-webkit-text-fill-color:transparent}}
.subtitle{{text-align:center;color:var(--dim);font-size:13px;margin-bottom:18px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:18px}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px;text-align:center}}
.card .k{{font-size:12px;color:var(--dim);margin-bottom:6px}}
.card .v{{font-size:20px;font-weight:800}}
h2{{font-size:17px;margin:22px 0 10px;padding-left:10px;border-left:4px solid var(--blue)}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--border);border-radius:10px;overflow:hidden;font-size:12.5px}}
th{{background:#162230;padding:9px;text-align:left;color:var(--dim);font-weight:600;white-space:nowrap}}
td{{padding:9px;border-top:1px solid var(--border);vertical-align:top}}
small{{color:var(--dim)}}
.hit{{color:var(--green);font-weight:700}}
.miss{{color:var(--red);font-weight:700}}
.pending{{color:var(--yellow);font-weight:700}}
.note{{background:rgba(255,215,64,.07);border:1px solid rgba(255,215,64,.25);border-radius:10px;padding:11px 14px;font-size:13px;color:#ffe082;margin:10px 0}}
.bad{{background:rgba(255,82,82,.08);border:1px solid rgba(255,82,82,.28);border-radius:10px;padding:11px 14px;font-size:13px;color:#ff8a80;margin:10px 0}}
ul{{margin-left:20px}}li{{font-size:13px;color:var(--text);margin:4px 0}}
code{{background:#162230;padding:2px 6px;border-radius:4px;color:var(--blue)}}
.wrap{{overflow-x:auto}}
</style></head><body><div class="container">
<h1>比分板块实证统计</h1>
<div class="subtitle">数据源：快照库 score_pick + 已回填常规时间赛果；口径：31 项比分、去水概率降序、不占资金</div>
<div class="grid">{card_html}</div>

<h2>1. 样本覆盖</h2>
<table>
<tr><th>项目</th><th>数值</th><th>说明</th></tr>
<tr><td>有比分推荐场次</td><td>{len(rows)}</td><td>快照 <code>score_pick.status=ok</code> 且选项完整</td></tr>
<tr><td>比分赔率缺失/选项不足</td><td>{missing}</td><td>已标注未生成，不计入命中率</td></tr>
<tr><td>已结算（常规时间比分已回填）</td><td>{n}</td><td>未开赛/无赛果一律“待结算”，不推断</td></tr>
<tr><td>历史报告覆盖</td><td>{report_covered}/{report_total} 份</td><td>含“比分赔率 31 项”板块的报告数</td></tr>
</table>
{('<div class="bad"><b>结论前置：可结算样本 n=0。</b>本报告只能给出样本清单、市场隐含概率与随机基线，不能给出任何命中率结论。</div>' if n == 0 else '')}

<h2>2. 推荐明细（Top1 / Top2 / Top3）</h2>
<div class="wrap"><table>
<tr><th>日期/场次</th><th>联赛</th><th>对阵</th><th>方向推荐</th><th>Top1</th><th>Top2</th><th>Top3</th><th>Top3 隐含合计</th><th>实际比分</th><th>状态</th></tr>
{''.join(detail_rows) if detail_rows else '<tr><td colspan="10">无</td></tr>'}
</table></div>
<div class="note">每个比分单元格第二行是去水概率 <code>p=(1/赔率)/Σ(1/赔率)</code>；“待结算”表示该场没有常规时间比分，不做任何推断。</div>

<h2>3. 实际命中 vs 市场隐含 vs 随机基线</h2>
<table>
<tr><th>口径</th><th>实际命中率</th><th>同一批场次隐含概率</th><th>差值</th><th>随机基线</th></tr>
{''.join(market_rows)}
</table>
<div class="note">真实命中率与隐含概率必须使用<b>同一批场次</b>；随机基线：31 项等概率时单项 1/31≈<b>3.23%</b>、前三项 3/31≈<b>9.68%</b>、全选 31 项覆盖 100%（需 31 份投入）。</div>

<h2>4. 结算口径</h2>
<ul>
<li>比分玩法共 31 项：28 个精确比分 + 胜其他/平其他/负其他。</li>
<li>结算用<b>常规时间比分</b>；加时/点球只认 <code>regularTime</code>，不用含加时的 <code>fullTime</code>。</li>
<li>推荐排序只来自比分赔率去水概率，不用胜平负概率拆分；不占资金、不进串关。</li>
<li>Top3 命中率 = 实际比分落在推荐的前三个选项内，与“选项集合覆盖率”同口径。</li>
</ul>

<h2>5. 结论边界</h2>
<ul>
<li>当前可结算 n={n}（{'&lt;20，命中率、差值、AUC 类判断一律不做' if n < MIN_SAMPLE else '≥20'}）。</li>
<li>不能回答“推荐是否跑赢市场”：需要同一批场次的实际比分与隐含概率，目前的比分推荐场次尚未开赛。</li>
<li>市场隐含概率只能当“期望值”，不是命中率；不能据此写“命中率高于随机”。</li>
<li>结论：<b>{e(verdict)}</b>。</li>
</ul>

<h2>6. 复跑</h2>
<ul>
<li>回填赛果：<code>python scripts/backfill_results.py</code>（幂等，已回填场次不重写）。</li>
<li>生成本报告：<code>python scripts/score_stats.py</code>。</li>
<li>综合比对（含方向/票级/维度）：<code>python scripts/prediction_review.py</code>。</li>
<li>11-05 两场开赛并回填后复跑，样本才会从 0 变为可结算。</li>
</ul>
</div></body></html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="比分板块实证统计（只读）")
    parser.add_argument("--out", default="reports/比分板块_实证统计.html")
    args = parser.parse_args()

    records = load_records(None)
    fixtures = build_fixtures(records)
    rows, missing = collect(fixtures)
    report_total, report_covered = report_coverage(PROJECT_ROOT / "reports")

    settled = [row for row in rows if row["top1_hit"] is not None]
    print(f"[OK] 有比分推荐场次 {len(rows)}，可结算 {len(settled)}，"
          f"标注未生成 {missing}；报告覆盖 {report_covered}/{report_total}")

    out_path = PROJECT_ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(build_html(rows, missing, report_total, report_covered),
                        encoding="utf-8")
    print(f"[OK] 报告已写入: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
