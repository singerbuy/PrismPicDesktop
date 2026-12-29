"""cosplaytele.com adapter.

WordPress REST exposes each cosplay post with its full content and embedded
taxonomies.  A post is represented by its first content image; the source site
does not expose a smaller generated size for those inline images.
"""
from __future__ import annotations

import base64
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

try:
    from Crypto.Cipher import AES
except Exception:
    AES = None

from ..errors import CapabilityUnavailable, NetworkError
from ..models import Capabilities, GalleryImage, GalleryPage, GalleryPost, SearchQuery
from .base import SiteAdapter, absolute_url, ext_from_url

BASE = "https://cosplaytele.com"
API = f"{BASE}/wp-json/wp/v2/posts"
PAGE_SIZE = 40
_BAD_SRC = re.compile(r"^data:", re.IGNORECASE)


class CosplayteleAdapter(SiteAdapter):
    id = "cosplaytele"
    name = "Cosplaytele"
    base_url = BASE
    capabilities = Capabilities(
        rating_filters=("safe", "all"),
        detail=False,
        max_page=0,
        tag_suggest=False,
    )

    def __init__(self, http, settings=None, *, site: str = "cosplaytele") -> None:
        super().__init__(http, settings, site_id=site)
        self.name = "Cosplaytele"
        self.base_url = BASE

    def search(self, query: SearchQuery) -> GalleryPage:
        page = max(1, int(query.page))
        params: dict[str, object] = {
            "page": page,
            "per_page": PAGE_SIZE,
            "_embed": 1,
        }
        tags = self.normalize_tags(query.tags)
        if tags:
            params["search"] = tags
        try:
            data = self.http.get_json(
                self.id,
                API,
                params=params,
                referer=self.referer,
                timeout=(8.0, 28.0),
            )
        except NetworkError as exc:
            raise CapabilityUnavailable(
                f"Cosplaytele 接口暂时不可用：{exc}"
            ) from exc
        if not isinstance(data, list):
            raise CapabilityUnavailable("Cosplaytele 接口返回了异常数据")
        posts: list[GalleryPost] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            post = self._post(item)
            if post is not None:
                if (
                    self.safe_mode
                    and query.rating != "all"
                    and post.rating != "s"
                ):
                    continue
                posts.append(post)
        return GalleryPage(
            posts=tuple(posts),
            page=page,
            has_more=len(data) >= PAGE_SIZE,
            total=0,
        )

    def resolve_video_url(self, embed_url: str) -> str:
        """Resolve a cossora.stream iframe to a playable HLS URL."""
        cache = getattr(self, "_video_cache", None)
        if cache is None:
            cache = {}
            self._video_cache = cache
        if embed_url in cache:
            return cache[embed_url]
        html = self.http.get_text(
            self.id,
            embed_url,
            referer=f"{BASE}/",
            timeout=(8.0, 30.0),
        )
        encrypted = re.search(
            r"const\s+videoURL\s*=\s*['\"]([^'\"]+)['\"]", html
        )
        key_match = re.search(
            r"decryptLink\s*\(\s*videoURL\s*,\s*['\"]([0-9a-fA-F]+)['\"]\s*\)",
            html,
        )
        if not encrypted or not key_match:
            direct = re.search(
                r"https?://[^'\"\s]+\.m3u8(?:\?[^'\"\s]*)?", html
            )
            if direct:
                cache[embed_url] = direct.group(0)
                return direct.group(0)
            raise CapabilityUnavailable("无法解析 Cosplaytele 视频地址")
        if AES is None:
            raise CapabilityUnavailable("缺少视频解密组件")
        try:
            raw = base64.b64decode(encrypted.group(1))
            cipher = AES.new(
                key_match.group(1).encode("ascii"),
                AES.MODE_CBC,
                raw[:16],
            )
            plain = cipher.decrypt(raw[16:])
            plain = plain[:-plain[-1]] if plain else plain
            stream_url = plain.decode("utf-8")
        except Exception as exc:
            raise CapabilityUnavailable(f"视频地址解密失败：{exc}") from exc
        playlist = self.http.get_text(
            self.id,
            stream_url,
            referer=embed_url,
            timeout=(8.0, 30.0),
        )
        variants = [
            line.strip()
            for line in playlist.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        resolved = urljoin(stream_url, variants[0]) if variants else stream_url
        cache[embed_url] = resolved
        return resolved

    def _post(self, item: dict) -> GalleryPost | None:
        post_id = str(item.get("id") or "")
        link = str(item.get("link") or "")
        if not post_id or not link:
            return None
        html = ""
        content = item.get("content")
        if isinstance(content, dict):
            html = str(content.get("rendered") or "")
        soup = BeautifulSoup(html or "", "lxml")
        image_urls: list[str] = []
        for image in soup.find_all("img"):
            for attr in ("data-src", "src"):
                value = str(image.get(attr) or "").strip()
                if not value or _BAD_SRC.match(value):
                    continue
                resolved = absolute_url(BASE, value)
                if resolved and resolved not in image_urls:
                    image_urls.append(resolved)
                break
        embedded = item.get("_embedded")
        featured = {}
        if isinstance(embedded, dict):
            media = embedded.get("wp:featuredmedia")
            if isinstance(media, list) and media and isinstance(media[0], dict):
                featured = media[0]
        if not image_urls and featured:
            value = str(featured.get("source_url") or "").strip()
            if value:
                image_urls.append(absolute_url(BASE, value))
        album = [
            GalleryImage(
                preview_url=url,
                sample_url=url,
                file_url=url,
                file_ext=ext_from_url(url, "webp"),
                media_type="image",
            )
            for url in image_urls
        ]
        for video in soup.find_all("video"):
            source = video.find("source", attrs={"src": True})
            file_url = str(
                (source.get("src") if source is not None else "")
                or video.get("src")
                or ""
            ).strip()
            if not file_url:
                continue
            file_url = absolute_url(BASE, file_url)
            poster = absolute_url(
                BASE, str(video.get("poster") or "").strip()
            )
            album.append(
                GalleryImage(
                    preview_url=poster,
                    sample_url=poster,
                    file_url=file_url,
                    file_ext=ext_from_url(file_url, "mp4"),
                    media_type="video",
                )
            )
        for iframe in soup.find_all("iframe"):
            src = str(iframe.get("src") or iframe.get("data-src") or "").strip()
            if not src:
                continue
            embed_url = absolute_url(BASE, src)
            if "cossora.stream" not in embed_url and "/embed/" not in embed_url:
                continue
            poster = album[0].preview_url if album else ""
            album.append(
                GalleryImage(
                    preview_url=poster,
                    sample_url=poster,
                    file_url=embed_url,
                    file_ext="mp4",
                    media_type="video",
                    embed_url=embed_url,
                )
            )
        if not album:
            return None
        first = album[0]
        album = tuple(album)
        tags: list[str] = []
        tag_types: dict[str, str] = {}
        categories: list[str] = []
        if isinstance(embedded, dict):
            groups = embedded.get("wp:term")
            if isinstance(groups, list):
                for group in groups:
                    if not isinstance(group, list):
                        continue
                    for term in group:
                        if not isinstance(term, dict):
                            continue
                        name = str(term.get("name") or "").strip()
                        taxonomy = str(term.get("taxonomy") or "")
                        if not name or name in tags:
                            continue
                        tags.append(name)
                        tag_types[name] = (
                            "copyright" if taxonomy == "category" else "general"
                        )
                        if taxonomy == "category":
                            categories.append(name.lower())
        rating = (
            "e"
            if any("nude" in name or "adult" in name for name in categories)
            else "q"
        )
        title_html = item.get("title")
        if isinstance(title_html, dict):
            title_html = str(title_html.get("rendered") or "")
        title = BeautifulSoup(str(title_html or ""), "lxml").get_text(" ", strip=True)
        return GalleryPost(
            site=self.id,
            id=post_id,
            title=title,
            preview_url=absolute_url(BASE, first.preview_url or first.file_url),
            sample_url=absolute_url(BASE, first.sample_url or first.file_url),
            file_url=absolute_url(BASE, first.file_url),
            width=0,
            height=0,
            file_ext=first.file_ext,
            tags=tuple(tags),
            tag_types=tag_types,
            score=0,
            rating=rating,
            page_url=link,
            source=str(item.get("link") or ""),
            images=album,
        )
