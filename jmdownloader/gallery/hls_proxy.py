"""Small loopback HLS proxy used by the gallery video viewer.

QtMultimedia's FFmpeg backend does not share the application's cookie/proxy/UA
stack.  For sites such as Cosplaytele the HLS media host is only reachable
through that stack, so the player gets a local playlist whose segment requests
are fetched by :class:`HttpClient`.
"""
from __future__ import annotations

import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    proxy: "HlsProxy"

    def _send(self, data: bytes, content_type: str) -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/playlist.m3u8":
            try:
                self._send(
                    self.proxy.playlist_bytes(), "application/vnd.apple.mpegurl"
                )
            except Exception:
                self.send_error(502)
            return
        if parsed.path == "/asset":
            values = parse_qs(parsed.query).get("u") or []
            if not values:
                self.send_error(400)
                return
            try:
                self.proxy.stream_asset(self, unquote(values[0]))
            except Exception:
                try:
                    self.send_error(502)
                except Exception:
                    pass
            return
        self.send_error(404)

    def do_HEAD(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.end_headers()

    def log_message(self, *_args) -> None:
        pass


class HlsProxy:
    def __init__(
        self,
        http,
        site: str,
        referer: str,
        playlist_url: str,
        media_cache=None,
    ) -> None:
        self._http = http
        self._site = site
        self._referer = referer
        self._playlist_url = playlist_url
        self._media_cache = media_cache
        self._cache: tuple[float, bytes] | None = None
        self._segments: list[str] = []
        self._play_index = -1
        self._segment_cache: dict[str, bytes] = {}
        self._segment_lock = threading.Lock()
        self._pending: dict[str, threading.Event] = {}
        self._prefetch_ahead = 4
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        handler = type("_BoundHlsHandler", (_Handler,), {"proxy": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="gallery-hls-proxy",
            daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("HLS proxy 未启动")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/playlist.m3u8"

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def playlist_bytes(self) -> bytes:
        import time

        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < 1.0:
            return self._cache[1]
        text = self._http.get_text(
            self._site,
            self._playlist_url,
            referer=self._referer,
            timeout=(8.0, 30.0),
        )
        lines: list[str] = []
        segments: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                lines.append(line)
                continue
            if stripped.startswith("#"):
                lines.append(self._rewrite_tag(line, self._playlist_url))
                continue
            absolute = urljoin(self._playlist_url, stripped)
            segments.append(absolute)
            lines.append(self._asset_url(absolute))
        with self._segment_lock:
            self._segments = segments
            self._play_index = 0
        data = ("\n".join(lines) + "\n").encode("utf-8")
        self._cache = (now, data)
        self._prefetch_window()
        return data

    def _rewrite_tag(self, line: str, base_url: str) -> str:
        def replace(match: re.Match[str]) -> str:
            absolute = urljoin(base_url, match.group(2))
            return f'{match.group(1)}"{self._asset_url(absolute)}"'

        return re.sub(
            r'(URI\s*=\s*")([^"]+)"',
            replace,
            line,
            flags=re.IGNORECASE,
        )

    def _asset_url(self, url: str) -> str:
        if self._server is None:
            return url
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/asset?u={quote(url, safe='')}"

    def fetch(self, url: str) -> tuple[bytes, str]:
        with self._segment_lock:
            cached = self._segment_cache.get(url)
            pending = self._pending.get(url)
        if cached is not None:
            return cached, self._content_type(url)
        if pending is not None:
            pending.wait(timeout=45.0)
            with self._segment_lock:
                cached = self._segment_cache.get(url)
            if cached is not None:
                return cached, self._content_type(url)
        event = threading.Event()
        with self._segment_lock:
            self._pending[url] = event
        try:
            data = self._http.get_bytes(
                self._site,
                url,
                referer=self._referer,
                timeout=(8.0, 60.0),
                retries=1,
            )
            with self._segment_lock:
                self._segment_cache[url] = data
                while len(self._segment_cache) > 3:
                    self._segment_cache.pop(next(iter(self._segment_cache)))
            self._prefetch_window()
        finally:
            with self._segment_lock:
                self._pending.pop(url, None)
            event.set()
        return data, self._content_type(url)

    def _segment_index(self, url: str) -> int:
        with self._segment_lock:
            try:
                return self._segments.index(url)
            except ValueError:
                return -1

    def _prefetch_window(self) -> None:
        with self._segment_lock:
            if not self._segments:
                return
            start = max(0, self._play_index)
            end = min(len(self._segments), start + self._prefetch_ahead)
            targets = [
                self._segments[index]
                for index in range(start, end)
                if self._segments[index] not in self._segment_cache
                and self._segments[index] not in self._pending
            ]
        for target in targets:
            self._start_prefetch(target)

    def _start_prefetch(self, url: str) -> None:
        with self._segment_lock:
            if url in self._segment_cache or url in self._pending:
                return
            event = threading.Event()
            self._pending[url] = event

        def worker() -> None:
            try:
                data = self._http.get_bytes(
                    self._site,
                    url,
                    referer=self._referer,
                    timeout=(8.0, 90.0),
                    retries=1,
                )
                with self._segment_lock:
                    self._segment_cache[url] = data
                    while len(self._segment_cache) > 8:
                        self._segment_cache.pop(next(iter(self._segment_cache)))
            except Exception:
                pass
            finally:
                with self._segment_lock:
                    self._pending.pop(url, None)
                event.set()
            self._prefetch_window()

        threading.Thread(
            target=worker,
            name="gallery-hls-prefetch",
            daemon=True,
        ).start()

    def _get_segment(self, url: str) -> bytes:
        with self._segment_lock:
            cached = self._segment_cache.get(url)
            pending = self._pending.get(url)
        if cached is not None:
            return cached
        if pending is None:
            self._start_prefetch(url)
            with self._segment_lock:
                pending = self._pending.get(url)
        if pending is not None:
            pending.wait(timeout=60.0)
            with self._segment_lock:
                cached = self._segment_cache.get(url)
            if cached is not None:
                return cached
        data = self._http.get_bytes(
            self._site,
            url,
            referer=self._referer,
            timeout=(8.0, 90.0),
            retries=1,
        )
        with self._segment_lock:
            self._segment_cache[url] = data
        return data

    def stream_asset(self, handler: BaseHTTPRequestHandler, url: str) -> None:
        index = self._segment_index(url)
        if index >= 0:
            with self._segment_lock:
                self._play_index = index
        data = self._get_segment(url)
        self._send_bytes(handler, data, self._content_type(url))
        self._prefetch_window()

    @staticmethod
    def _send_bytes(
        handler: BaseHTTPRequestHandler, data: bytes, content_type: str
    ) -> None:
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", content_type)
            handler.send_header("Content-Length", str(len(data)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            handler.wfile.write(data)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


    @staticmethod
    def _content_type(url: str) -> str:
        lower = url.lower()
        if ".m3u8" in lower:
            return "application/vnd.apple.mpegurl"
        if ".ts" in lower:
            return "video/mp2t"
        if ".m4s" in lower or ".mp4" in lower:
            return "video/mp4"
        return "application/octet-stream"
