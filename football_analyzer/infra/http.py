"""统一 HTTP 客户端（仅标准库）。

适配器只保留 URL/参数/鉴权/解析；传输、重试退避、限流桶、磁盘缓存、
负缓存、错误分类与请求计数全部集中在这里。

适配器级录制/回放：
- 设置 FA_ADAPTER_RECORD_DIR（或显式传 record_dir）后，每个逻辑请求都会把
  真实响应（live 或磁盘缓存）写成 <dir>/<source>/<kind>/<sha1(url)[:16]>.json；
- 设置 FA_ADAPTER_REPLAY_DIR（或显式传 replay_dir）后，同一 key 的请求直接
  回放录制响应，不联网；回放同样计入请求计数。
- key 与 real_stats 历史磁盘缓存一致（sha1(url) 前 16 位），保证旧缓存可读。
"""
import hashlib
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional

from .storage import atomic_write_json

ERROR_NETWORK = "network"
ERROR_TIMEOUT = "timeout"
ERROR_HTTP_4XX = "http_4xx"
ERROR_HTTP_5XX = "http_5xx"
ERROR_RATE_LIMIT = "rate_limit"
ERROR_PARSE = "parse"
ERROR_NEGATIVE_CACHE = "negative_cache"
ERROR_FIXTURE_MISSING = "fixture_missing"
ERROR_SKIPPED = "skipped"

_RECORD_ENV = "FA_ADAPTER_RECORD_DIR"
_REPLAY_ENV = "FA_ADAPTER_REPLAY_DIR"


def log(msg):
    print(msg, flush=True)


def url_key(url: str) -> str:
    """历史缓存与录制文件统一的 key：sha1(url) 前 16 位。"""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


class HttpError(Exception):
    """传输层错误；kind 用于适配器降级决策，status 为 HTTP 状态码（如有）。"""

    def __init__(self, kind: str, message: str = "", status: Optional[int] = None):
        super().__init__(message or kind)
        self.kind = kind
        self.message = message or kind
        self.status = status

    @property
    def retryable(self) -> bool:
        if self.kind == ERROR_RATE_LIMIT:
            return True
        if self.kind in (ERROR_NETWORK, ERROR_TIMEOUT, ERROR_PARSE, ERROR_HTTP_5XX):
            return True
        if self.kind == ERROR_HTTP_4XX:
            return self.status not in (401, 403, 404, 410)
        return False

    @property
    def negative(self) -> bool:
        """服务端明确确认「没有这个对象」，可写负缓存。"""
        return self.kind == ERROR_HTTP_4XX and self.status in (404, 410)


class RateLimiter:
    """滑动窗口限流：按分钟配额排队，命中 429 后整体退避。"""

    def __init__(self, per_minute: int):
        self.per_minute = max(1, int(per_minute))
        self.stamps: deque = deque()
        self.cooldown_until = 0.0

    def backoff(self, seconds: float):
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)

    def wait(self):
        now = time.monotonic()
        if now < self.cooldown_until:
            sleep_for = self.cooldown_until - now
            log(f"[INFO] 限流退避中，等待 {sleep_for:.1f}s")
            time.sleep(sleep_for)
            now = time.monotonic()
        while self.stamps and now - self.stamps[0] >= 60.0:
            self.stamps.popleft()
        if len(self.stamps) >= self.per_minute:
            sleep_for = 60.0 - (now - self.stamps[0]) + 0.5
            if sleep_for > 0:
                log(f"[INFO] 接近 API 限流，等待 {sleep_for:.1f}s")
                time.sleep(sleep_for)
            now = time.monotonic()
            while self.stamps and now - self.stamps[0] >= 60.0:
                self.stamps.popleft()
        self.stamps.append(now)


class RequestStats:
    """按 source:kind 累计请求行为，供测试断言与运行报告。"""

    FIELDS = ("calls", "cache_hits", "negative_hits", "retries",
              "replay_hits", "statuses")

    def __init__(self):
        self._rows: Dict[str, Dict] = {}
        self._lock = threading.Lock()

    def record(self, source: str, kind: str, *, calls: int = 0,
               cache_hits: int = 0, negative_hits: int = 0, retries: int = 0,
               replay_hits: int = 0, status: str = ""):
        key = f"{source}:{kind}"
        with self._lock:
            row = self._rows.setdefault(key, {
                "calls": 0, "cache_hits": 0, "negative_hits": 0,
                "retries": 0, "replay_hits": 0, "statuses": {},
            })
            row["calls"] += int(calls)
            row["cache_hits"] += int(cache_hits)
            row["negative_hits"] += int(negative_hits)
            row["retries"] += int(retries)
            row["replay_hits"] += int(replay_hits)
            if status:
                row["statuses"][status] = row["statuses"].get(status, 0) + 1

    def get(self, source: str, kind: str) -> Dict:
        with self._lock:
            row = self._rows.get(f"{source}:{kind}")
            if row is None:
                return {"calls": 0, "cache_hits": 0, "negative_hits": 0,
                        "retries": 0, "replay_hits": 0, "statuses": {}}
            return {
                "calls": row["calls"],
                "cache_hits": row["cache_hits"],
                "negative_hits": row["negative_hits"],
                "retries": row["retries"],
                "replay_hits": row["replay_hits"],
                "statuses": dict(row["statuses"]),
            }

    def snapshot(self) -> Dict[str, Dict]:
        with self._lock:
            return {
                key: {**row, "statuses": dict(row["statuses"])}
                for key, row in self._rows.items()
            }

    def reset(self):
        with self._lock:
            self._rows.clear()


DEFAULT_STATS = RequestStats()


class HttpResponse:
    def __init__(self, status: int, body: bytes, headers: Optional[Dict] = None):
        self.status = status
        self.body = body
        self.headers = headers or {}


class UrllibTransport:
    """真实网络传输；opener 用于需要 Cookie 的竞彩官网会话。"""

    def fetch(self, url: str, headers: Optional[Dict] = None,
              timeout: float = 15, opener=None) -> HttpResponse:
        request = urllib.request.Request(url, headers=headers or {})
        open_fn = opener.open if opener is not None else urllib.request.urlopen
        with open_fn(request, timeout=timeout) as resp:
            return HttpResponse(
                getattr(resp, "status", 200), resp.read(),
                dict(getattr(resp, "headers", {}) or {}),
            )


class HttpResult:
    def __init__(self, payload=None, text=None, error: Optional[HttpError] = None,
                 attempts: int = 0, from_cache: bool = False,
                 from_negative: bool = False, from_replay: bool = False,
                 status: str = "", headers: Optional[Dict] = None):
        self.payload = payload
        self.text = text
        self.error = error
        self.attempts = attempts
        self.from_cache = from_cache
        self.from_negative = from_negative
        self.from_replay = from_replay
        self.status = status
        self.headers = headers or {}

    @property
    def ok(self) -> bool:
        return self.error is None


class HttpClient:
    def __init__(self, source: str, *, retries: int = 3, backoff: float = 1.0,
                 timeout: float = 15, limiter: Optional[RateLimiter] = None,
                 stats: Optional[RequestStats] = None,
                 replay_dir=None, record_dir=None,
                 transport: Optional[UrllibTransport] = None,
                 sleep: Optional[Callable[[float], None]] = None,
                 negative_ttl: float = 0, max_backoff: float = 8.0,
                 rate_limit_backoff: float = 60.0):
        self.source = source
        self.retries = max(1, int(retries))
        self.backoff = float(backoff)
        self.timeout = float(timeout)
        self.limiter = limiter
        self.stats = stats or DEFAULT_STATS
        self.record_dir = self._resolve_dir(record_dir, _RECORD_ENV)
        self.replay_dir = self._resolve_dir(replay_dir, _REPLAY_ENV)
        self.transport = transport or UrllibTransport()
        self.sleep = sleep or time.sleep
        self.negative_ttl = float(negative_ttl)
        self.max_backoff = float(max_backoff)
        self.rate_limit_backoff = float(rate_limit_backoff)

    @staticmethod
    def _resolve_dir(explicit, env_name: str):
        raw = explicit
        if raw is None:
            raw = os.environ.get(env_name, "").strip()
        if not raw:
            return None
        return Path(raw)

    # ---------- 缓存 ----------
    @staticmethod
    def read_json_cache(path: Optional[Path], ttl: Optional[float]):
        if path is None:
            return None
        try:
            if not path.exists():
                return None
            if ttl is not None and time.time() - path.stat().st_mtime > float(ttl):
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _validated(payload: dict, validator: Optional[Callable[[dict], bool]]) -> bool:
        if validator is None:
            return True
        try:
            return bool(validator(payload))
        except Exception:
            return False

    @staticmethod
    def write_json_cache(path: Optional[Path], payload: dict):
        if path is None or not isinstance(payload, dict):
            return
        try:
            atomic_write_json(path, payload)
        except OSError:
            pass

    def _negative_path(self, cache_path: Optional[Path],
                       negative_path) -> Optional[Path]:
        if negative_path:
            return Path(negative_path)
        if cache_path is not None and self.negative_ttl > 0:
            return cache_path.with_name(cache_path.name + ".negative")
        return None

    # ---------- 录制 / 回放 ----------
    def _record_path(self, kind: str, url: str, root: Optional[Path] = None) -> Path:
        base = Path(root or self.record_dir)
        return base / self.source / kind / f"{url_key(url)}.json"

    def _write_record(self, kind: str, url: str, status: int, payload,
                      text: Optional[str], origin: str):
        if self.record_dir is None:
            return
        path = self._record_path(kind, url)
        entry = {
            "url": url,
            "source": self.source,
            "kind": kind,
            "status": int(status),
            "origin": origin,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "body": payload if payload is not None else text,
        }
        try:
            atomic_write_json(path, entry)
        except OSError:
            pass

    def _replay(self, kind: str, url: str) -> Optional[dict]:
        if self.replay_dir is None:
            return None
        path = self._record_path(kind, url, self.replay_dir)
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict):
            return None
        if (entry.get("source") != self.source or entry.get("kind") != kind
                or entry.get("url") != url):
            return None
        recorded_at = str(entry.get("recorded_at") or "").strip()
        try:
            datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
        except ValueError:
            return None
        try:
            raw_status = entry.get("status")
            if isinstance(raw_status, bool) or not isinstance(raw_status, (int, str)):
                return None
            status = int(raw_status)
        except (TypeError, ValueError, OverflowError):
            return None
        return entry if 200 <= status < 300 else None

    # ---------- 主流程 ----------
    def request(self, url: str, *, kind: str, headers: Optional[Dict] = None,
                cache_path=None, ttl: Optional[float] = None,
                negative_path=None, expect_json: bool = True,
                before_attempt: Optional[Callable[[], None]] = None,
                opener=None,
                cache_validate: Optional[Callable[[dict], bool]] = None,
                network_gate: Optional[Callable[[], bool]] = None) -> HttpResult:
        headers = headers or {}
        cache_path = Path(cache_path) if cache_path else None

        cached = self.read_json_cache(cache_path, ttl)
        if cached is not None and self._validated(cached, cache_validate):
            self.stats.record(self.source, kind, cache_hits=1, status="cache")
            if self.record_dir is not None:
                self._write_record(kind, url, 200, cached, None, "disk_cache")
            return HttpResult(payload=cached, from_cache=True, status="cache",
                              attempts=0)

        neg_path = self._negative_path(cache_path, negative_path)
        if neg_path is not None and self.negative_ttl > 0:
            try:
                fresh = (neg_path.exists() and
                         time.time() - neg_path.stat().st_mtime <= self.negative_ttl)
            except OSError:
                fresh = False
            if fresh:
                self.stats.record(self.source, kind, negative_hits=1, status="negative")
                return HttpResult(
                    error=HttpError(ERROR_NEGATIVE_CACHE, "负缓存命中"),
                    from_negative=True, status="negative")

        replayed = self._replay(kind, url)
        if replayed is None:
            if self.replay_dir is not None:
                self.stats.record(self.source, kind, status="fixture_missing")
                return HttpResult(
                    error=HttpError(ERROR_FIXTURE_MISSING, "回放记录缺失或损坏"),
                    status="fixture_missing")
        else:
            body = replayed.get("body")
            payload = body if isinstance(body, dict) else None
            text = body if isinstance(body, str) else None
            error = None
            if expect_json and payload is None:
                error = HttpError(ERROR_PARSE, "录制响应不是 JSON 对象")
            elif expect_json and not self._validated(payload, cache_validate):
                error = HttpError(ERROR_PARSE, "录制响应未通过校验")
            self.stats.record(self.source, kind, calls=1, replay_hits=1,
                              status="replay_ok" if error is None else "replay_error")
            if error is None:
                self.write_json_cache(cache_path, payload)
            return HttpResult(payload=payload, text=text, error=error, attempts=1,
                              from_replay=True,
                              status="replay_ok" if error is None else "replay_error")

        if network_gate is not None and not network_gate():
            self.stats.record(self.source, kind, status="skipped")
            return HttpResult(error=HttpError(ERROR_SKIPPED, "预算/额度不足，跳过"),
                              status="skipped")

        last_error: Optional[HttpError] = None
        attempts = 0
        for attempt in range(1, self.retries + 1):
            attempts = attempt
            if self.limiter is not None:
                self.limiter.wait()
            try:
                if before_attempt is not None:
                    before_attempt()
                response = self.transport.fetch(
                    url, headers=headers, timeout=self.timeout, opener=opener)
                if response.status and response.status >= 400:
                    raise HttpError(
                        ERROR_RATE_LIMIT if response.status == 429 else
                        ERROR_HTTP_4XX if response.status < 500 else ERROR_HTTP_5XX,
                        f"HTTP {response.status}", status=response.status)
                text = response.body.decode("utf-8", errors="replace")
                payload = None
                if expect_json:
                    payload = json.loads(text)
                    if not isinstance(payload, dict):
                        raise HttpError(ERROR_PARSE, "响应不是 JSON 对象")
                    if not self._validated(payload, cache_validate):
                        last_error = HttpError(ERROR_PARSE, "实时响应未通过校验")
                        break
                self.write_json_cache(cache_path, payload)
                if self.record_dir is not None:
                    self._write_record(kind, url, response.status or 200, payload,
                                       text, "live")
                self.stats.record(self.source, kind, calls=attempts,
                                  retries=attempts - 1, status="ok")
                return HttpResult(payload=payload, text=text, attempts=attempts,
                                  status="ok", headers=response.headers)
            except Exception as exc:  # noqa: BLE001 统一分类后由适配器降级
                last_error = self._classify(exc)
                if not last_error.retryable or attempt >= self.retries:
                    break
                self._wait_before_retry(last_error, attempt)

        if last_error is None:
            last_error = HttpError(ERROR_NETWORK, "未知网络错误")
        if last_error.negative:
            self._write_negative(neg_path, last_error)
        self.stats.record(self.source, kind, calls=attempts,
                          retries=max(0, attempts - 1), status=last_error.kind)
        return HttpResult(error=last_error, attempts=attempts, status=last_error.kind)

    def get_json(self, url: str, **kwargs) -> HttpResult:
        kwargs["expect_json"] = True
        return self.request(url, **kwargs)

    def get_text(self, url: str, **kwargs) -> HttpResult:
        kwargs["expect_json"] = False
        return self.request(url, **kwargs)

    def _wait_before_retry(self, error: HttpError, attempt: int):
        if error.kind == ERROR_RATE_LIMIT:
            if self.limiter is not None:
                self.limiter.backoff(self.rate_limit_backoff)
            self.sleep(self.rate_limit_backoff)
            return
        wait = min(self.backoff * attempt, self.max_backoff)
        log(f"[WARN] {self.source} 请求失败({error.kind})，{wait:.1f}s 后重试")
        self.sleep(wait)

    @staticmethod
    def _classify(exc: Exception) -> HttpError:
        if isinstance(exc, HttpError):
            return exc
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 429:
                return HttpError(ERROR_RATE_LIMIT, "HTTP 429", status=429)
            if 400 <= exc.code < 500:
                return HttpError(ERROR_HTTP_4XX, f"HTTP {exc.code}", status=exc.code)
            return HttpError(ERROR_HTTP_5XX, f"HTTP {exc.code}", status=exc.code)
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return HttpError(ERROR_TIMEOUT, "请求超时")
        if isinstance(exc, urllib.error.URLError) and isinstance(
                getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
            return HttpError(ERROR_TIMEOUT, "请求超时")
        if isinstance(exc, ValueError):
            return HttpError(ERROR_PARSE, "响应解析失败")
        return HttpError(ERROR_NETWORK, f"网络错误: {exc}")

    def _write_negative(self, path: Optional[Path], error: HttpError):
        if path is None or self.negative_ttl <= 0:
            return
        try:
            atomic_write_json(path, {
                "kind": error.kind, "status": error.status,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
        except OSError:
            pass
