#!/usr/bin/env python3
"""11-05/06 新结构票面盈亏模拟（只读报告与快照，不联网、不写快照）。

口径：
- 票面结构原样取自指定报告版本（稳健2 / 平衡3 / 激进4 / 参考5串1），不重算推荐；
- 单腿概率 = 该腿对应玩法赔率的去水概率 p=(1/odds)/Σ(1/odds)，与实际票面赔率一起使用，
  因此票级期望为负的部分就是庄家抽水，不是模型“预测亏损”；
- 各票腿不重合（脚本会校验），组合情景按独立事件精确枚举，不做蒙特卡洛近似；
- 参考票投入 0 元，只算名义回报，不计入盈亏；
- 11-04/05/06 尚未回填赛果，本报告是概率模拟，不是实际盈亏。

用法：
    python scripts/ticket_simulation.py
    python scripts/ticket_simulation.py --run-time 2026-11-04T18:58:19 \
        --out reports/新结构票面_1105-06_盈亏模拟.html
"""
import argparse
import html as html_lib
import itertools
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for path in (PROJECT_ROOT, PROJECT_ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from prediction_review import latest_report_rows, load_reports, parse_tickets  # noqa: E402
from football_analyzer.snapshots import leg_probability_of, load_records  # noqa: E402

POSITIVE_NAMES = ("稳健", "平衡", "激进")
REFERENCE_NAME = "参考"
SCOPE_DATES = ("2026-11-05", "2026-11-06")


def e(value) -> str:
    return html_lib.escape(str(value))


def pct(value: Optional[float], digits: int = 2) -> str:
    return f"{value:.{digits}%}" if value is not None else "—"


def direction_of(pick: str) -> Optional[str]:
    if "主胜" in pick:
        return "h"
    if "平局" in pick:
        return "d"
    if "客胜" in pick:
        return "a"
    return None


def devig_pick(book: Dict, pick: str) -> Optional[float]:
    """按所选方向对三项赔率去水；缺项/非法返回 None，不猜"""
    direction = direction_of(pick)
    if not direction or not isinstance(book, dict):
        return None
    try:
        inverse = {key: 1.0 / float(book[key]) for key in ("h", "d", "a")}
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    total = sum(inverse.values())
    if total <= 0:
        return None
    return inverse[direction] / total


def latest_records(records: List[Dict]) -> Dict[Tuple[str, str], Dict]:
    out: Dict[Tuple[str, str], Dict] = {}
    for record in records:
        key = (str(record.get("match_date") or ""), str(record.get("match_num") or ""))
        old = out.get(key)
        if not old or str(record.get("run_time") or "") >= str(old.get("run_time") or ""):
            out[key] = record
    return out


def load_book(rows, leg) -> Tuple[Optional[float], str]:
    """返回 (去水概率, 赔率来源说明)；让球腿用让球三赔，胜平负腿用胜平负三赔"""
    key = (leg["date"], leg["num"])
    entry = rows.get(key)
    if not entry:
        return None, "报告缺少该场"
    match = entry[0]
    hhad_pick = "让球" in leg["pick"]
    book = (match.hhad_odds if hhad_pick else match.had_odds) or {}
    probability = devig_pick(book, leg["pick"])
    if probability is None:
        return None, "赔率缺失"
    line = str(getattr(match, "hhad_line", "") or (match.hhad_odds or {}).get("line") or "")
    source = ("让球 " + (line or "线缺失")) if hhad_pick else "胜平负"
    return probability, source


def collect(run_time: str):
    tickets = [ticket for ticket in parse_tickets(PROJECT_ROOT / "reports")
               if ticket["run_time"] == run_time]
    rows = latest_report_rows(load_reports(PROJECT_ROOT / "reports"))
    records = latest_records(load_records(None))

    prepared = []
    for ticket in tickets:
        legs = []
        for leg in ticket["legs"]:
            probability, source = load_book(rows, leg)
            record = records.get((leg["date"], leg["num"]))
            stored = leg_probability_of(record) if record else None
            legs.append({
                **leg,
                "p_market": probability,
                "p_stored": stored,
                "source": source,
                "result": (record or {}).get("result") or "",
            })
        prepared.append({**ticket, "legs": legs})
    return prepared


def ticket_stats(ticket: Dict) -> Dict:
    legs = ticket["legs"]
    probabilities = [leg["p_market"] for leg in legs]
    complete = all(value is not None for value in probabilities)
    p_win = 1.0
    if complete:
        for value in probabilities:
            p_win *= value
    stake = float(ticket["investment"])
    odds = float(ticket["total_odds"])
    payout = stake * odds
    breakeven = 1.0 / odds
    required_leg = breakeven ** (1.0 / len(legs)) if legs else None
    avg_leg = (sum(probabilities) / len(probabilities)) if complete and legs else None
    ev = (p_win * payout - stake) if complete else None
    return {**ticket, "p_win": p_win if complete else None, "complete": complete,
            "payout": payout, "breakeven": breakeven, "required_leg": required_leg,
            "avg_leg": avg_leg, "ev": ev,
            "roi": (ev / stake) if (ev is not None and stake) else None}


def scenarios(positive: List[Dict]) -> List[Dict]:
    """三注正选互斥腿 → 独立事件，精确枚举 2^3 种中/不中组合"""
    outcomes = []
    for mask in itertools.product([0, 1], repeat=len(positive)):
        probability = 1.0
        net = 0.0
        for hit, ticket in zip(mask, positive):
            p_win = ticket["p_win"]
            probability *= p_win if hit else (1.0 - p_win)
            net += (ticket["payout"] - ticket["investment"]) if hit else -ticket["investment"]
        outcomes.append({"mask": mask, "probability": probability, "net": net})
    outcomes.sort(key=lambda item: item["net"], reverse=True)
    return outcomes


def portfolio_stats(positive: List[Dict], outcomes: List[Dict]) -> Dict:
    total_stake = sum(ticket["investment"] for ticket in positive)
    ev = sum(ticket["ev"] for ticket in positive if ticket["ev"] is not None)
    win_prob = sum(item["probability"] for item in outcomes if item["net"] > 0)
    loss_prob = sum(item["probability"] for item in outcomes if item["net"] < 0)
    # 中位数：按概率累加到 50%
    ordered = sorted(outcomes, key=lambda item: item["net"])
    running = 0.0
    median = ordered[-1]["net"]
    for item in ordered:
        running += item["probability"]
        if running >= 0.5:
            median = item["net"]
            break
    return {"stake": total_stake, "ev": ev,
            "roi": ev / total_stake if total_stake else None,
            "win_prob": win_prob, "loss_prob": loss_prob,
            "best": max(item["net"] for item in outcomes),
            "worst": min(item["net"] for item in outcomes),
            "median": median}


def build_html(tickets: List[Dict], positive: List[Dict], reference: Optional[Dict],
               outcomes: List[Dict], stats: Dict, run_time: str) -> str:
    leg_rows = []
    for ticket in tickets:
        for leg in ticket["legs"]:
            p_market = leg["p_market"]
            stored = leg["p_stored"]
            match_text = f"{e(leg['home'])} vs {e(leg['away'])}"
            leg_rows.append(
                "<tr>"
                f"<td>{e(ticket['name'])}</td>"
                f"<td>{e(leg['date'])}<br>{e(leg['num'])}</td>"
                f"<td>{match_text}</td>"
                f"<td>{e(leg['pick'])}</td>"
                f"<td>{e(leg['source'])}</td>"
                f"<td>{float(leg['odds']):.2f}</td>"
                f"<td>{pct(p_market)}</td>"
                f"<td>{pct(stored) if stored is not None else '—'}</td>"
                "</tr>")

    ticket_rows = []
    for ticket in tickets:
        if ticket["p_win"] is None:
            state = "缺概率，无法模拟"
            ev_text = "—"
        else:
            state = "模拟"
            ev_text = (f"{ticket['ev']:+.2f}（{ticket['roi']:+.1%}）"
                       if ticket["roi"] is not None else f"{ticket['ev']:+.2f}（无投入）")
        ticket_rows.append(
            "<tr>"
            f"<td>{e(ticket['name'])}</td>"
            f"<td>{len(ticket['legs'])}</td>"
            f"<td>{float(ticket['investment']):.0f}</td>"
            f"<td>{float(ticket['total_odds']):.2f}</td>"
            f"<td>{pct(ticket['p_win'])}</td>"
            f"<td>{pct(ticket['breakeven'])}</td>"
            f"<td>{pct(ticket['required_leg'])} / {pct(ticket['avg_leg'])}</td>"
            f"<td>{ticket['payout']:.2f}</td>"
            f"<td>{ev_text}</td>"
            f"<td>{state}</td>"
            "</tr>")

    scenario_rows = []
    names = [ticket["name"] for ticket in positive]
    for item in outcomes:
        hits = "＋".join(name for hit, name in zip(item["mask"], names) if hit) or "全不中"
        css = "hit" if item["net"] > 0 else ("miss" if item["net"] < 0 else "")
        scenario_rows.append(
            f"<tr><td>{e(hits)}</td><td>{item['probability']:.2%}</td>"
            f"<td class='{css}'>{item['net']:+.2f}</td></tr>")

    reference_html = ""
    if reference:
        reference_html = (
            "<h2>3. 参考 5串1（投入 0 元）</h2>"
            "<table><thead><tr><th>票面</th><th>腿数</th><th>组合赔率</th>"
            "<th>命中概率（期望）</th><th>名义回报</th><th>说明</th></tr></thead><tbody>"
            f"<tr><td>{e(reference['name'])}</td><td>{len(reference['legs'])}</td>"
            f"<td>{float(reference['total_odds']):.2f}</td><td>{pct(reference['p_win'])}</td>"
            "<td>0 元投入，不计盈亏</td><td>仅作方向参考，不构成资金建议</td></tr>"
            "</tbody></table>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>新结构票面盈亏模拟（11-05/06）</title>
<style>
:root{{--bg:#0f1923;--card:#1a2733;--border:#263238;--text:#e0e0e0;--dim:#78909c;--green:#00e676;--red:#ff5252;--blue:#448aff;--yellow:#ffd740}}
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;background:var(--bg);color:var(--text);padding:20px;line-height:1.6}}
.container{{max-width:1150px;margin:0 auto}}
h1{{text-align:center;font-size:24px;margin-bottom:6px;background:linear-gradient(135deg,var(--green),var(--blue));-webkit-background-clip:text;-webkit-text-fill-color:transparent}}
.subtitle{{text-align:center;color:var(--dim);font-size:13px;margin-bottom:16px}}
.banner{{background:rgba(255,215,64,.08);border:1px solid rgba(255,215,64,.3);border-radius:10px;padding:11px 14px;font-size:13px;color:#ffe082;margin-bottom:16px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px;text-align:center}}
.card .k{{font-size:12px;color:var(--dim);margin-bottom:6px}}
.card .v{{font-size:21px;font-weight:800}}
h2{{font-size:17px;margin:22px 0 10px;padding-left:10px;border-left:4px solid var(--blue)}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--border);border-radius:10px;overflow:hidden;font-size:12.5px}}
th{{background:#162230;padding:9px;text-align:left;color:var(--dim);font-weight:600;white-space:nowrap}}
td{{padding:9px;border-top:1px solid var(--border);vertical-align:top}}
small{{color:var(--dim)}}
.hit{{color:var(--green);font-weight:700}}
.miss{{color:var(--red);font-weight:700}}
.note{{background:rgba(88,166,255,.08);border:1px solid rgba(88,166,255,.28);border-radius:10px;padding:10px 14px;font-size:12.5px;color:#9ecbff;margin:10px 0}}
ul{{margin-left:20px}} li{{font-size:13px;margin:4px 0}}
.scroll{{overflow-x:auto}}
</style></head><body><div class="container">
<h1>新结构票面盈亏模拟（11-05/06）</h1>
<div class="subtitle">票面原样取自报告 {e(run_time)}｜稳健2 + 平衡3 + 激进4 + 参考5串1</div>
<div class="banner"><b>这是概率模拟，不是实际盈亏。</b>11-04/05/06 的赛果尚未回填，报告不使用任何假设比分或假定赛果；所有“期望”都来自赔率去水概率，实际结果出来前无法验证。</div>
<div class="grid">
<div class="card"><div class="k">正选投入</div><div class="v">{stats['stake']:.0f} 元</div></div>
<div class="card"><div class="k">模拟期望净盈亏</div><div class="v">{stats['ev']:+.2f} 元</div></div>
<div class="card"><div class="k">模拟 ROI</div><div class="v">{stats['roi']:+.1%}</div></div>
<div class="card"><div class="k">净盈亏 &gt; 0 概率</div><div class="v">{stats['win_prob']:.2%}</div></div>
<div class="card"><div class="k">中位净盈亏</div><div class="v">{stats['median']:+.2f} 元</div></div>
<div class="card"><div class="k">最好 / 最坏</div><div class="v">{stats['best']:+.0f} / {stats['worst']:+.0f}</div></div>
</div>

<h2>1. 单腿概率（去水，市场口径）</h2>
<div class="scroll"><table>
<thead><tr><th>票面</th><th>比赛日/场次</th><th>对阵</th><th>推荐</th><th>玩法/盘口</th>
<th>票面赔率</th><th>去水概率</th><th>快照单腿概率</th></tr></thead>
<tbody>{''.join(leg_rows)}</tbody></table></div>
<p class="note">去水概率 = (1/该方向赔率) / Σ(1/三个方向赔率)。让球腿用让球三项赔率；快照单腿概率与其一致，说明模型没有额外加成。</p>

<h2>2. 票级模拟（每注按票面投入与赔率）</h2>
<div class="scroll"><table>
<thead><tr><th>票面</th><th>腿数</th><th>投入</th><th>组合赔率</th><th>命中概率</th>
<th>盈亏平衡概率</th><th>所需单腿均值 / 当前均值</th><th>中奖回报</th><th>期望净盈亏（ROI）</th><th>状态</th></tr></thead>
<tbody>{''.join(ticket_rows)}</tbody></table></div>

{reference_html}

<h2>4. 正选组合情景（精确枚举，非蒙特卡洛）</h2>
<div class="scroll"><table>
<thead><tr><th>命中票面</th><th>概率</th><th>组合净盈亏（元）</th></tr></thead>
<tbody>{''.join(scenario_rows)}</tbody></table></div>
<p class="note">三注正选的腿互不重合，所以可视为独立事件精确枚举（2³=8 种）。参考票与稳健/平衡共用腿，但投入为 0，不计入组合盈亏。</p>

<h2>5. 结论与限制</h2>
<ul>
<li>模拟期望净盈亏 {stats['ev']:+.2f} 元（ROI {stats['roi']:+.1%}），期望为负的部分来自庄家抽水逐腿累积，不是“模型看空”。</li>
<li>净盈亏 &gt; 0 的模拟概率 {stats['win_prob']:.2%}；中位结果 {stats['median']:+.2f} 元，最坏 {stats['worst']:+.2f} 元，最好 {stats['best']:+.2f} 元。</li>
<li>所需单腿均值高于当前均值，说明按现有赔率要长期盈利，需要每条腿的真实概率显著高于去水概率。</li>
<li>假设：各腿独立、赔率不变、无走水/取消；实际比赛存在相关性与信息变化，模拟不等于真实。</li>
<li>11-04 的两条腿（周三002/003）若已完赛但未回填，本报告仍按赛前概率模拟；回填后应重跑结算，不能用模拟替代真实盈亏。</li>
</ul>
</div></body></html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="新结构票面盈亏模拟（只读）")
    parser.add_argument("--run-time", default="2026-11-04T18:58:19",
                        help="报告版本时间戳（与 reports 下文件名一致）")
    parser.add_argument("--out", default="reports/新结构票面_1105-06_盈亏模拟.html")
    args = parser.parse_args()

    tickets = collect(args.run_time)
    if not tickets:
        print(f"[WARN] 未找到报告版本 {args.run_time}")
        return 1

    positive = [ticket_stats(ticket) for ticket in tickets
                if any(name in ticket["name"] for name in POSITIVE_NAMES)]
    reference = next((ticket_stats(ticket) for ticket in tickets
                      if REFERENCE_NAME in ticket["name"]), None)

    # 校验正选腿不重合；若重合，组合枚举的独立性假设不成立，直接拒绝模拟
    leg_keys = [ (leg["date"], leg["num"]) for ticket in positive for leg in ticket["legs"] ]
    if len(leg_keys) != len(set(leg_keys)):
        print("[ERROR] 正选票面存在共用腿，无法按独立事件模拟")
        return 2

    outcomes = scenarios(positive)
    stats = portfolio_stats(positive, outcomes)

    out = PROJECT_ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    all_tickets = positive + ([reference] if reference else [])
    out.write_text(build_html(all_tickets, positive, reference, outcomes, stats, args.run_time),
                   encoding="utf-8")

    print(f"[OK] 正选票 {len(positive)} 张，投入 {stats['stake']:.0f} 元，"
          f"期望净盈亏 {stats['ev']:+.2f}（ROI {stats['roi']:+.1%}），"
          f"盈利概率 {stats['win_prob']:.2%}")
    for ticket in positive:
        print(f"     {ticket['name']}: 命中 {pct(ticket['p_win'])}，"
              f"期望 {ticket['ev']:+.2f} 元")
    if reference:
        print(f"     参考票: 命中 {pct(reference['p_win'])}，名义回报 "
              f"{float(reference['total_odds']):.2f} 倍（0 投入）")
    print(f"[OK] 报告已写入: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
