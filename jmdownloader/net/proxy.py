"""Proxy inheritance for the gallery.

The desktop client historically relied on ``requests``' ``trust_env``, which
only reads ``HTTP(S)_PROXY`` environment variables.  On Windows the proxy that
the rest of the desktop uses (and that the embedded browser will use) lives in
the WinINET registry instead.  This module resolves the same proxy for the
gallery HTTP client and can apply it to Qt (QWebEngine in step 3).

Resolution order:
1. manual override (``proxy_mode == "manual"`` + ``proxy_url``)
2. "off" -> no proxy
3. Windows system proxy (registry, only when ProxyEnable=1)
4. environment variables (HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY)
5. no proxy
"""
from __future__ import annotations

import fnmatch
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


@dataclass(frozen=True)
class ProxyConfig:
    mode: str = "system"
    http: str = ""
    https: str = ""
    bypass: tuple[str, ...] = ()
    source: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.http or self.https)

    @property
    def primary_url(self) -> str:
        return self.https or self.http

    @property
    def fingerprint(self) -> tuple:
        """Identity of this route; route memory is only valid for one identity."""
        return (self.mode, self.http, self.https, tuple(self.bypass))

    def describe(self) -> str:
        if not self.enabled:
            if self.mode == "off":
                return "不使用代理"
            if self.mode == "manual":
                return "手动代理未填写地址"
            return "直连（未发现系统代理）"
        label = self.primary_url
        if self.source:
            label = f"{label}（{self.source}）"
        return label


class ProxyResolver:
    """Resolve and cache the effective proxy configuration."""

    def __init__(self, settings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self._cached: ProxyConfig | None = None
        self._cached_at = 0.0
        self._generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def settings(self):
        return self._settings

    # -- public ---------------------------------------------------------
    def config(self, refresh: bool = False) -> ProxyConfig:
        with self._lock:
            now = time.monotonic()
            mode = str(
                self._settings.get("proxy_mode", "system") or "system"
            ).lower()
            stale = self._cached is None or now - self._cached_at >= 2.0
            if self._cached is not None and not refresh:
                # A manually selected mode can still change at runtime, so
                # keep a short TTL for every mode.  System proxy discovery is
                # especially important: the user may start the app before
                # enabling Clash/v2ray, then enable the system proxy.
                if not stale and self._cached.mode == mode:
                    return self._cached
            resolved = self._resolve()
            self._cached_at = now
            if (
                self._cached is None
                or resolved != self._cached
                or resolved.mode != mode
            ):
                self._generation += 1
            self._cached = resolved
            return self._cached

    def refresh(self) -> ProxyConfig:
        return self.config(refresh=True)

    def poll(self, seen_generation: int) -> tuple[bool, ProxyConfig]:
        """Cheap watcher used by timers: ``(changed, config)``.

        Honors the resolve TTL, so calling this from a 1-2 s timer performs at
        most one Windows registry read per TTL window.
        """
        config = self.config()
        return (self.generation != seen_generation, config)

    def mapping(self) -> dict[str, str]:
        """Return a ``{'http': ..., 'https': ...}`` mapping, or ``{}`` for direct.

        Used by stacks that keep a long-lived client (e.g. the upstream
        ``jmcomic``/curl_cffi postman) instead of per-request proxies.
        """
        config = self.config()
        if not config.enabled:
            return {}
        mapping: dict[str, str] = {}
        if config.http:
            mapping["http"] = config.http
        if config.https:
            mapping["https"] = config.https
        if not mapping:
            mapping["http"] = config.primary_url
            mapping["https"] = config.primary_url
        return mapping

    def proxies_for(self, url: str) -> dict[str, str] | None:
        """Return a requests ``proxies`` mapping, or ``None`` for direct."""
        config = self.config()
        if not config.enabled:
            return None
        host = urlsplit(url).hostname or ""
        if self._should_bypass(host, config):
            return None
        mapping: dict[str, str] = {}
        scheme = (urlsplit(url).scheme or "https").lower()
        if scheme == "https" and config.https:
            mapping["https"] = config.https
        elif scheme == "http" and config.http:
            mapping["http"] = config.http
        if not mapping:
            # Fall back to whichever endpoint exists (HTTP proxies tunnel HTTPS).
            fallback = config.https or config.http
            mapping[scheme] = fallback
        return mapping

    def describe(self) -> str:
        return self.config().describe()

    # -- resolution -----------------------------------------------------
    def _resolve(self) -> ProxyConfig:
        mode = str(self._settings.get("proxy_mode", "system") or "system").lower()
        if mode == "off":
            return ProxyConfig(mode="off", source="设置")

        if mode == "manual":
            raw = str(self._settings.get("proxy_url", "") or "").strip()
            bypass = self._split_bypass(
                str(self._settings.get("proxy_bypass", "") or "")
            )
            if not raw:
                return ProxyConfig(mode="manual", source="手动（未填写地址）")
            url = _normalize_proxy(raw)
            return ProxyConfig(
                mode="manual", http=url, https=url, bypass=bypass, source="手动设置"
            )

        system = _windows_system_proxy()
        if system is not None:
            http, https, bypass = system
            return ProxyConfig(
                mode="system",
                http=http,
                https=https,
                bypass=bypass,
                source="Windows 系统代理",
            )

        env = _environment_proxy()
        if env is not None:
            http, https, bypass = env
            return ProxyConfig(
                mode="system",
                http=http,
                https=https,
                bypass=bypass,
                source="环境变量",
            )

        return ProxyConfig(mode="system", source="系统")

    @staticmethod
    def _split_bypass(raw: str) -> tuple[str, ...]:
        items: list[str] = []
        for chunk in re.split(r"[;,]", raw or ""):
            value = chunk.strip()
            if value:
                items.append(value)
        return tuple(items)

    @staticmethod
    def _should_bypass(host: str, config: ProxyConfig) -> bool:
        host = (host or "").lower().strip(".")
        if not host:
            return True
        if host in _LOCAL_HOSTS or host.endswith(".local"):
            return True
        for pattern in config.bypass:
            pattern = pattern.strip().lower()
            if not pattern:
                continue
            if pattern == "<local>":
                if "." not in host:
                    return True
                continue
            if pattern.startswith("*."):
                if host == pattern[2:] or host.endswith(pattern[1:]):
                    return True
                continue
            if any(ch in pattern for ch in "*?[]"):
                if fnmatch.fnmatch(host, pattern):
                    return True
                continue
            if host == pattern or host.endswith("." + pattern):
                return True
        return False


# ---------------------------------------------------------------------------
# Process-wide resolver
# ---------------------------------------------------------------------------
#
# The desktop app has several independent network stacks (requests for the
# gallery, curl_cffi inside ``jmcomic``, QNetworkProxy/QWebEngine).  They must
# all observe the *same* answer at the same moment, otherwise enabling a proxy
# after launch leaves some of them on the direct route.  A single shared
# resolver also means one registry read instead of one per stack.

_shared_lock = threading.Lock()
_shared_resolver: "ProxyResolver | None" = None


def shared_resolver(settings=None) -> ProxyResolver:
    """Return the process-wide resolver, creating it on first use."""
    global _shared_resolver
    with _shared_lock:
        if _shared_resolver is None:
            if settings is None:
                from ..settings import Settings

                settings = Settings()
            _shared_resolver = ProxyResolver(settings)
        return _shared_resolver


def reset_shared_resolver() -> None:
    """Drop the shared resolver (tests / a deliberate settings reload)."""
    global _shared_resolver
    with _shared_lock:
        _shared_resolver = None


# ---------------------------------------------------------------------------
# Windows / environment discovery
# ---------------------------------------------------------------------------

def _windows_system_proxy() -> tuple[str, str, tuple[str, ...]] | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            try:
                enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
            except OSError:
                enabled = 0
            if not enabled:
                return None
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
            except OSError:
                server = ""
            try:
                override = str(winreg.QueryValueEx(key, "ProxyOverride")[0] or "")
            except OSError:
                override = ""
            try:
                pac = str(winreg.QueryValueEx(key, "AutoConfigURL")[0] or "")
            except OSError:
                pac = ""
    except Exception:
        return None

    if not server:
        # PAC-only setups cannot be evaluated here; leave the connection direct
        # so Qt/WebEngine can still use the system PAC configuration.
        _ = pac
        return None

    http = ""
    https = ""
    for part in re.split(r"[;]", server):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            scheme, _, value = part.partition("=")
            scheme = scheme.strip().lower()
            value = value.strip()
            if not value:
                continue
            url = _normalize_proxy(value, scheme=scheme)
            if scheme in ("http", "https"):
                http = http or url
                https = https or url
            elif scheme in ("socks", "socks4", "socks5"):
                # requests needs PySocks for socks; keep it only as a last resort.
                http = http or url
                https = https or url
        else:
            url = _normalize_proxy(part)
            http = http or url
            https = https or url

    bypass = ProxyResolver._split_bypass(override)
    if not http and not https:
        return None
    return http or https, https or http, bypass


def _environment_proxy() -> tuple[str, str, tuple[str, ...]] | None:
    def pick(*names: str) -> str:
        for name in names:
            value = os.environ.get(name, "").strip()
            if value:
                return _normalize_proxy(value)
        return ""

    http = pick("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    https = pick("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    if not http and not https:
        return None
    bypass = ProxyResolver._split_bypass(
        os.environ.get("NO_PROXY", "") or os.environ.get("no_proxy", "")
    )
    return http or https, https or http, bypass


def _normalize_proxy(value: str, scheme: str = "") -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        prefix = scheme if scheme in ("socks4", "socks5") else "http"
        value = f"{prefix}://{value}"
    elif scheme in ("socks4", "socks5") and value.startswith("socks://"):
        value = value.replace("socks://", f"{scheme}://", 1)
    return value


# ---------------------------------------------------------------------------
# Qt / QWebEngine
# ---------------------------------------------------------------------------

_qt_proxy_state = {"applied": "none"}  # "none" | "system" | "proxy" | "off"


def apply_qt_proxy(config: ProxyConfig | None = None) -> None:
    """Apply the resolved proxy to Qt so its network stack shares the route.

    Qt's application proxy is sticky: once an explicit ``QNetworkProxy`` is
    installed, later "no proxy" answers do not clear it automatically.  That
    mattered when the user disabled a proxy again while the app was running,
    so the previous state is tracked and explicitly reset.
    """
    try:
        from PySide6.QtNetwork import QNetworkProxy, QNetworkProxyFactory
    except Exception:
        return

    try:
        if config is None or not config.enabled:
            if config is not None and config.mode == "off":
                QNetworkProxy.setApplicationProxy(QNetworkProxy(QNetworkProxy.NoProxy))
                _qt_proxy_state["applied"] = "off"
            else:
                if _qt_proxy_state["applied"] in ("proxy", "off"):
                    # Drop the pinned proxy/NoProxy and fall back to the
                    # (possibly newly disabled) Windows/PAC configuration.
                    QNetworkProxy.setApplicationProxy(
                        QNetworkProxy(QNetworkProxy.DefaultProxy)
                    )
                # No explicit proxy: let Qt honour the system/PAC configuration.
                QNetworkProxyFactory.setUseSystemConfiguration(True)
                _qt_proxy_state["applied"] = "system"
            return

        raw = config.primary_url
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if not host:
            return
        try:
            port = parts.port or (1080 if parts.scheme.startswith("socks") else 8080)
        except ValueError:
            port = 8080
        if parts.scheme.startswith("socks"):
            proxy = QNetworkProxy(QNetworkProxy.Socks5Proxy, host, port)
        else:
            proxy = QNetworkProxy(QNetworkProxy.HttpProxy, host, port)
        if parts.username:
            proxy.setUser(unquote(parts.username))
            proxy.setPassword(unquote(parts.password or ""))
        QNetworkProxy.setApplicationProxy(proxy)
        _qt_proxy_state["applied"] = "proxy"
    except Exception:
        pass


def ensure_proxy_reachable(config: ProxyConfig, timeout: float = 1.5) -> bool:
    """Quick TCP probe used for diagnostics (not on the UI thread)."""
    if not config.enabled:
        return True
    import socket

    parts = urlsplit(config.primary_url)
    host = parts.hostname or ""
    try:
        port = parts.port or 8080
    except ValueError:
        return False
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def proxy_error_hint(config: ProxyConfig) -> str:
    if config.mode == "manual" and not config.enabled:
        return "已选择手动代理但没有填写地址"
    return f"当前代理：{config.describe()}"


__all__ = [
    "ProxyConfig",
    "ProxyResolver",
    "apply_qt_proxy",
    "ensure_proxy_reachable",
    "proxy_error_hint",
    "reset_shared_resolver",
    "shared_resolver",
]
