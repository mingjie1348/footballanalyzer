"""结构化快照库：按比赛日分文件追加写入 JSONL。

主流程每轮分析后调用 save_round；结算脚本/模拟脚本通过 load_records 读取。
写盘失败只记录告警，不抛出到主流程。
"""
import hashlib
import json
import math
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .config import (
    SNAPSHOT_DIR,
    SNAPSHOT_LOCK_FILE,
    SNAPSHOT_LOCK_POLL,
    SNAPSHOT_LOCK_STALE_SECONDS,
    SNAPSHOT_LOCK_TIMEOUT,
    RESULTS_SOURCE_NAME,
)
from .infra.storage import atomic_write_text, file_lock
from .lineage import record_lineage
from .analyzers.strategy import pick_probability
from .score_picks import parse_crs
from .scoring import parse_score_text, valid_result

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def log(message):
    print(message, flush=True)


def result_of(record: Dict) -> Tuple[Optional[str], str]:
    """只接受来源可信、时间有效且比分方向一致的已回填赛果。"""
    if not isinstance(record, dict):
        return None, ""
    result = str(record.get("result") or "").strip().lower()
    if not valid_result(result):
        return None, ""
    if str(record.get("result_source") or "").strip() != RESULTS_SOURCE_NAME:
        return None, ""
    updated_at = str(record.get("result_updated_at") or "").strip()
    try:
        datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return None, ""
    parsed = parse_score_text(record.get("score"))
    if parsed is None or parsed[0] != result:
        return None, ""
    return result, parsed[1]


def leg_probability_of(record: Dict) -> Optional[float]:
    """读取快照里的单腿去水概率；旧记录缺失/非法值返回 None。"""
    value = record.get("leg_probability")
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if 0 < value < 1 else None


def crs_odds_of(record: Dict) -> Dict[str, float]:
    """读取完整比分赔率；旧记录没有该字段返回空字典（按未采集处理）。

    保留 31 项原始赔率是为了后续能复算“全选 31 项”等口径，
    读取端不做任何补值或推断。
    """
    raw = record.get("crs_odds")
    if not isinstance(raw, dict):
        return {}
    return parse_crs(raw)


def hhad_missing_of(record: Dict) -> str:
    """读取盘口线缺失原因；旧记录没有该字段返回空字符串（按“未知”处理）"""
    raw = record.get("hhad_missing")
    return str(raw).strip() if raw not in (None, "") else ""


def _line_text(raw) -> str:
    if raw in (None, ""):
        return ""
    text = str(raw).strip().replace("−", "-").replace("＋", "+")
    try:
        value = float(text)
    except ValueError:
        return ""
    return text if math.isfinite(value) else ""


def hhad_line_of(record: Dict) -> str:
    """读取让球盘口线（主队视角，保留符号，如 '-1'）。

    优先读新字段 hhad_line；旧记录没有该字段时回退到 hhad_odds.line。
    两者都缺失或不是有限数值时返回空字符串，不得补成 0 或 -1。
    """
    hhad_odds = record.get("hhad_odds")
    nested_line = hhad_odds.get("line") if isinstance(hhad_odds, dict) else None
    for raw in (record.get("hhad_line"), nested_line):
        text = _line_text(raw)
        if text:
            return text
    return ""


def _pick_direction(recommendation) -> Optional[str]:
    text = str(recommendation or "")
    if "主胜" in text:
        return "h"
    if "平局" in text:
        return "d"
    if "客胜" in text:
        return "a"
    return None


def resolve_dir(snapshot_dir: Optional[str] = None) -> Path:
    raw = Path(snapshot_dir or SNAPSHOT_DIR)
    return raw if raw.is_absolute() else PROJECT_ROOT / raw


@contextmanager
def snapshot_lock(snapshot_dir: Optional[str] = None,
                  timeout: Optional[float] = None,
                  poll: Optional[float] = None):
    """跨进程快照锁：追加写入与回填整文件替换共用同一把锁。"""
    target_dir = resolve_dir(snapshot_dir)
    lock_path = target_dir / SNAPSHOT_LOCK_FILE
    timeout = SNAPSHOT_LOCK_TIMEOUT if timeout is None else timeout
    poll = SNAPSHOT_LOCK_POLL if poll is None else poll
    with file_lock(lock_path, timeout=timeout, poll=poll,
                   stale_seconds=SNAPSHOT_LOCK_STALE_SECONDS):
        yield target_dir


def _run_time_text(run_time) -> str:
    if isinstance(run_time, datetime):
        return run_time.strftime("%Y-%m-%dT%H:%M:%S")
    return str(run_time)


def _odds_payload(odds) -> Optional[Dict[str, float]]:
    if not isinstance(odds, dict):
        return None
    try:
        payload = {key: float(odds[key]) for key in ("h", "d", "a")}
    except (KeyError, TypeError, ValueError):
        return None
    if any(not math.isfinite(value) or value <= 1.0 for value in payload.values()):
        return None
    return payload


def _hhad_payload(odds) -> Optional[Dict[str, object]]:
    """让球胜平负赔率；保留 line 让球数，便于回放和结算"""
    payload = _odds_payload(odds)
    if payload is None:
        return None
    line = _line_text(odds.get("line"))
    if line:
        payload["line"] = line
    return payload


def _score_payload(score_pick) -> Optional[Dict[str, object]]:
    """比分参考快照字段；未进入比分板块的场次写 null/空，便于追溯缺失原因。

    只记录展示用的 Top 选项（选项、赔率、去水概率、排序），不写全量赔率。
    """
    if score_pick is None:
        return None
    options = []
    for option in getattr(score_pick, "options", None) or []:
        try:
            probability = float(option.probability)
            price = float(option.odds)
            rank = int(option.rank)
        except (TypeError, ValueError):
            continue
        if not (0 < probability < 1) or not math.isfinite(price) or price <= 1.0:
            continue
        options.append({
            "rank": rank,
            "label": str(option.label),
            "odds": price,
            "probability": round(probability, 6),
        })
    return {
        "status": str(getattr(score_pick, "status", "") or ""),
        "missing_reason": str(getattr(score_pick, "missing_reason", "") or ""),
        "option_count": int(getattr(score_pick, "option_count", 0) or 0),
        "expected_count": int(getattr(score_pick, "expected_count", 0) or 0),
        # 排序依据固定为“比分赔率去水概率降序”，写入快照便于回读核对
        "rank_basis": "去水概率降序",
        "options": options,
    }


def _crs_payload(raw) -> Optional[Dict[str, float]]:
    """完整比分赔率落盘：31 项按标签排序；无有效赔率写 None（不补值）"""
    if not isinstance(raw, dict):
        return None
    odds = parse_crs(raw)
    if not odds:
        return None
    return {label: round(float(value), 4) for label, value in sorted(odds.items())}


def _euro_payload(external) -> Optional[Dict[str, float]]:
    if not external:
        return None
    try:
        payload = {
            "h": float(external.home),
            "d": float(external.draw),
            "a": float(external.away),
        }
    except (AttributeError, TypeError, ValueError):
        return None
    if any(not math.isfinite(value) or value <= 1.0 for value in payload.values()):
        return None
    return payload


def _record_id(record: Dict) -> str:
    key = "|".join([
        str(record.get("source", "")),
        str(record.get("run_time", "")),
        str(record.get("match_date", "")),
        str(record.get("match_num", "")),
        json.dumps(record.get("jc_odds"), sort_keys=True, ensure_ascii=False),
        json.dumps(record.get("euro_odds"), sort_keys=True, ensure_ascii=False),
        str(record.get("recommendation", "")),
        f"{float(record.get('confidence') or 0):.6f}",
        str(bool(record.get("avoided"))),
    ])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _fixture_id(record: Dict) -> str:
    match_id = str(record.get("match_id") or "").strip()
    if match_id:
        return "match:" + match_id
    identity = "|".join(str(record.get(key) or "") for key in
                        ("match_date", "match_num", "league", "home_team", "away_team"))
    return "fixture:" + hashlib.sha1(identity.encode("utf-8")).hexdigest()[:16]


def record_from_match(match, run_time, source="live", match_date_default="",
                      source_detail="", report_file="", avoided=False,
                      score_pick=None) -> Dict:
    """把一场已分析的比赛转成快照记录；score_pick 为比分参考板块（可为空）"""
    details = match.analysis_details or {}
    divergence = details.get("market_divergence") or {}
    src = details.get("sources") or {}
    pick = _pick_direction(match.recommendation)
    pick_type = details.get("pick_type") or "had"
    try:
        pick_odds = float(details.get("pick_odds") or 0)
    except (TypeError, ValueError):
        pick_odds = 0.0
    leg_probability = None
    if pick and math.isfinite(pick_odds) and pick_odds > 1.0:
        book = getattr(match, "hhad_odds" if pick_type == "hhad" else "had_odds", None)
        payload = _odds_payload(book)
        if payload is not None:
            value = pick_probability(payload, pick, pick_odds)
            if 0 < value < 1:
                leg_probability = round(value, 6)
    real_bits = []
    if src.get("team_form"):
        real_bits.append("form:" + str(src["team_form"]))
    if src.get("h2h"):
        real_bits.append("h2h:" + str(src["h2h"]))
    if real_bits and src.get("transport"):
        real_bits.append(str(src["transport"]))
    record = {
        "run_time": _run_time_text(run_time),
        # 血缘字段为追加式：旧记录没有这三个字段时读取端按“未知”处理
        **record_lineage(),
        "match_date": match.match_date or match_date_default,
        "match_id": getattr(match, "match_id", "") or "",
        "match_num": match.match_num,
        "league": match.league,
        "home_team": match.home_team,
        "away_team": match.away_team,
        "match_time": match.match_time,
        "jc_odds": _odds_payload(match.had_odds),
        "hhad_odds": _hhad_payload(getattr(match, "hhad_odds", None)),
        # 让球盘口线（主队视角，带符号）：新字段；旧记录缺失时读取端回退到 hhad_odds.line。
        # 缺数据写空字符串，表示未采集，绝不补默认盘口。
        "hhad_line": hhad_line_of({
            "hhad_line": getattr(match, "hhad_line", ""),
            "hhad_odds": getattr(match, "hhad_odds", None),
        }),
        # 盘口线缺失原因：只记已知原因，旧记录缺该字段读取端按“未知”处理
        "hhad_missing": str(getattr(match, "hhad_missing", "") or "").strip(),
        "pick_type": details.get("pick_type") or "had",
        "euro_odds": _euro_payload(getattr(match, "external_odds", None)),
        "jc_probs": divergence.get("jc_probs"),
        "euro_probs": divergence.get("external_probs"),
        "divergence": (round(float(divergence["divergence"]), 6)
                       if divergence.get("divergence") is not None else None),
        "flag": divergence.get("flag", ""),
        "recommendation": match.recommendation,
        "confidence": round(float(match.confidence or 0), 6),
        # 单腿去水概率：所选市场的三项赔率归一化后的方向概率；
        # 无推荐或赔率非法时写 null，旧记录缺该字段视为未采集。
        "leg_probability": leg_probability,
        # 比分参考（独立板块，不占资金、不参与串关）：未进入板块的场次为 None；
        # 无比分赔率的场次 status=missing 并写明原因，绝不填充。
        "score_pick": _score_payload(score_pick),
        # 完整比分赔率（31 项）落盘，供后续复算“全选 31 项”等口径；
        # 旧记录缺该字段读取端返回空字典，不得用推荐选项反推全量赔率。
        "crs_odds": _crs_payload(getattr(match, "crs_odds", None)),
        # 写入侧预留赛果字段：赛后由 scripts/backfill_results.py 回填；
        # 空值表示“未回填”，读取方不得当成默认赛果使用。
        "result": "",
        "score": "",
        "result_source": "",
        "result_updated_at": "",
        "result_note": "",
        # 维度方向/评分快照：供后续按维度统计命中率，旧记录缺失属正常情况
        "scores": details.get("scores") or {},
        "directions": details.get("directions") or {},
        "real_stats": " ".join(real_bits),
        "no_source": src.get("no_source", ""),
        "avoided": bool(avoided),
        "source": source,
        "source_detail": source_detail,
        "report_file": report_file,
    }
    record["fixture_id"] = _fixture_id(record)
    return record


def _match_key(match):
    return match.match_id or match.match_num


def save_round(matches, strategy, run_time=None, source="live",
               match_date_default="", source_detail="", report_file="",
               snapshot_dir: Optional[str] = None) -> Dict[str, int]:
    """写入一轮分析的快照；任何异常都在内部吞掉，返回统计。

    report_file 必须是本轮真实生成/即将生成的报告路径；路径未知时传空字符串，
    不得写入“待定”“unknown”等占位值。
    """
    result = {"written": 0, "skipped": 0, "errors": 0}
    try:
        avoided_keys = {item.get("match_num") for item in
                        (getattr(strategy, "excluded_matches", None) or [])}
        score_map = {}
        for pick in getattr(strategy, "score_picks", None) or []:
            key = getattr(pick, "match_id", "") or getattr(pick, "match_num", "")
            if key:
                score_map[key] = pick
            if getattr(pick, "match_num", ""):
                score_map.setdefault(pick.match_num, pick)
        records = [
            record_from_match(
                match,
                run_time or datetime.now(),
                source=source,
                match_date_default=match_date_default,
                source_detail=source_detail,
                report_file=report_file,
                avoided=_match_key(match) in avoided_keys or match.match_num in avoided_keys,
                score_pick=score_map.get(_match_key(match)),
            )
            for match in matches
        ]
        written, skipped = append_records(records, snapshot_dir=snapshot_dir)
        result["written"] = written
        result["skipped"] = skipped
        if written or skipped:
            log(f"[OK] 快照已写入 {written} 条（跳过重复 {skipped} 条）")
        return result
    except Exception as exc:  # 快照失败不能影响主流程
        result["errors"] = 1
        log(f"[WARN] 快照写入失败，主流程继续: {exc}")
        return result


def append_records(records: Iterable[Dict], snapshot_dir: Optional[str] = None,
                   dedupe: bool = True) -> Tuple[int, int]:
    """按 match_date 分组追加写入；返回 (写入数, 跳过重复数)"""
    target_dir = resolve_dir(snapshot_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    grouped: Dict[str, List[Dict]] = {}
    for record in records:
        record = dict(record)
        record.setdefault("fixture_id", _fixture_id(record))
        record.setdefault("record_id", _record_id(record))
        date_key = record.get("match_date") or record.get("run_time", "")[:10] or "unknown"
        grouped.setdefault(date_key, []).append(record)

    written = skipped = 0
    # 读取已有序号与追加写入必须在同一把锁内完成，否则并发轮次会重复/丢失记录
    with snapshot_lock(target_dir):
        for date_key, items in grouped.items():
            path = target_dir / f"{date_key}.jsonl"
            existing = set()
            if dedupe and path.exists():
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        try:
                            record = json.loads(line)
                        except (ValueError, TypeError):
                            continue
                        if isinstance(record, dict):
                            existing.add(record.get("record_id"))
            with open(path, "a", encoding="utf-8") as handle:
                for record in items:
                    if dedupe and record["record_id"] in existing:
                        skipped += 1
                        continue
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    existing.add(record["record_id"])
                    written += 1
    return written, skipped


def load_records(snapshot_dir: Optional[str] = None,
                 date_from: Optional[str] = None,
                 date_to: Optional[str] = None) -> List[Dict]:
    """读取快照记录；按 match_date 过滤（含边界）"""
    target_dir = resolve_dir(snapshot_dir)
    if not target_dir.exists():
        log(f"[WARN] 快照库不存在: {target_dir}")
        return []

    records = []
    for path in sorted(target_dir.glob("*.jsonl")):
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    log(f"[WARN] 快照行解析失败，已跳过: {path.name}")
                    continue
                if not isinstance(record, dict):
                    log(f"[WARN] 快照行不是 JSON 对象，已跳过: {path.name}")
                    continue
                match_date = str(record.get("match_date") or "")
                if date_from and match_date < date_from:
                    continue
                if date_to and match_date > date_to:
                    continue
                records.append(record)
    return records


def baseline_records_by_match(snapshot_dir: Optional[str] = None) -> Dict[object, Dict]:
    """同一场比赛取最早一条有概率数据的快照，作为盘口漂移基准。

    键同时使用 match_id 与 (match_date, match_num)：竞彩场次编号每周重复，
    只按编号聚合会把上一周同编号比赛当成基准。只使用真实落盘记录；
    没有历史时返回空字典，分析层会自动跳过漂移维度。
    """
    baseline: Dict[object, Dict] = {}
    for record in load_records(snapshot_dir):
        if not record.get("jc_probs"):
            continue
        num = record.get("match_num")
        if not num:
            continue
        keys = [(record.get("match_date", ""), num)]
        match_id = record.get("match_id")
        if match_id:
            keys.append(match_id)
        for key in keys:
            current = baseline.get(key)
            if current is None or record.get("run_time", "") <= current.get("run_time", ""):
                baseline[key] = record
    return baseline
