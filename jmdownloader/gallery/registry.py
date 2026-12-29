"""Site registry: built-in adapters plus user JSON / Python rules."""
from __future__ import annotations

import logging
import re
from collections import OrderedDict
from pathlib import Path

from .adapters import (
    AllGirlAdapter,
    AnihonetWallpaperAdapter,
    AnimePicturesAdapter,
    DanbooruAdapter,
    EshuushuuAdapter,
    GelbooruAdapter,
    MoebooruAdapter,
    SixteenKAdapter,
    UhdpaperAdapter,
    WallhavenAdapter,
)
from .adapters.base import SiteAdapter
from .http import HttpClient
from .rule_loader import (
    bundled_rules_dir,
    load_python_adapters,
    load_rule_adapters,
    user_rules_dir,
)

log = logging.getLogger(__name__)

BUILTIN_ORDER = (
    "yande",
    "konachan",
    "danbooru",
    "gelbooru",
    "wallhaven",
    "allgirl",
    "16knote",
    "16kclub",
    "anihonetwallpaper",
    "animepictures",
    "eshuushuu",
    "uhdpaper",
)


class SiteRegistry:
    def __init__(self, http: HttpClient, settings) -> None:
        self._http = http
        self._settings = settings
        self._adapters: "OrderedDict[str, SiteAdapter]" = OrderedDict()
        self.last_errors: list[str] = []
        self.last_sources: dict[str, str] = {}
        self.last_builtin_count = 0
        self.last_rule_count = 0
        self.reload()

    def _builtin(self, site_id: str) -> SiteAdapter | None:
        if site_id in ("yande", "konachan"):
            return MoebooruAdapter(self._http, self._settings, site=site_id)
        if site_id == "danbooru":
            return DanbooruAdapter(self._http, self._settings)
        if site_id == "gelbooru":
            return GelbooruAdapter(self._http, self._settings)
        if site_id == "wallhaven":
            return WallhavenAdapter(self._http, self._settings)
        if site_id == "allgirl":
            return AllGirlAdapter(self._http, self._settings)
        if site_id in ("16knote", "16kclub"):
            return SixteenKAdapter(self._http, self._settings, site=site_id)
        if site_id == "anihonetwallpaper":
            return AnihonetWallpaperAdapter(self._http, self._settings)
        if site_id == "animepictures":
            return AnimePicturesAdapter(self._http, self._settings)
        if site_id == "eshuushuu":
            return EshuushuuAdapter(self._http, self._settings)
        if site_id == "uhdpaper":
            return UhdpaperAdapter(self._http, self._settings)
        return None

    # -- accessors -------------------------------------------------------
    def sites(self) -> list[SiteAdapter]:
        return list(self._adapters.values())

    def ids(self) -> list[str]:
        return list(self._adapters.keys())

    def builtin_ids(self) -> list[str]:
        """Built-in ids even when currently filtered out by site rules."""
        return list(BUILTIN_ORDER)

    def sources(self) -> dict[str, str]:
        """Map site id -> rule file path (built-in sites are absent)."""
        return dict(self.last_sources)

    def get(self, site_id: str) -> SiteAdapter:
        adapter = self._adapters.get(str(site_id or ""))
        if adapter is not None:
            return adapter
        if self._adapters:
            return next(iter(self._adapters.values()))
        raise KeyError("没有可用的图库站点")

    def default_site_id(self) -> str:
        configured = str(self._settings.get("gallery_site", "yande") or "yande")
        if configured in self._adapters:
            return configured
        return next(iter(self._adapters.keys()), "yande")

    # -- reload ----------------------------------------------------------
    def reload(self) -> tuple[int, list[str]]:
        """Rebuild built-ins and load JSON/.py rules from both rule folders."""
        adapters: "OrderedDict[str, SiteAdapter]" = OrderedDict()
        sources: dict[str, str] = {}
        for site_id in BUILTIN_ORDER:
            try:
                adapter = self._builtin(site_id)
            except Exception as exc:  # pragma: no cover - defensive
                continue
            if adapter is not None:
                adapters[site_id] = adapter
        builtin_count = len(adapters)
        errors: list[str] = []
        rule_count = 0
        for loader in (load_rule_adapters, load_python_adapters):
            try:
                items, errs = loader(self._http, self._settings)
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(str(exc))
                continue
            errors.extend(errs)
            for adapter in items:
                if not isinstance(adapter, SiteAdapter):
                    continue
                if adapter.id in adapters and not bool(
                    getattr(adapter, "override", False)
                ):
                    errors.append(
                        f"{adapter.id}: 与已有站点同名，需在规则中设置 override=true"
                    )
                    continue
                adapters[adapter.id] = adapter
                source = str(getattr(adapter, "source_path", "") or "")
                if source:
                    sources[adapter.id] = source
                    rule_count += 1
        filtered: "OrderedDict[str, SiteAdapter]" = OrderedDict(
            (site_id, adapter)
            for site_id, adapter in adapters.items()
            if self._site_allowed(site_id)
        )
        self._adapters = filtered
        self.last_errors = errors
        self.last_sources = {
            site_id: path for site_id, path in sources.items() if site_id in filtered
        }
        self.last_builtin_count = builtin_count
        self.last_rule_count = rule_count
        log.info(
            "gallery registry reload: %d sites (%d builtin, %d rules loaded, "
            "%d filtered), %d errors",
            len(filtered),
            builtin_count,
            rule_count,
            max(0, len(adapters) - len(filtered)),
            len(errors),
        )
        return len(filtered), errors

    def resolve_rule_target(self) -> Path:
        """Where the draft importer should write rule files.

        ``gallery_rules_import_target``: ``user`` (default) or ``bundled``.
        ``gallery_rules_import_dir`` overrides both when it is set.
        """
        custom = str(self._settings.get("gallery_rules_import_dir", "") or "").strip()
        if custom:
            return Path(custom).expanduser()
        mode = str(
            self._settings.get("gallery_rules_import_target", "user") or "user"
        ).lower()
        if mode == "bundled":
            return bundled_rules_dir()
        return user_rules_dir()

    def _site_allowed(self, site_id: str) -> bool:
        mode = str(
            self._settings.get("gallery_site_mode", "all") or "all"
        ).lower()
        raw = str(self._settings.get("gallery_site_filter", "") or "")
        ids = {
            part.strip().lower()
            for part in re.split(r"[,;\s]+", raw)
            if part.strip()
        }
        key = site_id.lower()
        if mode == "whitelist" and ids:
            return key in ids
        if mode == "blacklist":
            return key not in ids
        return True

    def is_site_allowed(self, site_id: str) -> bool:
        """Public wrapper used by the draft converter for accurate reporting."""
        return self._site_allowed(str(site_id or ""))
