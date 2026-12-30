"""Dedicated hdplay4u.net stream source adapter, manifest capture, and MP4 remux.

Kept completely isolated from legacy link-finder sources and delivery logic.
All outbound URLs pass SSRF validation via hls_proxy.validate_proxy_target_url.
Does not solve or bypass CAPTCHAs, bot checks, DRM, or authentication walls.
"""

from __future__ import annotations

import html
import re
import shutil
import subprocess
from http import HTTPStatus
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import hls_proxy

DEFAULT_STREAM_ORIGIN = "https://hdplay4u.net"
DEFAULT_STREAM_REFERER = "https://hdplay4u.net/"
DEFAULT_STREAM_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
MAX_SEARCH_HTML_BYTES = 2 * 1024 * 1024
MAX_SEARCH_RESULTS = 24
MAX_MANIFEST_INSPECT_BYTES = 2 * 1024 * 1024
FFMPEG_CHUNK_BYTES = 64 * 1024

_BOT_CHECK_PATTERNS = (
    "cf-turnstile",
    "challenges.cloudflare.com",
    "g-recaptcha",
    "hcaptcha.com",
    "verify you are human",
    "just a moment...",
)
_INSPECTABLE_CONTENT_TYPES = (
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
    "application/octet-stream",
    "text/plain",
    "text/html",
    "text/css",
    "javascript",
    "image/",
)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


class StreamAdapterError(RuntimeError):
    """Structured error returned by stream adapter endpoints."""

    def __init__(self, code: str, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _sanitize_header_url(raw: str, fallback: str = "") -> str:
    candidate = str(raw or "").replace("\r", "").replace("\n", "").strip()
    if not candidate:
        return fallback
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return fallback
    return candidate[:2048]


def _derive_origin(raw_origin: str, raw_referer: str) -> str:
    origin_url = _sanitize_header_url(raw_origin)
    if origin_url:
        parsed = urlparse(origin_url)
        return f"{parsed.scheme}://{parsed.netloc}"
    ref_url = _sanitize_header_url(raw_referer)
    if ref_url:
        parsed = urlparse(ref_url)
        return f"{parsed.scheme}://{parsed.netloc}"
    return DEFAULT_STREAM_ORIGIN


def _sanitize_user_agent(raw: str) -> str:
    cleaned = str(raw or "").replace("\r", "").replace("\n", "").replace("\x00", "").strip()
    if not cleaned or len(cleaned) > 512:
        return DEFAULT_STREAM_USER_AGENT
    return cleaned


def _looks_like_bot_check(body: str) -> bool:
    lowered = body.lower()
    return any(marker in lowered for marker in _BOT_CHECK_PATTERNS)


def _should_inspect_response(content_type: str, status: int) -> bool:
    if not 200 <= status < 300:
        return False
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if not media_type:
        return True
    return any(token in media_type for token in _INSPECTABLE_CONTENT_TYPES)


def _safe_filename(title: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", str(title or "").strip()).strip("._-")
    if not cleaned:
        cleaned = "stream"
    if len(cleaned) > 96:
        cleaned = cleaned[:96].rstrip("._-")
    if not cleaned.lower().endswith(".mp4"):
        cleaned = f"{cleaned}.mp4"
    return cleaned


class _CardLinkParser(HTMLParser):
    """Lightweight HTML parser extracting movie/episode links and posters."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.base_host = (urlparse(base_url).hostname or "").lower()
        self.items: list[dict[str, str]] = []
        self._in_anchor = False
        self._anchor_href = ""
        self._anchor_title = ""
        self._anchor_text: list[str] = []
        self._anchor_img = ""
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if lower in {"nav", "header", "footer", "aside", "script", "style"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if lower == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self._in_anchor = True
                self._anchor_href = urljoin(self.base_url, href)
                self._anchor_title = attr_map.get("title", "").strip()
                self._anchor_text = []
                self._anchor_img = ""
        elif lower == "img" and self._in_anchor and not self._anchor_img:
            src = (
                attr_map.get("data-src")
                or attr_map.get("data-lazy-src")
                or attr_map.get("src")
                or ""
            ).strip()
            if src and not src.startswith("data:"):
                self._anchor_img = urljoin(self.base_url, src)

    def handle_data(self, data: str) -> None:
        if self._in_anchor and not self._skip_depth:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"nav", "header", "footer", "aside", "script", "style"}:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if lower == "a" and self._in_anchor:
            self._in_anchor = False
            href = self._anchor_href
            parsed = urlparse(href)
            if parsed.scheme not in {"http", "https"}:
                return
            host = (parsed.hostname or "").lower()
            if self.base_host and host != self.base_host:
                return
            path = (parsed.path or "/").strip("/")
            if not path or path.startswith(("category/", "tag/", "page/", "genre/", "wp-", "author/")):
                return
            raw_title = " ".join(self._anchor_text).strip() or self._anchor_title
            title = re.sub(r"\s+", " ", html.unescape(raw_title)).strip()
            if len(title) < 2 or len(title) > 220:
                return
            year_match = _YEAR_RE.search(title)
            self.items.append({
                "title": title,
                "url": href,
                "poster": self._anchor_img,
                "year": year_match.group(1) if year_match else "",
            })


def parse_hdplay4u_search_results(page_html: str, base_url: str = DEFAULT_STREAM_ORIGIN) -> list[dict[str, str]]:
    parser = _CardLinkParser(base_url)
    parser.feed(page_html or "")
    deduped: list[dict[str, str]] = []
    by_url: dict[str, dict[str, str]] = {}
    for item in parser.items:
        url = item["url"]
        existing = by_url.get(url)
        if existing is not None:
            if not existing.get("poster") and item.get("poster"):
                existing["poster"] = item["poster"]
            if len(item["title"]) > len(existing["title"]) and len(existing["title"]) < 8:
                existing["title"] = item["title"]
            continue
        by_url[url] = dict(item)
        deduped.append(by_url[url])
        if len(deduped) >= MAX_SEARCH_RESULTS:
            break
    return deduped


def parse_hdplay4u_search_json(payload: Any, base_url: str = DEFAULT_STREAM_ORIGIN) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        return []
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = re.sub(r"\s+", " ", html.unescape(str(item.get("title") or ""))).strip()
        watch_path = str(item.get("watch") or "").strip()
        if not title or not watch_path:
            continue
        full_url = urljoin(base_url.rstrip("/") + "/", watch_path.lstrip("/")) if not watch_path.startswith("http") else watch_path
        parsed = urlparse(full_url)
        if parsed.scheme not in {"http", "https"} or full_url in seen:
            continue
        poster = str(item.get("poster_sm") or item.get("poster_url") or item.get("poster") or "").strip()
        if poster and not poster.startswith("http"):
            poster = urljoin(base_url.rstrip("/") + "/", poster.lstrip("/"))
        langs = item.get("langs") or item.get("languages") or []
        lang_str = ", ".join(str(x).strip() for x in langs if str(x).strip()) if isinstance(langs, list) else ""
        seen.add(full_url)
        results.append({
            "title": title,
            "url": full_url,
            "poster": poster,
            "year": str(item.get("year") or "").strip(),
            "media_type": str(item.get("media_type") or "").strip(),
            "quality": str(item.get("quality") or "").strip(),
            "languages": lang_str,
        })
        if len(results) >= MAX_SEARCH_RESULTS:
            break
    return results


def search_hdplay4u(
    query: str,
    base_url: str = DEFAULT_STREAM_ORIGIN,
    timeout: float = 15.0,
) -> dict[str, Any]:
    import json

    cleaned = str(query or "").strip()
    if not cleaned:
        raise StreamAdapterError("invalid_query", "Enter a title to search hdplay4u.net.", status=400)
    if len(cleaned) > 160:
        raise StreamAdapterError("invalid_query", "Search query is too long.", status=400)

    clean_base = base_url.rstrip("/")
    api_url = f"{clean_base}/api/search.php?q={quote_plus(cleaned)}"
    try:
        hls_proxy.validate_proxy_target_url(api_url)
    except hls_proxy.ProxyValidationError as exc:
        raise StreamAdapterError("unsafe_url", str(exc), status=400) from exc

    headers = {
        "User-Agent": DEFAULT_STREAM_USER_AGENT,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        "Referer": f"{clean_base}/",
        "Origin": clean_base,
        "Accept-Encoding": "identity",
    }

    # Try hdplay4u.net's public JSON search endpoint first.
    conn = None
    try:
        conn, resp, final_url = hls_proxy._open_pinned_upstream(api_url, headers, timeout=timeout)
        body = resp.read(MAX_SEARCH_HTML_BYTES).decode("utf-8", errors="replace")
        status = resp.status
        content_type = (resp.getheader("Content-Type") or "").lower()
    except hls_proxy.ProxyValidationError as exc:
        raise StreamAdapterError("unsafe_url", str(exc), status=400) from exc
    except Exception as exc:
        raise StreamAdapterError(
            "source_unreachable",
            "Could not reach hdplay4u.net. You can paste a direct stream URL instead.",
            status=502,
        ) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    if 200 <= status < 300 and "json" in content_type:
        try:
            data = json.loads(body)
            results = parse_hdplay4u_search_json(data, base_url=clean_base)
            return {
                "ok": True,
                "source": "hdplay4u.net",
                "query": cleaned,
                "results": results,
            }
        except ValueError:
            pass

    if _looks_like_bot_check(body) or status in {403, 429, 503}:
        raise StreamAdapterError(
            "bot_check_blocked",
            "hdplay4u.net returned a verification/block page. Try pasting a direct manifest URL.",
            status=502,
        )

    # Fallback: parse HTML search results page if JSON API is unavailable.
    fallback_url = f"{clean_base}/?q={quote_plus(cleaned)}"
    conn = None
    try:
        conn, resp, final_url = hls_proxy._open_pinned_upstream(fallback_url, headers, timeout=timeout)
        body = resp.read(MAX_SEARCH_HTML_BYTES).decode("utf-8", errors="replace")
        status = resp.status
    except hls_proxy.ProxyValidationError as exc:
        raise StreamAdapterError("unsafe_url", str(exc), status=400) from exc
    except Exception as exc:
        raise StreamAdapterError(
            "source_unreachable",
            "Could not reach hdplay4u.net. You can paste a direct stream URL instead.",
            status=502,
        ) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    if _looks_like_bot_check(body) or status in {403, 429, 503}:
        raise StreamAdapterError(
            "bot_check_blocked",
            "hdplay4u.net returned a verification/block page. Try pasting a direct manifest URL.",
            status=502,
        )
    if status >= 400:
        raise StreamAdapterError(
            "source_error",
            f"hdplay4u.net returned HTTP {status}.",
            status=502,
        )
    results = parse_hdplay4u_search_results(body, base_url=final_url)
    return {
        "ok": True,
        "source": "hdplay4u.net",
        "query": cleaned,
        "results": results,
    }


def _probe_direct_manifest(
    target_url: str,
    referer: str,
    origin: str,
    user_agent: str,
    timeout: float = 12.0,
) -> dict[str, Any] | None:
    headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Referer": referer,
        "Origin": origin,
        "Accept-Encoding": "identity",
    }
    conn = None
    try:
        conn, resp, final_url = hls_proxy._open_pinned_upstream(target_url, headers, timeout=timeout)
        sample = resp.read(256)
        if 200 <= resp.status < 300 and hls_proxy.is_hls_manifest_bytes(sample):
            content_type = (resp.getheader("Content-Type") or "application/octet-stream").split(";", 1)[0].strip().lower()
            return {
                "ok": True,
                "source": "hdplay4u.net",
                "mode": "direct",
                "manifest_url": final_url,
                "referer": referer,
                "origin": origin,
                "user_agent": user_agent,
                "content_type": content_type,
                "status": resp.status,
            }
        return None
    except hls_proxy.ProxyValidationError:
        raise
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def capture_stream_manifest(
    target_url: str,
    referer: str = DEFAULT_STREAM_REFERER,
    origin: str = DEFAULT_STREAM_ORIGIN,
    user_agent: str = DEFAULT_STREAM_USER_AGENT,
    timeout_ms: int = 20_000,
    settle_ms: int = 3_500,
    allow_private_for_test: bool = False,
) -> dict[str, Any]:
    raw_url = str(target_url or "").strip()
    if not allow_private_for_test:
        try:
            hls_proxy.validate_proxy_target_url(raw_url)
        except hls_proxy.ProxyValidationError as exc:
            raise StreamAdapterError("unsafe_url", str(exc), status=400) from exc
    else:
        parsed_test = urlparse(raw_url)
        if parsed_test.scheme not in {"http", "https"} or not parsed_test.hostname:
            raise StreamAdapterError("unsafe_url", "Invalid stream URL.", status=400)

    safe_referer = _sanitize_header_url(referer, DEFAULT_STREAM_REFERER)
    safe_origin = _derive_origin(origin, safe_referer)
    safe_ua = _sanitize_user_agent(user_agent)

    # Fast path: pasted URL directly serves a disguised #EXTM3U manifest.
    if not allow_private_for_test:
        try:
            direct = _probe_direct_manifest(raw_url, safe_referer, safe_origin, safe_ua)
            if direct is not None:
                return direct
        except hls_proxy.ProxyValidationError as exc:
            raise StreamAdapterError("unsafe_url", str(exc), status=400) from exc

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        raise StreamAdapterError(
            "playwright_unavailable",
            "Playwright is not installed in this environment. Paste a direct #EXTM3U URL instead.",
            status=503,
        ) from exc

    captured: list[dict[str, Any]] = []
    fallback_candidates: list[dict[str, str]] = []
    seen: set[str] = set()
    seen_candidates: set[str] = set()
    bot_blocked = False
    redirected_away = False
    target_path = (urlparse(raw_url).path or "/").rstrip("/")
    target_host = (urlparse(raw_url).hostname or "").lower()
    bounded_timeout = max(3_000, min(int(timeout_ms), 30_000))
    bounded_settle = max(0, min(int(settle_ms), 8_000))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = None
        try:
            context = browser.new_context(
                user_agent=safe_ua,
                ignore_https_errors=False,
                accept_downloads=False,
                service_workers="block",
                viewport={"width": 1280, "height": 720},
                extra_http_headers={
                    "Referer": safe_referer,
                },
            )
            page = context.new_page()

            def _route_guard(route: Any) -> None:
                req_url = route.request.url
                if not allow_private_for_test:
                    try:
                        hls_proxy.validate_proxy_target_url(req_url)
                    except Exception:
                        route.abort()
                        return
                if route.request.resource_type in {"font"}:
                    route.abort()
                    return
                route.continue_()

            context.route("**/*", _route_guard)

            def _on_response(resp: Any) -> None:
                try:
                    status = int(resp.status)
                    headers = resp.headers or {}
                    ct = str(headers.get("content-type") or "")
                    if not _should_inspect_response(ct, status):
                        return
                    resp_url = str(resp.url)
                    if resp_url in seen:
                        return
                    req_headers = resp.request.headers or {}
                    cap_ref = _sanitize_header_url(str(req_headers.get("referer") or ""), safe_referer)
                    cap_origin = _derive_origin(str(req_headers.get("origin") or ""), cap_ref or safe_origin)
                    cap_ua = _sanitize_user_agent(str(req_headers.get("user-agent") or safe_ua))
                    try:
                        body = resp.body()
                    except Exception:
                        # Chromium may evict the response body if the page navigates/redirects.
                        resp_host = (urlparse(resp_url).hostname or "").lower()
                        if resp_url not in seen_candidates and (
                            "/range/" in resp_url.lower()
                            or "mpegurl" in ct.lower()
                            or (resp_host and resp_host != target_host and ("text/html" in ct.lower() or "octet-stream" in ct.lower()))
                        ):
                            seen_candidates.add(resp_url)
                            fallback_candidates.append({
                                "url": resp_url,
                                "referer": cap_ref,
                                "origin": cap_origin,
                                "user_agent": cap_ua,
                            })
                        return
                    if not body or len(body) > MAX_MANIFEST_INSPECT_BYTES:
                        return
                    if not hls_proxy.is_hls_manifest_bytes(body):
                        return
                    seen.add(resp_url)
                    captured.append({
                        "manifest_url": resp_url,
                        "referer": cap_ref,
                        "origin": cap_origin,
                        "user_agent": cap_ua,
                        "content_type": ct.split(";", 1)[0].strip().lower() or "application/octet-stream",
                        "status": status,
                    })
                except Exception:
                    return

            page.on("response", _on_response)
            page.goto(raw_url, wait_until="domcontentloaded", timeout=bounded_timeout)
            page_content = ""
            try:
                page_content = page.content()
            except Exception:
                pass
            if _looks_like_bot_check(page_content):
                bot_blocked = True
            elif bounded_settle > 0 and not captured:
                elapsed = 0
                step = 250
                while elapsed < bounded_settle and not captured:
                    page.wait_for_timeout(step)
                    elapsed += step
            final_path = (urlparse(page.url).path or "/").rstrip("/")
            if target_path and target_path != "/" and final_path != target_path:
                redirected_away = True
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            try:
                browser.close()
            except Exception:
                pass

    if not captured and fallback_candidates and not allow_private_for_test:
        for cand in fallback_candidates[:5]:
            try:
                probed = _probe_direct_manifest(
                    cand["url"],
                    cand["referer"],
                    cand["origin"],
                    cand["user_agent"],
                )
                if probed is not None:
                    probed["mode"] = "playwright-url-probe"
                    return probed
            except hls_proxy.ProxyValidationError:
                continue

    if captured:
        best = captured[0]
        return {
            "ok": True,
            "source": "hdplay4u.net",
            "mode": "playwright-intercept",
            **best,
            "all_manifests": captured,
        }
    if bot_blocked:
        raise StreamAdapterError(
            "bot_check_blocked",
            "Target page presented a verification/CAPTCHA check; automated bypass is disabled. Paste a direct #EXTM3U URL instead.",
            status=502,
        )
    if redirected_away:
        raise StreamAdapterError(
            "stream_protected",
            "hdplay4u.net redirected away from this watch page (protected/headless check — automated bypass is disabled). Open the page in your browser and paste the direct disguised #EXTM3U URL in 'Paste Page / Manifest URL'.",
            status=502,
        )
    raise StreamAdapterError(
        "manifest_not_found",
        "No #EXTM3U stream manifest was detected on that page. Paste a direct disguised manifest URL instead.",
        status=404,
    )


def build_ffmpeg_remux_command(
    manifest_url: str,
    referer: str = DEFAULT_STREAM_REFERER,
    origin: str = DEFAULT_STREAM_ORIGIN,
    user_agent: str = DEFAULT_STREAM_USER_AGENT,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    safe_ref = _sanitize_header_url(referer, DEFAULT_STREAM_REFERER)
    safe_origin = _derive_origin(origin, safe_ref)
    safe_ua = _sanitize_user_agent(user_agent)
    header_block = f"Referer: {safe_ref}\r\nOrigin: {safe_origin}\r\nUser-Agent: {safe_ua}\r\n"
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-allowed_extensions", "ALL",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
        "-headers", header_block,
        "-i", manifest_url,
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4",
        "pipe:1",
    ]


def stream_mp4_remux(
    handler: Any,
    manifest_url: str,
    referer: str = DEFAULT_STREAM_REFERER,
    origin: str = DEFAULT_STREAM_ORIGIN,
    user_agent: str = DEFAULT_STREAM_USER_AGENT,
    title: str = "stream",
) -> None:
    import json

    def _err(status: HTTPStatus, code: str, message: str) -> None:
        raw = json.dumps({"ok": False, "code": code, "error": message}).encode("utf-8")
        handler.send_response(status)
        handler.send_header("content-type", "application/json; charset=utf-8")
        handler.send_header("cache-control", "no-store")
        handler.send_header("content-length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    try:
        hls_proxy.validate_proxy_target_url(manifest_url)
    except hls_proxy.ProxyValidationError as exc:
        _err(HTTPStatus.BAD_REQUEST, "unsafe_url", str(exc))
        return

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        _err(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg_unavailable", "ffmpeg is not installed on the server.")
        return

    cmd = build_ffmpeg_remux_command(
        manifest_url=manifest_url,
        referer=referer,
        origin=origin,
        user_agent=user_agent,
        ffmpeg_bin=ffmpeg_bin,
    )
    filename = _safe_filename(title)
    proc = None
    headers_sent = False
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdout is not None
        first_chunk = proc.stdout.read(FFMPEG_CHUNK_BYTES)
        if not first_chunk:
            stderr_msg = ""
            if proc.stderr is not None:
                stderr_msg = proc.stderr.read(2048).decode("utf-8", errors="replace").strip()
            proc.wait(timeout=5)
            _err(
                HTTPStatus.BAD_GATEWAY,
                "remux_failed",
                stderr_msg or "ffmpeg could not remux the requested stream into MP4.",
            )
            return
        handler.send_response(HTTPStatus.OK)
        handler.send_header("content-type", "video/mp4")
        handler.send_header("content-disposition", f'attachment; filename="{filename}"')
        handler.send_header("cache-control", "no-store")
        handler.end_headers()
        headers_sent = True
        handler.wfile.write(first_chunk)
        while True:
            chunk = proc.stdout.read(FFMPEG_CHUNK_BYTES)
            if not chunk:
                break
            handler.wfile.write(chunk)
        proc.wait(timeout=10)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception:
        if not headers_sent:
            try:
                _err(HTTPStatus.BAD_GATEWAY, "remux_failed", "MP4 remux failed.")
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
