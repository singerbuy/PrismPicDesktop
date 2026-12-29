"""Gallery error hierarchy with user-facing Chinese messages."""
from __future__ import annotations


class GalleryError(Exception):
    """Base error; ``str(exc)`` is safe to show in the UI."""


class NetworkError(GalleryError):
    """Transport failure (timeout, TLS, HTTP status)."""


class SiteRateLimited(NetworkError):
    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = float(retry_after or 0.0)


class SiteChallengeError(GalleryError):
    """Cloudflare-style human verification required."""

    def __init__(self, site: str, url: str = "", message: str = "") -> None:
        self.site = site
        self.url = url
        super().__init__(
            message
            or "站点要求人机验证，请打开内置浏览器完成验证后重试"
        )


class AdapterUnavailable(GalleryError):
    """Site is down, API key missing, or the adapter no longer matches."""


class CapabilityUnavailable(GalleryError):
    """This site does not support the requested feature (e.g. ranking)."""


class InvalidQuery(GalleryError):
    """User input cannot be sent to this site (e.g. too many tags)."""


class GalleryCancelled(GalleryError):
    """The caller cancelled a long-running request or download."""

    def __init__(self, message: str = "已取消") -> None:
        super().__init__(message)
