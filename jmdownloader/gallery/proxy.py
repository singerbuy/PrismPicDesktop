"""Compatibility shim: the gallery shares the application-wide proxy resolver."""
from __future__ import annotations

from ..net.proxy import (
    ProxyConfig,
    ProxyResolver,
    apply_qt_proxy,
    ensure_proxy_reachable,
    proxy_error_hint,
    reset_shared_resolver,
    shared_resolver,
)

__all__ = [
    "ProxyConfig",
    "ProxyResolver",
    "apply_qt_proxy",
    "ensure_proxy_reachable",
    "proxy_error_hint",
    "reset_shared_resolver",
    "shared_resolver",
]
