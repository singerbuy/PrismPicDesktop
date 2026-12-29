"""Thread-safe JSON backed settings store."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .config import (
    SETTINGS_FILE,
    default_download_dir,
    default_gallery_download_dir,
    ensure_dirs,
)


DEFAULTS: dict[str, Any] = {
    "download_dir": str(default_download_dir()),
    "format": "zip",
    "image_threads": 4,
    "chapter_threads": 2,
    "open_after_download": False,
    "skip_completed": True,
    "remember_session": True,
    "confirm_batch": True,
    "ai_upscale": True,
    "ai_model": "realesrgan_x4plus_anime_6B",
    "ai_scale": 2,
    "ai_tile": 0,
    "ai_tta": False,
    "online_sr_mode": "sr",
    "online_sr_model": "realesrgan_x4plus_anime_6B",
    "online_sr_scale": 4,
    "show_nsfw_notice": False,
    "start_page": "home",
    "last_folder_id": "0",
    "window": {"width": 1660, "height": 1020, "maximized": False},
    "cache": {"ranking": True},
    # Network: "system" follows the Windows/WinINET proxy then env vars,
    # "manual" uses proxy_url, "off" disables proxying.
    "proxy_mode": "system",
    "proxy_url": "",
    "proxy_bypass": "",
    "proxy_fallback": True,
    # JMComic domains (detected and saved by the app; best first).
    "jm_domain_auto_detect": True,
    "jm_domain_api_list": [],
    "jm_domain_html_list": [],
    "jm_domain_image": "",
    "jm_domains_checked_at": 0,
    # Account helpers.
    "jm_auto_checkin": True,
    "jm_last_checkin_date": "",
    "jm_last_checkin_status": "",
    "jm_history_auto_sync": True,
    "jm_history_last_sync_at": 0,
    "jm_favorites_last_sync_at": 0,
    "jm_custom_tags": [],
    "reader_zoom_custom": False,
    "reader_zoom": 1.0,
    "reader_mode": "strip",
    # Multi-site gallery ----------------------------------------------------
    "gallery_site": "yande",
    "gallery_query": "",
    "gallery_mode": "latest",
    "gallery_popular_period": "week",
    "gallery_popular_type": "",
    "gallery_safe_mode": True,
    "gallery_columns": 0,
    "gallery_min_column_width": 240,
    "gallery_show_meta": True,
    "gallery_sr_default": False,
    "gallery_sr_model": "realesrgan_x4plus_anime_6B",
    "gallery_sr_scale": 2,
    "gallery_tags_cn_path": "",
    "gallery_ua": {},
    "gallery_thumb_cache_mb": 1024,
    "gallery_media_cache_mb": 2048,
    "gallery_page_cache_ttl": 90,
    "gallery_detail_cache_ttl": 300,
    "gallery_video_volume": 80,
    "gallery_thumb_threads": 12,
    "gallery_thumb_interval": 0.02,
    "gallery_thumb_host_limit": 8,
    "gallery_tls_verify": True,
    "gallery_ca_bundle": "",
    "gallery_rules_enabled": True,
    "gallery_rules_import_target": "user",
    "gallery_rules_import_dir": "",
    "gallery_rules_convert_basic": True,
    "gallery_auto_verify": True,
    "gallery_auto_cookie": True,
    "gallery_site_mode": "all",
    "gallery_site_filter": "",
    "diversity_view": "VA",
    "diversity_requires": [],
    "diversity_sort": "newest",
    "gallery_upstream_repo": "https://github.com/asadahimeka/yandere-masonry",
    "gallery_upstream_branch": "main",
    "gallery_upstream_paths": "src/api/",
    "gallery_upstream_token": "",
    "gallery_download_dir": str(default_gallery_download_dir()),
    "gallery_group_by_site": True,
    "gallery_download_threads": 3,
    "gallery_overwrite_existing": False,
    "gallery_open_after_download": False,
    # Update checker (public GitHub Releases, no credentials shipped).
    "update_check_auto": True,
    "update_last_check_at": 0,
    "update_skipped_tag": "",
    "update_repo": "singerbuy/PrismPicDesktop",
}


class Settings:
    def __init__(self, path: Path = SETTINGS_FILE) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        ensure_dirs()
        self.load()

    # -- persistence -----------------------------------------------------
    def load(self) -> None:
        with self._lock:
            data: dict[str, Any] = {}
            try:
                if self._path.exists():
                    data = json.loads(self._path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            self._data = _deep_merge(DEFAULTS, data)
            # Migrate the previous Pictures/Downloads default to the new
            # E:\jm下载 default, while preserving an explicitly chosen path.
            legacy = {
                str(Path.home() / "Pictures" / "JM漫画"),
                str(Path.home() / "Downloads" / "JM漫画"),
                str(Path.home() / "JM漫画"),
            }
            if str(self._data.get("download_dir", "")) in legacy:
                self._data["download_dir"] = str(default_download_dir())
                try:
                    self.save()
                except Exception:
                    pass

    def save(self) -> None:
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(self._data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                tmp.replace(self._path)
            except Exception:
                pass

    # -- accessors -------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def set(self, key: str, value: Any, *, save: bool = True) -> None:
        with self._lock:
            self._data[key] = value
        if save:
            self.save()

    def update(self, mapping: dict[str, Any], *, save: bool = True) -> None:
        with self._lock:
            self._data.update(mapping)
        if save:
            self.save()

    @property
    def download_dir(self) -> Path:
        raw = str(self.get("download_dir") or default_download_dir())
        path = Path(raw).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return path

    @property
    def format(self) -> str:
        value = self.get("format", "zip")
        return value if value in ("zip", "pdf", "images") else "zip"

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data, ensure_ascii=False))


def _deep_merge(base: dict, override: dict) -> dict:
    result = json.loads(json.dumps(base))
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result
