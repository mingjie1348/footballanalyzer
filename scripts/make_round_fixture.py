"""从真实快照生成离线轮次 fixture（只取已落盘的真实赔率，不编造数据）。

用法：
    python scripts/make_round_fixture.py --date 2026-11-05 --limit 12

输出：tests/fixtures/round_2026-11-05/round.json
fixture 只保留竞彩接口同结构字段，供 main.py --fixture-dir 离线回放；
比分赔率只来自快照 score_pick 中已记录的 Top 选项（真实赔率，选项不全）。
"""
import argparse
import json
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
SNAPSHOT_DIR = PROJECT / "snapshots"
OUT_ROOT = PROJECT / "tests" / "fixtures"

OTHER_LABEL_TO_KEY = {"胜其他": "s1sh", "平其他": "s1sd", "负其他": "s1sa"}


def label_to_key(label: str) -> str:
    if label in OTHER_LABEL_TO_KEY:
        return OTHER_LABEL_TO_KEY[label]
    home, away = label.split(":")
    return f"s{int(home):02d}s{int(away):02d}"


def crs_payload(score_pick) -> dict:
    if not score_pick or score_pick.get("status") != "ok":
        return {}
    payload = {}
    for option in score_pick.get("options") or []:
        try:
            label = str(option["label"])
            price = float(option["odds"])
        except (KeyError, TypeError, ValueError):
            continue
        if price > 1:
            payload[label_to_key(label)] = price
    return payload


def _has_score_options(record) -> bool:
    score_pick = record.get("score_pick") or {}
    return score_pick.get("status") == "ok" and bool(score_pick.get("options"))


def build_round(date_texts, limit: int, anchor_date: str = "", exclude=None) -> dict:
    exclude_keys = set(exclude or [])
    records = []
    sources = []
    for date_text in date_texts:
        path = SNAPSHOT_DIR / f"{date_text}.jsonl"
        if not path.exists():
            raise SystemExit(f"快照文件不存在: {path}")
        sources.append(f"snapshots/{date_text}.jsonl")
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not record.get("jc_odds") or not record.get("match_num"):
                    continue
                records.append(record)

    # 同一场次多次快照时，优先取含比分选项的那次，其次取置信度最高的一次
    unique = {}
    for record in records:
        key = (record.get("match_date"), record.get("match_num"))
        current = unique.get(key)
        if current is None:
            unique[key] = record
            continue
        if _has_score_options(record) and not _has_score_options(current):
            unique[key] = record
        elif _has_score_options(record) == _has_score_options(current):
            if float(record.get("confidence") or 0) > float(current.get("confidence") or 0):
                unique[key] = record

    candidates = [
        item for key, item in unique.items()
        if f"{key[0]}|{key[1]}" not in exclude_keys
    ]
    candidates.sort(key=lambda item: float(item.get("confidence") or 0), reverse=True)

    selected = []
    if anchor_date:
        selected = [item for item in candidates if item.get("match_date") == anchor_date]
    # 不足时用其余比赛日置信度最低的场次补齐，避免额外场次挤掉已含比分选项的场次
    rest = [item for item in candidates if item not in selected]
    rest.sort(key=lambda item: float(item.get("confidence") or 0))
    selected.extend(rest)
    selected = selected[:max(1, limit)]

    matches = []
    for record in selected:
        jc = record["jc_odds"]
        hhad = record.get("hhad_odds") or {}
        item = {
            "matchId": record.get("match_id") or record.get("match_num"),
            "matchNumStr": record.get("match_num"),
            "leagueAbbName": record.get("league", ""),
            "homeTeamAbbName": record.get("home_team", ""),
            "awayTeamAbbName": record.get("away_team", ""),
            "homeRank": "",
            "awayRank": "",
            "matchDate": record.get("match_date", ""),
            "matchTime": record.get("match_time", ""),
            "matchStatus": "Selling",
            "had": {key: float(jc[key]) for key in ("h", "d", "a")},
            "crs": crs_payload(record.get("score_pick")),
        }
        if hhad and hhad.get("line") not in (None, ""):
            item["hhad"] = {
                "h": float(hhad["h"]),
                "d": float(hhad["d"]),
                "a": float(hhad["a"]),
                "goalLine": hhad.get("line"),
            }
        euro = record.get("euro_odds") or {}
        if euro:
            item["externalOdds"] = {
                "home": float(euro["h"]),
                "draw": float(euro["d"]),
                "away": float(euro["a"]),
            }
        matches.append(item)

    return {
        "fixture_schema": "p0-round-v1",
        "source": sources,
        "source_note": "赔率/比分选项均直接取自这些比赛日的真实快照，未补值、未推断",
        "dates": list(date_texts),
        "matches": matches,
    }


def main():
    parser = argparse.ArgumentParser(description="从真实快照生成离线轮次 fixture")
    parser.add_argument("--date", required=True, action="append",
                        help="比赛日 YYYY-MM-DD，可重复传入")
    parser.add_argument("--anchor-date", default="",
                        help="优先全量纳入该比赛日的场次（可保证含比分选项的场次靠前）")
    parser.add_argument("--exclude", action="append", default=[],
                        help="排除某场，格式 YYYY-MM-DD|编号，可重复")
    parser.add_argument("--limit", type=int, default=12, help="最终保留 N 场")
    parser.add_argument("--output-dir", help="输出目录，默认 tests/fixtures/round_<首个日期>")
    args = parser.parse_args()

    payload = build_round(args.date, args.limit, anchor_date=args.anchor_date,
                          exclude=args.exclude)
    first_date = args.date[0]
    out_dir = Path(args.output_dir) if args.output_dir else OUT_ROOT / f"round_{first_date}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "round.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(f"[OK] 已生成 {out_path}（{len(payload['matches'])} 场，来源 {payload['source']}）")


if __name__ == "__main__":
    main()
