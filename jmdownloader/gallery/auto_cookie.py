"""Automatic Cookie acquisition for gallery human verification.

When QtWebEngine is available, :mod:`browser` captures the cookies set by the
embedded Chromium profile as soon as the challenge is solved.  Lightweight
portable builds exclude QtWebEngine, so this module provides the complementary
source: reading already-verified cookies from the user's installed browsers
(Microsoft Edge / Chrome / Chromium / Firefox) on Windows.

The browser databases are always opened as read-only copies so locked SQLite
files and running browsers are never modified.  Chromium's DPAPI-protected
cookie values are decrypted for the current Windows user.  All records are
converted to the domain/path-aware format used by :class:`GalleryCookieStore`.
"""
from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

from .cookies import _root_domain

log = logging.getLogger(__name__)

# Cookies that indicate a Cloudflare / bot challenge has been passed.
CLEARANCE_NAMES = frozenset(
    {
        "cf_clearance",
        "__cf_bm",
        "__cflb",
        "__cfduid",
        "cf_chl_rt_tk",
        "cf_chl_tk",
        "ak_bmsc",
        "bm_sz",
        "bm_sv",
        "JSESSIONID",
        "PHPSESSID",
    }
)
STRONG_CLEARANCE_NAMES = frozenset(
    {"cf_clearance", "__cf_bm", "ak_bmsc", "bm_sz", "__Host-gd_until"}
)


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_unprotect(raw: bytes) -> bytes | None:
    """Decrypt a Chromium ``v10``/``v11`` DPAPI cookie for the current user."""
    if os.name != "nt" or not raw:
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_blob = _DATA_BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw, len(raw)), ctypes.POINTER(ctypes.c_ubyte)))
        out_blob = _DATA_BLOB()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        )
        if not ok or not out_blob.cbData:
            return None
        buffer = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        kernel32.LocalFree(out_blob.pbData)
        return buffer
    except Exception:
        log.debug("DPAPI cookie decrypt failed", exc_info=True)
        return None


def _chromium_value(value, encrypted_value) -> str:
    """Return plaintext cookie value from Chromium's ``value``/``encrypted_value``."""
    if value:
        try:
            return value.decode("utf-8", "ignore") if isinstance(value, bytes) else str(value)
        except Exception:
            return ""
    raw = encrypted_value or b""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        return ""
    raw = bytes(raw)
    if not raw:
        return ""
    if raw[:3] in (b"v10", b"v11"):
        plain = _dpapi_unprotect(raw)
        return plain.decode("utf-8", "ignore") if plain else ""
    # v20 (app-bound / AES-GCM) cannot be decrypted with DPAPI alone; skip it.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _local_app_data() -> Path:
    raw = os.environ.get("LOCALAPPDATA") or ""
    return Path(raw) if raw else Path.home() / "AppData" / "Local"


def _app_data() -> Path:
    raw = os.environ.get("APPDATA") or ""
    return Path(raw) if raw else Path.home() / "AppData" / "Roaming"


def _chromium_databases() -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    roots = [
        ("Edge", _local_app_data() / "Microsoft" / "Edge" / "User Data"),
        ("Chrome", _local_app_data() / "Google" / "Chrome" / "User Data"),
        ("Chromium", _local_app_data() / "Chromium" / "User Data"),
        ("Brave", _local_app_data() / "BraveSoftware" / "Brave-Browser" / "User Data"),
    ]
    for browser, user_data in roots:
        if not user_data.is_dir():
            continue
        try:
            profiles = [user_data / "Default"]
            profiles += sorted(
                path for path in user_data.glob("Profile *") if path.is_dir()
            )
            for profile in profiles:
                for relative in (Path("Network") / "Cookies", Path("Cookies")):
                    db = profile / relative
                    if db.is_file():
                        candidates.append((browser, db))
        except Exception:
            log.debug("could not scan %s profile", browser, exc_info=True)
    return candidates


def _firefox_databases() -> list[tuple[str, Path]]:
    base = _app_data() / "Mozilla" / "Firefox" / "Profiles"
    if not base.is_dir():
        return []
    try:
        return [
            ("Firefox", db)
            for db in sorted(base.glob("*.default*"))
            if (db / "cookies.sqlite").is_file()
            for db in [db / "cookies.sqlite"]
        ]
    except Exception:
        log.debug("could not scan Firefox profiles", exc_info=True)
        return []


def _copy_sqlite(db: Path) -> Path | None:
    """Copy a locked browser SQLite database into a private temporary file."""
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix="prismpic_cookies_"))
        target = tmp_dir / "cookies.sqlite"
        shutil.copyfile(db, target)
        return target
    except Exception:
        log.debug("could not copy cookie database %s", db, exc_info=True)
        return None


def _related(domain: str, root: str, host: str) -> bool:
    clean = (domain or "").lstrip(".").lower()
    if not clean:
        return False
    if host and (clean == host or clean.endswith("." + host) or host.endswith("." + clean)):
        return True
    return bool(root) and _root_domain(clean) == root


def _read_chromium(db: Path, host: str, root: str) -> list[dict]:
    copy = _copy_sqlite(db)
    if copy is None:
        return []
    records: list[dict] = []
    try:
        conn = sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT host_key, name, value, encrypted_value, path, "
                "is_secure, expires_utc, creation_utc "
                "FROM cookies WHERE name IS NOT NULL AND name != ''"
            ).fetchall()
        finally:
            conn.close()
        now_chromium = int((time.time() + 11644473600) * 1_000_000)
        for domain, name, value, encrypted, path, secure, expires, created in rows:
            if not _related(domain, root, host):
                continue
            if expires and expires < now_chromium:
                continue
            text = _chromium_value(value, encrypted)
            if not text:
                continue
            expires_unix = 0
            if expires:
                expires_unix = max(0, int(expires / 1_000_000 - 11644473600))
            records.append(
                {
                    "name": str(name),
                    "value": text,
                    "domain": str(domain or "").lstrip(".").lower(),
                    "path": str(path or "/"),
                    "secure": bool(secure),
                    "expires": expires_unix,
                    "_created": int(created or 0),
                }
            )
    except Exception:
        log.debug("could not read Chromium cookies from %s", db, exc_info=True)
    finally:
        try:
            copy.unlink(missing_ok=True)
            copy.parent.rmdir()
        except Exception:
            pass
    return records


def _read_firefox(db: Path, host: str, root: str) -> list[dict]:
    copy = _copy_sqlite(db)
    if copy is None:
        return []
    records: list[dict] = []
    try:
        conn = sqlite3.connect(f"file:{copy.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT host, name, value, path, isSecure, expiry, creationTime "
                "FROM moz_cookies WHERE name IS NOT NULL AND name != ''"
            ).fetchall()
        finally:
            conn.close()
        now = time.time()
        for domain, name, value, path, secure, expires, created in rows:
            if not _related(domain, root, host):
                continue
            if expires and expires < now:
                continue
            if not value:
                continue
            records.append(
                {
                    "name": str(name),
                    "value": str(value),
                    "domain": str(domain or "").lstrip(".").lower(),
                    "path": str(path or "/"),
                    "secure": bool(secure),
                    "expires": int(expires or 0),
                    "_created": int(created or 0),
                }
            )
    except Exception:
        log.debug("could not read Firefox cookies from %s", db, exc_info=True)
    finally:
        try:
            copy.unlink(missing_ok=True)
            copy.parent.rmdir()
        except Exception:
            pass
    return records


def collect_system_cookies(site_id: str, adapter) -> list[dict]:
    """Collect domain-relevant cookies from installed browsers (no writeback)."""
    host = (urlsplit(adapter.base_url).hostname or "").lower()
    root = _root_domain(host)
    if not host:
        return []
    gathered: list[dict] = []
    for browser, db in _chromium_databases():
        try:
            gathered.extend(_read_chromium(db, host, root))
        except Exception:
            continue
    for browser, db in _firefox_databases():
        try:
            gathered.extend(_read_firefox(db, host, root))
        except Exception:
            continue
    # Prefer challenge cookies and fresh entries when keys collide.
    gathered.sort(
        key=lambda item: (
            item["name"] in STRONG_CLEARANCE_NAMES,
            item["name"] in CLEARANCE_NAMES,
            item.get("_created", 0),
        ),
        reverse=True,
    )
    merged: dict[tuple[str, str, str], dict] = {}
    for item in gathered:
        key = (item["name"], item["domain"], item["path"])
        if key not in merged:
            merged[key] = item
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in merged.values()]


def import_system_cookies(service, site_id: str) -> list[dict]:
    """Import cookies from installed browsers and persist them for ``site_id``."""
    adapter = service.adapter(site_id)
    records = collect_system_cookies(site_id, adapter)
    if not records:
        return []
    try:
        service.cookies.update_records(site_id, records, merge=True)
    except Exception:
        log.debug("could not persist imported cookies for %s", site_id, exc_info=True)
        return []
    log.info(
        "auto cookie import: site=%s records=%d names=%s",
        site_id,
        len(records),
        ",".join(sorted({item["name"] for item in records}))[:200],
    )
    return records


def has_clearance(records: list[dict]) -> bool:
    """True when the record set includes a bot-challenge clearance cookie."""
    return any(
        str(item.get("name") or "") in STRONG_CLEARANCE_NAMES
        for item in records or []
    )


__all__ = [
    "CLEARANCE_NAMES",
    "STRONG_CLEARANCE_NAMES",
    "collect_system_cookies",
    "has_clearance",
    "import_system_cookies",
]
