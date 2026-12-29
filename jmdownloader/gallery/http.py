"""HTTP transport for the gallery: proxy inheritance, retries and challenges."""
from __future__ import annotations

import contextlib
import logging
import json
import os
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from ..config import GALLERY_ROUTE_CACHE
from .cookies import GalleryCookieStore
from .errors import (
    GalleryCancelled,
    NetworkError,
    SiteChallengeError,
    SiteRateLimited,
)
from .proxy import ProxyConfig, ProxyResolver

log = logging.getLogger(__name__)

ROUTE_CACHE_VERSION = 2

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)
ACCEPT_JSON = "application/json, text/plain, */*"
ACCEPT_HTML = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)
ACCEPT_IMAGE = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"

_MAX_BODY = 64 * 1024 * 1024
_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-challenge",
    "cf_chl_",
    "__cf_chl",
    "attention required",
    "challenge-platform",
    "enable javascript and cookies",
    "checking your browser",
    "bot verification",
    "verifying that you are not a robot",
    "recaptcha",
)

DEFAULT_INTERVALS = {
    "yande": 0.9,
    "konachan": 0.9,
    "danbooru": 0.3,
    "gelbooru": 1.1,
    "wallhaven": 0.45,
    "github": 0.3,
}

# Image traffic (thumbnails / originals) is not the site's JSON API.  The API
# limiter intentionally paces metadata at ~1 req/s; applying that to a CDN
# serialises an entire waterfall grid.  Image requests use a separate cheap
# per-host bucket plus a bounded number of in-flight connections per host.
IMAGE_INTERVAL = 0.02


class RateLimiter:
    """A tiny serialized token bucket: one request per ``interval`` seconds."""

    def __init__(self, interval: float) -> None:
        self.interval = max(0.0, float(interval or 0.0))
        self._next = 0.0
        self._penalty = 0.0
        self._lock = threading.Lock()

    def wait(self, cancel_event: threading.Event | None = None) -> None:
        with self._lock:
            now = time.monotonic()
            target = max(self._next, now + self._penalty)
            delay = target - now
            self._next = target + self.interval
            self._penalty = 0.0
        if delay > 0:
            _sleep(delay, cancel_event)

    def penalize(self, seconds: float) -> None:
        with self._lock:
            self._penalty = max(self._penalty, min(30.0, max(0.0, seconds)))


@dataclass
class _RouteState:
    """Learned health/latency for one host and its two possible routes."""

    preferred: str = ""  # "", "direct" or "proxy"
    proxy_latency: float = 0.0
    direct_latency: float = 0.0
    proxy_fail_until: float = 0.0
    direct_fail_until: float = 0.0
    proxy_fails: int = 0
    direct_fails: int = 0


class HttpClient:
    """Thread-safe facade over thread-local ``requests.Session`` objects."""

    def __init__(
        self,
        cookies: GalleryCookieStore,
        settings,
        proxy: ProxyResolver | None = None,
    ) -> None:
        self._cookies = cookies
        self._settings = settings
        self._proxy = proxy or ProxyResolver(settings)
        self._local = threading.local()
        self._limiters: dict[str, RateLimiter] = {}
        self._routes: dict[str, _RouteState] = {}
        self._last_status: dict[str, int] = {}
        self._last_request_info: dict[str, dict[str, Any]] = {}
        self._host_semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._host_limits: dict[str, int] = {}
        self._lock = threading.Lock()
        self._route_save_at = 0.0
        self._proxy_config = self._proxy.config()
        self._proxy_generation = self._proxy.generation
        self._load_route_cache()

    # -- configuration ---------------------------------------------------
    @property
    def proxy(self) -> ProxyResolver:
        return self._proxy

    def user_agent(self, site_id: str) -> str:
        mapping = self._settings.get("gallery_ua", {}) or {}
        if isinstance(mapping, dict):
            value = str(mapping.get(site_id) or "").strip()
            if value:
                return value
        return DEFAULT_UA

    def set_user_agent(self, site_id: str, user_agent: str) -> None:
        if not user_agent:
            return
        mapping = dict(self._settings.get("gallery_ua", {}) or {})
        mapping[str(site_id)] = str(user_agent)
        self._settings.set("gallery_ua", mapping, save=False)

    def ensure_cookie(
        self,
        site_id: str,
        name: str,
        value: str,
        *,
        domain: str = "",
        path: str = "/",
        secure: bool = False,
    ) -> None:
        """Install a required site cookie (e.g. anime-pictures' kira=2)."""
        self._cookies.update_records(
            str(site_id),
            [
                {
                    "name": str(name),
                    "value": str(value),
                    "domain": str(domain or ""),
                    "path": str(path or "/"),
                    "secure": bool(secure),
                    "expires": 0,
                }
            ],
            merge=True,
        )

    def limiter(self, key: str, interval: float | None = None) -> RateLimiter:
        """Return the limiter for ``key`` (site id, or ``img:<host>``).

        The first caller decides the interval for a new key; adapters may still
        tune ``limiter(site_id).interval`` directly (rules use ``rate_limit``).
        """
        key = str(key or "")
        with self._lock:
            limiter = self._limiters.get(key)
            if limiter is None:
                if interval is None:
                    interval = (
                        IMAGE_INTERVAL
                        if key.startswith("img:")
                        else DEFAULT_INTERVALS.get(key, 0.6)
                    )
                limiter = RateLimiter(interval)
                self._limiters[key] = limiter
            return limiter

    @contextlib.contextmanager
    def _host_slot(
        self,
        host: str,
        limit: int,
        cancel_event: threading.Event | None = None,
    ):
        """Bound concurrent connections to one host (0 = unlimited)."""
        host = (host or "").lower()
        try:
            limit = int(limit)
        except Exception:
            limit = 0
        if not host or limit <= 0:
            yield
            return
        with self._lock:
            current = self._host_limits.get(host, 0)
            if limit > current:
                self._host_semaphores[host] = threading.BoundedSemaphore(limit)
                self._host_limits[host] = limit
            semaphore = self._host_semaphores.get(host)
        if semaphore is None:  # pragma: no cover - defensive
            yield
            return
        deadline = time.monotonic() + 45.0
        while not semaphore.acquire(timeout=0.2):
            _check_cancel(cancel_event)
            if time.monotonic() >= deadline:
                raise NetworkError(f"等待 {host} 的可用连接超时")
        try:
            yield
        finally:
            semaphore.release()

    def _verify(self):
        raw = self._settings.get("gallery_ca_bundle", "") or ""
        if raw:
            path = Path(str(raw)).expanduser()
            if path.exists():
                return str(path)
        return bool(self._settings.get("gallery_tls_verify", True))

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            # We resolve proxies explicitly (registry + env) so requests must not
            # silently add its own environment handling on top.
            session.trust_env = False
            adapter = requests.adapters.HTTPAdapter(
                pool_connections=16, pool_maxsize=16, max_retries=0
            )
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            self._local.session = session
        return session

    def _reset_session(self) -> None:
        """Drop the thread-local pool after a TLS/connection failure.

        Reusing connections that died behind a flaky proxy causes healthy
        retries to fail immediately; a fresh pool makes them independent.
        """
        session = getattr(self._local, "session", None)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
            self._local.session = None

    def _headers(
        self, site_id: str, referer: str, extra: dict[str, str] | None
    ) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent(site_id),
            "Accept-Language": LANGUAGE,
            "Accept-Encoding": "gzip, deflate",
        }
        if referer:
            headers["Referer"] = referer
        if extra:
            headers.update({str(k): str(v) for k, v in extra.items()})
        return headers

    # -- route selection -------------------------------------------------
    def _state(self, host: str) -> _RouteState:
        with self._lock:
            state = self._routes.get(host)
            if state is None:
                state = _RouteState()
                self._routes[host] = state
            return state

    def _route_plan(self, url: str, config) -> list[dict[str, str] | None]:
        """Order the routes for one request.

        An enabled proxy is authoritative: every request goes through it, even
        if direct happened to work earlier.  Direct is only a *failure*
        fallback, and after a proxy failure it stays first for a short cooling
        period so a restarting Clash/v2ray does not cost every request a
        timeout.  This matches what "use the system proxy" means to the user.
        """
        proxies = self._proxy.proxies_for(url)
        if not proxies:
            return [None]
        if config.mode == "manual":
            return [proxies]
        host = url_host(url)
        state = self._state(host)
        now = time.monotonic()
        fallback = bool(self._settings.get("gallery_proxy_fallback", True))
        if fallback and now < state.proxy_fail_until:
            return [None, proxies]
        return [proxies, None] if fallback else [proxies]

    def _report_route(
        self,
        url: str,
        via_proxy: bool,
        ok: bool,
        elapsed: float = 0.0,
        generation: int | None = None,
    ) -> None:
        host = url_host(url)
        if not host:
            return
        state = self._state(host)
        now = time.monotonic()
        with self._lock:
            if generation is not None and generation != self._proxy_generation:
                # The proxy changed while this request was in flight; its
                # outcome describes the old route and must not re-teach the
                # host after route memory was cleared.
                return
            if ok:
                if via_proxy:
                    state.proxy_latency = (
                        elapsed
                        if state.proxy_latency <= 0
                        else state.proxy_latency * 0.7 + elapsed * 0.3
                    )
                    state.proxy_fails = 0
                    state.proxy_fail_until = 0.0
                    # Latency is kept for diagnostics only.  A slow proxy is
                    # not a reason to silently switch back to direct: the user
                    # explicitly enabled the proxy, so it stays authoritative.
                    state.preferred = "proxy"
                else:
                    state.direct_latency = (
                        elapsed
                        if state.direct_latency <= 0
                        else state.direct_latency * 0.7 + elapsed * 0.3
                    )
                    state.direct_fails = 0
                    state.direct_fail_until = 0.0
                    state.preferred = "direct"
            else:
                # A failed route only cools down; it does not get promoted.
                if via_proxy:
                    state.proxy_fails += 1
                    state.proxy_fail_until = now + 45.0
                else:
                    state.direct_fails += 1
                    state.direct_fail_until = now + 45.0
            should_save = now - self._route_save_at > 2.0
            if should_save:
                self._route_save_at = now
        if should_save:
            self._save_route_cache()

    def _route_cache_proxy(self) -> dict[str, Any]:
        config = self._proxy_config
        return {
            "mode": config.mode,
            "http": config.http,
            "https": config.https,
            "bypass": list(config.bypass),
        }

    def _load_route_cache(self) -> None:
        """Restore diagnostic route memory for the current proxy identity.

        Ordering never depends on this cache (an enabled proxy is always
        authoritative), but keeping it tied to one proxy configuration avoids
        showing stale "learned" data in the header after the proxy changed.
        """
        try:
            if not GALLERY_ROUTE_CACHE.exists():
                return
            raw = json.loads(GALLERY_ROUTE_CACHE.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        hosts = raw.get("hosts")
        if raw.get("version") != ROUTE_CACHE_VERSION or not isinstance(hosts, dict):
            # Older format has no proxy identity: discard it rather than risk
            # forcing a stale direct route.
            return
        if raw.get("proxy") != self._route_cache_proxy():
            # Do not log the stored mapping: a manual proxy URL may embed
            # credentials.
            log.info(
                "gallery route cache invalidated: the proxy configuration "
                "changed since it was written"
            )
            return
        for host, payload in hosts.items():
            if not isinstance(payload, dict):
                continue
            state = _RouteState()
            state.preferred = str(payload.get("preferred") or "")
            try:
                state.proxy_latency = float(payload.get("proxy_latency") or 0)
                state.direct_latency = float(payload.get("direct_latency") or 0)
            except Exception:
                pass
            self._routes[str(host)] = state

    def _save_route_cache(self) -> None:
        try:
            with self._lock:
                snapshot = {
                    "version": ROUTE_CACHE_VERSION,
                    "proxy": self._route_cache_proxy(),
                    "hosts": {
                        host: {
                            "preferred": state.preferred,
                            "proxy_latency": round(state.proxy_latency, 3),
                            "direct_latency": round(state.direct_latency, 3),
                        }
                        for host, state in list(self._routes.items())[-500:]
                    },
                }
            GALLERY_ROUTE_CACHE.parent.mkdir(parents=True, exist_ok=True)
            temporary = GALLERY_ROUTE_CACHE.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            temporary.replace(GALLERY_ROUTE_CACHE)
        except Exception:
            pass

    def forget_routes(self) -> None:
        with self._lock:
            self._routes.clear()
        try:
            GALLERY_ROUTE_CACHE.unlink(missing_ok=True)
        except Exception:
            pass

    def sync_proxy(self, config: ProxyConfig | None = None) -> bool:
        """Apply the current proxy and invalidate route memory when it changed.

        Called by every request (cheap thanks to the resolver TTL) and by the
        application timer, so enabling a system proxy while the app is running
        takes effect for the very next request instead of after a restart.
        """
        try:
            config = config if config is not None else self._proxy.config(refresh=True)
            generation = self._proxy.generation
        except Exception:
            return False
        with self._lock:
            changed = (
                generation != self._proxy_generation
                or config.fingerprint != self._proxy_config.fingerprint
            )
            self._proxy_generation = generation
            self._proxy_config = config
            if not changed:
                return False
            self._routes.clear()
        try:
            GALLERY_ROUTE_CACHE.unlink(missing_ok=True)
        except Exception:
            pass
        self._reset_session()
        log.info("gallery proxy switched: %s", config.describe())
        return True

    def route_description(self) -> str:
        with self._lock:
            learned = sum(1 for state in self._routes.values() if state.preferred)
        base = self._proxy.describe()
        return f"{base} · 已学习 {learned} 个域名的线路" if learned else base

    def remember_route(self, url: str, via_proxy: bool) -> None:
        """Record the route the embedded browser just used successfully."""
        host = url_host(url)
        if not host:
            return
        state = self._state(host)
        with self._lock:
            state.preferred = "proxy" if via_proxy else "direct"
            state.proxy_fails = 0
            state.direct_fails = 0
            state.proxy_fail_until = 0.0
            state.direct_fail_until = 0.0
            self._route_save_at = time.monotonic()
        self._save_route_cache()

    def forget_host_route(self, url: str) -> None:
        """Drop learned failures/preference for one host before a forced retry."""
        host = url_host(url)
        if not host:
            return
        with self._lock:
            self._routes.pop(host, None)
            self._route_save_at = time.monotonic()
        self._save_route_cache()

    def last_request_info(self, site_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_request_info.get(str(site_id), {}))

    def last_status(self, site_id: str) -> int:
        with self._lock:
            return int(self._last_status.get(str(site_id), 0))

    def request(
        self,
        site_id: str,
        url: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        referer: str = "",
        timeout: tuple[float, float] = (3.5, 15.0),
        retries: int = 3,
        stream: bool = False,
        allow_redirects: bool = True,
        cancel_event: threading.Event | None = None,
        limiter_key: str = "",
        limiter_interval: float | None = None,
        host_limit: int = 0,
    ) -> requests.Response:
        if not url:
            raise NetworkError("请求地址为空")
        self._local.last_route = None
        track_status = not str(limiter_key or "").startswith("img:")
        if track_status:
            with self._lock:
                self._last_status.pop(str(site_id), None)
        # API calls are paced by the site limiter; images pass their own
        # (much cheaper) per-host key so they never inherit the API rate.
        limiter = self.limiter(limiter_key or site_id, limiter_interval)
        if limiter_interval is not None:
            # Keep runtime setting changes effective for existing hosts.
            limiter.interval = max(0.0, float(limiter_interval))
        limiter.wait(cancel_event)
        last_error: Exception | None = None
        last_challenge: SiteChallengeError | None = None
        attempts = max(1, int(retries) + 1)
        config = self._proxy.config()
        # The system/manual proxy may have changed while the app was running
        # (e.g. Clash was enabled after startup).  Drop "direct" preferences
        # learned before the proxy existed so the next connection uses it.
        self.sync_proxy(config)
        route_generation = self._proxy_generation
        self._local.last_generation = route_generation
        cookie_jar = self._cookies.jar(site_id, url)
        cookie_names = sorted({cookie.name for cookie in cookie_jar})
        for attempt in range(attempts):
            _check_cancel(cancel_event)
            routes = self._route_plan(url, config)
            for route_index, proxies in enumerate(routes):
                _check_cancel(cancel_event)
                via_proxy = proxies is not None
                route_name = "proxy" if via_proxy else "direct"
                session = self._session()
                started = time.monotonic()
                try:
                    with self._host_slot(
                        url_host(url), host_limit, cancel_event
                    ):
                        response = session.request(
                            method=method,
                            url=url,
                            params=params,
                            headers=self._headers(site_id, referer, headers),
                            cookies=cookie_jar,
                            timeout=timeout,
                            proxies=proxies,
                            stream=stream,
                            allow_redirects=allow_redirects,
                            verify=self._verify(),
                        )
                except requests.exceptions.SSLError as exc:
                    elapsed = time.monotonic() - started
                    last_error = NetworkError(
                        f"{site_id} TLS 连接失败：{_short(exc)}；"
                        f"{self._proxy.describe()}；请检查系统代理或证书设置"
                    )
                    log.debug(
                        "gallery %s via %s TLS failed after %.2fs: %s",
                        url_host(url),
                        route_name,
                        elapsed,
                        _short(exc, 90),
                    )
                    self._report_route(url, via_proxy, False, elapsed, route_generation)
                    if _should_reset_pool(exc):
                        self._reset_session()
                    if route_index + 1 < len(routes):
                        continue
                    break
                except requests.exceptions.Timeout as exc:
                    elapsed = time.monotonic() - started
                    last_error = NetworkError(f"{site_id} 请求超时：{_short(exc)}")
                    log.debug(
                        "gallery %s via %s timed out after %.2fs",
                        url_host(url),
                        route_name,
                        elapsed,
                    )
                    self._report_route(url, via_proxy, False, elapsed, route_generation)
                    # A read timeout usually leaves a usable keep-alive pool;
                    # only connection-level failures need a fresh session.
                    if _should_reset_pool(exc):
                        self._reset_session()
                    if route_index + 1 < len(routes):
                        continue
                    break
                except requests.exceptions.RequestException as exc:
                    elapsed = time.monotonic() - started
                    last_error = NetworkError(
                        f"{site_id} 网络请求失败：{_short(exc)}；"
                        f"{self._proxy.describe()}"
                    )
                    log.debug(
                        "gallery %s via %s failed after %.2fs: %s",
                        url_host(url),
                        route_name,
                        elapsed,
                        _short(exc, 90),
                    )
                    self._report_route(url, via_proxy, False, elapsed, route_generation)
                    if _should_reset_pool(exc):
                        self._reset_session()
                    if route_index + 1 < len(routes):
                        continue
                    break

                elapsed = time.monotonic() - started
                status = int(response.status_code)
                if track_status:
                    with self._lock:
                        self._last_status[site_id] = status
                # Capture Set-Cookie from this response and any redirect hop so
                # the next JAR request (and the embedded browser) can reuse it.
                self._cookies.capture_response(site_id, response)
                challenge = bool(
                    status in (401, 403, 503, 521, 522, 523, 524)
                    and (status == 401 or _looks_like_challenge(response))
                )
                if track_status:
                    proxy_url = ""
                    if proxies:
                        proxy_url = str(
                            proxies.get("https") or proxies.get("http") or ""
                        )
                    info = {
                        "url": str(getattr(response, "url", url) or url),
                        "status": status,
                        "route": "proxy" if via_proxy else "direct",
                        "proxy": proxy_url,
                        "ua": str(self.user_agent(site_id))[:90],
                        "cookies": cookie_names,
                        "challenge": challenge,
                        "host": url_host(url),
                    }
                    with self._lock:
                        self._last_request_info[str(site_id)] = info
                    if status >= 400 or challenge:
                        log.info(
                            "gallery request: site=%s url=%s status=%s "
                            "route=%s proxy=%s ua=%s cookies=%s challenge=%s",
                            site_id,
                            info["url"],
                            status,
                            info["route"],
                            proxy_url or "-",
                            info["ua"],
                            ",".join(cookie_names) or "-",
                            challenge,
                        )
                    else:
                        log.debug(
                            "gallery request: site=%s url=%s status=%s "
                            "route=%s proxy=%s cookies=%s",
                            site_id,
                            info["url"],
                            status,
                            info["route"],
                            proxy_url or "-",
                            ",".join(cookie_names) or "-",
                        )
                if status >= 500:
                    # A proxy/gateway may return 502/503 while the direct
                    # route works; report this route as unhealthy and try the
                    # fallback before retrying.
                    last_error = NetworkError(
                        f"{site_id} 返回 HTTP {status}{_response_hint(response)}"
                    )
                    log.debug(
                        "gallery %s via %s -> HTTP %s in %.2fs, trying fallback",
                        url_host(url),
                        route_name,
                        status,
                        elapsed,
                    )
                    self._report_route(url, via_proxy, False, elapsed, route_generation)
                    try:
                        response.close()
                    except Exception:
                        pass
                    if route_index + 1 < len(routes):
                        continue
                    break

                # A bot-verification page or a plain 403 means this route is
                # blocked, not that it is a healthy route.  In particular,
                # Hostinger/HCDN sites can challenge one route (usually a
                # direct datacenter IP) while the system proxy returns 200.
                # Try the other route before surfacing the verification error,
                # and do not teach the route cache that a 403 was a success.
                if challenge or status == 403:
                    self._report_route(
                        url, via_proxy, False, elapsed, route_generation
                    )
                    if challenge:
                        last_challenge = SiteChallengeError(
                            site_id,
                            str(getattr(response, "url", url) or url),
                            f"{site_id} 要求人机验证，"
                            "请打开内置浏览器完成验证后重试",
                        )
                    try:
                        response.close()
                    except Exception:
                        pass
                    log.debug(
                        "gallery %s via %s -> HTTP %s in %.2fs, blocked; trying fallback",
                        url_host(url),
                        route_name,
                        status,
                        elapsed,
                    )
                    if route_index + 1 < len(routes):
                        continue
                    if challenge:
                        raise last_challenge
                    if last_challenge is not None:
                        raise last_challenge
                    raise NetworkError(
                        f"{site_id} 返回 HTTP {status}{_response_hint(response)}"
                    )

                self._report_route(url, via_proxy, True, elapsed, route_generation)
                self._local.last_route = via_proxy
                log.debug(
                    "gallery %s via %s -> HTTP %s in %.2fs",
                    url_host(url),
                    route_name,
                    status,
                    elapsed,
                )
                if status == 429:
                    retry_after = _retry_after(response)
                    # Penalise the limiter that actually served the request so
                    # image bursts back off instead of the (unrelated) API one.
                    self.limiter(limiter_key or site_id).penalize(
                        retry_after or 2.0
                    )
                    if attempt < attempts - 1:
                        _sleep(min(15.0, retry_after or 2.0), cancel_event)
                        break
                    raise SiteRateLimited(
                        f"{site_id} 请求过于频繁，请稍后再试",
                        retry_after=retry_after,
                    )
                if status >= 400:
                    raise NetworkError(
                        f"{site_id} 返回 HTTP {status}{_response_hint(response)}"
                    )
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        if int(content_length) > _MAX_BODY:
                            raise NetworkError(f"{site_id} 返回内容过大")
                    except ValueError:
                        pass
                return response
            if last_challenge is not None:
                raise last_challenge
            if attempt < attempts - 1:
                _sleep(
                    0.6 * (attempt + 1) + random.uniform(0.0, 0.4),
                    cancel_event,
                )

        if isinstance(last_error, NetworkError):
            raise last_error
        raise NetworkError(f"{site_id} 请求失败：{last_error or '未知错误'}")

    # -- helpers ---------------------------------------------------------
    def get_json(
        self,
        site_id: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        referer: str = "",
        headers: dict[str, str] | None = None,
        timeout: tuple[float, float] = (4.0, 12.0),
        retries: int = 3,
        cancel_event: threading.Event | None = None,
        limiter_key: str = "",
        limiter_interval: float | None = None,
        host_limit: int = 0,
    ) -> Any:
        merged = {"Accept": ACCEPT_JSON}
        if headers:
            merged.update(headers)
        response = self.request(
            site_id,
            url,
            params=params,
            headers=merged,
            referer=referer,
            timeout=timeout,
            retries=retries,
            cancel_event=cancel_event,
            limiter_key=limiter_key,
            limiter_interval=limiter_interval,
            host_limit=host_limit,
        )
        try:
            return response.json()
        except ValueError as exc:
            raise NetworkError(f"{site_id} 返回了非 JSON 数据") from exc

    def get_text(
        self,
        site_id: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        referer: str = "",
        headers: dict[str, str] | None = None,
        timeout: tuple[float, float] = (4.0, 12.0),
        retries: int = 3,
        cancel_event: threading.Event | None = None,
        limiter_key: str = "",
        limiter_interval: float | None = None,
        host_limit: int = 0,
    ) -> str:
        merged = {"Accept": ACCEPT_HTML}
        if headers:
            merged.update(headers)
        response = self.request(
            site_id,
            url,
            params=params,
            headers=merged,
            referer=referer,
            timeout=timeout,
            retries=retries,
            cancel_event=cancel_event,
            limiter_key=limiter_key,
            limiter_interval=limiter_interval,
            host_limit=host_limit,
        )
        return response.text

    def get_bytes(
        self,
        site_id: str,
        url: str,
        *,
        referer: str = "",
        headers: dict[str, str] | None = None,
        timeout: tuple[float, float] = (4.0, 20.0),
        retries: int = 2,
        cancel_event: threading.Event | None = None,
        limiter_key: str = "",
        limiter_interval: float | None = None,
        host_limit: int = 0,
    ) -> bytes:
        merged = {"Accept": ACCEPT_IMAGE}
        if headers:
            merged.update(headers)
        response = self.request(
            site_id,
            url,
            headers=merged,
            referer=referer,
            timeout=timeout,
            retries=retries,
            cancel_event=cancel_event,
            limiter_key=limiter_key,
            limiter_interval=limiter_interval,
            host_limit=host_limit,
        )
        return response.content

    def download_to(
        self,
        site_id: str,
        url: str,
        target: Path,
        *,
        referer: str = "",
        headers: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        progress: Callable[[int, int], None] | None = None,
        timeout: tuple[float, float] = (8.0, 60.0),
        retries: int = 2,
    ) -> int:
        """Stream a file to ``target`` atomically; returns the byte count."""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        merged = {"Accept": ACCEPT_IMAGE}
        if headers:
            merged.update(headers)
        temporary = target.with_name(f"{target.name}.part")
        last_error: Exception | None = None
        attempts = 2
        for attempt in range(attempts):
            _check_cancel(cancel_event)
            response = None
            try:
                response = self.request(
                    site_id,
                    url,
                    headers=merged,
                    referer=referer,
                    timeout=timeout,
                    retries=retries,
                    stream=True,
                    cancel_event=cancel_event,
                )
                try:
                    total = int(response.headers.get("Content-Length") or 0)
                except ValueError:
                    total = 0
                done = 0
                last_report = 0.0
                with temporary.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        _check_cancel(cancel_event)
                        if not chunk:
                            continue
                        handle.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if progress and (now - last_report > 0.15 or done == total):
                            last_report = now
                            try:
                                progress(done, total)
                            except Exception:
                                pass
                if done < 32:
                    raise NetworkError(f"{site_id} 下载内容为空")
                if total and done != total:
                    raise NetworkError(
                        f"{site_id} 下载不完整（{done}/{total} 字节）"
                    )
                os.replace(temporary, target)
                return done
            except GalleryCancelled:
                raise
            except Exception as exc:
                last_error = exc
                via_proxy = getattr(self._local, "last_route", None)
                if via_proxy is not None:
                    self._report_route(
                        url,
                        bool(via_proxy),
                        False,
                        generation=getattr(self._local, "last_generation", None),
                    )
                self._reset_session()
                try:
                    if temporary.exists():
                        temporary.unlink()
                except Exception:
                    pass
                if attempt + 1 < attempts:
                    log.debug(
                        "gallery download retry %s after %s: %s",
                        url_host(url),
                        type(exc).__name__,
                        _short(exc, 120),
                    )
                    _sleep(0.7 + random.uniform(0.0, 0.5), cancel_event)
                    continue
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
        if isinstance(last_error, GalleryCancelled):
            raise last_error
        if isinstance(last_error, NetworkError):
            raise last_error
        raise NetworkError(f"{site_id} 下载失败：{_short(last_error or Exception('未知错误'))}")

    def close(self) -> None:
        session = getattr(self._local, "session", None)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
            self._local.session = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _should_reset_pool(exc: Exception) -> bool:
    """Only connection-fatal errors justify throwing away the keep-alive pool."""
    if isinstance(exc, requests.exceptions.SSLError):
        return True
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        return True
    return False


def _sleep(seconds: float, cancel_event: threading.Event | None = None) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        _check_cancel(cancel_event)
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise GalleryCancelled("已取消")


def _looks_like_challenge(response: requests.Response) -> bool:
    if response.headers.get("cf-mitigated"):
        return True
    content_type = (response.headers.get("Content-Type") or "").lower()
    if "html" not in content_type and "text" not in content_type:
        return False
    try:
        text = response.text[:200_000].lower()
    except Exception:
        return False
    return any(marker in text for marker in _CHALLENGE_MARKERS)


def _response_hint(response: requests.Response) -> str:
    try:
        text = response.text[:4000]
    except Exception:
        return ""
    lowered = text.lower()
    if "cloudflare" in lowered or "cf-" in lowered:
        return "（站点防护拦截）"
    if "not found" in lowered:
        return "（页面不存在）"
    if "rate limit" in lowered or "too many" in lowered:
        return "（请求过快）"
    return ""


def _retry_after(response: requests.Response) -> float:
    raw = response.headers.get("Retry-After") or ""
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def _short(exc: Exception, limit: int = 180) -> str:
    text = str(exc).strip().replace("\n", " ")
    if not text:
        text = type(exc).__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


def url_host(url: str) -> str:
    return urlsplit(url).hostname or ""
