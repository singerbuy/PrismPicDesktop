"""GitHub Releases update check for the desktop client.

The updater performs an unauthenticated GET against the public Releases API.
No token or credential is ever embedded in the client.  Requests follow the
same proxy resolution as the rest of the application so users behind a proxy
still receive update notices.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import urlsplit

from .config import APP_VERSION, UPDATE_LATEST_API, UPDATE_RELEASES_URL, UPDATE_REPO

log = logging.getLogger(__name__)
AUTO_CHECK_INTERVAL = 24 * 3600
DEFAULT_TIMEOUT = 12
USER_AGENT = f"PrismPic-Desktop/{APP_VERSION} (Windows; Portable)"


class UpdateStatus(str, Enum):
    AVAILABLE = "available"
    UP_TO_DATE = "up_to_date"
    FAILED = "failed"


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    size: int
    url: str


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    title: str
    notes: str
    page_url: str
    published_at: str = ""
    assets: tuple[ReleaseAsset, ...] = field(default_factory=tuple)

    def portable_asset(self) -> ReleaseAsset | None:
        """Return the Windows portable zip asset when available."""
        zips = [a for a in self.assets if a.name.lower().endswith(".zip")]
        if not zips:
            return None
        for asset in zips:
            if "portable" in asset.name.lower():
                return asset
        for asset in zips:
            if "windows" in asset.name.lower() or "win" in asset.name.lower():
                return asset
        return zips[0]


@dataclass(frozen=True)
class UpdateResult:
    status: UpdateStatus
    release: ReleaseInfo | None = None
    message: str = ""


# ---------------------------------------------------------------------------
# Version comparison
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(r"v?(\d+(?:\.\d+)+)(?:[-+]|$)", re.IGNORECASE)


def parse_version(tag: str) -> str:
    """Extract a dotted numeric version from a release tag such as ``v1.2.0``."""
    text = str(tag or "").strip()
    match = _VERSION_RE.search(text)
    if match:
        return match.group(1)
    return text.lstrip("vV")


def version_tuple(version: str) -> tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", str(version or ""))]
    return tuple(parts) if parts else (0,)


def is_newer_version(remote: str, current: str = APP_VERSION) -> bool:
    """Return True when ``remote`` is strictly greater than ``current``."""
    r = version_tuple(parse_version(remote))
    c = version_tuple(parse_version(current))
    width = max(len(r), len(c), 3)
    r += (0,) * (width - len(r))
    c += (0,) * (width - len(c))
    return r > c


def should_auto_check(settings, interval: int = AUTO_CHECK_INTERVAL) -> bool:
    """Throttle automatic checks to one request per ``interval`` seconds."""
    if settings is None:
        return True
    if not bool(settings.get("update_check_auto", True)):
        return False
    last = float(settings.get("update_last_check_at", 0) or 0)
    return (time.time() - last) >= interval


def mark_checked(settings) -> None:
    if settings is not None:
        settings.set("update_last_check_at", int(time.time()))


def is_skipped(settings, tag: str) -> bool:
    if settings is None or not tag:
        return False
    return str(settings.get("update_skipped_tag", "") or "") == tag


def skip_release(settings, tag: str) -> None:
    if settings is not None:
        settings.set("update_skipped_tag", str(tag or ""))


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

def _resolve_proxy(settings=None, proxy=None, url: str = UPDATE_LATEST_API) -> dict[str, str]:
    resolver = proxy
    if resolver is None:
        from .net.proxy import shared_resolver

        resolver = shared_resolver(settings)
    try:
        return resolver.proxies_for(url) or {}
    except Exception:
        return {}


def _open_json(url: str, *, settings=None, proxy=None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    proxies = _resolve_proxy(settings, proxy, url)
    handler = urllib.request.ProxyHandler(proxies) if proxies else urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handler)
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        },
    )
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(2 * 1024 * 1024)
    return json.loads(raw.decode("utf-8"))


def _release_from_payload(payload: dict) -> ReleaseInfo:
    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        raise ValueError("发布信息为空")
    assets: list[ReleaseAsset] = []
    for item in payload.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("browser_download_url") or "").strip()
        if name and url:
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            assets.append(ReleaseAsset(name=name, size=size, url=url))
    return ReleaseInfo(
        tag=tag,
        version=parse_version(tag),
        title=str(payload.get("name") or "").strip() or tag,
        notes=str(payload.get("body") or "").strip(),
        page_url=str(payload.get("html_url") or "").strip() or UPDATE_RELEASES_URL,
        published_at=str(payload.get("published_at") or "").strip(),
        assets=tuple(assets),
    )


def fetch_latest_release(
    *,
    settings=None,
    proxy=None,
    timeout: float = DEFAULT_TIMEOUT,
    current_version: str = APP_VERSION,
    repo: str | None = UPDATE_REPO,
    include_prerelease: bool = False,
) -> UpdateResult:
    """Query the latest GitHub Release and compare it with the installed version.

    Returns ``UpdateResult`` instead of raising so callers can treat network
    failures as non-blocking.  A 404 means the repository has no release yet.
    """
    url = str(repo or UPDATE_REPO).strip()
    api = f"https://api.github.com/repos/{url}/releases/latest"
    try:
        payload = _open_json(api, settings=settings, proxy=proxy, timeout=timeout)
        if payload.get("draft"):
            return UpdateResult(UpdateStatus.UP_TO_DATE, message="最新发布尚未公开")
        if payload.get("prerelease") and not include_prerelease:
            return UpdateResult(UpdateStatus.UP_TO_DATE, message="最新版本为预发布，已跳过")
        release = _release_from_payload(payload)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return UpdateResult(UpdateStatus.UP_TO_DATE, message="暂无发布版本")
        if exc.code == 403:
            return UpdateResult(UpdateStatus.FAILED, message="GitHub 接口访问频率受限，请稍后重试")
        return UpdateResult(UpdateStatus.FAILED, message=f"GitHub 返回 HTTP {exc.code}")
    except Exception as exc:
        log.debug("update check failed: %s", exc, exc_info=True)
        return UpdateResult(UpdateStatus.FAILED, message=_friendly_network_error(exc))

    if not is_newer_version(release.version, current_version):
        return UpdateResult(UpdateStatus.UP_TO_DATE, release=release)
    return UpdateResult(UpdateStatus.AVAILABLE, release=release)


def download_asset(
    url: str,
    destination: Path,
    *,
    settings=None,
    proxy=None,
    timeout: float = 60,
    progress=None,
) -> Path:
    """Stream a release asset into ``destination`` with atomic rename."""
    proxies = _resolve_proxy(settings, proxy, url)
    handler = urllib.request.ProxyHandler(proxies) if proxies else urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handler)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    try:
        with opener.open(request, timeout=timeout) as response:
            total = 0
            try:
                total = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            done = 0
            with partial.open("wb") as out:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        percent = int(done * 100 / total) if total > 0 else 0
                        progress(percent, done, total)
        partial.replace(destination)
        return destination
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _friendly_network_error(exc: Exception) -> str:
    text = str(exc or "").strip()
    name = type(exc).__name__
    if "timed out" in text.lower() or name == "TimeoutError":
        return "连接 GitHub 超时，请检查网络或代理设置"
    if "urlopen error" in text.lower() or "Connection" in name:
        return "无法连接 GitHub，请检查网络或代理设置"
    if "SSL" in name or "certificate" in text.lower():
        return "证书校验失败，请检查系统时间或代理证书"
    return (text or name)[:120]


def release_page_url(repo: str | None = None) -> str:
    target = str(repo or UPDATE_REPO).strip()
    return f"https://github.com/{target}/releases/latest"


__all__ = [
    "AUTO_CHECK_INTERVAL",
    "ReleaseAsset",
    "ReleaseInfo",
    "UpdateResult",
    "UpdateStatus",
    "download_asset",
    "fetch_latest_release",
    "is_newer_version",
    "is_skipped",
    "mark_checked",
    "parse_version",
    "release_page_url",
    "should_auto_check",
    "skip_release",
    "version_tuple",
]
