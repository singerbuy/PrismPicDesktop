"""Per-site cookie persistence for gallery requests and the embedded browser.

Cookies are stored as domain/path-aware records so the embedded browser's
root-domain and API-subdomain cookies can be replayed through a real
``RequestsCookieJar`` instead of a flat name/value dictionary.  The legacy
``cookies`` JSON mapping is still written for compatibility.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from ..config import GALLERY_COOKIE_FILE, ensure_dirs

log = logging.getLogger(__name__)

_MULTI_PART_SUFFIXES = {
    "co.uk",
    "org.uk",
    "ac.uk",
    "com.cn",
    "net.cn",
    "org.cn",
    "com.au",
    "net.au",
    "co.jp",
    "co.kr",
    "com.br",
    "com.tw",
    "com.hk",
}


def _root_domain(host: str) -> str:
    host = (host or "").lower().strip(".")
    if not host:
        return ""
    try:
        ip_address(host)
        return host
    except ValueError:
        pass
    parts = [part for part in host.split(".") if part]
    if len(parts) <= 2:
        return ".".join(parts)
    if ".".join(parts[-2:]) in _MULTI_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _domain_matches(host: str, domain: str) -> bool:
    host = (host or "").lower().strip(".")
    domain = (domain or "").lower().strip(".")
    if not domain:
        return True
    return host == domain or host.endswith("." + domain)


def _normalize_domain(domain: str) -> str:
    return (domain or "").strip().lower()


def _normalize_path(path: str) -> str:
    value = (path or "/").strip()
    return value if value.startswith("/") else "/" + value


class GalleryCookieStore:
    """Thread-safe store: one list of cookie records per site."""

    def __init__(self, path: Path = GALLERY_COOKIE_FILE) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._items: dict[str, list[dict]] = {}
        self._updated: dict[str, float] = {}
        self._load()

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        with self._lock:
            try:
                if not self._path.exists():
                    return
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except Exception:
                log.debug("gallery cookies load failed", exc_info=True)
                return
            sites = raw.get("sites") if isinstance(raw, dict) else None
            if not isinstance(sites, dict):
                return
            for site, payload in sites.items():
                if not isinstance(payload, dict):
                    continue
                records: list[dict] = []
                raw_items = payload.get("items")
                if isinstance(raw_items, list):
                    for item in raw_items:
                        if not isinstance(item, dict):
                            continue
                        try:
                            record = self._normalize_record(item)
                        except Exception:
                            continue
                        if record["name"]:
                            records.append(record)
                if not records:
                    raw_cookies = payload.get("cookies")
                    if isinstance(raw_cookies, dict):
                        records.extend(
                            {
                                "name": str(name),
                                "value": str(value),
                                "domain": "",
                                "path": "/",
                                "secure": False,
                                "expires": 0,
                            }
                            for name, value in raw_cookies.items()
                            if str(name)
                        )
                if records:
                    self._items[str(site)] = self._dedupe(records)
                    try:
                        self._updated[str(site)] = float(
                            payload.get("updated_at") or 0
                        )
                    except Exception:
                        self._updated[str(site)] = 0.0

    def _save_locked(self) -> None:
        try:
            ensure_dirs()
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "sites": {
                    site: {
                        "cookies": {
                            str(item["name"]): str(item["value"])
                            for item in records
                        },
                        "items": records,
                        "updated_at": self._updated.get(site, 0.0),
                    }
                    for site, records in self._items.items()
                }
            }
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self._path)
        except Exception:
            log.debug("gallery cookies save failed", exc_info=True)

    # -- record helpers --------------------------------------------------
    @staticmethod
    def _normalize_record(item: dict) -> dict:
        try:
            expires = int(float(item.get("expires") or 0))
        except Exception:
            expires = 0
        return {
            "name": str(item.get("name") or ""),
            "value": str(item.get("value") if item.get("value") is not None else ""),
            "domain": _normalize_domain(str(item.get("domain") or "")),
            "path": _normalize_path(str(item.get("path") or "/")),
            "secure": bool(item.get("secure")),
            "expires": expires,
        }

    @staticmethod
    def _dedupe(records: list[dict]) -> list[dict]:
        merged: dict[tuple[str, str, str], dict] = {}
        for item in records:
            key = (item["name"], item["domain"], item["path"])
            if item["name"]:
                merged[key] = item
        return list(merged.values())

    # -- accessors -------------------------------------------------------
    def cookies(self, site_id: str) -> dict[str, str]:
        """Flat mapping kept for older callers/UI."""
        with self._lock:
            result: dict[str, str] = {}
            for item in self._items.get(str(site_id), []):
                result[str(item["name"])] = str(item["value"])
            return result

    def records(self, site_id: str) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._items.get(str(site_id), [])]

    def header(self, site_id: str) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies(site_id).items())

    def update(self, site_id: str, cookies: dict[str, str], *, merge: bool = True) -> None:
        records = [
            {
                "name": str(name),
                "value": str(value),
                "domain": "",
                "path": "/",
                "secure": False,
                "expires": 0,
            }
            for name, value in (cookies or {}).items()
            if str(name).strip() and value is not None
        ]
        self.update_records(site_id, records, merge=merge)

    def update_records(
        self, site_id: str, records: list[dict], *, merge: bool = True
    ) -> None:
        site_id = str(site_id)
        cleaned = [
            self._normalize_record(item)
            for item in (records or [])
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if not cleaned and not merge:
            return
        with self._lock:
            if merge:
                merged = {
                    (item["name"], item["domain"], item["path"]): item
                    for item in self._items.get(site_id, [])
                }
                for item in cleaned:
                    if item["domain"]:
                        # Replace legacy flat entries for this name with the
                        # domain-scoped cookie captured from the browser.
                        for key in [
                            key
                            for key in merged
                            if key[0] == item["name"] and not key[1]
                        ]:
                            merged.pop(key, None)
                    merged[(item["name"], item["domain"], item["path"])] = item
                self._items[site_id] = list(merged.values())
            else:
                self._items[site_id] = self._dedupe(cleaned)
            self._updated[site_id] = time.time()
            self._save_locked()

    def capture_response(self, site_id: str, response) -> None:
        """Persist cookies set by a gallery HTTP response and redirects."""
        try:
            cookies = []
            for item in [response, *list(getattr(response, "history", []) or [])]:
                request_url = getattr(item, "url", "") or ""
                host = (urlsplit(request_url).hostname or "").lower()
                for cookie in getattr(item, "cookies", []) or []:
                    domain = _normalize_domain(
                        getattr(cookie, "domain", "") or host
                    )
                    if not domain:
                        continue
                    expires = getattr(cookie, "expires", None)
                    cookies.append(
                        {
                            "name": getattr(cookie, "name", ""),
                            "value": getattr(cookie, "value", ""),
                            "domain": domain,
                            "path": getattr(cookie, "path", "/") or "/",
                            "secure": bool(getattr(cookie, "secure", False)),
                            "expires": int(expires or 0),
                        }
                    )
            if cookies:
                self.update_records(site_id, cookies, merge=True)
        except Exception:
            log.debug("could not capture response cookies", exc_info=True)

    def jar(self, site_id: str, url: str):
        """Build a domain/path/secure-aware requests CookieJar for ``url``."""
        from requests.cookies import RequestsCookieJar, create_cookie

        jar = RequestsCookieJar()
        parts = urlsplit(url or "")
        host = (parts.hostname or "").lower()
        request_path = parts.path or "/"
        is_https = parts.scheme.lower() == "https"
        now = time.time()
        for item in self.records(site_id):
            domain = item["domain"].lstrip(".")
            if not domain:
                domain = host
            if not domain:
                continue
            if (
                not _domain_matches(host, domain)
                and _root_domain(domain) != _root_domain(host)
            ):
                continue
            path = _normalize_path(item["path"])
            if not request_path.startswith(path):
                continue
            if item["secure"] and not is_https:
                continue
            expires = int(item["expires"] or 0)
            if expires and expires <= now:
                continue
            root = _root_domain(domain)
            try:
                ip_address(root)
                cookie_domain = root
            except ValueError:
                cookie_domain = f".{root}"
            try:
                cookie = create_cookie(
                    item["name"],
                    item["value"],
                    domain=cookie_domain,
                    path=path,
                    secure=bool(item["secure"]),
                    expires=expires or None,
                )
                jar.set_cookie(cookie)
            except Exception:
                continue
        return jar

    def clear(self, site_id: str) -> None:
        site_id = str(site_id)
        with self._lock:
            self._items.pop(site_id, None)
            self._updated.pop(site_id, None)
            self._save_locked()

    def status(self, site_id: str) -> tuple[int, float]:
        with self._lock:
            return len(self.cookies(site_id)), self._updated.get(
                str(site_id), 0.0
            )


__all__ = [
    "GalleryCookieStore",
    "_domain_matches",
    "_root_domain",
]
