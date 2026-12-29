"""JMComic API/HTML/image domain discovery, health checks and persistence.

The upstream ``jmcomic`` package ships candidate domain lists and can rotate
between them, but it keeps that state in memory.  This module performs a
real health check (which is what ``check_domains.py`` from upstream does),
applies the working domains to the clients and stores the result so the next
launch starts on the best known routes.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from jmcomic import JmModuleConfig, JmOption

log = logging.getLogger(__name__)

# Kept as a safety net when every discovered / configured domain fails the
# health check.  These are the same fallbacks used by the upstream diagnostic.
FALLBACK_API_DOMAINS = (
    "www.cdnutc.club",
    "www.cdngwc.net",
    "www.cdngwc.club",
    "www.cdngwc.cc",
    "www.cdnhjk.net",
)
FALLBACK_HTML_DOMAINS = (
    "18comic.vip",
    "18comic.ink",
    "18comic.org",
    "jmcomic-zzz.one",
    "jmcomic-zzz.org",
    "comic18j-jjeg.cc",
    "comic18j-hbd.online",
    "comic18j-jjeg.club",
)

# One directory-health check at a time; probing uses short-lived clients but
# still reads/writes a few global jmcomic settings.
_PROBE_LOCK = threading.RLock()


@dataclass
class DomainProbe:
    kind: str  # "api" or "html"
    domain: str
    ok: bool
    latency_ms: float
    status: int | None = None
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "domain": self.domain,
            "ok": self.ok,
            "latency_ms": self.latency_ms,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class DomainDetection:
    api: list[str] = field(default_factory=list)
    html: list[str] = field(default_factory=list)
    image: str = ""
    probes: list[DomainProbe] = field(default_factory=list)
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "api": list(self.api),
            "html": list(self.html),
            "image": self.image,
            "probes": [probe.to_dict() for probe in self.probes],
            "checked_at": self.checked_at,
        }


def _unique_domains(values) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values or ():
        text = str(value or "").strip()
        if not text:
            continue
        try:
            parsed = urlsplit(text if "://" in text else f"//{text}")
            host = (parsed.hostname or "").lower()
        except Exception:
            host = ""
        if not host or host == "t.me":
            continue
        normalized = text.rstrip("/")
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def candidate_api_domains(settings) -> list[str]:
    saved = settings.get("jm_domain_api_list", []) or []
    current = list(JmModuleConfig.DOMAIN_API_LIST or [])
    updated = list(JmModuleConfig.DOMAIN_API_UPDATED_LIST or [])
    return _unique_domains(
        list(saved) + updated + current + list(FALLBACK_API_DOMAINS)
    )


def candidate_html_domains(
    settings, *, discover: bool = True, extra=()
) -> list[str]:
    values: list = list(settings.get("jm_domain_html_list", []) or [])
    values.extend(JmModuleConfig.DOMAIN_HTML_LIST or [])
    values.extend(extra or ())
    values.extend(FALLBACK_HTML_DOMAINS)
    if discover:
        try:
            values.extend(JmModuleConfig.get_html_domain_all() or [])
        except Exception as exc:
            log.debug("HTML domain discovery failed: %s", exc)
    return _unique_domains(values)


def _looks_like_challenge(text: str) -> bool:
    lowered = (text or "").lower()
    if "just a moment" in lowered or "cf-browser-verification" in lowered:
        return True
    # Cloudflare injects a challenge-platform script into normal JM pages too,
    # so only treat those markers as a challenge when the page is tiny (an
    # interstitial instead of a real album page).
    if len(text or "") < 20000 and any(
        marker in lowered
        for marker in ("challenge-platform", "__cf_chl", "cf-chl-")
    ):
        return True
    return False


def _looks_like_jm_html(text: str) -> bool:
    lowered = (text or "").lower()
    return any(
        marker in lowered
        for marker in ("18comic", "jmcomic", "禁漫")
    )


def _probe_api_domain(
    domain: str,
    proxies: dict[str, str] | None,
    timeout: float,
) -> tuple[DomainProbe, str, str]:
    """Probe one API domain; returns (probe, img_host, main_web_host)."""
    started = time.perf_counter()
    try:
        option = JmOption.default()
        try:
            option.client.retry_times = 0
        except Exception:
            pass
        with _PROBE_LOCK:
            # A non-empty cookie skips ensure_have_cookies()'s extra /setting
            # request during client creation.
            client = option.new_jm_client(
                impl="api",
                domain_list=[domain],
                proxies=proxies,
                cookies={"_domain_probe": "1"},
            )
        resp = client.req_api("/setting", timeout=timeout, retry_times=0)
        elapsed = (time.perf_counter() - started) * 1000.0
        status = int(getattr(resp.resp, "status_code", 0) or 0)
        data = getattr(resp, "res_data", None)
        if not hasattr(data, "get"):
            data = getattr(resp, "model_data", None)
        if not hasattr(data, "get") or not (
            data.get("version") or data.get("jm3_version") or data.get("img_host")
        ):
            return (
                DomainProbe("api", domain, False, round(elapsed, 1), status, "非 API 设置响应"),
                "",
                "",
            )
        image = str(data.get("img_host") or "").strip()
        web = str(data.get("main_web_host") or "").strip()
        return (
            DomainProbe("api", domain, True, round(elapsed, 1), status, "API 可用"),
            image,
            web,
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - started) * 1000.0
        return (
            DomainProbe("api", domain, False, round(elapsed, 1), None, str(exc)[:180]),
            "",
            "",
        )


def _probe_html_domain(
    domain: str,
    proxies: dict[str, str] | None,
    timeout: float,
) -> DomainProbe:
    started = time.perf_counter()
    try:
        option = JmOption.default()
        try:
            option.client.retry_times = 0
        except Exception:
            pass
        with _PROBE_LOCK:
            client = option.new_jm_client(
                impl="html",
                domain_list=[domain],
                proxies=proxies,
            )
        resp = client.get(
            "/", allow_redirects=True, timeout=timeout, retry_times=0
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        status = int(resp.status_code)
        text = resp.text or ""
        if status == 200:
            if _looks_like_challenge(text):
                return DomainProbe(
                    "html", domain, False, round(elapsed, 1), status, "Cloudflare 验证"
                )
            if not _looks_like_jm_html(text):
                return DomainProbe(
                    "html", domain, False, round(elapsed, 1), status, "非 JM 网页"
                )
            final_domain = ""
            try:
                final_domain = (urlsplit(str(getattr(resp, "url", "") or "")).hostname or "")
            except Exception:
                final_domain = ""
            detail = "网页可用" if not final_domain or final_domain == domain else f"跳转至 {final_domain}"
            return DomainProbe("html", domain, True, round(elapsed, 1), status, detail)
        return DomainProbe(
            "html", domain, False, round(elapsed, 1), status, f"HTTP {status}"
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - started) * 1000.0
        return DomainProbe("html", domain, False, round(elapsed, 1), None, str(exc)[:180])


def detect_domains(
    settings,
    proxies: dict[str, str] | None = None,
    *,
    timeout: float = 5.0,
    max_api: int = 14,
    max_html: int = 18,
) -> DomainDetection:
    """Check candidate domains concurrently and return the working ones."""
    api_candidates = candidate_api_domains(settings)[:max_api]
    api_probes: list[DomainProbe] = []
    api_images: dict[str, str] = {}
    html_extra: list[str] = []

    if api_candidates:
        workers = min(8, max(1, len(api_candidates)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jm-domain-api") as pool:
            futures = {
                domain: pool.submit(_probe_api_domain, domain, proxies, timeout)
                for domain in api_candidates
            }
            for domain, future in futures.items():
                try:
                    probe, image, web = future.result()
                except Exception as exc:
                    probe = DomainProbe("api", domain, False, 0.0, None, str(exc)[:180])
                    image, web = "", ""
                api_probes.append(probe)
                if image:
                    api_images[domain] = image
                if web:
                    html_extra.append(web)

    available_api = sorted(
        (probe for probe in api_probes if probe.ok),
        key=lambda item: item.latency_ms,
    )

    html_candidates = candidate_html_domains(
        settings, extra=html_extra
    )[:max_html]
    html_probes: list[DomainProbe] = []
    if html_candidates:
        workers = min(8, max(1, len(html_candidates)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jm-domain-html") as pool:
            futures = [
                pool.submit(_probe_html_domain, domain, proxies, timeout)
                for domain in html_candidates
            ]
            for future in futures:
                try:
                    html_probes.append(future.result())
                except Exception as exc:
                    html_probes.append(
                        DomainProbe("html", "?", False, 0.0, None, str(exc)[:180])
                    )

    available_html = sorted(
        (probe for probe in html_probes if probe.ok),
        key=lambda item: item.latency_ms,
    )

    image = ""
    for probe in available_api:
        image = api_images.get(probe.domain, "")
        if image:
            break

    detection = DomainDetection(
        api=[probe.domain for probe in available_api],
        html=[probe.domain for probe in available_html],
        image=image,
        probes=api_probes + html_probes,
        checked_at=time.time(),
    )
    log.info(
        "JM domain check: api=%s html=%s image=%s (probed %d)",
        detection.api[:3] or "-",
        detection.html[:3] or "-",
        detection.image or "-",
        len(detection.probes),
    )
    return detection
