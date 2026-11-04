#!/usr/bin/env python3
"""预测 vs 赛果比对（独立脚本，标准库）。

数据来源：
- 快照库 `snapshots/*.jsonl`：赛果（result/score）与比分板块字段；
- `reports/*.html`：当时发布的推荐方向、赔率、综合置信度、票面结构。

口径：
- 只结算真实回填的常规时间赛果；无赛果/无让球盘口线的场次不结算、不推断；
- 逐场取同一场最新一版报告；票级按历史报告原样还原（不按现在规则重算）；
- 维度复用 dimension_stats 的分桶/AUC/极端方向口径；
- 样本 <20 只展示、不下结论。
"""
import argparse
import html as html_lib
import re
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for path in (PROJECT_ROOT, PROJECT_ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from football_analyzer.analyzers.match_analyzer import MatchAnalyzer  # noqa: E402
from football_analyzer.analyzers.strategy import pick_probability  # noqa: E402
from football_analyzer.snapshots import (  # noqa: E402
    hhad_line_of, hhad_missing_of, load_records, result_of,
)
from dimension_stats import (  # noqa: E402
    MIN_SAMPLE, build_fixtures, coverage, dimension_table, fixture_key,
    fmt_rate, score_table, settle_hhad,
)
from report_parser import parse_report, direction_of  # noqa: E402

HEADER = re.compile(
    r"^(?:[①②③④]\s*)?(.+?)｜(?:\d串1)｜(?:组合赔率|总赔率) ([\d.]+)｜"
    r"(?:单腿概率连乘（模型估计） [\d.]+%｜)?投入 ([\d.]+)元")
LEG = re.compile(
    r"^\s*(\d+)\)\s*(\d{4}-\d{2}-\d{2})\s+(\S+)\s+(.+?) vs (.+?)\s+"
    r"(让球主胜|让球平局|让球客胜|主胜|平局|客胜)\s+"
    r"(?:([-+]?\d+(?:\.\d+)?)\s+)?@([\d.]+)")
RESULT_TEXT = {"h": "主胜", "d": "平局", "a": "客胜"}
PICK_TEXT = {"h": "主胜", "d": "平局", "a": "客胜"}


def run_time_of(path: Path) -> str:
    matched = re.search(r"(\d{8})_(\d{6})", path.stem)
    if not matched:
        return path.stem
    raw = matched.group(1) + matched.group(2)
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}T{raw[8:10]}:{raw[10:12]}:{raw[12:14]}"


def load_reports(report_dir: Path):
    analyzer = MatchAnalyzer()
    reports = []
    for path in sorted(report_dir.glob("*.html")):
        snapshot = parse_report(path, analyzer)
        reports.append({"path": path, "run_time": run_time_of(path),
                        "snapshot": snapshot})
    return reports


def latest_report_rows(reports) -> Dict[Tuple[str, str], object]:
    rows = {}
    for report in sorted(reports, key=lambda item: item["run_time"]):
        for match in report["snapshot"].rows:
            rows[fixture_key({"match_date": match.match_date,
                              "match_num": match.match_num})] = (match, report)
    return rows


def report_history(reports) -> Dict[Tuple[str, str], List[Tuple[str, str, str]]]:
    history = defaultdict(list)
    for report in sorted(reports, key=lambda item: item["run_time"]):
        for match in report["snapshot"].rows:
            key = fixture_key({"match_date": match.match_date,
                               "match_num": match.match_num})
            text = match.recommendation or ""
            kind = "hhad" if "让球" in text else "had"
            history[key].append((report["run_time"], direction_of(text), kind))
    return history


def actual_market(row, result: str, score: str) -> Optional[str]:
    if "让球" in (row.recommendation or ""):
        if not (row.hhad_odds or {}).get("line"):
            return None
        return settle_hhad({"hhad_odds": row.hhad_odds}, score)
    return result


def per_match_rows(latest, results, history, records):
    """同一场取最新一版报告；报告缺失时回退到最新快照记录（只读真实字段）"""
    snapshot_latest = {}
    for record in records:
        key = fixture_key(record)
        if not record.get("recommendation"):
            continue
        if key not in snapshot_latest or str(record.get("run_time") or "") > str(
                snapshot_latest[key].get("run_time") or ""):
            snapshot_latest[key] = record

    rows = []
    for key, (result, score) in sorted(results.items()):
        match = None
        report_time = ""
        if key in latest:
            match, report = latest[key]
            report_time = report["run_time"]
        elif key in snapshot_latest:
            record = snapshot_latest[key]
            line = hhad_line_of(record)
            book = dict(record.get("hhad_odds") or {})
            if line and not book.get("line"):
                book["line"] = line
            match = SimpleNamespace(
                match_date=key[0], match_num=key[1],
                home_team=record.get("home_team", ""),
                away_team=record.get("away_team", ""),
                league=record.get("league", ""),
                recommendation=record.get("recommendation", ""),
                confidence=float(record.get("confidence") or 0.0),
                had_odds=record.get("jc_odds") or {},
                hhad_odds=book,
                hhad_line=line,
                analysis_details={},
            )
            report_time = str(record.get("run_time") or "")
        if match is None:
            continue
        direction = direction_of(match.recommendation or "")
        if not direction:
            continue
        market = "hhad" if "让球" in (match.recommendation or "") else "had"
        actual = actual_market(match, result, score)
        if actual is None:
            continue
        book = (match.hhad_odds if market == "hhad" else match.had_odds) or {}
        try:
            odds = float(book.get(direction) or 0)
        except (TypeError, ValueError):
            odds = 0.0
        probability = pick_probability(book, direction, odds) if odds > 1 else None
        avoided = bool((match.analysis_details or {}).get("avoided_by_report"))
        events = history.get(key, [])
        changed = False
        if len(events) >= 2:
            first = (events[0][1], events[0][2])
            last = (events[-1][1], events[-1][2])
            changed = first != last and first[0] is not None and last[0] is not None
        rows.append({
            "key": key, "date": key[0], "num": key[1], "match": match,
            "report_time": report_time, "pick": match.recommendation,
            "direction": direction, "market": market, "odds": odds,
            "probability": probability, "result": result, "score": score,
            "actual": actual, "hit": direction == actual, "avoided": avoided,
            "confidence": float(match.confidence or 0.0), "changed": changed,
            "line": str(getattr(match, "hhad_line", "") or
                        (getattr(match, "hhad_odds", None) or {}).get("line") or "").strip(),
        })
    return rows


def parse_tickets(report_dir: Path):
    tickets = []
    for path in sorted(report_dir.glob("*.html")):
        text = path.read_text(encoding="utf-8", errors="replace")
        block = re.search(r'<pre class="simple-list">(.*?)</pre>', text, re.S)
        if not block:
            continue
        current = None
        for line in block.group(1).splitlines():
            header = HEADER.search(line)
            if header:
                current = {
                    "name": header.group(1).strip(),
                    "total_odds": float(header.group(2)),
                    "investment": float(header.group(3)),
                    "legs": [], "report": path.name,
                    "run_time": run_time_of(path),
                }
                tickets.append(current)
                continue
            leg = LEG.search(line)
            if leg and current is not None:
                current["legs"].append({
                    "date": leg.group(2), "num": leg.group(3),
                    "home": leg.group(4).strip(), "away": leg.group(5).strip(),
                    "pick": leg.group(6), "line": (leg.group(7) or "").strip(),
                    "odds": float(leg.group(8)),
                })
    return tickets


def settle_tickets(tickets, results, report_rows):
    """每个报告日只结算当天最后一版，避免同一天多次运行重复下注/重复计数"""
    last_by_day = {}
    for ticket in tickets:
        day = ticket["run_time"][:10]
        if day not in last_by_day or ticket["run_time"] > last_by_day[day]["run_time"]:
            last_by_day[day] = {"run_time": ticket["run_time"], "tickets": []}
        if ticket["run_time"] == last_by_day[day]["run_time"]:
            last_by_day[day]["tickets"].append(ticket)
    unique = {}
    for day, item in last_by_day.items():
        for ticket in item["tickets"]:
            signature = (day, ticket["name"],
                         tuple((leg["date"], leg["num"], leg["pick"])
                               for leg in ticket["legs"]))
            unique[signature] = ticket
    settled = []
    for ticket in unique.values():
        legs = []
        complete = True
        for leg in ticket["legs"]:
            key = (leg["date"], leg["num"])
            result, score = results.get(key, ("", ""))
            row = report_rows.get(key)
            if not result:
                complete = False
                legs.append({**leg, "status": "赛果未回填", "hit": None})
                continue
            if "让球" in leg["pick"]:
                # 优先用当时票面自带的盘口线（新报告会写出“让球主胜 -1”）；
                # 旧报告没有时回退到该场报告/快照的 line；两者都缺则不结算，不猜
                line = leg.get("line") or ""
                if not line and row:
                    line = str(getattr(row[0], "hhad_line", "") or
                               (getattr(row[0], "hhad_odds", None) or {}).get("line") or "")
                if line in (None, ""):
                    complete = False
                    legs.append({**leg, "status": "缺让球盘口线", "hit": None})
                    continue
                actual = settle_hhad({"hhad_line": line}, score)
            else:
                actual = result
            direction = direction_of(leg["pick"])
            legs.append({**leg, "status": "已结算", "score": score,
                         "actual": actual, "hit": direction == actual})
        is_reference = ticket["investment"] <= 0 or "参考" in ticket["name"]
        if complete:
            won = all(leg["hit"] for leg in legs)
            payout = ticket["investment"] * ticket["total_odds"] if won else 0.0
            net = payout - ticket["investment"]
        else:
            won, payout, net = None, None, None
        settled.append({**ticket, "legs": legs, "complete": complete,
                        "won": won, "payout": payout, "net": net,
                        "reference": is_reference})
    return settled


def ticket_summary(tickets):
    positive = [ticket for ticket in tickets if not ticket["reference"]]
    complete = [ticket for ticket in positive if ticket["complete"]]
    investment = sum(ticket["investment"] for ticket in complete)
    net = sum(ticket["net"] for ticket in complete)
    wins = sum(1 for ticket in complete if ticket["won"])
    reference = [ticket for ticket in tickets if ticket["reference"]]
    ref_complete = [ticket for ticket in reference if ticket["complete"]]
    ref_wins = sum(1 for ticket in ref_complete if ticket["won"])
    new_positive = [ticket for ticket in positive
                    if any(key in ticket["name"] for key in ("稳健", "平衡", "激进"))]
    new_complete = [ticket for ticket in new_positive if ticket["complete"]]
    new_investment = sum(ticket["investment"] for ticket in new_complete)
    new_net = sum(ticket["net"] for ticket in new_complete)
    return {
        "unique": len(tickets), "positive": len(positive),
        "complete": len(complete), "wins": wins,
        "investment": investment, "net": net,
        "roi": (net / investment * 100) if investment else None,
        "reference": len(reference), "ref_complete": len(ref_complete),
        "ref_wins": ref_wins,
        "new_positive": len(new_positive), "new_complete": len(new_complete),
        "new_investment": new_investment, "new_net": new_net,
        "new_roi": (new_net / new_investment * 100) if new_investment else None,
        "pending": sum(1 for ticket in tickets if not ticket["complete"]),
    }


def md_table_html(lines: List[str]) -> str:
    rows = []
    for line in lines:
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    if not rows:
        return ""
    head, body = rows[0], rows[1:]
    head_html = "".join(f"<th>{html_lib.escape(cell)}</th>" for cell in head)
    body_html = "".join(
        "<tr>" + "".join(f"<td>{html_lib.escape(cell)}</td>" for cell in row) + "</tr>"
        for row in body
    )
    return f"<table><thead><tr>{head_html}</tr></thead><tbody>{body_html}</tbody></table>"


def notes_html(lines: List[str]) -> str:
    return "".join(
        f"<p class='note'>{html_lib.escape(line.lstrip('> ').strip())}</p>"
        for line in lines if line.strip().startswith(">"))


def ticket_table_html(tickets) -> str:
    rows = []
    for ticket in tickets:
        status = "待结算" if not ticket["complete"] else (
            "命中" if ticket["won"] else "未中")
        net = "—" if ticket["net"] is None else f"{ticket['net']:+.2f}"
        legs = "<br>".join(
            f"{leg['date']} {leg['num']} {html_lib.escape(leg['home'])} vs "
            f"{html_lib.escape(leg['away'])} {html_lib.escape(leg['pick'])} "
            f"@{leg['odds']:.2f} "
            f"[{'✓' if leg['hit'] else ('✗' if leg['hit'] is not None else leg['status'])}]"
            for leg in ticket["legs"])
        rows.append(
            "<tr>"
            f"<td>{html_lib.escape(ticket['name'])}</td>"
            f"<td>{ticket['total_odds']:.2f}</td>"
            f"<td>{ticket['investment']:.0f}</td>"
            f"<td>{status}</td><td>{net}</td><td>{legs}</td>"
            f"<td>{html_lib.escape(ticket['report'])}</td>" "</tr>")
    return ("<table><thead><tr><th>票面</th><th>组合赔率</th><th>投入</th>"
            "<th>状态</th><th>净盈亏</th><th>逐腿</th><th>来源报告</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>")


def backfill_section_html(stats) -> str:
    """本次回填运行统计；数字直接来自 backfill_directory，不做二次推断"""
    from football_analyzer.results import REASON_TEXT

    reasons = stats.get("reasons") or {}
    reason_fixtures = stats.get("reason_fixtures") or {}
    ordered = sorted(set(reasons) | set(reason_fixtures),
                     key=lambda key: reasons.get(key, 0), reverse=True)
    reason_rows = "".join(
        f"<tr><td>{html_lib.escape(REASON_TEXT.get(key, key))}（{html_lib.escape(key)}）</td>"
        f"<td>{reasons.get(key, 0)} 条</td>"
        f"<td>{reason_fixtures.get(key, 0)} 场</td></tr>"
        for key in ordered) or "<tr><td colspan='3'>无未回填场次</td></tr>"

    table = (
        "<table><thead><tr><th>项目</th><th>数值</th></tr></thead><tbody>"
        f"<tr><td>快照文件 / 记录 / 唯一场次</td><td>{stats.get('files', 0)} / "
        f"{stats.get('records', 0)} / {stats.get('unique_fixtures', 0)}</td></tr>"
        f"<tr><td>本轮新增回填记录（唯一场次 {stats.get('filled_fixtures', 0)}）</td>"
        f"<td>{stats.get('filled_records', 0)} 条</td></tr>"
        f"<tr><td>原本已回填记录</td><td>{stats.get('already_filled_records', 0)} 条</td></tr>"
        f"<tr><td>本轮跳过（未回填）记录</td><td>{stats.get('unfilled_records', 0)} 条</td></tr>"
        f"<tr><td>赛果源请求 / 缓存命中 / 网络失败</td><td>{stats.get('requests', 0)} / "
        f"{stats.get('cache_hits', 0)} / {stats.get('network_errors', 0)}</td></tr>"
        f"<tr><td>写入快照文件</td><td>{stats.get('written_files', 0)} 个</td></tr>"
        "</tbody></table>")

    note = ("<p class='note'>回填口径：只写真实取到的常规时间赛果；已回填记录不重写，"
            "重复运行新增应为 0（幂等）。取不到就留空并写 result_note，"
            "不推断比分、不用赔率反推、不补默认值。</p>"
            "<table><thead><tr><th>未回填原因</th><th>记录数</th><th>唯一场次</th></tr>"
            f"</thead><tbody>{reason_rows}</tbody></table>")
    return table + note


def build_html(data) -> str:
    rows = data["rows"]
    n = len(rows)
    hits = sum(1 for row in rows if row["hit"])
    avoided_rows = [row for row in rows if row["avoided"]]
    valid_rows = [row for row in rows if not row["avoided"]]
    valid_hits = sum(1 for row in valid_rows if row["hit"])
    changed = [row for row in rows if row["changed"]]
    changed_hits = sum(1 for row in changed if row["hit"])
    summary = data["ticket_summary"]

    detail_rows = "".join(
        "<tr>"
        f"<td>{row['date']}<br>{row['num']}</td>"
        f"<td>{html_lib.escape(row['match'].home_team)} vs "
        f"{html_lib.escape(row['match'].away_team)}</td>"
        f"<td>{html_lib.escape(row['pick'] + (' ' + row['line'] if row['line'] else ''))}</td>"
        f"<td>{'让球' if row['market'] == 'hhad' else '胜平负'}</td>"
        f"<td>{row['odds']:.2f}</td><td>{row['confidence']:.1%}</td>"
        f"<td>{html_lib.escape(row['score'])} / "
        f"{RESULT_TEXT.get(row['actual'], row['actual'])}</td>"
        f"<td>{'✓' if row['hit'] else '✗'}</td>"
        f"<td>{'是' if row['avoided'] else '否'}</td>"
        f"<td>{'是' if row['changed'] else '否'}</td></tr>"
        for row in rows)

    sample_class = "bad" if n < MIN_SAMPLE else "ok"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>预测 vs 赛果比对</title>
<style>
body{{margin:0;background:#0d1117;color:#e6edf3;font-family:-apple-system,"Microsoft YaHei",sans-serif}}
.wrap{{max-width:1280px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:28px;margin:0 0 6px}} .sub{{color:#8b949e;margin-bottom:22px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:22px}}
.card{{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:14px 16px}}
.card .k{{color:#8b949e;font-size:12px}} .card .v{{font-size:24px;font-weight:700;margin-top:4px}}
.section{{margin-top:26px}} h2{{font-size:18px;border-left:4px solid #58a6ff;padding-left:10px}}
table{{width:100%;border-collapse:collapse;background:#161b22;border:1px solid #30363d;border-radius:10px;overflow:hidden;font-size:13px}}
th{{background:#1c2430;padding:9px;text-align:left;color:#8b949e;white-space:nowrap}}
td{{padding:9px;border-top:1px solid #30363d;vertical-align:top}}
.note{{color:#d29922;background:rgba(210,153,34,.08);border:1px solid rgba(210,153,34,.3);border-radius:8px;padding:10px 12px;font-size:13px}}
.badge{{display:inline-block;padding:3px 9px;border-radius:999px;font-size:12px}}
.bad{{background:rgba(248,81,73,.15);color:#ff7b72}} .ok{{background:rgba(63,185,80,.15);color:#3fb950}}
.scroll{{overflow-x:auto}}
</style></head><body><div class="wrap">
<h1>预测 vs 赛果比对</h1>
<div class="sub">常规时间（90 分钟含补时）结算；无赛果/无让球盘口线不结算、不推断</div>
<div class="grid">
<div class="card"><div class="k">快照记录 / 唯一场次</div><div class="v">{data['records']} / {data['fixtures']}</div></div>
<div class="card"><div class="k">已回填赛果场次</div><div class="v">{data['resolved']}</div></div>
<div class="card"><div class="k">逐场可评估 n</div><div class="v">{n}</div></div>
<div class="card"><div class="k">命中 / 命中率</div><div class="v">{hits}/{n} · {fmt_rate(hits, n)}</div></div>
<div class="card"><div class="k">非回避命中 / n</div><div class="v">{valid_hits}/{len(valid_rows)} · {fmt_rate(valid_hits, len(valid_rows))}</div></div>
<div class="card"><div class="k">已结算正选票（全部结构）</div><div class="v">{summary['complete']}/{summary['positive']}</div></div>
<div class="card"><div class="k">正选实际净盈亏（全部结构）</div><div class="v">{summary['net']:+.2f} 元</div></div>
<div class="card"><div class="k">新结构 稳健/平衡/激进 已结算</div><div class="v">{summary['new_complete']}/{summary['new_positive']} · {summary['new_net']:+.2f} 元</div>
<div class="k">其余含 11-05/06 未开赛，待结算</div></div>
</div>
<p><span class="badge {sample_class}">逐场样本 n={n}（{'不足 20，不下结论' if n < MIN_SAMPLE else '≥20'}）</span>
<span class="badge {'bad' if summary['complete'] < MIN_SAMPLE else 'ok'}">票级已结算 n={summary['complete']}（{'不足 20，不下结论' if summary['complete'] < MIN_SAMPLE else '≥20'}）</span></p>

<div class="section"><h2>1. 逐场明细（最新一版推荐 vs 真实赛果）</h2>
<p>综合置信度是排序分，不是胜率。让球推荐按盘口线+比分结算。</p>
<div class="scroll"><table><thead><tr><th>比赛日/场次</th><th>对阵</th><th>推荐</th><th>盘口</th><th>赔率</th>
<th>综合置信度</th><th>比分/实际盘口</th><th>命中</th><th>强分歧回避</th><th>方向变过</th></tr></thead>
<tbody>{detail_rows}</tbody></table></div>
{data['changed_html']}
</div>

<div class="section"><h2>2. 票级结算（按历史报告原样还原，唯一票面去重）</h2>
<div class="grid">
<div class="card"><div class="k">唯一票面 / 正选 / 参考</div><div class="v">{summary['unique']} / {summary['positive']} / {summary['reference']}</div></div>
<div class="card"><div class="k">已结算正选（投入 / 净盈亏 / ROI）</div><div class="v">{summary['investment']:.0f} / {summary['net']:+.2f} / {f"{summary['roi']:.1f}%" if summary['roi'] is not None else '—'}</div></div>
<div class="card"><div class="k">已结算参考命中</div><div class="v">{summary['ref_wins']}/{summary['ref_complete']}</div></div>
</div>
<p class="note">票级完整结算需全部腿都有常规时间赛果；任一腿未开赛/未覆盖联赛即列为待结算，不按部分腿推算盈亏。每个报告日只取当天最后一版，避免同一天多次运行重复下注。</p>
<p class="note">新结构（稳健2/平衡3/激进4 + 参考5串1）的 3 注正选共 {summary['new_positive']} 张（2 个报告日），已结算 {summary['new_complete']} 张；其余均含 2026-11-05/06 未开赛场次，暂列为待结算，因此“正选 100 元整日净盈亏”目前无法计算。</p>
<div class="scroll">{data['ticket_html']}</div></div>

<div class="section"><h2>3. 维度效果（沿用既有口径）</h2>
<p class="note">维度口径：方向值直接对照<b>胜平负赛果</b>（按 90 分钟主/平/客），不按让球盘口结算，因此与第 1 节逐场表（让球按盘口线结算）不同口径，数字不可混用。极端方向 = 最高支持度 ≥0.50 且领先第二名 ≥0.10。维度样本来自全部已回填唯一场次（旧快照缺方向值时用赔率/盘口反算），可多于逐场表 n。</p>
<div class="scroll">{data['dimension_html']}</div>{data['dimension_notes']}</div>

<div class="section"><h2>4. 比分板块表现</h2>
<div class="scroll">{data['score_html']}</div>{data['score_notes']}</div>

<div class="section"><h2>5. 回填与覆盖</h2>
{data.get('backfill_html', '')}{data.get('backfill_note', '')}
<h3>5.1 赛果覆盖与原因（当前全库）</h3>
<div class="scroll">{data['coverage_html']}</div>{data.get('missing_line_html', '')}</div>

<div class="section"><h2>6. 结论边界</h2>
<p class="note">逐场 n={n}，{'样本不足 20，命中率只作记录，不能判断准确率提升/下降。' if n < MIN_SAMPLE else '可做初步描述，但单一时间段仍不足以证明稳定优势。'}
票级已结算 n={summary['complete']}，{'样本严重不足，实际盈亏不能作为策略优劣结论。' if summary['complete'] < MIN_SAMPLE else '可作初步参考。'}
比分板块可结算 n={data['score_evaluable']}，{'样本不足，不能判断是否跑赢市场。' if data['score_evaluable'] < MIN_SAMPLE else '可作初步对照。'}</p>
</div>
</div></body></html>"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot-dir", default="")
    parser.add_argument("--reports-dir", default=str(PROJECT_ROOT / "reports"))
    parser.add_argument("--out", default="")
    parser.add_argument("--backfill", action="store_true",
                        help="生成报告前先跑一次赛果回填（幂等；结果写入第 5 节）")
    args = parser.parse_args()

    backfill_html, backfill_note = "", ""
    if args.backfill:
        from football_analyzer.results import ResultsFetcher, backfill_directory

        fetcher = ResultsFetcher()
        if fetcher.available:
            stats = backfill_directory(fetcher=fetcher)
            backfill_html = backfill_section_html(stats)
            print(f"[OK] 回填：新增 {stats.get('filled_records', 0)} 条，"
                  f"请求 {stats.get('requests', 0)} 次，缓存 {stats.get('cache_hits', 0)} 次")
        else:
            backfill_note = ("<p class='note'>未配置 FOOTBALL_DATA_TOKEN，"
                             "本次未执行回填，也不写空结果。</p>")

    records = load_records(args.snapshot_dir or None)
    fixtures = build_fixtures(records)
    results = {item["key"]: (item["result"], item["score"])
               for item in fixtures if item["result"]}
    reports = load_reports(Path(args.reports_dir))
    latest = latest_report_rows(reports)
    history = report_history(reports)

    # 旧快照缺让球盘口线时，用报告里的让球列补齐，仅用于本次比对，不写回快照
    for record in records:
        key = fixture_key(record)
        if "让球" not in (record.get("recommendation") or ""):
            continue
        line = hhad_line_of(record)
        if not line and key in latest:
            source = latest[key][0]
            line = str(getattr(source, "hhad_line", "") or
                       (source.hhad_odds or {}).get("line") or "").strip()
        if not line:
            continue
        record["hhad_line"] = line
        book = record.get("hhad_odds")
        if isinstance(book, dict) and not book.get("line"):
            book["line"] = line

    rows = per_match_rows(latest, results, history, records)
    tickets = settle_tickets(parse_tickets(Path(args.reports_dir)), results, latest)
    summary = ticket_summary(tickets)

    # 已完赛但因缺让球盘口线无法结算的场次：明确标注永久缺失，不用赔率反推
    covered = {(row["date"], row["num"]) for row in rows}
    missing_line = []
    for item in build_fixtures(records):
        if not item["result"] or item["key"] in covered:
            continue
        record = item["record"]
        if "让球" not in (record.get("recommendation") or ""):
            continue
        if hhad_line_of(record):
            continue
        missing_line.append(
            f"{item['key'][0]} {item['key'][1]} {record.get('home_team', '')} vs "
            f"{record.get('away_team', '')}（{record.get('recommendation', '')}，"
            f"缺失原因：{hhad_missing_of(record) or '旧记录未记录'}）")
    missing_line_html = ""
    if missing_line:
        missing_line_html = (
            f"<p class='note'>让球盘口线永久缺失，无法结算：共 {len(missing_line)} 场。"
            "这些场次的快照没有 hhad 赔率、旧报告没有让球列、磁盘也没有可回放的原始 "
            "goalLine 数据，无法推导；不补默认盘口、不用赔率反推，永久排除在让球统计外。"
            f"清单：{'；'.join(missing_line)}</p>")

    changed_rows = [row for row in rows if row["changed"]]
    changed_hits = sum(1 for row in changed_rows if row["hit"])
    changed_html = (
        "<p><strong>方向变化场次：</strong>"
        f"变过 n={len(changed_rows)}，其中变了且命中 {changed_hits}、"
        f"变了且落空 {len(changed_rows) - changed_hits}；"
        f"未变 n={len(rows) - len(changed_rows)}，命中 "
        f"{sum(1 for row in rows if not row['changed'] and row['hit'])}。</p>")
    if len(changed_rows) < MIN_SAMPLE:
        changed_html += (f"<p class='note'>方向变化样本 n={len(changed_rows)}<20，"
                         "只记录命中/落空分布，不判断“改方向是否更准”。</p>")

    dimension_lines = dimension_table(build_fixtures(records))
    score_lines = score_table(build_fixtures(records))
    coverage_lines = coverage(fixtures, records)
    score_evaluable = sum(
        1 for item in build_fixtures(records)
        if item["result"] and (item["record"].get("score_pick") or {}).get("status") == "ok")

    out = Path(args.out) if args.out else (
        PROJECT_ROOT / "reports" / f"预测vs赛果_比对_{len(rows)}场.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_html({
        "records": len(records), "fixtures": len(fixtures),
        "resolved": len(results), "rows": rows,
        "missing_line_html": missing_line_html,
        "ticket_summary": summary, "ticket_html": ticket_table_html(tickets),
        "changed_html": changed_html,
        "dimension_html": md_table_html(dimension_lines),
        "dimension_notes": notes_html(dimension_lines),
        "score_html": md_table_html(score_lines),
        "score_notes": notes_html(score_lines),
        "coverage_html": md_table_html(coverage_lines),
        "backfill_html": backfill_html, "backfill_note": backfill_note,
        "score_evaluable": score_evaluable,
    }), encoding="utf-8")

    print(f"[OK] 逐场可评估 n={len(rows)}，命中 {sum(1 for row in rows if row['hit'])}")
    print(f"[OK] 唯一票面 {summary['unique']}，已结算正选 {summary['complete']}，"
          f"投入 {summary['investment']:.0f}，净盈亏 {summary['net']:+.2f}")
    print(f"[OK] 报告已写入: {out}")


if __name__ == "__main__":
    main()
