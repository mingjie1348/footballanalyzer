"""赛果回填：只读取公开免费赛果源，取不到就留空并记录原因。

原则：
- 没有 Key 不发请求；不使用任何推断、默认值或“看起来像”的比分；
- 请求带超时、重试、每分钟限流和磁盘缓存，Key 只从环境变量读取；
- 赛果优先取常规时间（90 分钟）比分，其次全场比分；加时/点球不改变
  竞彩胜平负口径；
- 只有「比赛日 + 对阵双方」能在数据源唯一匹配时才写入结果，方向不确定
  （主客颠倒、同对阵多条）一律放弃。
"""
import json
import os
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import (
    FOOTBALL_DATA_BASE,
    REAL_STATS_LEARNED_ALIAS_FILE, REAL_STATS_TEAM_ALIAS_FILE,
    RESULTS_CACHE_DIR, RESULTS_CACHE_TTL, RESULTS_COMPETITIONS,
    RESULTS_MAX_DATES_PER_RUN, RESULTS_MAX_RANGE_DAYS,
    RESULTS_RATE_LIMIT_PER_MIN, RESULTS_RETRIES,
    RESULTS_SOURCE_NAME, RESULTS_TODAY_CACHE_TTL, RESULTS_TIMEOUT,
    RESULTS_TOKEN_ENV,
)
from .infra import HttpClient, RateLimiter
from .infra.storage import atomic_write_text
from .data_fetchers.team_mapping import TeamMapper, normalize_name
from .scoring import parse_score_payload, parse_score_text, valid_result
from .snapshots import result_of, resolve_dir, snapshot_lock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CHINA_TZ = timezone(timedelta(hours=8))

REASON_TEXT = {
    "missing_identity": "缺少比赛日或对阵双方",
    "match_not_played": "比赛日尚未到来",
    "league_not_supported": "联赛不在免费赛果源覆盖范围",
    "no_team_alias": "队名未收录，无法安全匹配",
    "source_unavailable": "赛果源不可用（无 Key / 网络失败）",
    "source_forbidden": "赛果源拒绝访问（Key 无效或套餐受限）",
    "not_finished": "数据源显示比赛未结束",
    "postponed": "比赛延期，未结算",
    "cancelled": "比赛取消，未结算",
    "abandoned": "比赛腰斩，未结算",
    "suspended": "比赛中断/暂停，未结算",
    "invalid_score": "数据源未给出有效比分",
    "fd_no_match": "数据源当天无此对阵",
    "home_away_mismatch": "仅匹配到主客颠倒的同对阵，放弃",
    "ambiguous_fixture": "数据源同对阵存在多条，无法唯一确认",
}


def log(message):
    print(message, flush=True)


def parse_score(score: Dict) -> Optional[Tuple[str, str]]:
    """解析常规时间比分；加时/点球数据不能替代竞彩 90 分钟口径。"""
    return parse_score_payload(score)


def _team_names(team) -> set:
    names = set()
    if isinstance(team, dict):
        for key in ("name", "shortName"):
            value = team.get(key)
            if value:
                names.add(normalize_name(str(value)))
    names.discard("")
    return names


def _fixture_date(item: Dict) -> str:
    raw = item.get("utcDate")
    if not raw:
        return ""
    try:
        kickoff = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    return kickoff.astimezone(CHINA_TZ).date().isoformat()


def build_fixture_index(payload: Dict) -> List[Dict]:
    """把 football-data 返回的赛程转成可匹配索引（每场保留双方规范化队名）"""
    entries = []
    if not isinstance(payload, dict):
        return entries
    matches = payload.get("matches")
    if not isinstance(matches, list):
        return entries
    for item in matches:
        if not isinstance(item, dict):
            continue
        home = _team_names(item.get("homeTeam"))
        away = _team_names(item.get("awayTeam"))
        if not home or not away:
            continue
        entries.append({"home": home, "away": away, "item": item,
                        "date": _fixture_date(item)})
    return entries


def match_fixture(entries: List[Dict], home_aliases: List[str],
                  away_aliases: List[str], date_text: Optional[str] = None
                  ) -> Tuple[Optional[Dict], str]:
    """按规范化队名匹配对阵；返回 (entry, same/reversed/not_found/ambiguous)。

    只有唯一命中才返回 entry；同对阵多条或主客颠倒都不猜，交给调用方留空。
    """
    home_norms = {normalize_name(alias) for alias in home_aliases} - {""}
    away_norms = {normalize_name(alias) for alias in away_aliases} - {""}
    if not home_norms or not away_norms:
        return None, "not_found"
    same, reversed_ = [], []
    for entry in entries:
        if date_text and entry.get("date") != date_text:
            continue
        if entry["home"] & home_norms and entry["away"] & away_norms:
            same.append(entry)
        elif entry["home"] & away_norms and entry["away"] & home_norms:
            reversed_.append(entry)
    if len(same) == 1:
        return same[0], "same"
    if len(same) > 1:
        return None, "ambiguous"
    if len(reversed_) == 1:
        return None, "reversed"
    if len(reversed_) > 1:
        return None, "ambiguous"
    return None, "not_found"


def failure(reason: str) -> Dict[str, str]:
    """回填失败：结果字段全部留空，只记录原因"""
    return {
        "result": "", "score": "", "result_source": "",
        "result_updated_at": "", "result_note": reason,
    }


def success(result: str, score: str) -> Dict[str, str]:
    return {
        "result": result,
        "score": score,
        "result_source": RESULTS_SOURCE_NAME,
        "result_updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "result_note": "",
    }


def apply_result_fields(record: Dict, outcome: Dict[str, str]) -> Dict:
    """应用权威赛果；查询失败只更新原因，不覆盖已有赛果。"""
    updated = dict(record)
    result = str(outcome.get("result") or "").strip().lower()
    parsed = parse_score_text(outcome.get("score"))
    if valid_result(result) and parsed is not None and parsed[0] == result:
        values = {
            "result": result,
            "score": parsed[1],
            "result_source": str(outcome.get("result_source") or "").strip(),
            "result_updated_at": str(outcome.get("result_updated_at") or "").strip(),
            "result_note": str(outcome.get("result_note") or "").strip(),
        }
        if values["result_source"] == RESULTS_SOURCE_NAME and values["result_updated_at"]:
            candidate = dict(updated)
            candidate.update(values)
            if result_of(candidate)[0] == result:
                return candidate
    for key in ("result", "score", "result_source", "result_updated_at"):
        updated.setdefault(key, "")
    updated["result_note"] = str(outcome.get("result_note") or "invalid_score")
    return updated


class ResultsFetcher:
    def __init__(self, cache_dir: Optional[str] = None):
        self.token = os.environ.get(RESULTS_TOKEN_ENV, "").strip()
        self.available = bool(self.token)
        self.mapper = TeamMapper(str(PROJECT_ROOT / REAL_STATS_TEAM_ALIAS_FILE),
                                 str(PROJECT_ROOT / REAL_STATS_LEARNED_ALIAS_FILE))
        raw_cache = Path(cache_dir or RESULTS_CACHE_DIR)
        self.cache_root = raw_cache if raw_cache.is_absolute() else PROJECT_ROOT / raw_cache
        self.http = HttpClient(
            "results", retries=RESULTS_RETRIES, backoff=1.0,
            timeout=RESULTS_TIMEOUT,
            limiter=RateLimiter(RESULTS_RATE_LIMIT_PER_MIN),
        )
        self._window_cache: Dict[Tuple[str, str], Optional[Dict]] = {}
        self._date_windows: Dict[str, Tuple[str, str]] = {}
        self._fixture_cache: Dict[Tuple[str, str, str, str], Dict[str, str]] = {}
        # 回放模式不联网，也不需要 Key
        if self.http.replay_dir is not None:
            self.available = True
        self.requests = 0
        self.cache_hits = 0
        self.network_errors = 0
        self.forbidden = False
        self._forbidden_logged = False
        if not self.available:
            log(f"[INFO] 未配置 {RESULTS_TOKEN_ENV}，赛果回填整体跳过（不写任何结果）")

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def plan_dates(self, dates: List[str]) -> None:
        """把需要查询的比赛日合并成日期窗口。

        实测 football-data.org 免费额度对单日查询（dateFrom=dateTo）返回 0 场，
        必须用至少 2 天的区间；这里按最多 7 天一个窗口合并，减少请求次数。
        """
        valid = sorted({date for date in dates if self._valid_date(date)})
        self._date_windows = {}
        if not valid:
            return
        windows: List[Tuple[str, str]] = []
        start = previous = valid[0]
        for date_text in valid[1:]:
            span = (self._parse_date(date_text) - self._parse_date(start)).days
            if span >= RESULTS_MAX_RANGE_DAYS:
                windows.append((start, previous))
                start = date_text
            previous = date_text
        windows.append((start, previous))

        final = []
        for begin, end in windows:
            if begin == end:
                end = self._shift(begin, 1)   # 单日窗口补齐为 2 天，规避数据源限制
            final.append((begin, end))
        for begin, end in final:
            for date_text in valid:
                if begin <= date_text <= end:
                    self._date_windows[date_text] = (begin, end)

    @staticmethod
    def _valid_date(date_text: str) -> bool:
        try:
            datetime.strptime(str(date_text), "%Y-%m-%d")
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _parse_date(date_text: str) -> datetime:
        return datetime.strptime(date_text, "%Y-%m-%d")

    def _shift(self, date_text: str, days: int) -> str:
        return (self._parse_date(date_text) + timedelta(days=days)).strftime("%Y-%m-%d")

    def _cache_path(self, start: str, end: str) -> Path:
        return self.cache_root / "football_data" / f"{start}_{end}.json"

    def _ttl(self, end_text: str) -> int:
        return RESULTS_TODAY_CACHE_TTL if end_text >= self._today() else RESULTS_CACHE_TTL

    def _request_window(self, start: str, end: str) -> Optional[Dict]:
        key = (start, end)
        if key in self._window_cache:
            return self._window_cache[key]
        if not self.available:
            self._window_cache[key] = None
            return None
        if self.forbidden:
            self._window_cache[key] = None
            return None

        cache_path = self._cache_path(start, end)
        params = {
            "competitions": RESULTS_COMPETITIONS,
            "dateFrom": start,
            "dateTo": end,
        }
        url = f"{FOOTBALL_DATA_BASE}/matches?{urllib.parse.urlencode(params)}"
        headers = {"X-Auth-Token": self.token, "Accept": "application/json",
                   "User-Agent": "football-analyzer/1.0"}
        result = self.http.get_json(
            url, kind="window", headers=headers,
            cache_path=cache_path, ttl=self._ttl(end),
        )
        # 缓存优先由统一客户端负责；缓存命中不计入网络请求
        self.requests += result.attempts
        if result.from_cache:
            self.cache_hits += 1
            self._window_cache[key] = result.payload
            return result.payload

        if not result.ok:
            self.network_errors += 1
            error = result.error
            if error is not None and error.status in (401, 403):
                self.forbidden = True
                if not self._forbidden_logged:
                    log(f"[WARN] 赛果源拒绝访问(HTTP {error.status})，"
                        "本次运行停止请求（检查 Key/套餐，不伪造赛果）")
                    self._forbidden_logged = True
            elif error is not None and error.kind == "rate_limit":
                log(f"[WARN] 赛果源持续限流(HTTP 429)，本次窗口放弃 {start}~{end}")
            else:
                log(f"[WARN] 赛果源请求失败 {start}~{end}: "
                    f"{error.message if error else '返回非 JSON'}")
            self._window_cache[key] = None
            return None

        payload = result.payload
        self._window_cache[key] = payload
        return payload

    def _window_entries(self, start: str, end: str) -> Optional[List[Dict]]:
        payload = self._request_window(start, end)
        if payload is None:
            return None
        return build_fixture_index(payload)

    def evaluate_fixture(self, date_text: str, league: str,
                         home_team: str, away_team: str) -> Dict[str, str]:
        """评估一场比赛：能唯一匹配到已结束比赛才返回结果，否则返回原因"""
        key = (date_text, league, home_team, away_team)
        if key in self._fixture_cache:
            return self._fixture_cache[key]

        outcome = self._evaluate_fixture(date_text, league, home_team, away_team)
        self._fixture_cache[key] = outcome
        return outcome

    def _evaluate_fixture(self, date_text: str, league: str,
                          home_team: str, away_team: str) -> Dict[str, str]:
        if not self._valid_date(date_text) or not league or not home_team or not away_team:
            return failure("missing_identity")
        if date_text > self._today():
            return failure("match_not_played")
        meta = self.mapper.league_meta(league)
        code = meta.get("football_data")
        supported = {item.strip() for item in RESULTS_COMPETITIONS.split(",") if item.strip()}
        if not code or code not in supported:
            return failure("league_not_supported")
        if not self.available:
            return failure("source_unavailable")

        home_alias = self.mapper.resolve(league, home_team)
        away_alias = self.mapper.resolve(league, away_team)
        if not home_alias or not away_alias:
            return failure("no_team_alias")

        window = self._date_windows.get(date_text)
        if window is None:
            # 直接调用（未 plan_dates）时退化为 2 天窗口，避免单日查询返回 0
            window = (date_text, self._shift(date_text, 1))
        entries = self._window_entries(*window)
        if entries is None:
            return failure("source_forbidden" if self.forbidden else "source_unavailable")

        entry, status = match_fixture(entries, home_alias["aliases"], away_alias["aliases"],
                                      date_text=date_text)
        if status == "ambiguous":
            return failure("ambiguous_fixture")
        if status == "reversed":
            return failure("home_away_mismatch")
        if status == "not_found" or entry is None:
            return failure("fd_no_match")

        item = entry["item"]
        status = str(item.get("status") or "").upper()
        if status != "FINISHED":
            # 延期/取消/腰斩/中断给出明确原因，避免与“尚未结束”混在一起
            return failure({
                "POSTPONED": "postponed",
                "CANCELLED": "cancelled",
                "ABANDONED": "abandoned",
                "SUSPENDED": "suspended",
            }.get(status, "not_finished"))
        parsed = parse_score(item.get("score") or {})
        if not parsed:
            return failure("invalid_score")
        return success(*parsed)


def _fixture_key(record: Dict) -> Tuple[str, str, str, str]:
    return (
        str(record.get("match_date") or ""),
        str(record.get("league") or ""),
        str(record.get("home_team") or ""),
        str(record.get("away_team") or ""),
    )


def _fields_changed(record: Dict, outcome: Dict[str, str]) -> bool:
    for key, value in outcome.items():
        if str(record.get(key) or "") != str(value or ""):
            return True
    return False


def backfill_directory(snapshot_dir: Optional[str] = None,
                       date_from: Optional[str] = None,
                       date_to: Optional[str] = None,
                       dry_run: bool = False,
                       force: bool = False,
                       max_dates: Optional[int] = None,
                       fetcher: Optional[ResultsFetcher] = None) -> Dict:
    """遍历快照 JSONL 回填赛果；幂等、原子重写，失败只写 result_note。

    已回填的记录默认跳过（force=True 可重查）；同一场的多条快照共享一次
    数据源查询结果，避免重复请求。
    """
    target_dir = resolve_dir(snapshot_dir)
    fetcher = fetcher or ResultsFetcher()
    stats = {
        "snapshot_dir": str(target_dir),
        "files": 0, "records": 0,
        "already_filled_records": 0,
        "filled_records": 0, "unfilled_records": 0,
        "corrected_records": 0, "preserved_records": 0,
        "unique_fixtures": 0, "filled_fixtures": 0,
        "reasons": {}, "reason_fixtures": {},
        "written_files": 0,
        "requests": 0, "cache_hits": 0, "network_errors": 0,
        "dry_run": bool(dry_run),
    }
    if not target_dir.exists():
        log(f"[WARN] 快照库不存在: {target_dir}")
        stats["error"] = "snapshot_dir_missing"
        return stats

    paths = sorted(target_dir.glob("*.jsonl"))
    # 第一遍：确定需要查询的比赛日（避免同一天重复网络请求）
    needed_dates = []
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        record = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if date_from and str(record.get("match_date") or "") < date_from:
                        continue
                    if date_to and str(record.get("match_date") or "") > date_to:
                        continue
                    result, _ = result_of(record)
                    if result and not force:
                        continue
                    date_text = str(record.get("match_date") or "")
                    if date_text and date_text not in needed_dates:
                        needed_dates.append(date_text)
        except OSError as exc:
            log(f"[WARN] 快照文件读取失败 {path.name}: {exc}")

    cap = max(0, int(max_dates or RESULTS_MAX_DATES_PER_RUN))
    skipped_dates = sorted(needed_dates)[cap:]
    needed_dates = sorted(needed_dates)[:cap]
    needed_set = set(needed_dates)
    for date_text in skipped_dates:
        log(f"[WARN] 超出单次回填日期上限 {cap}，暂不查询 {date_text}")

    planner = getattr(fetcher, "plan_dates", None)
    if callable(planner):
        planner([date_text for date_text in needed_dates if date_text <= fetcher._today()])

    scoped_keys = set()
    filled_keys = set()
    reason_keys: Dict[Tuple[str, str, str, str], str] = {}

    # 第一阶段：在锁外查询数据源，逐文件记录每个 fixture 的回填结果。
    # 这样网络请求不会长时间占用锁，后续写入阶段再重新读取文件，避免丢追加。
    outcomes_by_file: Dict[str, Dict[Tuple[str, str, str, str], Dict]] = {}
    for path in paths:
        file_outcomes: Dict[Tuple[str, str, str, str], Dict] = {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                raw_lines = handle.readlines()
        except OSError as exc:
            log(f"[WARN] 快照文件读取失败 {path.name}: {exc}")
            continue
        for raw in raw_lines:
            text = raw.strip()
            if not text:
                continue
            try:
                record = json.loads(text)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            date_text = str(record.get("match_date") or "")
            if date_from and date_text < date_from:
                continue
            if date_to and date_text > date_to:
                continue
            result, _ = result_of(record)
            if result and not force:
                continue
            if date_text not in needed_set:
                continue
            key = _fixture_key(record)
            if key not in file_outcomes:
                file_outcomes[key] = fetcher.evaluate_fixture(*key)
        outcomes_by_file[path.name] = file_outcomes

    # 第二阶段：持锁重新读取并应用结果；追加进来的新记录不受影响。
    with snapshot_lock(target_dir):
        for path in paths:
            stats["files"] += 1
            changed = False
            output_lines = []
            file_outcomes = outcomes_by_file.get(path.name, {})
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    raw_lines = handle.readlines()
            except OSError as exc:
                log(f"[WARN] 快照文件读取失败 {path.name}: {exc}")
                continue

            for raw in raw_lines:
                text = raw.rstrip("\n")
                if not text.strip():
                    output_lines.append(raw)
                    continue
                try:
                    record = json.loads(text)
                except ValueError:
                    output_lines.append(raw)
                    continue
                if not isinstance(record, dict):
                    output_lines.append(raw)
                    continue
                stats["records"] += 1
                date_text = str(record.get("match_date") or "")
                if date_from and date_text < date_from:
                    output_lines.append(raw)
                    continue
                if date_to and date_text > date_to:
                    output_lines.append(raw)
                    continue

                key = _fixture_key(record)
                result, old_score = result_of(record)
                if result and not force:
                    scoped_keys.add(key)
                    filled_keys.add(key)
                    stats["already_filled_records"] += 1
                    output_lines.append(raw)
                    continue
                if date_text not in needed_set:
                    output_lines.append(raw)
                    continue

                outcome = file_outcomes.get(key)
                if outcome is None:
                    # 本阶段新追加、第一阶段尚未查询的记录：保持原样，等下一轮回填
                    output_lines.append(raw)
                    continue

                scoped_keys.add(key)
                updated = apply_result_fields(record, outcome)
                applied_result, applied_score = result_of(updated)
                expected_result = str(outcome.get("result") or "").strip().lower()
                if expected_result and applied_result == expected_result:
                    stats["filled_records"] += 1
                    filled_keys.add(key)
                    if record.get("result") and (result, old_score) != (applied_result, applied_score):
                        stats["corrected_records"] += 1
                else:
                    if result:
                        stats["preserved_records"] += 1
                    else:
                        stats["unfilled_records"] += 1
                    reason = updated.get("result_note", "") or "unknown"
                    stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1
                    reason_keys[key] = reason

                if _fields_changed(record, outcome):
                    changed = True
                    output_lines.append(json.dumps(updated, ensure_ascii=False) + "\n")
                else:
                    output_lines.append(raw)

            if changed and not dry_run:
                try:
                    atomic_write_text(path, "".join(output_lines))
                    stats["written_files"] += 1
                except OSError as exc:
                    log(f"[WARN] 快照写入失败 {path.name}: {exc}")

    stats["requests"] = fetcher.requests
    stats["cache_hits"] = fetcher.cache_hits
    stats["network_errors"] = fetcher.network_errors
    stats["unique_fixtures"] = len(scoped_keys)
    stats["filled_fixtures"] = len(filled_keys)
    reason_fixture_counts: Dict[str, int] = {}
    for reason in reason_keys.values():
        reason_fixture_counts[reason] = reason_fixture_counts.get(reason, 0) + 1
    stats["reason_fixtures"] = reason_fixture_counts
    return stats


def summarize(stats: Dict) -> List[str]:
    """把回填统计转成人类可读的行，供脚本/报告使用"""
    lines = [
        f"快照文件 {stats.get('files', 0)} 个，记录 {stats.get('records', 0)} 条；"
        f"唯一场次 {stats.get('unique_fixtures', 0)} 场",
        f"已回填记录 {stats.get('filled_records', 0)} 条"
        f"（唯一场次 {stats.get('filled_fixtures', 0)} 场），"
        f"原本已回填 {stats.get('already_filled_records', 0)} 条，"
        f"未回填记录 {stats.get('unfilled_records', 0)} 条，"
        f"失败保留旧赛果 {stats.get('preserved_records', 0)} 条，"
        f"修正旧赛果 {stats.get('corrected_records', 0)} 条",
        f"赛果源请求 {stats.get('requests', 0)} 次，缓存命中 {stats.get('cache_hits', 0)} 次，"
        f"网络失败 {stats.get('network_errors', 0)} 次",
    ]
    reasons = stats.get("reasons") or {}
    if reasons:
        ordered = sorted(reasons.items(), key=lambda item: item[1], reverse=True)
        text = "，".join(f"{REASON_TEXT.get(key, key)} {count} 条"
                        for key, count in ordered)
        lines.append("失败原因（按记录数）：" + text)
    fixture_reasons = stats.get("reason_fixtures") or {}
    if fixture_reasons:
        ordered = sorted(fixture_reasons.items(), key=lambda item: item[1], reverse=True)
        text = "，".join(f"{REASON_TEXT.get(key, key)} {count} 场"
                        for key, count in ordered)
        lines.append("失败原因（按唯一场次）：" + text)
    if stats.get("dry_run"):
        lines.append("dry-run：未写入任何快照")
    return lines
