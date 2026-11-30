"""基础设施层：统一 HTTP 传输、缓存、限流、错误分类与适配器级录制/回放。

只依赖 Python 标准库；不做任何业务解析。
"""
from .http import (
    ERROR_HTTP_4XX, ERROR_HTTP_5XX, ERROR_NETWORK, ERROR_PARSE,
    ERROR_RATE_LIMIT, ERROR_SKIPPED, ERROR_TIMEOUT,
    HttpClient, HttpError, HttpResult, RateLimiter, RequestStats,
    DEFAULT_STATS,
)

__all__ = [
    "ERROR_HTTP_4XX", "ERROR_HTTP_5XX", "ERROR_NETWORK", "ERROR_PARSE",
    "ERROR_RATE_LIMIT", "ERROR_SKIPPED", "ERROR_TIMEOUT",
    "HttpClient", "HttpError", "HttpResult", "RateLimiter", "RequestStats",
    "DEFAULT_STATS",
]
