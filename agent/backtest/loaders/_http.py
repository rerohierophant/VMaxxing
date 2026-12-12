"""Shared HTTP helpers for direct-API loaders: per-host throttling + JSON/CSV GET.

Several free providers — Eastmoney most notably — rate-limit by source IP and
will temporarily ban a client that bursts requests. Rather than scatter sleep
calls across loaders, every ban-prone call routes through :func:`throttled_get`
here, which enforces a minimum spacing between consecutive requests to the same
*host bucket* (plus a little jitter so concurrent workers don't lock-step) and
reuses one :class:`requests.Session` per process so TCP/TLS setup is amortized.

This module is intentionally provider-agnostic: it knows nothing about
Eastmoney/Sina/Stooq field layouts, only how to space requests politely. A
loader picks its own ``host_key`` and ``min_interval`` and stays ignorant of
the locking mechanics.

All spacing is best-effort and process-local — it does not coordinate across
machines. For batch jobs raise the relevant ``*_MIN_INTERVAL`` env var.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from typing import Any

import requests
from requests.exceptions import (
    ChunkedEncodingError,
    ConnectTimeout,
    ConnectionError,
    ProxyError,
    ReadTimeout,
)

from backtest.loaders.base import positive_env_float

logger = logging.getLogger(__name__)


class SourceUnavailable(requests.RequestException):
    """Raised when a data source is intentionally skipped (e.g. its required
    proxy is known to be down). Carries a clean, demo-safe message instead of a
    raw network traceback."""

# Transient network conditions that are worth retrying. The big one in practice
# is ProxyError: a flaky local proxy (ClashX, a corporate or IDE-injected proxy)
# will intermittently drop the connection, which surfaces as a burst of "Unable
# to connect to proxy" errors even though the upstream host is perfectly
# reachable. Retrying against a direct (no-proxy) path recovers transparently
# because every provider we hit is also reachable without the proxy.
_TRANSIENT = (
    ProxyError,
    ConnectTimeout,
    ReadTimeout,
    ConnectionError,
    ChunkedEncodingError,
)

# Per-attempt ceiling for a direct retry. Eastmoney's push2 host is reachable
# without a proxy but is slower (~10-12s), so the default socket timeout is
# raised for the fallback leg to avoid a false ReadTimeout.
_DIRECT_TIMEOUT = 25.0

# Default User-Agent. Many free quote endpoints reject the bare urllib/requests
# UA, so we present a normal desktop browser string. Loaders may override.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Upper bound on the random jitter (seconds) added on top of the configured
# minimum interval, so parallel callers de-synchronize instead of all firing
# the instant the interval elapses.
_JITTER_MAX_S = 0.4


class HostThrottle:
    """Process-wide minimum-spacing gate keyed by an arbitrary host bucket.

    One instance guards all callers; ``wait(bucket, min_interval)`` blocks until
    at least ``min_interval`` seconds (plus jitter) have elapsed since the last
    request tagged with the same ``bucket``. The lock is held only for the
    bookkeeping arithmetic, not across the sleep, so distinct buckets never block
    one another.
    """

    def __init__(self) -> None:
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, bucket: str, min_interval: float) -> None:
        """Block until ``bucket`` is allowed to fire again, then record the slot.

        The *reserved fire time* — jitter included — is what gets stored, so the
        next caller spaces off this caller's actual fire instant rather than an
        earlier un-jittered one. This keeps consecutive requests at least
        ``min_interval`` apart even when many callers burst concurrently (the
        exact scenario the throttle exists for); the jitter only ever pushes a
        slot later, never earlier.
        """
        if min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            last = self._last.get(bucket)
            if last is None or now >= last + min_interval:
                # Slot is free right now — fire immediately, no jitter needed.
                fire_at = now
            else:
                # Chain off the previous reservation and add jitter to desync
                # concurrent callers, baking the jitter into the stored slot.
                fire_at = last + min_interval + random.uniform(0.0, _JITTER_MAX_S)
            self._last[bucket] = fire_at
        sleep_for = fire_at - time.monotonic()
        if sleep_for > 0:
            time.sleep(sleep_for)


# One shared gate for the whole process.
_THROTTLE = HostThrottle()

# Per-process session reuse, keyed by host bucket so different providers keep
# independent connection pools and cookie jars.
_SESSIONS: dict[str, requests.Session] = {}
_SESSIONS_LOCK = threading.Lock()

# A second, proxy-disabled session per bucket. When the env proxy is flaky we
# retry the exact same request through this session (trust_env=False) so a
# dead/flapping local proxy never takes the whole data layer down — every host
# we depend on is also reachable directly.
_DIRECT_SESSIONS: dict[str, requests.Session] = {}


def _session_for(bucket: str) -> requests.Session:
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(bucket)
        if session is None:
            session = requests.Session()
            _SESSIONS[bucket] = session
        return session


def _direct_session_for(bucket: str) -> requests.Session:
    with _SESSIONS_LOCK:
        session = _DIRECT_SESSIONS.get(bucket)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            _DIRECT_SESSIONS[bucket] = session
        return session


def _max_http_retries() -> int:
    """Number of transient-failure retries before giving up (env-overridable)."""
    return int(positive_env_float("VIBE_TRADING_HTTP_RETRIES", 3.0))


def _http_backoff(attempt: int) -> float:
    """Small, growing pause between retries so a flapping proxy can recover."""
    return min(0.4 * attempt, 2.0)


def _is_transient(exc: Exception) -> bool:
    """True if ``exc`` (or any exception in its ``__cause__``/``__context__``
    chain) is a retryable transient network error.

    A flaky proxy rarely raises a bare :class:`ProxyError`; instead the failed
    CONNECT surfaces as a wrapped :class:`ConnectionError` whose cause is a
    low-level ``RemoteDisconnected``/``Remote end closed connection``. Walking
    the cause chain catches both shapes.
    """
    seen = set()
    node: Exception | None = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        if isinstance(node, _TRANSIENT):
            return True
        # urllib3's RemoteDisconnected (and friends) sometimes survive as a
        # wrapped cause rather than a directly-importable class. Match by name
        # or by the canonical "Remote end closed connection" message.
        name = type(node).__name__
        text = str(node)
        if name in ("RemoteDisconnected", "ProtocolError", "ConnectionResetError") \
                or "Remote end closed" in text \
                or "Connection aborted" in text \
                or "Connection reset" in text:
            return True
        node = node.__cause__ or node.__context__
    return False


def resolve_min_interval(env_name: str, default: float) -> float:
    """Resolve a per-provider minimum request interval from the environment.

    Args:
        env_name: Env var carrying an override in seconds (e.g.
            ``VIBE_TRADING_EASTMONEY_MIN_INTERVAL``).
        default: Fallback interval when the env var is absent or invalid.

    Returns:
        The override when it parses to a positive float, else ``default``.
    """
    return positive_env_float(env_name, default)


def throttled_get(
    url: str,
    *,
    host_key: str,
    min_interval: float,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> requests.Response:
    """GET ``url`` after waiting out the per-host minimum interval.

    Args:
        url: Fully-qualified request URL.
        host_key: Throttle/session bucket. All calls sharing a key are spaced
            by ``min_interval`` and reuse one session.
        min_interval: Minimum seconds between consecutive calls to ``host_key``.
        params: Optional query parameters.
        headers: Optional headers merged over the default browser UA.
        timeout: Per-request socket timeout in seconds.

    Returns:
        The :class:`requests.Response`; the caller decides how to parse it.

    Raises:
        requests.RequestException: Re-raised after all transient-failure retries
            are exhausted. The transient set (proxy flaps, connection resets,
            timeouts) is retried with a direct (no-proxy) fallback leg so a flaky
            local proxy cannot black out the data layer.
    """
    merged_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        merged_headers.update(headers)
    _THROTTLE.wait(host_key, min_interval)

    # Graceful opt-out for Eastmoney: it is only reachable through the user's
    # local proxy on this machine, and when that proxy is down there is nothing
    # to retry against. The demo launcher's preflight sets VMAX_EASTMONEY_OFF=1
    # when it detects Eastmoney is unreachable, so we skip the network attempt
    # entirely and surface a clean, non-scary error instead of a storm of
    # ProxyError/RemoteDisconnected tracebacks in the TUI.
    if (
        os.environ.get("VMAX_EASTMONEY_OFF") == "1"
        and "eastmoney" in (host_key or url)
    ):
        raise SourceUnavailable(
            "EastMoney 数据源当前不可用（需本地代理，且代理未运行），已跳过"
        )

    # Decide whether a proxy->direct fallback is even possible: only when the
    # environment actually configures a proxy. If not, both legs are identical
    # (direct) and we just retry in place.
    proxy_configured = bool(
        os.environ.get("HTTP_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("http_proxy")
        or os.environ.get("https_proxy")
    )
    proxied = _session_for(host_key)
    direct = _direct_session_for(host_key)

    last_exc: Exception | None = None
    for attempt in range(1, _max_http_retries() + 1):
        # Leg 0: honor the env proxy (fast path when the proxy is healthy).
        # Leg >=1: bypass the proxy entirely — covers a dead/flapping proxy.
        use_direct = proxy_configured and attempt > 1
        session = direct if use_direct else proxied
        req_timeout = _DIRECT_TIMEOUT if use_direct else timeout
        try:
            return session.get(
                url, params=params, headers=merged_headers, timeout=req_timeout
            )
        except Exception as exc:  # noqa: BLE001 - we classify before retrying
            if not _is_transient(exc):
                raise
            last_exc = exc
            kind = "direct" if use_direct else "proxy"
            logger.warning(
                "transient HTTP error on %s leg (attempt %d/%d, host=%s): %s",
                kind, attempt, _max_http_retries(), host_key, exc,
            )
            if attempt < _max_http_retries():
                time.sleep(_http_backoff(attempt))
    assert last_exc is not None
    raise last_exc


def throttled_get_json(
    url: str,
    *,
    host_key: str,
    min_interval: float,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> Any:
    """Throttled GET that decodes the response body as JSON.

    Same contract as :func:`throttled_get`, plus ``response.raise_for_status()``
    and ``response.json()``. A non-2xx status or undecodable body raises, which
    the caller's bounded-retry wrapper treats as transient.
    """
    response = throttled_get(
        url,
        host_key=host_key,
        min_interval=min_interval,
        params=params,
        headers=headers,
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()
