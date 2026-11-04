"""历史报告 HTML 解析（供回填与阈值模拟共用）

只解析报告比赛列表中的结构化字段，不解析票面。分歧度统一调用
MatchAnalyzer._market_cross_check，避免出现第二套计算口径。
"""
import html as html_lib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)
NUM_RE = re.compile(r'<td[^>]*data-label="场次"[^>]*>(.*?)</td>', re.S)
NUM_PLAIN_RE = re.compile(r"<td>(.*?)</td>", re.S)
LEAGUE_RE = re.compile(r'<span class="league-tag">([^<]+)</span>', re.S)
ODDS_CELL_RE = re.compile(r'<td class="odds-cell"[^>]*>([^<]*)</td>', re.S)
PICK_RE = re.compile(r'<span class="pick">([^<]*)</span>', re.S)
CONF_RE = re.compile(r"(?:综合置信度[^0-9]*|置信\s*)([0-9.]+)%")
DIVERGENCE_RE = re.compile(r"分歧\s*([0-9.]+)%")
REPORT_DATE_RE = re.compile(r'<p class="subtitle">([0-9-]+)')
ROW_DATE_RE = re.compile(r'<td[^>]*>(\d{4}-\d{2}-\d{2})<br>')
RUN_TIME_RE = re.compile(r"(\d{8})_(\d{6})")
HHAD_CELL_RE = re.compile(
    r'<td class="hhad-cell"[^>]*>\s*([-+−＋]?\d+(?:\.\d+)?)?\s*'
    r"([0-9]+\.[0-9]+/[0-9]+\.[0-9]+/[0-9]+\.[0-9]+)\s*</td>",
    re.S,
)


@dataclass
class Snapshot:
    path: Path
    report_date: str = ""
    run_time: str = ""
    rows: List = field(default_factory=list)
    total_rows: int = 0
    cross_rows: int = 0
    failed_rows: int = 0
    missing_had_rows: int = 0
    proxy_rows: int = 0
    avoided_rows: int = 0
    note: str = ""


def parse_odds(triplet: str) -> Optional[Dict[str, float]]:
    parts = [p.strip() for p in triplet.split("/")]
    if len(parts) != 3:
        return None
    try:
        odds = {"h": float(parts[0]), "d": float(parts[1]), "a": float(parts[2])}
    except ValueError:
        return None
    if any(value <= 1.0 for value in odds.values()):
        return None
    return odds


def parse_hhad_cell(block: str) -> Optional[Dict[str, object]]:
    """解析让球赔率单元格，形如 '-1 2.10/3.40/3.00'；无该列或无法解析返回 None"""
    match = HHAD_CELL_RE.search(block)
    if not match:
        return None
    odds = parse_odds(match.group(2))
    if not odds:
        return None
    if match.group(1):
        odds["line"] = match.group(1)
    return odds


def direction_of(recommendation: str) -> Optional[str]:
    if "主胜" in recommendation:
        return "h"
    if "平局" in recommendation:
        return "d"
    if "客胜" in recommendation:
        return "a"
    return None


def run_time_from_filename(path: Path) -> str:
    match = RUN_TIME_RE.search(path.stem)
    if not match:
        return ""
    raw = f"{match.group(1)}{match.group(2)}"
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}T{raw[8:10]}:{raw[10:12]}:{raw[12:14]}"


def parse_report(path: Path, analyzer) -> Snapshot:
    from football_analyzer.models import Match, EuroOdds
    from football_analyzer.config import LEAGUE_STABILITY, DEFAULT_LEAGUE_STABILITY

    snapshot = Snapshot(path=path)
    snapshot.run_time = run_time_from_filename(path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        snapshot.note = f"读取失败: {exc}"
        return snapshot

    date_match = REPORT_DATE_RE.search(text)
    snapshot.report_date = date_match.group(1) if date_match else ""

    for block in ROW_RE.findall(text):
        if 'class="league-tag"' not in block:
            continue
        snapshot.total_rows += 1

        num_match = NUM_RE.search(block) or NUM_PLAIN_RE.search(block)
        league_match = LEAGUE_RE.search(block)
        if not num_match or not league_match:
            snapshot.failed_rows += 1
            continue
        num = html_lib.unescape(num_match.group(1)).strip()
        league = html_lib.unescape(league_match.group(1)).strip()

        team_divs = re.findall(r"<div>([^<]*)<small", block)
        if len(team_divs) < 2:
            snapshot.failed_rows += 1
            continue
        home = html_lib.unescape(team_divs[0]).strip()
        away = html_lib.unescape(team_divs[1]).replace("vs", "", 1).strip()

        cells = ODDS_CELL_RE.findall(block)
        if len(cells) < 3:
            snapshot.failed_rows += 1
            continue
        had = parse_odds("/".join(cells[:3]))
        hhad = parse_hhad_cell(block)
        if not had and not hhad:
            snapshot.missing_had_rows += 1
            continue
        euro = parse_odds(cells[3]) if len(cells) >= 4 else None
        if len(cells) < 4:
            snapshot.note = snapshot.note or "旧报告无欧赔列"

        pick_match = PICK_RE.search(block)
        recommendation = pick_match.group(1).strip() if pick_match else ""
        conf_match = CONF_RE.search(block)
        confidence = float(conf_match.group(1)) / 100 if conf_match else 0.0
        row_date_match = ROW_DATE_RE.search(block)
        match_date = row_date_match.group(1) if row_date_match else snapshot.report_date
        avoided = "强分歧·已回避" in block

        direction = direction_of(recommendation)
        hhad_pick = "让球" in recommendation
        if hhad_pick:
            snapshot.proxy_rows += 1
        if hhad_pick and not hhad:
            hhad_missing = "missing_in_source"
        elif hhad_pick and not hhad.get("line"):
            hhad_missing = "no_goal_line_in_source"
        else:
            hhad_missing = ""
        pick_source = hhad if (hhad_pick and hhad) else had
        pick_odds = pick_source.get(direction, 0.0) if (direction and pick_source) else 0.0
        match = Match(
            match_id=num, match_num=num, league=league,
            home_team=home, away_team=away,
            home_rank="", away_rank="", match_date=match_date, match_time="",
            status="Selling", had_odds=had or {}, hhad_odds=hhad or {},
            hhad_line=(str(hhad.get("line") or "") if hhad else ""),
            hhad_missing=hhad_missing,
            external_odds=(EuroOdds(source="报告快照", home=euro["h"],
                                    draw=euro["d"], away=euro["a"]) if euro else None),
            confidence=confidence, recommendation=recommendation,
            analysis_details={
                "league_stability": LEAGUE_STABILITY.get(league, DEFAULT_LEAGUE_STABILITY),
                "pick_odds": pick_odds,
                "pick_type": "hhad" if "让球" in recommendation else "had",
                "avoided_by_report": avoided,
            },
        )
        if euro:
            info = analyzer._market_cross_check(match)
            match.analysis_details["market_divergence"] = info
            snapshot.cross_rows += 1
            if avoided:
                snapshot.avoided_rows += 1
            shown = DIVERGENCE_RE.search(block)
            if info and shown:
                shown_value = float(shown.group(1)) / 100
                if abs(shown_value - info["divergence"]) > 0.0015:
                    snapshot.failed_rows += 1
                    continue
        snapshot.rows.append(match)

    if snapshot.total_rows and snapshot.failed_rows:
        snapshot.note = (snapshot.note + "；" if snapshot.note else "") + \
            f"{snapshot.failed_rows} 行格式解析失败已跳过"
    if snapshot.missing_had_rows:
        snapshot.note = (snapshot.note + "；" if snapshot.note else "") + \
            f"{snapshot.missing_had_rows} 场无可用赔率（胜平负/让球均缺失），已跳过"
    if snapshot.total_rows and snapshot.cross_rows == 0:
        snapshot.note = (snapshot.note + "；" if snapshot.note else "") + \
            "无欧赔数据，不参与模拟"
    return snapshot
