#!/usr/bin/env python3
"""
Small web UI for report-link evidence collection.

The app reuses the CLI finder logic and serves a dependency-free single page UI.
It inspects pages and redirect headers only; it does not download file bodies.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen
from custom_authorized_source import (detect_selectors, parse_html as parse_authorized_sample,
                                      preview_selectors, search_authorized_source,
                                      guided_source_setup, live_auto_detect, live_preview, LiveFetchError,
                                      validate_config as validate_authorized_config,
                                      resolve_authorized_result, auto_setup_from_site_url)
from local_ai import LocalAIError, review_source_html

from evidence_link_finder import LinkParser, fetch_html, final_or_next_url, follow_redirects
from movie_report_finder import Candidate, build_evidence, find_listing_links, search_movie, search_movie_on_site
from library_backend import LibraryService
from adapter_analyzer import analyze as analyze_adapter, discover_search_results
from adapter_storage import AdapterStorage
from adapter_models import adapter_id, enable_workflow_fallback_for_verified_onboarding
from adapter_runtime import SiteAdapter, normalized_title
from content_aggregation import (
    aggregate_candidates, compatibility_candidates, find_variant,
    serialize_contents,
)
from workflow_analyzer import analyze_movie_workflow
from hls_proxy import HLS_PROXY_PATH, handle_hls_proxy_get, handle_hls_proxy_options
from stream_adapter import (
    DEFAULT_STREAM_ORIGIN,
    DEFAULT_STREAM_REFERER,
    DEFAULT_STREAM_USER_AGENT,
    StreamAdapterError,
    capture_stream_manifest,
    search_hdplay4u,
    stream_mp4_remux,
)
from stream_ui import STREAM_HTML
from network_safety import redact_url
from runtime_support import BoundedCache


DEFAULT_QUALITIES = ("480p", "720p", "1080p", "2160p", "4k")
_QUALITY_ALIASES = {"fhd": "1080p", "4k": "2160p", "uhd": "2160p"}
DIRECT_HOST_MARKERS = (
    "video-downloads.googleusercontent.com",
)


def normalize_quality_choice(value: Any) -> str:
    """Normalize quality aliases before they reach a focused content lookup."""
    normalized = str(value or "").strip().lower()
    return _QUALITY_ALIASES.get(normalized, normalized)


def variant_available_qualities(variant: Any) -> tuple[str, ...]:
    """Expose one stable quality spelling for a normalized release variant."""
    choices: list[str] = []
    for value in getattr(variant, "availableQualities", []) or []:
        quality = normalize_quality_choice(value)
        if quality and quality not in choices:
            choices.append(quality)
    if choices:
        return tuple(choices)
    fallback = normalize_quality_choice(getattr(variant, "quality", ""))
    if fallback and fallback not in {"multiple", "unknown", "all", "*"}:
        return (fallback,)
    return ()


def preferred_variant_quality(variant: Any) -> str:
    """Keep older identity-only callers focused on one deterministic quality."""
    choices = variant_available_qualities(variant)
    if "1080p" in choices:
        return "1080p"
    return choices[0] if choices else "1080p"


def selected_content_variant_quality(value: Any, candidate_payload: dict[str, Any]) -> str:
    """Validate a quality selected within the normalized content workspace."""
    requested = normalize_quality_choice(value)
    if requested in {"all", "*"}:
        raise ValueError("Select one quality to continue.")
    available = tuple(
        quality
        for quality in (normalize_quality_choice(item) for item in (candidate_payload.get("availableQualities") or []))
        if quality
    )
    if requested:
        if available and requested not in available:
            raise ValueError("Select a quality available for this release.")
        return requested
    fallback = normalize_quality_choice(candidate_payload.get("selected_quality"))
    return fallback if fallback and fallback not in {"all", "*", "multiple", "unknown"} else "1080p"


def quality_targets(quality: str) -> tuple[str, ...]:
    """Preserve legacy multi-quality requests while focused content calls stay single."""
    return DEFAULT_QUALITIES if str(quality or "").strip().lower() in {"all", "*"} else (quality,)


COPYABLE_HOST_MARKERS = DIRECT_HOST_MARKERS + (
    "cloud-dl.",
    "quick.cloudpaglu",
)
INTERMEDIATE_HOST_MARKERS = (
    "fxlinks.",
    "dl.fastdlserver.site",
    "gdflix",
    "instant.busycdn.xyz",
    "fastcdn-dl.pages.dev",
)
ACCESS_TOKEN = ""
TMDB_API_KEY = ""
APP_BASE_PATH = "/index"
MEDIA_LIBRARY_PATHS: list[str] = []
JELLYFIN_URL = ""
JELLYFIN_API_KEY = ""
JELLYFIN_LIBRARY_IDS: set[str] = set()
LIBRARY: LibraryService | None = None
APP_DATA_DIR = Path(os.environ.get("APP_DATA_DIR", str(Path(__file__).resolve().parent)))
ADAPTERS = AdapterStorage(APP_DATA_DIR / "adapters")
ENABLED_ADAPTERS: list[dict[str, Any]] = []
ADMIN_TOKEN = ""
ANALYZER_ENABLED_DOMAINS: set[str] = set()
LOG = logging.getLogger("link_evidence_helper")
TMDB_POSTER_CACHE: BoundedCache[str, tuple[float, str]] = BoundedCache(512)
TMDB_BACKDROP_CACHE: tuple[float, list[str]] = (0, [])
TMDB_RECOMMENDATIONS_CACHE: BoundedCache[str, tuple[float, dict[str, Any]]] = BoundedCache(16)
RECOMMENDATION_CACHE_SECONDS = 1800
RECOMMENDATION_CATEGORIES: dict[str, tuple[str, str, str]] = {
    "trending": ("Trending this week", "/trending/all/week", ""),
    "popular_movies": ("Popular movies", "/movie/popular", "movie"),
    "top_rated_movies": ("Top rated movies", "/movie/top_rated", "movie"),
    "upcoming": ("Upcoming movies", "/movie/upcoming", "movie"),
    "popular_tv": ("Popular TV shows", "/tv/popular", "tv"),
    "top_rated_tv": ("Top rated TV shows", "/tv/top_rated", "tv"),
}
GDFLIX_LINK_CACHE: BoundedCache[str, tuple[float, str]] = BoundedCache(512)
DFAST_LINK_CACHE: BoundedCache[str, tuple[float, str]] = BoundedCache(512)
FXLINKS_LINK_CACHE: BoundedCache[str, tuple[float, list[dict[str, str]]]] = BoundedCache(256)
FXLINKS_LISTING_CACHE: BoundedCache[str, tuple[float, list[dict[str, str]]]] = BoundedCache(256)
RESOLVED_SIZE_CACHE: BoundedCache[str, str] = BoundedCache(1024)
FIND_RESULT_CACHE: BoundedCache[str, tuple[float, dict[str, Any]]] = BoundedCache(256)
CONTENT_VARIANT_CACHE: BoundedCache[str, tuple[float, list[Any]]] = BoundedCache(128)
WORKFLOW_PREFETCH_CACHE: BoundedCache[str, tuple[float, dict[str, Any]]] = BoundedCache(128)
SEARCH_ADAPTER_FAILURE_UNTIL: BoundedCache[str, float] = BoundedCache(128)
WORKFLOW_PREFETCH_INFLIGHT: set[str] = set()
WORKFLOW_PREFETCH_LOCK = threading.Lock()
WORKFLOW_PREFETCH_SLOTS = threading.BoundedSemaphore(4)
WORKFLOW_PREFETCH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="workflow-prefetch")
MEDIA_LIBRARY_CACHE: tuple[float, dict[str, list[dict[str, str]]]] = (0, {})
JELLYFIN_LIBRARY_CACHE: tuple[float, dict[str, list[dict[str, str]]]] = (0, {})
# An unavailable optional integration must not make every public search wait
# for a fresh connection timeout.  Unlike a successful index this stores no
# media data; it is only a short retry-backoff marker.
JELLYFIN_LIBRARY_FAILURE_UNTIL = 0.0
JELLYFIN_SHOW_DETAIL_CACHE: BoundedCache[str, tuple[float, dict[str, Any]]] = BoundedCache(256)
AUTO_SYNC_LAST_RUN = 0.0
TMDB_CACHE_SECONDS = 86400
GDFLIX_CACHE_SECONDS = 21600
FIND_CACHE_SECONDS = 3600
CONTENT_VARIANT_CACHE_SECONDS = 900
WORKFLOW_PREFETCH_CACHE_SECONDS = 1800
MEDIA_LIBRARY_CACHE_SECONDS = 300
JELLYFIN_FAILURE_BACKOFF_SECONDS = 60
SEARCH_ADAPTER_TIMEOUT_SECONDS = 5
SEARCH_ADAPTER_FAILURE_BACKOFF_SECONDS = 60
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w154"
TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w1280"
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts"}
DEFAULT_MEDIA_LIBRARY_PATHS = (
    "/home/ubuntu/Cloud/movies",
    "/home/ubuntu/Cloud/movies1",
    "/home/ubuntu/Cloud/tvshows",
    "/home/ubuntu/Cloud/kdrama",
    "/home/ubuntu/Cloud/anime",
)
DEFAULT_JELLYFIN_API_KEY_DB = "/home/ubuntu/Config/Jellyfin/data/data/jellyfin.db"


def safe_log_warning(event: str, exc: Exception | None = None) -> None:
    """Log the failure class, never a URL or credential-bearing exception."""
    LOG.warning("%s%s", event, f" ({type(exc).__name__})" if exc else "")


def configure_analyzer_domains(value: str) -> None:
    """Load the explicit domain allowlist for internal workflow inspection.

    Deep analysis is never attempted for arbitrary candidate URLs.  A saved
    adapter can also opt in with ``workflow_analyzer.enabled: true``.
    """
    ANALYZER_ENABLED_DOMAINS.clear()
    for item in value.split(","):
        host = item.strip().lower().removeprefix("https://").removeprefix("http://").split("/", 1)[0]
        if host and re.fullmatch(r"[a-z0-9.-]+", host):
            ANALYZER_ENABLED_DOMAINS.add(host)


def analyzer_enabled_for(url: str, adapter: dict[str, Any] | None = None) -> bool:
    host = (urlparse(url).hostname or "").lower()
    adapter_enabled = bool((adapter or {}).get("workflow_analyzer", {}).get("enabled"))
    return adapter_enabled or any(host == domain or host.endswith("." + domain) for domain in ANALYZER_ENABLED_DOMAINS)


def normalize_workflow_result(workflow: dict[str, Any], source_url: str, source_name: str, include_debug: bool) -> dict[str, Any]:
    """Convert internal analyzer output to the established Find Links payload."""
    links = [
        enrich_delivery_link({
            "quality": item.get("quality") or "Unknown", "quality_label": item.get("quality") or "Unknown",
            "size": item.get("size") or "verified", "url": item["final_url"], "source": source_url,
            "source_name": source_name, "variant": item.get("source") or "Verified file",
            "filename": item.get("file_name") or "", "content_length": item.get("content_length") or "",
            "content_type": item.get("content_type") or "",
            "temporary": True,
        })
        for item in workflow.get("results", [])
        if item.get("is_final_file") and item.get("final_url")
    ]
    message = "" if links else "No verified final link is available for this source."
    return {"ok": True, "links": links, "message": message, "debug": workflow.get("execution_log", []) if include_debug else [], "cached": False, "temporary": True, "workflow_status": workflow.get("status", "partial")}


def workflow_prefetch_key(adapter_id: str, page_url: str, quality: str) -> str:
    return f"{adapter_id}|{page_url}|{quality.lower()}"


def prefetch_adapter_workflow(adapter: dict[str, Any], page_url: str, quality: str = "1080p") -> None:
    """Warm a verified public-link result while the user reviews search cards."""
    key = workflow_prefetch_key(str(adapter["id"]), page_url, quality)
    with WORKFLOW_PREFETCH_LOCK:
        cached = WORKFLOW_PREFETCH_CACHE.get(key)
        if key in WORKFLOW_PREFETCH_INFLIGHT or (cached and time.time() - cached[0] < WORKFLOW_PREFETCH_CACHE_SECONDS):
            return
        if not WORKFLOW_PREFETCH_SLOTS.acquire(blocking=False):
            LOG.info("workflow prefetch skipped: capacity reached adapter=%s page=%s", adapter.get("id", ""), redact_url(page_url))
            return
        WORKFLOW_PREFETCH_INFLIGHT.add(key)

    def run() -> None:
        try:
            workflow = analyze_movie_workflow("https://" + str((adapter.get("domains") or [urlparse(page_url).hostname or ""])[0]), page_url, quality)
            payload = normalize_workflow_result(workflow, f"adapter:{adapter['id']}", adapter["name"], False)
            if payload["links"]:
                WORKFLOW_PREFETCH_CACHE[key] = (time.time(), payload)
        except Exception as exc:
            LOG.warning("workflow prefetch failed adapter=%s page=%s error=%s", adapter.get("id", ""), redact_url(page_url), type(exc).__name__)
        finally:
            with WORKFLOW_PREFETCH_LOCK:
                WORKFLOW_PREFETCH_INFLIGHT.discard(key)
            WORKFLOW_PREFETCH_SLOTS.release()

    try:
        WORKFLOW_PREFETCH_EXECUTOR.submit(run)
    except Exception:
        with WORKFLOW_PREFETCH_LOCK:
            WORKFLOW_PREFETCH_INFLIGHT.discard(key)
        WORKFLOW_PREFETCH_SLOTS.release()
        LOG.warning("workflow prefetch could not be scheduled adapter=%s page=%s", adapter.get("id", ""), redact_url(page_url))


def combined_sources() -> list[dict[str, Any]]:
    """Present runtime sources and JSON adapters as one user-facing inventory."""
    rows: list[dict[str, Any]] = []
    for item in (LIBRARY.list_sources() if LIBRARY else []):
        rows.append({"id": item["id"], "kind": "runtime", "name": item["name"], "domain": urlparse(item["base_url"]).hostname or item["base_url"], "enabled": item["enabled"], "search_status": item.get("last_status") or "Not tested", "resolver_status": item.get("last_status") or "Not tested", "last_tested_at": item.get("last_checked_at") or ""})
    for item in ENABLED_ADAPTERS:
        health = item.get("health", {})
        rows.append({"id": item["id"], "kind": "adapter", "name": item.get("name") or item["id"], "domain": (item.get("domains") or [""])[0], "enabled": bool(item.get("enabled")), "search_status": health.get("status") or "Not tested", "resolver_status": health.get("last_test_status") or "Not tested", "last_tested_at": health.get("last_tested_at") or ""})
    return sorted(rows, key=lambda row: (not row["enabled"], row["name"].lower()))


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="description" content="Search movies and series, check library availability, choose release and quality, and retrieve verified delivery links.">
  <meta name="theme-color" content="#0c0d11">
  <title>FREEMIUM INDEX</title>
  <style>
    /* =====================================================================
       FREEMIUM INDEX — Cinema Gold Console (FrameVault-inspired)
       Palette: Deep Charcoal + Elevated Slate + Warm Cinema Gold
       ===================================================================== */
    :root {
      color-scheme: dark;
      --bg: #0c0d11;
      --rail: #101218;
      --surface: #151720;
      --surface-elevated: #1c1f2b;
      --surface-hover: #232736;
      --surface-sunken: #0f1117;
      --line: rgba(255, 255, 255, 0.09);
      --line-strong: rgba(255, 255, 255, 0.17);
      --ink: #f5f5f7;
      --ink-secondary: #a8adba;
      --ink-muted: #767c8c;
      --primary: #f0b840;
      --primary-hover: #f7c95f;
      --primary-ink: #111318;
      --amber: #f0b840;
      --amber-soft: rgba(240, 184, 64, 0.14);
      --emerald: #34d399;
      --emerald-soft: rgba(52, 211, 153, 0.13);
      --coral: #f87171;
      --coral-soft: rgba(248, 113, 113, 0.12);
      --r-sm: 8px;
      --r-md: 12px;
      --r-lg: 16px;
      --ease: cubic-bezier(0.22, 1, 0.36, 1);
      --shadow-card: 0 14px 36px rgba(0, 0, 0, 0.44);
      --shadow-pop: 0 28px 72px rgba(0, 0, 0, 0.68);
    }

    *, *::before, *::after { box-sizing: border-box; }

    html, body { margin: 0; padding: 0; }

    body {
      min-height: 100vh;
      background:
        radial-gradient(ellipse 75% 42% at 58% -8%, rgba(240, 184, 64, 0.065), transparent 70%),
        var(--bg);
      color: var(--ink);
      font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      -webkit-font-smoothing: antialiased;
      text-rendering: optimizeLegibility;
      overflow-x: hidden;
    }

    button, input, select, textarea { font: inherit; color: inherit; }

    button { cursor: pointer; }

    ::selection { background: rgba(240, 184, 64, 0.28); color: #fff; }

    /* Unused ambient layer kept hidden for DOM compatibility */
    .wallpaper-bg { display: none; }

    /* ---- Scrollbar ---- */
    ::-webkit-scrollbar { width: 8px; height: 8px; }
    ::-webkit-scrollbar-track { background: transparent; }
    ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.12); border-radius: 999px; }
    ::-webkit-scrollbar-thumb:hover { background: rgba(255, 255, 255, 0.22); }

    /* ---- Focus Ring ---- */
    :focus-visible {
      outline: 2px solid var(--amber);
      outline-offset: 2px;
    }

    /* =====================================================================
       App Shell: Minimal Obsidian Top Header + Spacious Search Stage
       ===================================================================== */
    .shell {
      min-height: 100vh;
      padding: 0 0 48px;
    }

    .topbar {
      position: sticky;
      top: 0;
      z-index: 30;
      width: 100%;
      min-height: 62px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 10px 24px;
      background: rgba(12, 13, 17, 0.88);
      border-bottom: 1px solid var(--line);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 11px;
      min-width: 0;
    }

    .mark {
      width: 34px;
      height: 34px;
      flex: 0 0 34px;
      display: grid;
      place-items: center;
      border-radius: 9px;
      background: linear-gradient(145deg, #24211a, #14161b);
      border: 1px solid rgba(240, 184, 64, 0.34);
      color: var(--primary);
    }

    .brand h1 {
      margin: 0;
      font-size: 13px;
      font-weight: 800;
      letter-spacing: 0.1em;
      line-height: 1.15;
      color: var(--ink);
      white-space: nowrap;
    }

    .brand p { display: none; }

    .brand { cursor: pointer; }

    .topbar-actions {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }

    .home-btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      min-height: 32px;
      padding: 5px 12px;
      border-radius: 999px;
      border: 1px solid rgba(240, 184, 64, 0.32);
      background: rgba(240, 184, 64, 0.1);
      color: var(--primary);
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.02em;
      text-decoration: none;
      cursor: pointer;
      white-space: nowrap;
      transition: background 0.16s ease, border-color 0.16s ease, transform 0.12s ease;
    }

    .home-btn.stream-nav-btn {
      border-color: rgba(225, 29, 72, 0.42);
      background: rgba(225, 29, 72, 0.14);
      color: #fecdd3;
    }

    .home-btn.stream-nav-btn:hover {
      background: rgba(225, 29, 72, 0.25);
      border-color: rgba(225, 29, 72, 0.65);
    }

    .home-btn:hover {
      background: rgba(240, 184, 64, 0.2);
      border-color: rgba(240, 184, 64, 0.55);
    }

    .home-btn:active {
      transform: translateY(1px);
    }

    .home-btn svg {
      width: 14px;
      height: 14px;
      flex: 0 0 14px;
    }

    .status {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      width: auto;
      max-width: 46vw;
      min-height: 30px;
      padding: 5px 12px;
      border-radius: 999px;
      border: 1px solid var(--line);
      background: var(--surface);
      color: var(--ink-secondary);
      font-size: 12px;
      font-weight: 500;
      line-height: 1.3;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .status::before {
      content: "";
      flex: 0 0 7px;
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--emerald);
    }

    .status.error {
      border-color: rgba(248, 113, 113, 0.35);
      background: var(--coral-soft);
      color: #fecaca;
    }

    .status.error::before { background: var(--coral); }

    .workspace-bar { display: none; }

    /* =====================================================================
       Main Content Stage
       ===================================================================== */
    .search-workspace {
      width: 100%;
      max-width: 1220px;
      margin: 0 auto;
      padding: 36px 40px 80px;
    }

    .search-workspace {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 28px;
      align-content: start;
    }

    .search-workspace.hidden { display: none; }

    /* Idle Discovery Layout: Search bar + filter pills + TMDB poster wall */
    .search-workspace:has(#welcomePanel:not(.is-hidden)) {
      gap: 20px;
      padding-top: 22px;
      padding-bottom: 56px;
    }

    .panel.is-hidden,
    .welcome-panel.is-hidden { display: none; }

    /* ---- Spotlight Search Bar ---- */
    .search-panel {
      background: transparent;
      border: 0;
      box-shadow: none;
    }

    .search-panel .panel-head,
    .search-panel .search-intro,
    .search-panel label { display: none; }

    .search-panel .panel-body {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto auto;
      gap: 8px;
      align-items: center;
      padding: 8px;
      border: 1px solid var(--line-strong);
      border-radius: var(--r-lg);
      background: var(--surface);
      box-shadow: 0 20px 48px rgba(0, 0, 0, 0.42);
      transition: border-color 160ms var(--ease), box-shadow 160ms var(--ease);
    }

    .search-panel .panel-body:focus-within {
      border-color: rgba(229, 169, 60, 0.55);
      box-shadow: 0 0 0 4px rgba(229, 169, 60, 0.1), 0 24px 56px rgba(0, 0, 0, 0.5);
    }

    .search-panel .row { display: contents; }
    .search-panel .field { margin: 0; min-width: 0; }
    .search-panel .actions { margin: 0; width: 42px; }

    .search-panel input {
      width: 100%;
      min-height: 46px;
      padding: 10px 14px 10px 44px;
      border: 0;
      border-radius: var(--r-md);
      background-color: transparent;
      background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='18' height='18' viewBox='0 0 24 24' fill='none' stroke='%23888b94' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='11' cy='11' r='7'/%3E%3Cpath d='m21 21-4.3-4.3'/%3E%3C/svg%3E");
      background-repeat: no-repeat;
      background-position: 14px center;
      background-size: 18px 18px;
      color: var(--ink);
      font-size: 15.5px;
      outline: none;
      box-shadow: none;
    }

    .search-panel input:focus {
      box-shadow: none;
      outline: none;
    }

    .search-panel input::placeholder { color: var(--ink-muted); }

    .search-panel #searchBtn {
      min-height: 44px;
      min-width: 112px;
      padding: 0 22px;
      border-radius: 10px;
    }

    .search-panel .actions .btn {
      width: 42px;
      min-width: 42px;
      min-height: 44px;
      padding: 0;
      border: 0;
      border-radius: 10px;
      background: transparent;
      color: var(--ink-muted);
      font-size: 0;
      box-shadow: none;
    }

    .search-panel .actions .btn::before {
      content: "×";
      font-size: 22px;
      font-weight: 400;
      line-height: 1;
    }

    .search-panel .actions .btn:hover:not(:disabled) {
      background: rgba(255, 255, 255, 0.06);
      color: var(--ink);
    }

    /* FrameVault Discovery Grid */
    .discover-panel {
      display: grid;
      gap: 18px;
      text-align: left;
    }

    .discover-tabs {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }

    .discover-tab {
      min-height: 36px;
      padding: 6px 16px;
      border: 1px solid var(--line-strong);
      border-radius: 999px;
      background: var(--surface);
      color: var(--ink-secondary);
      font-size: 13px;
      font-weight: 600;
      transition: background-color 140ms var(--ease), color 140ms var(--ease), border-color 140ms var(--ease);
    }

    .discover-tab:hover {
      border-color: rgba(255, 255, 255, 0.28);
      color: var(--ink);
    }

    .discover-tab.active {
      border-color: #ffffff;
      background: #ffffff;
      color: #0c0d11;
    }

    .discover-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
    }

    .discover-head h2 {
      margin: 0;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--ink);
    }

    .discover-count {
      color: var(--ink-muted);
      font-size: 12.5px;
      font-weight: 500;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }

    .discover-grid {
      display: grid;
      grid-template-columns: repeat(6, minmax(0, 1fr));
      gap: 16px;
    }

    .rec-card {
      display: flex;
      flex-direction: column;
      min-width: 0;
      padding: 0;
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: 13px;
      background: var(--surface);
      text-align: left;
      transition: transform 180ms var(--ease), border-color 180ms var(--ease), box-shadow 200ms var(--ease);
    }

    .rec-card:hover {
      transform: translateY(-3px);
      border-color: rgba(240, 184, 64, 0.55);
      box-shadow: 0 14px 32px rgba(0, 0, 0, 0.48);
    }

    .rec-card:focus-visible {
      outline: 2px solid var(--primary);
      outline-offset: 2px;
    }

    .rec-poster {
      position: relative;
      width: 100%;
      aspect-ratio: 2 / 3;
      overflow: hidden;
      background: linear-gradient(160deg, #1b1e29, #0f1117);
    }

    .rec-poster img {
      width: 100%;
      height: 100%;
      display: block;
      object-fit: cover;
      transition: transform 280ms var(--ease);
    }

    .rec-card:hover .rec-poster img { transform: scale(1.045); }

    .rec-poster::after {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(180deg, rgba(8, 9, 12, 0.34) 0%, transparent 28%, transparent 72%, rgba(8, 9, 12, 0.55) 100%);
      pointer-events: none;
    }

    .rec-type {
      position: absolute;
      top: 8px;
      left: 8px;
      z-index: 2;
      padding: 2px 7px;
      border-radius: 6px;
      background: rgba(12, 13, 17, 0.82);
      border: 1px solid rgba(255, 255, 255, 0.14);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      color: #f4f4f5;
      font-size: 9.5px;
      font-weight: 800;
      letter-spacing: 0.06em;
      text-transform: uppercase;
    }

    .rec-rating {
      position: absolute;
      top: 8px;
      right: 8px;
      z-index: 2;
      padding: 2px 7px;
      border-radius: 6px;
      background: rgba(12, 13, 17, 0.84);
      border: 1px solid rgba(240, 184, 64, 0.35);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      color: var(--primary);
      font-size: 11px;
      font-weight: 800;
      font-variant-numeric: tabular-nums;
    }

    .rec-meta {
      display: grid;
      gap: 3px;
      padding: 10px 11px 11px;
      min-width: 0;
    }

    .rec-title {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      color: var(--ink);
      font-size: 13px;
      font-weight: 700;
      line-height: 1.25;
    }

    .rec-sub {
      color: var(--ink-muted);
      font-size: 11.5px;
      font-weight: 500;
      font-variant-numeric: tabular-nums;
    }

    @keyframes recPulse {
      0%, 100% { opacity: 0.48; }
      50% { opacity: 0.82; }
    }

    .rec-skeleton {
      border-radius: 13px;
      border: 1px solid var(--line);
      background: var(--surface);
      overflow: hidden;
      animation: recPulse 1.4s ease-in-out infinite;
    }

    .rec-skeleton-poster {
      width: 100%;
      aspect-ratio: 2 / 3;
      background: #1b1e29;
    }

    .rec-skeleton-line {
      height: 12px;
      margin: 10px 11px 6px;
      border-radius: 5px;
      background: #232736;
    }

    .rec-skeleton-line.short {
      width: 48%;
      height: 10px;
      margin: 0 11px 11px;
    }

    /* ---- Editorial Welcome Hero ---- */
    .welcome-panel {
      display: grid;
      gap: 36px;
      padding: 0;
      border: 0;
      background: transparent;
      text-align: center;
    }

    .welcome-copy { text-align: center; }

    .welcome-copy h2 {
      margin: 0 0 12px;
      font-size: clamp(32px, 4.8vw, 48px);
      font-weight: 700;
      letter-spacing: -0.04em;
      line-height: 1.06;
      color: var(--ink);
    }

    .welcome-copy p {
      max-width: 500px;
      margin: 0 auto;
      font-size: 15.5px;
      line-height: 1.6;
      color: var(--ink-secondary);
    }

    .workflow-steps {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 24px;
      padding-top: 28px;
      border-top: 1px solid var(--line);
      text-align: left;
    }

    .workflow-step {
      display: grid;
      grid-template-columns: 28px 1fr;
      gap: 10px;
      align-items: start;
      color: var(--ink-secondary);
      font-size: 13px;
      line-height: 1.5;
    }

    .workflow-step b {
      display: inline-grid;
      place-items: center;
      width: 24px;
      height: 24px;
      margin-top: 1px;
      border-radius: 6px;
      background: var(--amber-soft);
      color: var(--amber);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      font-weight: 700;
    }

    .workflow-step strong {
      color: var(--ink);
      font-size: 13.5px;
      font-weight: 600;
    }

    /* =====================================================================
       Shared Inputs & Buttons
       ===================================================================== */
    input, select, textarea {
      width: 100%;
      min-height: 40px;
      padding: 9px 12px;
      border: 1px solid var(--line-strong);
      border-radius: var(--r-sm);
      background: var(--surface-sunken);
      color: var(--ink);
      outline: none;
      transition: border-color 140ms var(--ease), box-shadow 140ms var(--ease);
    }

    textarea { resize: vertical; line-height: 1.5; }
    input::placeholder, textarea::placeholder { color: var(--ink-muted); }

    input:focus, select:focus, textarea:focus {
      border-color: var(--amber);
      box-shadow: 0 0 0 3px rgba(229, 169, 60, 0.14);
    }

    label {
      display: block;
      margin-bottom: 6px;
      color: var(--ink-secondary);
      font-size: 12.5px;
      font-weight: 500;
    }

    .field { display: grid; gap: 2px; margin-bottom: 14px; }

    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      min-height: 40px;
      padding: 8px 16px;
      border: 1px solid transparent;
      border-radius: var(--r-sm);
      background: var(--primary);
      color: var(--primary-ink);
      font-size: 13.5px;
      font-weight: 650;
      letter-spacing: -0.005em;
      transition: opacity 140ms var(--ease), transform 120ms var(--ease), background-color 140ms var(--ease), border-color 140ms var(--ease);
    }

    .btn:hover:not(:disabled) { background: var(--primary-hover); }
    .btn:active:not(:disabled) { transform: translateY(1px); }

    .btn.secondary {
      background: var(--surface-elevated);
      border-color: var(--line-strong);
      color: var(--ink);
      font-weight: 550;
    }

    .btn.secondary:hover:not(:disabled) {
      background: var(--surface-hover);
      border-color: rgba(255, 255, 255, 0.24);
      opacity: 1;
    }

    .btn:disabled { cursor: not-allowed; opacity: 0.42; }

    .actions { display: flex; gap: 8px; flex-wrap: wrap; }

    .icon-btn {
      width: 36px;
      min-width: 36px;
      min-height: 36px;
      padding: 0;
    }

    .icon-btn svg {
      width: 16px;
      height: 16px;
      stroke: currentColor;
    }

    /* =====================================================================
       Matches Panel & Content Cards (Frameless Open Stage)
       ===================================================================== */
    .poster-panel {
      background: transparent;
      border: 0;
      box-shadow: none;
    }

    .poster-panel > .panel-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      margin: 0 0 14px;
      padding: 0 2px 10px;
      border-bottom: 1px solid var(--line);
      background: transparent;
    }

    .poster-panel > .panel-head h2 {
      margin: 0;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--ink-secondary);
    }

    .head-note {
      color: var(--ink-muted);
      font-size: 12.5px;
    }

    .poster-panel > .panel-body { padding: 0; }

    .results {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
      gap: 14px;
    }

    .results.content-results {
      grid-template-columns: minmax(0, 1fr);
      max-height: none;
      overflow: visible;
      gap: 14px;
    }

    .links-panel-home { display: contents; }

    /* Legacy poster card fallback (preserved selector compatibility) */
    .poster-card {
      display: grid;
      grid-template-rows: auto 42px;
      padding: 0;
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
      text-align: left;
      transition: transform 160ms var(--ease), border-color 160ms var(--ease);
    }
    .poster-card:hover { transform: translateY(-2px); border-color: var(--line-strong); }
    .poster-card.active { border-color: var(--amber); }
    .poster-card strong { display: block; font-size: 13px; overflow-wrap: anywhere; }
    .poster-card span { display: block; margin-top: 4px; color: var(--ink-secondary); font-size: 12px; overflow-wrap: anywhere; }
    .poster-language { display: grid; align-items: center; padding: 6px 8px; border-top: 1px solid var(--line); font-size: 12px; font-weight: 600; color: var(--ink); }
    .poster-card .poster-language { margin-top: 0; }
    .poster-badge { position: absolute; top: 8px; left: 8px; min-width: 24px; height: 24px; display: grid; place-items: center; border-radius: 999px; background: rgba(8, 9, 12, 0.82); color: var(--ink); font-size: 11px; font-weight: 700; }
    .poster-card .poster-badge { margin-top: 0; }

    /* Aggregated Content Card */
    .content-card {
      grid-column: 1 / -1;
      display: grid;
      grid-template-columns: 106px minmax(0, 1fr);
      padding: 0;
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: var(--r-lg);
      background: var(--surface);
      transition: border-color 160ms var(--ease), background-color 160ms var(--ease), box-shadow 180ms var(--ease);
    }

    .content-card:hover {
      border-color: var(--line-strong);
      background: var(--surface-elevated);
    }

    .content-card.active {
      border-color: rgba(240, 184, 64, 0.36);
      background:
        linear-gradient(120deg, rgba(240, 184, 64, 0.10), rgba(21, 23, 32, 0.98) 42%, var(--surface) 100%);
      box-shadow: 0 14px 36px rgba(0, 0, 0, 0.42);
    }

    .content-card .poster-frame { width: 106px; min-width: 0; min-height: 0; aspect-ratio: auto; align-self: stretch; position: relative; overflow: hidden; background: var(--surface-sunken); }

    .poster {
      width: 100%;
      height: 100%;
      min-height: 106px;
      display: block;
      object-fit: cover;
      transition: transform 300ms var(--ease);
    }

    .content-card:hover .poster { transform: scale(1.03); }

    .poster.empty-poster {
      display: grid;
      place-items: center;
      min-height: 106px;
      padding: 12px 6px;
      background:
        url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='22' height='22' viewBox='0 0 24 24' fill='none' stroke='%23464b57' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect width='18' height='18' x='3' y='3' rx='2'/%3E%3Cpath d='M7 3v18M17 3v18M3 12h18M3 7.5h4M3 16.5h4M17 7.5h4M17 16.5h4'/%3E%3C/svg%3E") center 36% / 22px 22px no-repeat,
        linear-gradient(160deg, #161922, #0d0f14);
      color: var(--ink-muted);
      font-size: 9px;
      font-weight: 700;
      letter-spacing: 0.1em;
      padding-top: 42px;
      text-align: center;
    }

    .content-summary {
      display: grid;
      align-content: center;
      gap: 9px;
      padding: 16px 22px;
      border: 0;
      background: transparent;
      text-align: left;
      min-width: 0;
    }

    .content-card.active .content-title {
      font-size: 20px;
      color: #fff;
    }

    .content-title {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-size: 17px;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--ink);
    }

    .content-meta {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }

    .content-meta span {
      display: inline-flex;
      align-items: center;
      padding: 3px 9px;
      border-radius: 6px;
      border: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.03);
      color: var(--ink-secondary);
      font-size: 12px;
      font-weight: 500;
      font-variant-numeric: tabular-nums;
      line-height: 1.3;
    }

    .content-meta .available {
      border-color: rgba(52, 211, 153, 0.3);
      background: var(--emerald-soft);
      color: #a7f3d0;
    }

    .content-meta .missing {
      border-color: rgba(229, 169, 60, 0.32);
      background: var(--amber-soft);
      color: #fde68a;
    }

    /* ---- Expanded Release Workspace ---- */
    .release-workspace {
      grid-column: 1 / -1;
      display: grid;
      gap: 16px;
      padding: 18px 22px 22px;
      border-top: 1px solid var(--line);
      background: rgba(12, 13, 17, 0.72);
    }

    .release-variants { display: grid; gap: 8px; }

    .variant-choice {
      display: flex;
      align-items: center;
      gap: 12px;
      width: 100%;
      min-height: 46px;
      padding: 11px 14px;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
      color: var(--ink-secondary);
      font-size: 13.5px;
      font-weight: 500;
      font-variant-numeric: tabular-nums;
      text-align: left;
      transition: border-color 140ms var(--ease), background-color 140ms var(--ease), color 140ms var(--ease);
    }

    .variant-choice::before {
      content: "";
      flex: 0 0 14px;
      width: 14px;
      height: 14px;
      border-radius: 50%;
      border: 1.5px solid var(--ink-muted);
      transition: border-color 140ms var(--ease), background-color 140ms var(--ease), box-shadow 140ms var(--ease);
    }

    .variant-choice:hover {
      border-color: var(--line-strong);
      background: var(--surface-elevated);
      color: var(--ink);
    }

    .variant-choice.active {
      border-color: rgba(240, 184, 64, 0.48);
      background: var(--surface-elevated);
      color: var(--ink);
      font-weight: 600;
    }

    .variant-choice.active::before {
      border-color: var(--primary);
      background: var(--primary);
      box-shadow: inset 0 0 0 3px var(--surface-elevated);
    }

    /* FrameVault Poster Sub-Cards */
    .variant-quality-picker { display: grid; gap: 10px; }

    .variant-quality-label {
      color: var(--ink-secondary);
      font-size: 11.5px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }

    .variant-quality-options {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(156px, 188px));
      gap: 14px;
    }

    .variant-quality-choice {
      display: flex;
      flex-direction: column;
      align-items: stretch;
      min-width: 0;
      min-height: 44px;
      padding: 0;
      overflow: hidden;
      border: 1.5px solid var(--line);
      border-radius: 12px;
      background: var(--surface);
      color: var(--ink-secondary);
      text-align: left;
      font-variant-numeric: tabular-nums;
      transition: transform 160ms var(--ease), border-color 160ms var(--ease), box-shadow 180ms var(--ease), background-color 160ms var(--ease);
    }

    .variant-quality-choice:hover {
      transform: translateY(-2px);
      border-color: rgba(240, 184, 64, 0.55);
      background: var(--surface-elevated);
      color: var(--ink);
    }

    .variant-quality-choice:focus-visible {
      outline: 2px solid var(--primary);
      outline-offset: 2px;
    }

    .variant-quality-choice.active {
      border-color: var(--primary);
      background: var(--surface-elevated);
      color: var(--ink);
      box-shadow: 0 0 0 2px rgba(240, 184, 64, 0.2), 0 12px 26px rgba(0, 0, 0, 0.44);
    }

    .vq-poster {
      position: relative;
      display: block;
      width: 100%;
      aspect-ratio: 2 / 3;
      max-height: 270px;
      overflow: hidden;
      background: linear-gradient(160deg, #1b1e29, #101219);
    }

    .vq-poster img {
      width: 100%;
      height: 100%;
      display: block;
      object-fit: cover;
      object-position: center center;
      transition: transform 280ms var(--ease);
    }

    .variant-quality-choice:hover .vq-poster img { transform: scale(1.04); }

    .vq-poster::after {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(180deg, rgba(8, 9, 12, 0.36) 0%, transparent 32%, rgba(8, 9, 12, 0.24) 100%);
      pointer-events: none;
    }

    .vq-poster-empty {
      width: 100%;
      height: 100%;
      display: grid;
      place-items: center;
      background:
        radial-gradient(circle at 50% 35%, rgba(240, 184, 64, 0.14), transparent 62%),
        linear-gradient(165deg, #1d202d, #0e1017);
      color: rgba(255, 255, 255, 0.86);
      font-size: 26px;
      font-weight: 800;
      letter-spacing: -0.03em;
    }

    .vq-badge {
      position: absolute;
      left: 9px;
      top: 9px;
      z-index: 2;
      padding: 3px 9px;
      border-radius: 6px;
      background: rgba(12, 13, 17, 0.86);
      border: 1px solid rgba(255, 255, 255, 0.14);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      color: #fff;
      font-size: 12px;
      font-weight: 800;
      letter-spacing: -0.01em;
    }

    .variant-quality-choice.active .vq-badge {
      background: var(--primary);
      border-color: transparent;
      color: var(--primary-ink);
    }

    .vq-check {
      position: absolute;
      top: 9px;
      right: 9px;
      z-index: 2;
      width: 20px;
      height: 20px;
      display: grid;
      place-items: center;
      border-radius: 999px;
      background: rgba(12, 13, 17, 0.65);
      border: 1.5px solid rgba(255, 255, 255, 0.35);
      color: transparent;
      font-size: 11px;
      font-weight: 900;
      line-height: 1;
      transition: background-color 140ms var(--ease), border-color 140ms var(--ease), color 140ms var(--ease);
    }

    .variant-quality-choice.active .vq-check {
      background: var(--primary);
      border-color: var(--primary);
      color: var(--primary-ink);
    }

    .vq-meta {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 9px 10px;
      border-top: 1px solid var(--line);
      background: var(--surface);
      font-size: 12px;
      font-weight: 700;
    }

    .vq-name {
      color: var(--ink);
      font-size: 13px;
      font-weight: 700;
    }

    .vq-tier {
      padding: 2px 6px;
      border-radius: 5px;
      background: rgba(255, 255, 255, 0.06);
      color: var(--ink-secondary);
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.04em;
    }

    .variant-quality-choice.active .vq-meta {
      border-top-color: transparent;
      background: var(--primary);
    }

    .variant-quality-choice.active .vq-name { color: var(--primary-ink); }
    .variant-quality-choice.active .vq-tier {
      background: rgba(17, 19, 24, 0.16);
      color: var(--primary-ink);
    }

    .variant-helper {
      margin: 0;
      color: var(--ink-muted);
      font-size: 12.5px;
    }

    .find-release {
      justify-self: start;
      width: auto;
      min-width: 156px;
      min-height: 44px;
      padding: 0 22px;
      border-radius: 10px;
    }

    /* ---- Inline Delivery Links ---- */
    @keyframes rowIn {
      from { opacity: 0; transform: translateY(4px); }
      to { opacity: 1; transform: translateY(0); }
    }

    .delivery-links-slot { display: grid; margin-top: 4px; }

    .links-panel {
      border: 1px solid var(--line);
      border-radius: 14px;
      background: var(--surface);
      overflow: hidden;
      animation: rowIn 220ms var(--ease);
    }

    .links-panel .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      min-height: 44px;
      padding: 10px 18px;
      border-bottom: 1px solid var(--line);
      background: rgba(255, 255, 255, 0.02);
    }

    .links-panel .panel-head h2 {
      margin: 0;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.1em;
      text-transform: uppercase;
      color: var(--ink-secondary);
    }

    .links-panel .panel-body { padding: 0; }

    .filters {
      display: grid;
      gap: 8px;
      padding: 10px 16px;
      border-bottom: 1px solid var(--line);
      background: var(--surface-sunken);
    }
    .filters:empty { display: none; }

    .filter-row { display: flex; flex-wrap: wrap; gap: 6px; }

    .filter-chip {
      min-height: 28px;
      padding: 4px 12px;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: transparent;
      color: var(--ink-secondary);
      font-size: 12px;
      font-weight: 550;
      transition: border-color 140ms var(--ease), background-color 140ms var(--ease), color 140ms var(--ease);
    }

    .filter-chip:hover { border-color: var(--line-strong); color: var(--ink); }
    .filter-chip.active { border-color: var(--primary); background: var(--primary); color: var(--primary-ink); }

    .link-list {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(210px, 248px));
      gap: 14px;
      padding: 14px;
      align-items: stretch;
    }

    .link-list > .pending-note,
    .link-list > .empty {
      grid-column: 1 / -1;
    }

    .link-card {
      display: flex;
      flex-direction: column;
      min-width: 0;
      padding: 0;
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: 12px;
      background: var(--surface-elevated);
      transition: border-color 160ms var(--ease), background-color 160ms var(--ease), transform 160ms var(--ease), box-shadow 180ms var(--ease);
    }

    .link-card:hover {
      transform: translateY(-2px);
      border-color: rgba(240, 184, 64, 0.45);
      background: var(--surface-hover);
      box-shadow: 0 12px 28px rgba(0, 0, 0, 0.42);
    }

    .link-card-poster {
      position: relative;
      width: 100%;
      aspect-ratio: 2 / 3;
      max-height: 330px;
      overflow: hidden;
      background: linear-gradient(160deg, #1b1e29, #0f1117);
    }

    .link-card-poster img {
      width: 100%;
      height: 100%;
      display: block;
      object-fit: cover;
      object-position: center center;
      transition: transform 280ms var(--ease);
    }

    .link-card:hover .link-card-poster img { transform: scale(1.04); }

    .link-card-poster::after {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(180deg, rgba(8, 9, 12, 0.42) 0%, transparent 32%, rgba(8, 9, 12, 0.20) 100%);
      pointer-events: none;
    }

    .link-poster-empty {
      width: 100%;
      height: 100%;
      display: grid;
      place-items: center;
      background:
        radial-gradient(circle at 50% 38%, rgba(240, 184, 64, 0.16), transparent 64%),
        linear-gradient(165deg, #1f2331, #0d0f15);
      color: rgba(255, 255, 255, 0.88);
      font-size: 30px;
      font-weight: 800;
      letter-spacing: -0.03em;
    }

    .link-index {
      position: absolute;
      top: 9px;
      right: 9px;
      z-index: 2;
      display: inline-grid;
      place-items: center;
      min-width: 24px;
      height: 22px;
      padding: 0 6px;
      border-radius: 6px;
      background: rgba(12, 13, 17, 0.78);
      border: 1px solid rgba(255, 255, 255, 0.12);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      color: var(--ink-secondary);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 10.5px;
      font-weight: 700;
      font-variant-numeric: tabular-nums;
    }

    .link-card-poster .pill {
      position: absolute;
      left: 9px;
      top: 9px;
      z-index: 2;
      background: var(--primary);
      color: var(--primary-ink);
      border: 0;
      padding: 3px 9px;
      font-size: 12px;
      font-weight: 800;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.45);
    }

    .link-card-poster .pill::before { display: none; }

    /* Whole Season Zip / Episode poster badge */
    .link-card.is-zip {
      border-color: rgba(240, 184, 64, 0.42);
    }

    .link-kind-badge {
      position: absolute;
      left: 9px;
      bottom: 9px;
      z-index: 2;
      padding: 2px 8px;
      border-radius: 6px;
      background: rgba(12, 13, 17, 0.86);
      border: 1px solid rgba(255, 255, 255, 0.16);
      backdrop-filter: blur(8px);
      -webkit-backdrop-filter: blur(8px);
      color: #f4f4f5;
      font-size: 10px;
      font-weight: 800;
      letter-spacing: 0.04em;
      text-transform: uppercase;
    }

    .link-kind-badge.zip {
      border-color: rgba(240, 184, 64, 0.55);
      color: var(--primary);
    }

    .chip-count {
      display: inline-block;
      margin-left: 5px;
      padding: 0 5px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.10);
      font-size: 10.5px;
      font-weight: 700;
      font-variant-numeric: tabular-nums;
    }

    .filter-chip.active .chip-count {
      background: rgba(17, 19, 24, 0.18);
    }

    .link-card-body {
      display: flex;
      flex-direction: column;
      gap: 8px;
      flex: 1;
      padding: 10px 11px 11px;
      min-width: 0;
    }

    .link-meta {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      font-size: 12px;
      min-width: 0;
    }

    .link-main {
      min-width: 0;
      display: flex;
      align-items: center;
      gap: 6px;
      color: var(--ink-secondary);
    }

    .pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 9px;
      border-radius: 6px;
      background: var(--emerald-soft);
      color: var(--emerald);
      font-size: 11.5px;
      font-weight: 700;
      letter-spacing: 0.02em;
      font-variant-numeric: tabular-nums;
    }

    .pill::before {
      content: "";
      width: 5px;
      height: 5px;
      border-radius: 50%;
      background: currentColor;
    }

    .link-size {
      color: var(--ink);
      font-size: 13px;
      font-weight: 700;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }

    .link-quality { color: var(--ink); font-weight: 700; }

    .link-variant {
      margin: 0;
      color: #d4d4d8;
      font-size: 12px;
      font-weight: 500;
      line-height: 1.35;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      overflow-wrap: anywhere;
    }

    .link-page-url {
      margin: 0;
      color: var(--ink-muted);
      font-size: 10.5px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .link-tags {
      display: flex;
      gap: 4px;
      flex-wrap: wrap;
      margin: 0;
      min-width: 0;
    }

    .tag {
      max-width: 100%;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      padding: 2px 6px;
      border: 0;
      border-radius: 5px;
      background: rgba(255, 255, 255, 0.06);
      color: var(--ink-secondary);
      font-size: 10px;
      font-weight: 600;
    }

    .link-actions {
      display: flex;
      align-items: center;
      gap: 6px;
      margin-top: auto;
      width: 100%;
    }

    .link-actions .btn {
      min-height: 34px;
      padding: 6px 10px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 700;
    }

    .link-actions .btn.copy {
      flex: 1 1 auto;
      min-width: 0;
      background: var(--primary);
      border-color: transparent;
      color: var(--primary-ink);
      white-space: nowrap;
    }

    .link-actions .btn.copy:hover:not(:disabled) {
      background: var(--primary-hover);
      color: var(--primary-ink);
    }

    .link-actions .btn.icon-btn {
      flex: 0 0 34px;
      width: 34px;
      min-width: 34px;
      min-height: 34px;
      padding: 0;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.06);
      border-color: var(--line);
      color: var(--ink-secondary);
    }

    .link-actions .btn.icon-btn:hover:not(:disabled) {
      background: rgba(255, 255, 255, 0.12);
      border-color: var(--line-strong);
      color: var(--ink);
    }

    .url-box {
      width: 100%;
      height: 32px;
      min-height: 32px;
      padding: 0 9px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: var(--surface-sunken);
      color: var(--ink-muted);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 10.5px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      cursor: text;
      transition: border-color 140ms var(--ease), color 140ms var(--ease);
    }

    .url-box:hover {
      border-color: var(--line-strong);
      color: var(--ink-secondary);
    }

    .url-box:focus {
      border-color: rgba(240, 184, 64, 0.55);
      color: var(--ink);
      box-shadow: 0 0 0 2px rgba(240, 184, 64, 0.14);
    }

    .link-card .pending-note {
      padding: 6px 8px;
      font-size: 11px;
    }

    .pending-note {
      padding: 10px 12px;
      border: 1px dashed var(--line-strong);
      border-radius: var(--r-sm);
      background: var(--surface-sunken);
      color: var(--ink-secondary);
      font-size: 12.5px;
    }

    .empty {
      display: grid;
      place-items: center;
      min-height: 180px;
      padding: 28px;
      border: 1px dashed var(--line-strong);
      border-radius: var(--r-md);
      background: var(--surface-sunken);
      color: var(--ink-muted);
      font-size: 14px;
      text-align: center;
    }

    .error {
      color: #fecaca;
      border-color: rgba(248, 113, 113, 0.36);
      background: var(--coral-soft);
    }

    /* =====================================================================
       Overlays: Progress, Toast, Back-to-top
       ===================================================================== */
    .progress-wrap { display: none; }
    .progress-wrap.active {
      display: block;
      position: fixed;
      left: 50%;
      bottom: 20px;
      z-index: 60;
      width: min(560px, calc(100% - 32px));
      transform: translateX(-50%);
      overflow: hidden;
      border: 1px solid var(--line-strong);
      border-radius: var(--r-md);
      background: rgba(18, 21, 28, 0.96);
      backdrop-filter: blur(12px);
      box-shadow: var(--shadow-pop);
    }

    .progress-info {
      display: flex;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 14px;
      color: var(--ink-secondary);
      font-size: 12.5px;
      font-variant-numeric: tabular-nums;
    }
    .progress-info strong { color: var(--ink); font-weight: 600; }
    .progress-track { height: 4px; background: rgba(255, 255, 255, 0.08); }
    .progress-bar { width: 0%; height: 100%; background: var(--amber); transition: width 220ms var(--ease); }

    .toast {
      position: fixed;
      left: 50%;
      bottom: 24px;
      z-index: 80;
      max-width: min(400px, calc(100% - 32px));
      padding: 10px 16px;
      border: 1px solid var(--line-strong);
      border-radius: 999px;
      background: rgba(23, 27, 36, 0.96);
      backdrop-filter: blur(12px);
      color: var(--ink);
      font-size: 13px;
      font-weight: 550;
      box-shadow: var(--shadow-pop);
      transform: translate(-50%, 10px);
      opacity: 0;
      pointer-events: none;
      transition: opacity 180ms var(--ease), transform 180ms var(--ease);
    }
    .toast.active { opacity: 1; transform: translate(-50%, 0); }

    .back-to-top {
      position: fixed;
      right: 24px;
      bottom: 24px;
      z-index: 35;
      display: none;
      width: 40px;
      height: 40px;
      border: 1px solid var(--line-strong);
      border-radius: 50%;
      background: var(--surface-elevated);
      color: var(--ink);
      font-size: 16px;
      box-shadow: var(--shadow-card);
      transition: transform 140ms var(--ease), background-color 140ms var(--ease);
    }
    .back-to-top:hover { background: var(--primary); color: var(--primary-ink); transform: translateY(-2px); }
    .back-to-top.visible { display: grid; place-items: center; }

    /* =====================================================================
       Tablet & Mobile Responsive (< 760px)
       ===================================================================== */
    @media (max-width: 1140px) {
      .discover-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    }

    @media (max-width: 900px) {
      .discover-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
      .workflow-steps { grid-template-columns: 1fr; gap: 16px; }
    }

    @media (max-width: 760px) {
      .shell { padding: 0 0 28px; }

      .topbar {
        min-height: 56px;
        padding: 8px 14px;
      }

      .topbar-actions { gap: 6px; }
      .home-btn { min-height: 30px; padding: 4px 10px; font-size: 11px; }
      .status { max-width: 40vw; padding: 4px 10px; font-size: 11px; }

      .search-workspace { padding: 18px 14px 28px; }

      .search-workspace:has(#welcomePanel:not(.is-hidden)) {
        padding-top: 16px;
        gap: 16px;
      }

      .discover-tabs {
        flex-wrap: nowrap;
        overflow-x: auto;
        padding-bottom: 4px;
        scrollbar-width: none;
      }
      .discover-tabs::-webkit-scrollbar { display: none; }
      .discover-tab { flex: 0 0 auto; min-height: 36px; padding: 6px 14px; font-size: 12.5px; }
      .discover-head h2 { font-size: 18px; }
      .discover-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }

      .welcome-copy h2 { font-size: 30px; }
      .welcome-copy p { font-size: 14px; }

      .search-panel .panel-body {
        grid-template-columns: minmax(0, 1fr);
        padding: 8px;
        border-radius: var(--r-md);
      }
      .search-panel #searchBtn { width: 100%; min-height: 44px; }
      .search-panel .actions { display: none; }

      .results.content-results {
        display: grid;
        grid-template-columns: minmax(0, 1fr);
        overflow: visible;
        padding: 0;
      }

      .content-card {
        grid-template-columns: 76px minmax(0, 1fr);
        width: 100%;
        min-width: 0;
        border-radius: var(--r-md);
      }

      .content-card .poster-frame {
        width: 76px;
        min-width: 0;
        min-height: 114px;
        aspect-ratio: auto;
      }

      .content-summary { padding: 11px 12px; gap: 7px; }
      .content-title { font-size: 15px; }
      .content-card.active .content-title { font-size: 17px; }
      .release-workspace { padding: 12px; gap: 12px; }
      .variant-choice { min-height: 44px; padding: 10px 12px; font-size: 13px; }
      .variant-quality-options {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(96px, 1fr));
        gap: 8px;
      }
      .variant-quality-choice { min-height: 44px; border-radius: 10px; }
      .vq-poster { max-height: 156px; }
      .vq-badge { left: 6px; top: 6px; padding: 2px 6px; font-size: 10.5px; }
      .vq-check { top: 6px; right: 6px; width: 18px; height: 18px; font-size: 10px; }
      .vq-meta { padding: 7px 7px; }
      .vq-name { font-size: 12px; }
      .vq-tier { font-size: 9px; padding: 1px 4px; }
      .vq-poster-empty { font-size: 20px; }
      .find-release { width: 100%; justify-self: stretch; min-height: 44px; }

      .link-list {
        grid-template-columns: repeat(auto-fit, minmax(146px, 1fr));
        gap: 10px;
        padding: 10px;
      }
      .link-card-poster { max-height: 220px; }
      .link-card-poster .pill { left: 7px; top: 7px; padding: 2px 7px; font-size: 11px; }
      .link-kind-badge { left: 7px; bottom: 7px; padding: 2px 6px; font-size: 9px; }
      .link-index { right: 7px; top: 7px; min-width: 22px; height: 20px; font-size: 10px; }
      .link-card-body { padding: 8px 9px 9px; gap: 6px; }
      .link-meta { align-items: center; flex-wrap: wrap; gap: 4px; }
      .link-actions { width: 100%; gap: 4px; }
      .link-actions .btn { min-height: 36px; padding: 4px 8px; font-size: 11.5px; }
      .link-actions .btn.copy { flex: 1 1 auto; }
      .link-actions .btn.icon-btn { flex: 0 0 32px; width: 32px; min-width: 32px; min-height: 36px; }

      .progress-wrap.active { left: 50%; bottom: 18px; width: calc(100% - 24px); }
      .toast { left: 50%; bottom: 20px; }
      .back-to-top { right: 14px; bottom: 18px; }
    }

    /* Multi-Audio HLS Video Player (Cinema #0a0a0c) */
    .btn.play-stream {
      background: linear-gradient(135deg, rgba(245, 197, 24, 0.22), rgba(245, 197, 24, 0.08));
      border-color: rgba(245, 197, 24, 0.45);
      color: #fde68a;
    }
    .btn.play-stream:hover { background: rgba(245, 197, 24, 0.3); }
    .hls-modal {
      position: fixed;
      inset: 0;
      z-index: 120;
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      background: rgba(5, 6, 8, 0.86);
      backdrop-filter: blur(14px);
    }
    .hls-modal.open { display: flex; }
    .hls-shell {
      position: relative;
      width: min(1080px, 100%);
      background: #0a0a0c;
      border: 1px solid rgba(255, 255, 255, 0.14);
      border-radius: 16px;
      overflow: hidden;
      box-shadow: 0 28px 80px rgba(0, 0, 0, 0.72);
    }
    .hls-stage {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 9;
      background: #0a0a0c;
      user-select: none;
      -webkit-tap-highlight-color: transparent;
    }
    .hls-video {
      width: 100%;
      height: 100%;
      display: block;
      background: #0a0a0c;
    }
    .hls-topbar {
      position: absolute;
      inset: 0 0 auto 0;
      z-index: 4;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 14px;
      background: linear-gradient(180deg, rgba(10, 10, 12, 0.86), transparent);
      transition: opacity 0.22s ease;
    }
    .hls-title {
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-size: 13.5px;
      font-weight: 700;
      color: #f4f4f6;
    }
    .hls-icon-btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      min-width: 34px;
      height: 34px;
      padding: 0 9px;
      border: 1px solid rgba(255, 255, 255, 0.16);
      border-radius: 10px;
      background: rgba(18, 18, 22, 0.72);
      color: #f4f4f6;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      backdrop-filter: blur(10px);
      text-decoration: none;
    }
    .hls-icon-btn:hover { background: rgba(255, 255, 255, 0.16); }
    .hls-controls {
      position: absolute;
      inset: auto 0 0 0;
      z-index: 4;
      padding: 14px 14px 12px;
      background: linear-gradient(0deg, rgba(10, 10, 12, 0.92), rgba(10, 10, 12, 0.48) 65%, transparent);
      transition: opacity 0.22s ease;
    }
    .hls-shell.controls-hidden .hls-topbar,
    .hls-shell.controls-hidden .hls-controls {
      opacity: 0;
      pointer-events: none;
    }
    .hls-seek {
      width: 100%;
      height: 6px;
      margin-bottom: 10px;
      accent-color: #f5c518;
      cursor: pointer;
    }
    .hls-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .hls-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }
    .hls-time {
      font-size: 12px;
      font-variant-numeric: tabular-nums;
      color: rgba(244, 244, 246, 0.86);
      margin-left: 4px;
    }
    .hls-vol {
      width: 72px;
      accent-color: #f5c518;
    }
    .hls-select {
      height: 32px;
      padding: 0 8px;
      border-radius: 9px;
      border: 1px solid rgba(255, 255, 255, 0.18);
      background: rgba(18, 18, 22, 0.82);
      color: #f4f4f6;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .hls-tap-zone {
      position: absolute;
      top: 56px;
      bottom: 84px;
      width: 34%;
      z-index: 2;
      display: flex;
      align-items: center;
      justify-content: center;
      pointer-events: auto;
    }
    .hls-tap-zone.left { left: 0; }
    .hls-tap-zone.right { right: 0; }
    .hls-tap-badge {
      opacity: 0;
      padding: 8px 14px;
      border-radius: 999px;
      background: rgba(10, 10, 12, 0.78);
      border: 1px solid rgba(255, 255, 255, 0.18);
      color: #f4f4f6;
      font-size: 12.5px;
      font-weight: 700;
      transition: opacity 0.18s ease;
    }
    .hls-tap-badge.show { opacity: 1; }
    .hls-banner {
      position: absolute;
      inset: 50% auto auto 50%;
      transform: translate(-50%, -50%);
      z-index: 5;
      width: min(440px, calc(100% - 28px));
      padding: 16px 18px;
      border-radius: 14px;
      background: rgba(14, 15, 20, 0.92);
      border: 1px solid rgba(255, 255, 255, 0.16);
      backdrop-filter: blur(12px);
      text-align: center;
      display: none;
      gap: 10px;
      flex-direction: column;
    }
    .hls-banner.open { display: flex; }
    .hls-banner p { margin: 0; font-size: 13px; color: #e2e8f0; line-height: 1.45; }
    .hls-fallbacks {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 14px;
      border-top: 1px solid rgba(255, 255, 255, 0.08);
      background: #0d0e12;
      font-size: 12px;
      color: rgba(244, 244, 246, 0.75);
    }
    .hls-file-input { display: none; }
    @media (max-width: 640px) {
      .hls-modal { padding: 8px; }
      .hls-vol { width: 52px; }
      .hls-bar { gap: 6px; }
    }
  </style>
</head>
<body>
  <div class="wallpaper-bg" id="wallpaperBg" aria-hidden="true"></div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>

  <main class="shell">
    <header class="topbar">
      <div class="brand" id="brandHome" role="button" tabindex="0" aria-label="Go to Home">
        <div class="mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect width="18" height="18" x="3" y="3" rx="3"/>
            <path d="m10 8 6 4-6 4V8Z"/>
          </svg>
        </div>
        <div>
          <h1>FREEMIUM INDEX</h1>
          <p>Media discovery and link console</p>
        </div>
      </div>
      <div class="topbar-actions">
        <button type="button" class="home-btn" id="homeBtn" aria-label="Go to Home">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M3 10.5 12 3l9 7.5"/>
            <path d="M5 9.5V20a1 1 0 0 0 1 1h4.5v-6h3v6H18a1 1 0 0 0 1-1V9.5"/>
          </svg>
          <span>Home</span>
        </button>
        <a class="home-btn stream-nav-btn" id="streamNavLink" href="/stream" aria-label="Open Stream tab">
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg>
          <span>Stream</span>
        </a>
        <div class="status" id="status">Ready</div>
      </div>
    </header>


    <div class="workspace-bar" aria-label="Application status"></div>

    <div class="progress-wrap" id="progressWrap" aria-live="polite">
      <div class="progress-info">
        <strong id="progressLabel">Working</strong>
        <span id="progressMeta">0% • estimating...</span>
      </div>
      <div class="progress-track">
        <div class="progress-bar" id="progressBar"></div>
      </div>
    </div>

    <section class="layout search-workspace" id="searchWorkspace">
      <div class="panel search-panel">
        <div class="panel-head">
          <h2>Search</h2>
          <span class="head-note">New lookup</span>
        </div>
        <div class="panel-body">
          <p class="search-intro">Search by movie or series title.</p>
          <div class="row">
            <div class="field">
              <label for="query">Name</label>
              <input id="query" aria-label="Search title" autocomplete="off" placeholder="Search movies, series, or episodes…">
            </div>
            <button class="btn" id="searchBtn">Search</button>
          </div>
          <div class="actions">
            <button class="btn secondary" id="clearBtn" aria-label="Clear search">Clear</button>
          </div>
        </div>
      </div>

      <div class="panel poster-panel is-hidden" id="posterPanel">
        <div class="panel-head">
          <h2>Matches</h2>
          <span class="head-note">Select a title to inspect releases</span>
        </div>
        <div class="panel-body">
          <div class="results" id="candidates">
            <div class="empty">Search for a title to load matching releases.</div>
          </div>
        </div>
      </div>

      <div class="links-panel-home" id="linksPanelHome">
        <div class="panel links-panel is-hidden" id="linksPanel">
          <div class="panel-head">
            <h2>Delivery Links</h2>
            <span class="head-note">Copy, open, or send</span>
          </div>
          <div class="panel-body">
            <div class="filters" id="linkFilters"></div>
            <div class="link-list" id="links">
              <div class="empty">Choose a release, then retrieve the available links.</div>
            </div>
          </div>
        </div>
      </div>

      <section class="welcome-panel" id="welcomePanel" aria-label="Recommendations">
        <div class="discover-panel" id="discoverPanel">
          <div class="discover-tabs" id="discoverTabs" role="tablist" aria-label="Recommendation categories">
            <button class="discover-tab active" data-category="trending" role="tab" aria-selected="true">Trending</button>
            <button class="discover-tab" data-category="popular_movies" role="tab" aria-selected="false">Popular Movies</button>
            <button class="discover-tab" data-category="top_rated_movies" role="tab" aria-selected="false">Top Rated</button>
            <button class="discover-tab" data-category="upcoming" role="tab" aria-selected="false">Upcoming</button>
            <button class="discover-tab" data-category="popular_tv" role="tab" aria-selected="false">Popular TV</button>
            <button class="discover-tab" data-category="top_rated_tv" role="tab" aria-selected="false">Top Rated TV</button>
          </div>
          <div class="discover-head">
            <h2 id="discoverHeading">Trending this week</h2>
            <span class="discover-count" id="discoverCount"></span>
          </div>
          <div class="discover-grid" id="discoverGrid" aria-live="polite"></div>
        </div>
        <div class="welcome-copy is-hidden" id="emptyStateCopy">
          <h2 id="welcomeTitle">Find the right release.</h2>
          <p>Search across your configured sources, pick the exact language and quality, and retrieve verified links in one place.</p>
        </div>
      </section>
    </section>

  </main>

  <button class="back-to-top" id="backToTop" aria-label="Back to top">↑</button>

  <script>
    const state = {
      quality: "1080p",
      contents: [],
      candidates: [],
      linkMessage: "",
      links: [],
      selected: -1,
      selectedContent: -1,
      selectedVariant: -1,
      selectedVariantQuality: "",
      busy: false,
      seasonFilter: "all",
      typeFilter: "all",
      showLinks: false,
      progressTimer: null,
      progressStartedAt: 0,
      progressEstimateMs: 0,
      episodeTarget: null,
      episodeFallback: false,
      hasSearched: false,
      recCategory: "trending",
      recCache: {},
      requestSequence: { search: 0, find: 0 },
      activeRequests: {},
    };

    const $ = (id) => document.getElementById(id);
    const statusEl = $("status");
    const queryEl = $("query");
    const candidatesEl = $("candidates");
    const linksEl = $("links");
    const linkFiltersEl = $("linkFilters");
    const progressWrapEl = $("progressWrap");
    const progressBarEl = $("progressBar");
    const progressLabelEl = $("progressLabel");
    const progressMetaEl = $("progressMeta");
    const searchBtn = $("searchBtn");
    const posterPanelEl = $("posterPanel");
    const welcomePanelEl = $("welcomePanel");
    const linksPanelEl = $("linksPanel");
    const linksPanelHomeEl = $("linksPanelHome");
    const wallpaperEl = $("wallpaperBg");
    const toastEl = $("toast");
    let toastTimer = null;

    function setStatus(text, isError = false) {
      statusEl.textContent = text;
      statusEl.classList.toggle("error", isError);
    }

    function showToast(text) {
      if (!toastEl) return;
      toastEl.textContent = text;
      toastEl.classList.add("active");
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => {
        toastEl.classList.remove("active");
      }, 2800);
    }

    function parkDeliveryLinks() {
      if (linksPanelHomeEl && linksPanelEl.parentElement !== linksPanelHomeEl) {
        linksPanelHomeEl.appendChild(linksPanelEl);
      }
    }

    function placeDeliveryLinks() {
      const slot = state.showLinks
        ? candidatesEl.querySelector("[data-delivery-links-slot]")
        : null;
      const visible = Boolean(slot && state.links.length);
      const destination = visible ? slot : linksPanelHomeEl;
      if (destination && linksPanelEl.parentElement !== destination) {
        destination.appendChild(linksPanelEl);
      }
      linksPanelEl.classList.toggle("is-hidden", !visible);
      return visible;
    }

    function focusDeliveryLinks() {
      if (linksPanelEl.classList.contains("is-hidden")) return;
      const target = linksPanelEl;
      const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      requestAnimationFrame(() => target.scrollIntoView({
        behavior: reduceMotion ? "auto" : "smooth",
        block: "start",
        inline: "nearest",
      }));
    }

    function setBusy(value) {
      state.busy = value;
      searchBtn.disabled = value;
      renderCandidates();
    }

    function renderProgress(percent, label, meta) {
      progressWrapEl.classList.add("active");
      progressBarEl.style.width = `${Math.max(0, Math.min(100, percent))}%`;
      progressLabelEl.textContent = label;
      progressMetaEl.textContent = meta;
    }

    function startProgress(label, estimatedSeconds) {
      stopProgress(false);
      state.progressStartedAt = Date.now();
      state.progressEstimateMs = Math.max(1, estimatedSeconds) * 1000;
      renderProgress(0, label, "0% • estimating...");
      state.progressTimer = setInterval(() => {
        const elapsedMs = Date.now() - state.progressStartedAt;
        const ratio = Math.min(0.95, elapsedMs / state.progressEstimateMs);
        const percent = Math.max(1, Math.round(ratio * 95));
        const leftMs = Math.max(0, state.progressEstimateMs - elapsedMs);
        const leftSec = Math.ceil(leftMs / 1000);
        const elapsedSec = Math.floor(elapsedMs / 1000);
        const leftText = ratio >= 0.95 ? "almost done" : `~${leftSec}s left`;
        renderProgress(percent, label, `${percent}% • ${leftText} • ${elapsedSec}s elapsed`);
      }, 300);
    }

    function stopProgress(done = true, label = "Done") {
      if (state.progressTimer) {
        clearInterval(state.progressTimer);
        state.progressTimer = null;
      }
      if (done) {
        renderProgress(100, label, "100% • complete");
        setTimeout(() => {
          if (!state.progressTimer) progressWrapEl.classList.remove("active");
        }, 1200);
      }
    }

    function failProgress(label = "Stopped") {
      if (state.progressTimer) {
        clearInterval(state.progressTimer);
        state.progressTimer = null;
      }
      const elapsedSec = state.progressStartedAt ? Math.floor((Date.now() - state.progressStartedAt) / 1000) : 0;
      renderProgress(100, label, `stopped after ${elapsedSec}s`);
      setTimeout(() => {
        if (!state.progressTimer) progressWrapEl.classList.remove("active");
      }, 1800);
    }

    async function loadWallpapers() {
      if (!wallpaperEl) return;
      try {
        const body = await api("/api/wallpapers");
        const images = (body.images || []).filter(Boolean);
        if (!images.length) return;
        let index = 0;
        const apply = () => {
          wallpaperEl.style.backgroundImage = `url("${images[index % images.length]}")`;
          index += 1;
        };
        apply();
        setInterval(apply, 9000);
      } catch (_) {}
    }

    function escapeHtml(value) {
      return String(value || "").replace(/[&<>"']/g, (char) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[char]));
    }

    function episodeTargetFromQuery(value) {
      const text = String(value || "");
      const patterns = [/\bS(?:eason)?\s*0*(\d{1,2})\s*[-_. ]*E(?:pisode)?\s*0*(\d{1,3})\b/i, /\b(\d{1,2})\s*[xX]\s*0*(\d{1,3})\b/, /\bSeason\s*0*(\d{1,2})\s*Episode\s*0*(\d{1,3})\b/i];
      for (const pattern of patterns) { const match = text.match(pattern); if (match) return {season:Number(match[1]), episode:Number(match[2])}; }
      return null;
    }

    function downloadIconSvg() {
      return `
        <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
          <path d="M7 10l5 5 5-5"></path>
          <path d="M12 15V3"></path>
        </svg>
      `;
    }

    function telegramIconSvg() {
      return `
        <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M21.5 4.5 3 11.8l7.2 2.1 2.1 6.8 3.1-4.5 5.3-9.9c.5-.9-.2-2-1.2-1.8Z"></path>
          <path d="m10.2 13.9 5.9-4.7"></path>
        </svg>
      `;
    }

    const accessToken = new URLSearchParams(location.search).get("token") || localStorage.getItem("accessToken") || "";
    if (accessToken) localStorage.setItem("accessToken", accessToken);
    // Password stays only in this JavaScript runtime.  It is never persisted
    // in local/session storage; a refresh simply returns to the lock screen.
    let adminPassword = "";

    class ApiError extends Error {
      constructor(message, status = 0, code = "request_failed") {
        super(message);
        this.name = "ApiError";
        this.status = status;
        this.code = code;
      }
    }

    async function api(path, options = {}) {
      const appBase = location.pathname.startsWith("/index") ? "/index" : "";
      const response = await fetch(`${appBase}${path}`, {
        ...options,
        headers: {
          "content-type": "application/json",
          "x-app-token": accessToken,
          "x-admin-password": adminPassword,
          ...(options.headers || {}),
        },
      });
      const isSuccess = response.status >= 200 && response.status < 300;
      const contentType = response.headers.get("content-type") || "";
      let body;
      if (contentType.includes("application/json")) {
        body = await response.json().catch(() => ({success:false, message:"Invalid response format"}));
      } else {
        body = await response.text();
      }
      if (!isSuccess) {
        const message = typeof body === "object" ? (body.message || body.error) : body;
        throw new ApiError(message || `Request failed: ${response.status}`, response.status, typeof body === "object" ? (body.code || "http_error") : "http_error");
      }
      if (typeof body !== "object" || body === null) {
        throw new ApiError("Invalid response format", response.status, "invalid_response");
      }
      if (body.success === false || body.ok === false) {
        throw new ApiError(body.message || body.error || "Request failed", response.status, body.code || "application_error");
      }
      if ((location.hostname === "localhost" || location.hostname === "127.0.0.1") && body) {
        const safeDebug = {...body};
        if (typeof safeDebug.html === "string") safeDebug.html = `[redacted HTML: ${safeDebug.html.length} chars]`;
        console.debug("API response", response.status, safeDebug);
      }
      body.apiHttpStatus = response.status;
      return body;
    }

    function cancelRequest(kind) {
      const active = state.activeRequests[kind];
      if (!active) return;
      state.requestSequence[kind] += 1;
      active.controller.abort();
      delete state.activeRequests[kind];
    }

    function beginRequest(kind, cancelKinds = []) {
      cancelKinds.forEach(cancelRequest);
      cancelRequest(kind);
      const id = ++state.requestSequence[kind];
      const controller = new AbortController();
      state.activeRequests[kind] = { id, controller };
      setBusy(true);
      return { id, signal: controller.signal };
    }

    function requestIsCurrent(kind, id) {
      return state.activeRequests[kind]?.id === id;
    }

    function finishRequest(kind, id) {
      if (requestIsCurrent(kind, id)) delete state.activeRequests[kind];
      setBusy(Object.keys(state.activeRequests).length > 0);
    }

    function requestWasCancelled(error) {
      return error?.name === "AbortError";
    }
    function candidateLanguage(candidate) {
      if (candidate?.language) return candidate.language;
      const text = String(candidate?.title || "");
      const lower = text.toLowerCase();
      const languages = [
        ["Hindi", /\\bhindi\\b/i],
        ["English", /\\benglish\\b/i],
        ["Tamil", /\\btamil\\b/i],
        ["Telugu", /\\btelugu\\b/i],
        ["Malayalam", /\\bmalayalam\\b/i],
        ["Kannada", /\\bkannada\\b/i],
        ["Punjabi", /\\bpunjabi\\b/i],
        ["Bengali", /\\bbengali\\b/i],
        ["Marathi", /\\bmarathi\\b/i],
      ].filter(([, pattern]) => pattern.test(text)).map(([name]) => name);
      if (/\\bmulti[\\s-]*audio\\b/i.test(text)) return languages.length ? languages.join("-") : "Multi Audio";
      if (/\\bdual[\\s-]*audio\\b/i.test(text) || /\\bdualaudio\\b/i.test(text)) return languages.length ? languages.join("-") : "Hindi-English";
      return languages.length ? languages.join("-") : "Language unknown";
    }

    function selectedContent() {
      return state.contents[state.selectedContent] || null;
    }

    function selectedVariant() {
      const content = selectedContent();
      return content?.releaseVariants?.[state.selectedVariant] || null;
    }

    function normalizeVariantQuality(value) {
      const quality = String(value || "").trim().toLowerCase();
      return ({ fhd: "1080p", "4k": "2160p", uhd: "2160p" })[quality] || quality;
    }

    function formatVariantQuality(value) {
      return normalizeVariantQuality(value) || "Quality";
    }

    function variantQualityOptions(variant) {
      const listed = Array.isArray(variant?.availableQualities)
        ? variant.availableQualities.map(normalizeVariantQuality).filter(Boolean)
        : [];
      const unique = [...new Set(listed)];
      if (unique.length) return unique;
      const fallback = normalizeVariantQuality(variant?.quality);
      if (fallback && !["multiple", "unknown", "all", "*"].includes(fallback)) return [fallback];
      // A source can omit quality labels entirely. Asking once here still
      // keeps its lookup focused rather than falling back to every quality.
      return ["480p", "720p", "1080p", "2160p"];
    }

    function chosenVariantQuality() {
      const options = variantQualityOptions(selectedVariant());
      return state.selectedVariantQuality || (options.length === 1 ? options[0] : "");
    }

    function variantQualitySummary(variant) {
      return variantQualityOptions(variant).map(formatVariantQuality).join(" / ");
    }

    function qualityTierLabel(quality) {
      const normalized = normalizeVariantQuality(quality);
      return ({ "2160p": "UHD", "1080p": "FHD", "720p": "HD", "480p": "SD", "360p": "LQ" })[normalized] || "";
    }

    function variantQualityPicker(variant, contentIndex, variantIndex, content) {
      const options = variantQualityOptions(variant);
      if (options.length <= 1) return "";
      const selectedQuality = chosenVariantQuality();
      const poster = String((content || state.contents[contentIndex])?.poster || "").trim();
      return `<div class="variant-quality-picker"><span class="variant-quality-label">Choose quality</span><div class="variant-quality-options">${options.map((quality) => {
        const label = formatVariantQuality(quality);
        const tier = qualityTierLabel(quality);
        const isActive = quality === selectedQuality;
        return `<button class="variant-quality-choice ${isActive ? "active" : ""}" data-content-index="${contentIndex}" data-variant-index="${variantIndex}" data-quality="${escapeHtml(quality)}" aria-pressed="${isActive ? "true" : "false"}"><span class="vq-poster">${poster ? `<img src="${escapeHtml(poster)}" alt="" loading="lazy">` : `<span class="vq-poster-empty">${escapeHtml(label)}</span>`}<span class="vq-badge">${escapeHtml(label)}</span><span class="vq-check" aria-hidden="true">${isActive ? "✓" : ""}</span></span><span class="vq-meta"><span class="vq-name">${isActive ? "Selected" : "Select"}</span>${tier ? `<span class="vq-tier">${escapeHtml(tier)}</span>` : ""}</span></button>`;
      }).join("")}</div></div>`;
    }

    function releaseWorkspaceMarkup(content, contentIndex) {
      const variant = selectedVariant();
      const selectedQuality = chosenVariantQuality();
      const helper = !variant
        ? "Select a release to continue."
        : !selectedQuality
          ? "Select a quality to continue."
          : "";
      const findDisabled = state.busy || !variant || !selectedQuality;
      return `<div class="release-workspace"><div class="release-variants">${(content.releaseVariants || []).map((item, variantIndex) => `<button class="variant-choice ${variantIndex === state.selectedVariant ? "active" : ""}" data-content-index="${contentIndex}" data-variant-index="${variantIndex}">${escapeHtml([variantLanguage(item), item.releaseType !== "Unknown" ? item.releaseType : "Release", variantQualitySummary(item), `${item.sources?.length || 0} sources`].filter(Boolean).join(" · "))}</button>`).join("")}</div>${variant ? variantQualityPicker(variant, contentIndex, state.selectedVariant, content) : ""}${helper ? `<p class="variant-helper">${helper}</p>` : ""}<button class="btn find-release" data-find-content="${contentIndex}" ${findDisabled ? "disabled" : ""}>${state.episodeTarget ? "Find Episode Link" : "Find Links"}</button>${state.showLinks && state.links.length ? '<div class="delivery-links-slot" data-delivery-links-slot aria-live="polite"></div>' : ""}</div>`;
    }

    function selectedCandidate() {
      const variant = selectedVariant();
      return variant?.sources?.[0]?.workflowMetadata?.candidate || state.candidates[state.selected] || null;
    }

    function hasSelection() {
      return Boolean(selectedVariant() || state.candidates[state.selected]);
    }

    function variantLanguage(variant) {
      if (!variant) return "";
      return variant.audioVariant === "Dual Audio" ? String(variant.language || "").replaceAll("/", "-") : variant.language;
    }

    function libraryBadge(candidate) {
      const status = candidate?.library_status || "";
      if (status !== "available" && status !== "missing") return "";
      const label = status === "available" ? "Available" : "Not available";
      const title = candidate?.library_path ? `${label}: ${candidate.library_path}` : label;
      return `<span class="library-badge ${status}" title="${escapeHtml(title)}">${label}</span>`;
    }

    function episodeRanges(values) {
      const numbers = [...new Set((values || []).map(Number).filter(Number.isFinite))].sort((a, b) => a - b);
      const labels = [];
      for (let index = 0; index < numbers.length;) {
        const start = numbers[index];
        let end = start;
        while (numbers[index + 1] === end + 1) end = numbers[++index];
        const episode = (number) => `E${String(number).padStart(2, "0")}`;
        labels.push(start === end ? episode(start) : `${episode(start)}–${episode(end)}`);
        index += 1;
      }
      return labels.join(", ");
    }

    function tvAvailabilityMarkup(detail) {
      if (!detail) return "";
      if (detail.loading) return '<span>Loading season and episode availability…</span>';
      if (detail.error) return `<span>${escapeHtml(detail.error)}</span>`;
      const summary = detail.summary || {};
      const seasonText = summary.expected_seasons
        ? `${summary.available_seasons || 0}/${summary.expected_seasons} seasons available`
        : `${summary.available_seasons || 0} seasons available`;
      const episodeText = summary.expected_episodes
        ? `${summary.available_episodes || 0}/${summary.expected_episodes} episodes available`
        : `${summary.available_episodes || 0} episodes found`;
      const seasons = (detail.seasons || []).map((season) => {
        const expected = Number(season.expected_episodes || 0);
        const available = Number(season.available_count || 0);
        const state = expected && available >= expected ? "Complete" : available ? "Partial" : "Not available";
        const stateClass = state === "Complete" ? "complete" : state === "Partial" ? "partial" : "unavailable";
        const availableList = episodeRanges(season.available_episodes);
        const missingList = expected ? episodeRanges(season.missing_episodes) : "Official episode count unavailable";
        return `<li><details class="season-row"><summary><span class="season-head"><strong>Season ${escapeHtml(String(season.season))}</strong></span><span class="season-state ${stateClass}">${available}${expected ? ` / ${expected}` : ""}</span></summary><div class="episode-summary"><span><b>Available</b> ${escapeHtml(availableList || "None")}</span>${expected ? `<span><b>Missing</b> ${escapeHtml(missingList || "None")}</span>` : ""}</div></details></li>`;
      }).join("");
      return `<details class="tv-availability"><summary><span>Episode availability</span><span class="tv-summary-stats">${escapeHtml(seasonText)} · ${escapeHtml(episodeText)}</span></summary>${seasons ? `<ul class="season-list">${seasons}</ul>` : "<span>No season data found.</span>"}</details>`;
    }

    function renderCandidates() {
      // The active card owns its links. Park the reusable panel before
      // rebuilding card markup so it cannot be detached with stale content.
      parkDeliveryLinks();
      const hasContents = state.contents.length > 0;
      candidatesEl.classList.toggle("content-results", hasContents);
      if (!hasContents && !state.candidates.length) {
        posterPanelEl.classList.add("is-hidden");
        welcomePanelEl.classList.remove("is-hidden");
        const discoverEl = $("discoverPanel");
        const emptyCopyEl = $("emptyStateCopy");
        if (state.hasSearched) {
          if (discoverEl) discoverEl.classList.add("is-hidden");
          if (emptyCopyEl) {
            emptyCopyEl.classList.remove("is-hidden");
            emptyCopyEl.innerHTML = `<h2>No matching releases.</h2><p>Try a shorter title, a different spelling, or click Clear to browse trending titles.</p>`;
          }
        } else {
          if (emptyCopyEl) emptyCopyEl.classList.add("is-hidden");
          if (discoverEl) discoverEl.classList.remove("is-hidden");
        }
        placeDeliveryLinks();
        return;
      }
      welcomePanelEl.classList.add("is-hidden");
      posterPanelEl.classList.remove("is-hidden");
      if (hasContents) {
        candidatesEl.innerHTML = state.contents.map((content, contentIndex) => `
          <article class="candidate content-card ${contentIndex === state.selectedContent ? "active" : ""}" data-content-index="${contentIndex}" title="${escapeHtml(content.title)}">
            <span class="poster-frame">
              ${content.poster
                ? `<img class="poster" src="${escapeHtml(content.poster)}" alt="" loading="lazy">`
                : `<span class="poster empty-poster">NO IMG</span>`}
            </span>
            <button class="content-summary content-select" data-content-index="${contentIndex}" aria-expanded="${contentIndex === state.selectedContent ? "true" : "false"}"><strong class="content-title">${escapeHtml(content.title || "Untitled result")}</strong><span class="content-meta"><span>${escapeHtml(content.year || "Year unknown")}</span><span>${escapeHtml(content.mediaType === "tv" ? "TV Show" : "Movie")}</span><span>${escapeHtml((content.languages || []).join(" · ") || "Language unknown")}</span><span>${content.releaseVariants?.length || 0} release variants</span><span>${content.totalSources || 0} sources</span>${(() => { const status = content.releaseVariants?.[0]?.sources?.[0]?.workflowMetadata?.candidate?.library_status; return status === "available" ? '<span class="available">In Jellyfin</span>' : status === "missing" ? '<span class="missing">Not in Jellyfin</span>' : '<span>Jellyfin unknown</span>'; })()}</span></button>
            ${contentIndex === state.selectedContent ? releaseWorkspaceMarkup(content, contentIndex) : ""}
          </article>
        `).join("");
        candidatesEl.querySelectorAll(".content-select").forEach((button) => {
          button.addEventListener("click", () => selectContent(Number(button.dataset.contentIndex)));
        });
        candidatesEl.querySelectorAll(".variant-choice").forEach((button) => {
          button.addEventListener("click", () => selectContentVariant(Number(button.dataset.contentIndex), Number(button.dataset.variantIndex)));
        });
        candidatesEl.querySelectorAll(".variant-quality-choice").forEach((button) => {
          button.addEventListener("click", () => selectContentVariantQuality(Number(button.dataset.contentIndex), Number(button.dataset.variantIndex), button.dataset.quality || ""));
        });
        candidatesEl.querySelectorAll(".find-release").forEach((button) => button.addEventListener("click", findLink));
        placeDeliveryLinks();
        return;
      }
      candidatesEl.innerHTML = state.candidates.map((candidate, index) => `
        <button class="candidate poster-card ${index === state.selected ? "active" : ""}" data-index="${index}" title="${escapeHtml(candidate.title)}">
          <span class="poster-frame">
            ${candidate.poster_url
              ? `<img class="poster" src="${escapeHtml(candidate.poster_url)}" alt="" loading="lazy">`
              : `<span class="poster empty-poster">NO IMG</span>`}
            <span class="poster-badge">${index + 1}</span>
            ${libraryBadge(candidate)}
          </span>
          <span class="poster-language">${escapeHtml(candidateLanguage(candidate))}</span>
          <span class="poster-language">${escapeHtml(candidate.source_name || "Existing Site")}</span>
        </button>
      `).join("");
      candidatesEl.querySelectorAll(".candidate").forEach((button) => {
        button.addEventListener("click", () => {
          state.selected = Number(button.dataset.index);
          state.selectedContent = -1;
          state.selectedVariant = -1;
          state.selectedVariantQuality = "";
          state.links = [];
          state.showLinks = false;
          state.seasonFilter = "all";
          state.typeFilter = "all";
          linkFiltersEl.innerHTML = "";
          linksEl.innerHTML = '<div class="empty">Find links will appear here.</div>';
          renderLinks([]);
          renderCandidates();
          setStatus(`Selected result ${state.selected + 1}`);
        });
      });
      placeDeliveryLinks();
    }

    function selectContent(contentIndex) {
      const changed = state.selectedContent !== contentIndex;
      state.selectedContent = contentIndex;
      state.selectedVariant = -1;
      state.selectedVariantQuality = "";
      state.selected = -1;
      if (changed) resetLinkResults();
      renderCandidates();
      setStatus("Select a release to continue.");
    }

    function resetLinkResults() {
      state.links = [];
      state.showLinks = false;
      state.seasonFilter = "all";
      state.typeFilter = "all";
      linkFiltersEl.innerHTML = "";
      linksEl.innerHTML = '<div class="empty">Find links will appear here.</div>';
      renderLinks([]);
    }

    function selectContentVariant(contentIndex, variantIndex) {
      state.selectedContent = contentIndex;
      state.selectedVariant = variantIndex;
      state.selected = -1;
      const options = variantQualityOptions(selectedVariant());
      state.selectedVariantQuality = options.length === 1 ? options[0] : "";
      resetLinkResults();
      renderCandidates();
      if (!chosenVariantQuality()) {
        setStatus("Select a quality to continue.");
        return;
      }
      setStatus(`Selected ${variantLanguage(selectedVariant()) || "release"} ${formatVariantQuality(chosenVariantQuality())}`.trim());
    }

    function selectContentVariantQuality(contentIndex, variantIndex, quality) {
      state.selectedContent = contentIndex;
      state.selectedVariant = variantIndex;
      state.selected = -1;
      const selectedQuality = normalizeVariantQuality(quality);
      if (!variantQualityOptions(selectedVariant()).includes(selectedQuality)) return;
      state.selectedVariantQuality = selectedQuality;
      resetLinkResults();
      renderCandidates();
      setStatus(`${formatVariantQuality(selectedQuality)} selected. Find Links is ready.`);
    }

    function linkType(item) {
      const kind = String(item.kind || "");
      if (kind === "Season Zip" || kind === "Archive") return "zip";
      if (kind.startsWith("Episode")) return "episode";
      const text = `${item.variant || ""} ${item.filename || ""}`.toLowerCase();
      if (/\b(?:season\s*(?:zip|pack)|complete\s+(?:season|pack)|full\s+season|all\s+episodes?|batch|zip)\b/.test(text)) {
        return "zip";
      }
      return "file";
    }

    function renderLinkFilters(items) {
      const activeContent = state.contents[state.selectedContent] || null;
      const isEpisodic =
        activeContent?.mediaType === "tv"
        || Boolean(state.episodeTarget)
        || items.some((item) => {
          const kind = String(item.kind || "");
          return kind === "Season Zip" || kind.startsWith("Episode") || linkType(item) === "zip";
        });
      const seasons = isEpisodic
        ? [...new Set(items.map((item) => item.season).filter(Boolean))].sort((a, b) => {
            const num = (label) => Number((String(label).match(/\d+/) || [999])[0]);
            return num(a) - num(b);
          })
        : [];
      if (!seasons.length || (state.seasonFilter !== "all" && !seasons.includes(state.seasonFilter))) {
        state.seasonFilter = "all";
      }
      const seasonItems = state.seasonFilter === "all"
        ? items
        : items.filter((item) => item.season === state.seasonFilter);
      const typeCounts = { zip: 0, episode: 0, file: 0 };
      seasonItems.forEach((item) => {
        const type = linkType(item);
        typeCounts[type] = (typeCounts[type] || 0) + 1;
      });
      const availableTypes = ["zip", "episode", "file"].filter((type) => typeCounts[type] > 0);
      if (state.typeFilter !== "all" && !availableTypes.includes(state.typeFilter)) {
        state.typeFilter = "all";
      }
      const showTypeRow = availableTypes.length > 1 || (isEpisodic && typeCounts.zip > 0);
      if (!seasons.length && !showTypeRow) {
        linkFiltersEl.innerHTML = "";
        return;
      }
      const seasonButtons = seasons.length ? `
        <div class="filter-row">
          ${["all", ...seasons].map((season) => `
            <button class="filter-chip ${state.seasonFilter === season ? "active" : ""}" data-filter="season" data-value="${escapeHtml(season)}">
              ${escapeHtml(season === "all" ? "All Seasons" : season)}
            </button>
          `).join("")}
        </div>
      ` : "";
      const typeLabels = { all: "All", zip: "Season Zip", episode: "Episodes", file: "Files" };
      const typeValues = availableTypes.length > 1 ? ["all", ...availableTypes] : availableTypes;
      const typeButtons = showTypeRow ? `
        <div class="filter-row" aria-label="Filter by season zip or episodes">
          ${typeValues.map((type) => {
            const count = type === "all" ? seasonItems.length : (typeCounts[type] || 0);
            const active = state.typeFilter === type || (availableTypes.length === 1 && state.typeFilter === "all");
            return `
            <button class="filter-chip ${active ? "active" : ""}" data-filter="type" data-value="${escapeHtml(type)}">
              ${escapeHtml(typeLabels[type] || type)}<span class="chip-count">${count}</span>
            </button>`;
          }).join("")}
        </div>
      ` : "";
      linkFiltersEl.innerHTML = seasonButtons + typeButtons;
      linkFiltersEl.querySelectorAll(".filter-chip").forEach((button) => {
        button.addEventListener("click", () => {
          if (button.dataset.filter === "season") {
            state.seasonFilter = button.dataset.value || "all";
            state.typeFilter = "all";
          }
          if (button.dataset.filter === "type") state.typeFilter = button.dataset.value || "all";
          renderLinks(state.links);
        });
      });
    }

    function filteredLinks(items) {
      return items.filter((item) => {
        const seasonOk = state.seasonFilter === "all" || item.season === state.seasonFilter;
        const typeOk = state.typeFilter === "all" || linkType(item) === state.typeFilter;
        return seasonOk && typeOk;
      });
    }

    function renderLinks(items) {
      if (!placeDeliveryLinks()) return;
      renderLinkFilters(items);
      const visibleItems = filteredLinks(items);
      if (!items.length) {
        linkFiltersEl.innerHTML = "";
        linksEl.innerHTML = `<div class="empty">${escapeHtml(state.linkMessage || "Direct final link not found.")}</div>`;
        return;
      }
      if (!visibleItems.length) {
        linksEl.innerHTML = '<div class="empty">No links for this filter.</div>';
        return;
      }
      const targetNote = state.episodeTarget
        ? (state.episodeFallback
          ? `<div class="pending-note">S${String(state.episodeTarget.season).padStart(2,"0")}E${String(state.episodeTarget.episode).padStart(2,"0")} ka individual link source par nahi mila. Neeche show/season fallback links hain.</div>`
          : `<div class="pending-note">Direct episode result: S${String(state.episodeTarget.season).padStart(2,"0")}E${String(state.episodeTarget.episode).padStart(2,"0")}</div>`)
        : "";
      const activePoster = String(
        state.contents[state.selectedContent]?.poster
        || state.candidates[state.selected]?.poster_url
        || ""
      ).trim();
      linksEl.innerHTML = targetNote + visibleItems.map((item, index) => {
        const pending = Boolean(item.pending);
        const fileName = String(item.filename || "");
        const displayUrl = pending ? "Direct link not loaded yet." : item.url;
        const buttonText = pending ? "Get Link" : "Copy";
        const qualityLabel = String(item.quality || "Link");
        const tier = qualityTierLabel(qualityLabel);
        const itemKindType = linkType(item);
        const isZipCard = itemKindType === "zip";
        const isEpCard = itemKindType === "episode";
        const kindBadgeText = isZipCard
          ? "ZIP · Full Season"
          : (isEpCard ? String(item.kind || "").replace(/^Episode\s+/i, "EP ") : "");
        const itemKey = item.resolve_url || item.url || `${item.quality}-${item.variant}-${index}`;
        return `
        <div class="link-card ${isZipCard ? "is-zip" : ""}">
          <div class="link-card-poster">
            ${activePoster
              ? `<img src="${escapeHtml(activePoster)}" alt="" loading="lazy">`
              : `<span class="link-poster-empty">${escapeHtml(qualityLabel)}</span>`}
            <span class="link-index">${String(index + 1).padStart(2, "0")}</span>
            <span class="pill">${escapeHtml(qualityLabel)}</span>
            ${kindBadgeText ? `<span class="link-kind-badge ${isZipCard ? "zip" : ""}">${escapeHtml(kindBadgeText)}</span>` : ""}
          </div>
          <div class="link-card-body">
            <div class="link-meta">
              <span class="link-main">
                <span class="link-size">${escapeHtml(item.size)}</span>
              </span>
              ${tier ? `<span class="vq-tier">${escapeHtml(tier)}</span>` : ""}
            </div>
            ${item.variant ? `<div class="link-variant">${escapeHtml(item.variant)}</div>` : ""}
            ${(item.source_name || item.provider || item.confidence || item.season || item.kind || fileName) ? `
              <div class="link-tags">
                ${item.source_name ? `<span class="tag">${escapeHtml(item.source_name)}</span>` : ""}
                ${item.provider ? `<span class="tag">${escapeHtml(item.provider)}</span>` : ""}
                ${item.confidence ? `<span class="tag">${escapeHtml(item.confidence)}</span>` : ""}
                ${item.season ? `<span class="tag">${escapeHtml(item.season)}</span>` : ""}
                ${fileName ? `<span class="tag" title="${escapeHtml(fileName)}">${escapeHtml(fileName)}</span>` : ""}
                ${item.kind ? `<span class="tag">${escapeHtml(item.kind)}</span>` : ""}
              </div>
            ` : ""}
            ${item.page_url ? `<div class="link-page-url" title="${escapeHtml(item.page_url)}">${escapeHtml(item.page_url)}</div>` : ""}
            ${pending
              ? `<div class="pending-note">${escapeHtml(displayUrl)}</div>`
              : `<input type="text" class="url-box" readonly value="${escapeHtml(displayUrl)}" aria-label="Direct download URL" onclick="this.select()">`}
            <div class="link-actions">
              <button
                class="btn copy"
                data-key="${escapeHtml(itemKey)}"
                data-url="${escapeHtml(item.url)}"
                data-resolve="${escapeHtml(item.resolve_url || "")}"
                data-quality="${escapeHtml(qualityLabel)}"
                data-pending="${pending ? "1" : "0"}"
              >${buttonText}</button>
              <button
                class="btn play-stream icon-btn"
                data-key="${escapeHtml(itemKey)}"
                data-url="${escapeHtml(item.url)}"
                data-resolve="${escapeHtml(item.resolve_url || "")}"
                data-quality="${escapeHtml(qualityLabel)}"
                data-title="${escapeHtml(item.variant || fileName || qualityLabel)}"
                data-referer="${escapeHtml(item.referer || "")}"
                data-origin="${escapeHtml(item.origin || "")}"
                data-pending="${pending ? "1" : "0"}"
                aria-label="Play stream"
                title="Play stream"
              >
                <svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg>
              </button>
              <button
                class="btn secondary open-link icon-btn"
                data-key="${escapeHtml(itemKey)}"
                data-url="${escapeHtml(item.url)}"
                data-resolve="${escapeHtml(item.resolve_url || "")}"
                data-pending="${pending ? "1" : "0"}"
                aria-label="Open direct link"
                title="Open direct link"
              >
                ${downloadIconSvg()}
              </button>
              <button
                class="btn secondary telegram-link icon-btn"
                data-key="${escapeHtml(itemKey)}"
                data-url="${escapeHtml(item.url)}"
                data-resolve="${escapeHtml(item.resolve_url || "")}"
                data-pending="${pending ? "1" : "0"}"
                aria-label="Copy Telegram message and open bot"
                title="Copy Telegram message and open bot"
              >
                ${telegramIconSvg()}
              </button>
            </div>
          </div>
        </div>
      `;
      }).join("");
      async function ensureDirectLink(button) {
          let url = button.dataset.url || "";
          const isPending = button.dataset.pending === "1";
          const card = button.closest(".link-card");
          const urlBox = card?.querySelector(".url-box");
          const pendingNote = card?.querySelector(".pending-note");
          if (isPending) {
            const resolveUrl = button.dataset.resolve || "";
            if (!resolveUrl) {
              setStatus("Direct link source missing", true);
              return "";
            }
            button.disabled = true;
            if (button.classList.contains("copy")) {
              button.textContent = "Getting...";
            } else {
              button.setAttribute("aria-busy", "true");
            }
            setStatus("Getting direct link...");
            try {
              const body = await api("/api/resolve", {
                method: "POST",
                body: JSON.stringify({
                  url: resolveUrl,
                  quality: button.dataset.quality || chosenVariantQuality() || state.quality,
                  label: button.closest(".link-card")?.querySelector(".link-variant")?.textContent || "",
                  kind: button.closest(".link-card")?.querySelector(".link-tags .tag:last-child")?.textContent || "",
                }),
              });
              url = body.url || "";
              const resolvedReferer = body.referer || "";
              const resolvedOrigin = body.origin || "";
              const key = button.dataset.key || resolveUrl;
              state.links = state.links.map((item) => {
                const itemKey = item.resolve_url || item.url || "";
                if (itemKey !== key && item.resolve_url !== resolveUrl) return item;
                return {
                  ...item,
                  url,
                  size: body.size || item.size,
                  referer: resolvedReferer || item.referer || "",
                  origin: resolvedOrigin || item.origin || "",
                  pending: false,
                };
              });
              card?.querySelectorAll("[data-resolve]").forEach((action) => {
                action.dataset.url = url;
                action.dataset.pending = "0";
                if (action.classList.contains("play-stream")) {
                  if (resolvedReferer) action.dataset.referer = resolvedReferer;
                  if (resolvedOrigin) action.dataset.origin = resolvedOrigin;
                }
              });
              const copyButton = card?.querySelector(".copy");
              const openButton = card?.querySelector(".open-link");
              const telegramButton = card?.querySelector(".telegram-link");
              if (copyButton) copyButton.textContent = "Copy";
              if (openButton) openButton.innerHTML = downloadIconSvg();
              if (telegramButton) telegramButton.innerHTML = telegramIconSvg();
              if (urlBox) urlBox.value = url;
              const sizeEl = card?.querySelector(".link-size");
              if (sizeEl && body.size) sizeEl.textContent = body.size;
              if (pendingNote) pendingNote.textContent = "Direct link ready.";
            } catch (error) {
              button.disabled = false;
              button.removeAttribute("aria-busy");
              if (button.classList.contains("copy")) {
                button.textContent = "Get Link";
              } else if (button.classList.contains("telegram-link")) {
                button.innerHTML = telegramIconSvg();
              } else if (button.classList.contains("play-stream")) {
                button.innerHTML = '<svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg>';
              } else {
                button.innerHTML = downloadIconSvg();
              }
              setStatus(error.message, true);
              return "";
            }
            button.disabled = false;
            button.removeAttribute("aria-busy");
          }
          return url;
      }
      linksEl.querySelectorAll(".play-stream").forEach((button) => {
        button.addEventListener("click", async () => {
          const url = await ensureDirectLink(button);
          if (!url) return;
          const title = button.dataset.title || "Stream Player";
          const referer = button.dataset.referer || "";
          const origin = button.dataset.origin || "";
          openStreamPlayer(url, title, referer, origin);
        });
      });
      linksEl.querySelectorAll(".copy").forEach((button) => {
        button.addEventListener("click", async () => {
          const url = await ensureDirectLink(button);
          if (!url) return;
          const urlBox = button.closest(".link-card")?.querySelector(".url-box");
          const copied = await copyText(url, urlBox);
          if (copied) {
            button.textContent = "Copied";
            setStatus("Copied");
            setTimeout(() => {
              button.textContent = "Copy";
            }, 1400);
            return;
          }
          if (urlBox) {
            urlBox.focus();
            urlBox.select();
            urlBox.setSelectionRange(0, urlBox.value.length);
          }
          setStatus("Selected, long-press copy", true);
        });
      });
      linksEl.querySelectorAll(".open-link").forEach((button) => {
        button.addEventListener("click", async () => {
          const pending = button.dataset.pending === "1";
          const popup = pending ? window.open("", "_blank") : null;
          const url = await ensureDirectLink(button);
          if (!url) {
            if (popup) popup.close();
            return;
          }
          if (popup) {
            popup.location.href = url;
          } else {
            window.open(url, "_blank");
          }
          setStatus("Opened direct link");
        });
      });
      linksEl.querySelectorAll(".telegram-link").forEach((button) => {
        button.addEventListener("click", async () => {
          const url = await ensureDirectLink(button);
          if (!url) {
            setStatus("No link available.", true);
            showToast("No link available.");
            return;
          }
          const card = button.closest(".link-card");
          const isZip = [...(card?.querySelectorAll(".tag") || [])].some((tag) => tag.textContent.trim() === "Season Zip");
          const message = isZip ? `/m ${url} -e -up rcl` : `/m ${url} -up rcl`;
          const copied = await copyText(message);
          if (copied) {
            const message = "Message copied. Paste it in Telegram and press Send.";
            setStatus(message);
            showToast(message);
            window.open("https://t.me/HEROKU8267BOT", "_blank");
            return;
          }
          setStatus("Selected, long-press copy", true);
        });
      });
    }

    async function copyText(text, sourceElement) {
      if (!text) return false;
      if (navigator.clipboard && window.isSecureContext) {
        try {
          await navigator.clipboard.writeText(text);
          return true;
        } catch (_) {}
      }

      const textarea = sourceElement || document.createElement("textarea");
      const created = !sourceElement;
      if (created) {
        textarea.value = text;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.top = "0";
        textarea.style.left = "0";
        textarea.style.width = "1px";
        textarea.style.height = "1px";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
      }
      textarea.focus({ preventScroll: true });
      textarea.select();
      textarea.setSelectionRange(0, textarea.value.length);
      let copied = false;
      try {
        copied = document.execCommand("copy");
      } catch (_) {
        copied = false;
      } finally {
        if (created) {
          document.body.removeChild(textarea);
        }
      }
      return copied;
    }

    async function search() {
      const query = queryEl.value.trim();
      if (!query) {
        setStatus("Name required", true);
        return;
      }
      const request = beginRequest("search", ["find"]);
      setStatus("Searching...");
      startProgress("Searching titles", 10);
      state.links = [];
      state.showLinks = false;
      linkFiltersEl.innerHTML = "";
      linksEl.innerHTML = '<div class="empty">Choose a result and find a link.</div>';
      try {
        const body = await api(`/api/search?q=${encodeURIComponent(query)}`, { signal: request.signal });
        if (!requestIsCurrent("search", request.id)) return;
        // `contents` is the primary movie search contract.  A flat candidate
        // list is retained only for older servers during a rolling deploy.
        state.contents = Array.isArray(body.contents) ? body.contents : [];
        state.candidates = state.contents.length ? [] : (body.candidates || []);
        state.hasSearched = true;
        state.episodeTarget = body.episodeTarget || episodeTargetFromQuery(query);
        state.episodeFallback = false;
        state.selected = -1;
        state.selectedContent = -1;
        state.selectedVariant = -1;
        state.selectedVariantQuality = "";
        renderCandidates();
        const sourceCounts=(body.sources||[]).filter(source=>source.enabled).map(source=>`${source.name}: ${source.results||0}`).join(" • ");
        const adapterFailures=(body.adapterFailures||[]).map(item=>`⚠ ${item.name}: ${item.reason||"adapter failed"}`).join(" • ");
        setStatus(
          (state.contents.length || state.candidates.length)
            ? `${state.contents.length || state.candidates.length} results${sourceCounts?` • ${sourceCounts}`:""}${adapterFailures?` • ${adapterFailures}`:""}${body.searchedAsShow ? " • show page matched for episode" : ""}`
            : `No results${adapterFailures?` • ${adapterFailures}`:""}`
        );
        stopProgress(true, "Search complete");
      } catch (error) {
        if (requestWasCancelled(error) || !requestIsCurrent("search", request.id)) return;
        state.contents = [];
        state.candidates = [];
        state.hasSearched = true;
        state.selected = -1;
        state.selectedContent = -1;
        state.selectedVariant = -1;
        state.selectedVariantQuality = "";
        renderCandidates();
        setStatus(error.message, true);
        failProgress("Search failed");
      } finally {
        finishRequest("search", request.id);
      }
    }

    async function findLink() {
      const content = selectedContent();
      const variant = selectedVariant();
      if (!content || !variant) {
        setStatus("Select a release to continue.", true);
        return;
      }
      const selectedQuality = chosenVariantQuality();
      if (!selectedQuality) {
        setStatus("Select a quality to continue.", true);
        return;
      }
      const request = beginRequest("find");
      setStatus(`Verifying ${formatVariantQuality(selectedQuality)} sources...`);
      startProgress(`Finding ${formatVariantQuality(selectedQuality)} verified delivery link`, 8);
      state.links = [];
      state.showLinks = false;
      state.linkMessage = "";
      linkFiltersEl.innerHTML = "";
      linksEl.innerHTML = '<div class="empty">Scanning...</div>';
      renderLinks([]);
      try {
        const body = await api("/api/find", {
          method: "POST",
          signal: request.signal,
          body: JSON.stringify({ contentId: content.contentId, variantId: variant.variantId, quality: selectedQuality }),
        });
        if (!requestIsCurrent("find", request.id)) return;
        state.links = body.links || [];
        state.linkMessage = body.message || "";
        state.episodeTarget = body.episodeTarget || state.episodeTarget;
        state.episodeFallback = Boolean(body.episodeFallback);
        state.seasonFilter = "all";
        state.typeFilter = "all";
        state.showLinks = Boolean(state.links.length);
        renderCandidates();
        renderLinks(state.links);
        if (state.showLinks) focusDeliveryLinks();
        setStatus((body.links || []).length ? (body.cached ? "Done (cached)" : "Done") : "No final link");
        stopProgress(true, (body.links || []).length ? (body.cached ? "Links ready from cache" : "Links ready") : "No final link");
      } catch (error) {
        if (requestWasCancelled(error) || !requestIsCurrent("find", request.id)) return;
        renderLinks([]);
        setStatus(error.message, true);
        failProgress("Find failed");
      } finally {
        finishRequest("find", request.id);
      }
    }

    function goHome(scrollTop = true) {
      const hlsModal = $("hlsModal");
      if (hlsModal?.classList.contains("open")) {
        $("hlsCloseBtn")?.click();
      }
      queryEl.value = "";
      state.contents = [];
      state.candidates = [];
      state.hasSearched = false;
      state.links = [];
      state.showLinks = false;
      state.selected = -1;
      state.selectedContent = -1;
      state.selectedVariant = -1;
      state.selectedVariantQuality = "";
      state.seasonFilter = "all";
      state.typeFilter = "all";
      state.episodeTarget = null;
      state.episodeFallback = false;
      renderCandidates();
      renderLinks([]);
      setStatus("Ready");
      stopProgress(false);
      progressWrapEl.classList.remove("active");
      if (scrollTop) window.scrollTo({ top: 0, behavior: "smooth" });
    }

    searchBtn.addEventListener("click", search);
    $("clearBtn").addEventListener("click", () => goHome(false));
    $("homeBtn").addEventListener("click", () => goHome(true));
    const brandHomeEl = $("brandHome");
    brandHomeEl.addEventListener("click", () => goHome(true));
    brandHomeEl.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        goHome(true);
      }
    });
    queryEl.addEventListener("keydown", (event) => {
      if (event.key === "Enter") search();
    });
    const backToTopEl = $("backToTop");
    window.addEventListener("scroll", () => backToTopEl.classList.toggle("visible", window.scrollY > 700));
    backToTopEl.onclick = () => window.scrollTo({ top: 0, behavior: "smooth" });
    function renderDiscoverSkeletons() {
      const grid = $("discoverGrid");
      if (!grid) return;
      grid.innerHTML = Array.from({ length: 12 }, () => `
        <div class="rec-skeleton" aria-hidden="true">
          <div class="rec-skeleton-poster"></div>
          <div class="rec-skeleton-line"></div>
          <div class="rec-skeleton-line short"></div>
        </div>
      `).join("");
    }

    function renderRecommendations(data) {
      const grid = $("discoverGrid");
      const heading = $("discoverHeading");
      const count = $("discoverCount");
      const emptyCopy = $("emptyStateCopy");
      const discoverPanel = $("discoverPanel");
      if (!grid) return;
      const items = Array.isArray(data?.items) ? data.items : [];
      if (heading && data?.heading) heading.textContent = data.heading;
      if (count) count.textContent = items.length ? `${items.length} titles` : "";
      if (!items.length) {
        if (!state.hasSearched && emptyCopy && discoverPanel) {
          discoverPanel.classList.add("is-hidden");
          emptyCopy.classList.remove("is-hidden");
        }
        grid.innerHTML = "";
        return;
      }
      if (!state.hasSearched && emptyCopy && discoverPanel) {
        emptyCopy.classList.add("is-hidden");
        discoverPanel.classList.remove("is-hidden");
      }
      grid.innerHTML = items.map((item) => {
        const title = String(item.title || "");
        const typeLabel = item.mediaType === "tv" ? "TV" : "MOVIE";
        const sub = [item.year, item.language].filter(Boolean).join(" · ");
        return `
          <button class="rec-card" type="button" data-title="${escapeHtml(title)}" title="Search ${escapeHtml(title)}">
            <span class="rec-poster">
              <img src="${escapeHtml(item.posterUrl || "")}" alt="${escapeHtml(title)}" loading="lazy">
              <span class="rec-type">${typeLabel}</span>
              ${item.rating ? `<span class="rec-rating">${escapeHtml(item.rating)}</span>` : ""}
            </span>
            <span class="rec-meta">
              <span class="rec-title">${escapeHtml(title)}</span>
              <span class="rec-sub">${escapeHtml(sub || "TMDB")}</span>
            </span>
          </button>
        `;
      }).join("");
      grid.querySelectorAll(".rec-card").forEach((card) => {
        card.addEventListener("click", () => {
          const title = card.dataset.title || "";
          if (!title) return;
          queryEl.value = title;
          window.scrollTo({ top: 0, behavior: "smooth" });
          search();
        });
      });
    }

    async function loadRecommendations(category = state.recCategory) {
      state.recCategory = category;
      document.querySelectorAll(".discover-tab").forEach((btn) => {
        const active = btn.dataset.category === category;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (state.recCache[category]) {
        renderRecommendations(state.recCache[category]);
        return;
      }
      renderDiscoverSkeletons();
      try {
        const body = await api(`/api/recommendations?category=${encodeURIComponent(category)}`);
        if (state.recCategory !== category) return;
        state.recCache[category] = body;
        renderRecommendations(body);
      } catch (_) {
        if (state.recCategory !== category) return;
        renderRecommendations({ heading: "Trending this week", items: [] });
      }
    }

    document.querySelectorAll(".discover-tab").forEach((btn) => {
      btn.addEventListener("click", () => loadRecommendations(btn.dataset.category || "trending"));
    });

    loadWallpapers();
    loadRecommendations("trending");
  </script>

  <div class="hls-modal" id="hlsModal" role="dialog" aria-modal="true" aria-label="Video Stream Player">
    <div class="hls-shell" id="hlsShell">
      <div class="hls-stage" id="hlsStage">
        <video class="hls-video" id="hlsVideo" playsinline crossorigin="anonymous"></video>
        <div class="hls-tap-zone left" id="hlsTapLeft"><span class="hls-tap-badge" id="hlsBadgeLeft">−10s</span></div>
        <div class="hls-tap-zone right" id="hlsTapRight"><span class="hls-tap-badge" id="hlsBadgeRight">+10s</span></div>
        <div class="hls-topbar">
          <div class="hls-title" id="hlsTitle">Stream Player</div>
          <button type="button" class="hls-icon-btn" id="hlsCloseBtn" aria-label="Close player">✕</button>
        </div>
        <div class="hls-banner" id="hlsBanner">
          <p id="hlsBannerMsg">Ready</p>
          <div class="hls-group" style="justify-content:center;">
            <button type="button" class="hls-icon-btn" id="hlsRetryBtn">Retry</button>
            <a class="hls-icon-btn" id="hlsBannerVlc" href="#">Open in VLC</a>
            <a class="hls-icon-btn" id="hlsBannerMx" href="#">Open in MX Player</a>
          </div>
        </div>
        <div class="hls-controls" id="hlsControls">
          <input type="range" class="hls-seek" id="hlsSeek" min="0" max="0" step="0.1" value="0" aria-label="Seek timeline">
          <div class="hls-bar">
            <div class="hls-group">
              <button type="button" class="hls-icon-btn" id="hlsPlayBtn" aria-label="Play or pause">Play</button>
              <button type="button" class="hls-icon-btn" id="hlsBackBtn" aria-label="Rewind 10 seconds">−10s</button>
              <button type="button" class="hls-icon-btn" id="hlsFwdBtn" aria-label="Forward 10 seconds">+10s</button>
              <button type="button" class="hls-icon-btn" id="hlsMuteBtn" aria-label="Mute or unmute">Mute</button>
              <input type="range" class="hls-vol" id="hlsVol" min="0" max="1" step="0.05" value="1" aria-label="Volume">
              <span class="hls-time" id="hlsTime">0:00 / 0:00</span>
            </div>
            <div class="hls-group">
              <select class="hls-select" id="hlsAudioSel" aria-label="Audio track" style="display:none;"></select>
              <select class="hls-select" id="hlsSubSel" aria-label="Subtitle track">
                <option value="-1">Sub: Off</option>
              </select>
              <label class="hls-icon-btn" for="hlsSubFile" title="Upload .srt or .vtt subtitle">CC+</label>
              <input type="file" class="hls-file-input" id="hlsSubFile" accept=".srt,.vtt,text/vtt">
              <select class="hls-select" id="hlsSpeedSel" aria-label="Playback speed">
                <option value="0.5">0.5x</option>
                <option value="0.75">0.75x</option>
                <option value="1" selected>1x</option>
                <option value="1.25">1.25x</option>
                <option value="1.5">1.5x</option>
                <option value="2">2x</option>
              </select>
              <button type="button" class="hls-icon-btn" id="hlsPipBtn" aria-label="Picture in Picture">PiP</button>
              <button type="button" class="hls-icon-btn" id="hlsFsBtn" aria-label="Fullscreen">Full</button>
            </div>
          </div>
        </div>
      </div>
      <div class="hls-fallbacks">
        <span id="hlsModeLabel">Proxied HLS / Direct Stream</span>
        <div class="hls-group">
          <a class="hls-icon-btn" id="hlsVlcLink" href="#">Open in VLC</a>
          <a class="hls-icon-btn" id="hlsMxLink" href="#">Open in MX Player</a>
        </div>
      </div>
    </div>
  </div>

  <script>
    (() => {
      const HLS_JS_CDN = "https://cdn.jsdelivr.net/npm/hls.js@1.6.15/dist/hls.min.js";
      const modal = document.getElementById("hlsModal");
      const shell = document.getElementById("hlsShell");
      const stage = document.getElementById("hlsStage");
      const video = document.getElementById("hlsVideo");
      const titleEl = document.getElementById("hlsTitle");
      const closeBtn = document.getElementById("hlsCloseBtn");
      const playBtn = document.getElementById("hlsPlayBtn");
      const backBtn = document.getElementById("hlsBackBtn");
      const fwdBtn = document.getElementById("hlsFwdBtn");
      const muteBtn = document.getElementById("hlsMuteBtn");
      const volEl = document.getElementById("hlsVol");
      const seekEl = document.getElementById("hlsSeek");
      const timeEl = document.getElementById("hlsTime");
      const audioSel = document.getElementById("hlsAudioSel");
      const subSel = document.getElementById("hlsSubSel");
      const subFile = document.getElementById("hlsSubFile");
      const speedSel = document.getElementById("hlsSpeedSel");
      const pipBtn = document.getElementById("hlsPipBtn");
      const fsBtn = document.getElementById("hlsFsBtn");
      const banner = document.getElementById("hlsBanner");
      const bannerMsg = document.getElementById("hlsBannerMsg");
      const retryBtn = document.getElementById("hlsRetryBtn");
      const vlcLink = document.getElementById("hlsVlcLink");
      const mxLink = document.getElementById("hlsMxLink");
      const bannerVlc = document.getElementById("hlsBannerVlc");
      const bannerMx = document.getElementById("hlsBannerMx");
      const modeLabel = document.getElementById("hlsModeLabel");
      const tapLeft = document.getElementById("hlsTapLeft");
      const tapRight = document.getElementById("hlsTapRight");
      const badgeLeft = document.getElementById("hlsBadgeLeft");
      const badgeRight = document.getElementById("hlsBadgeRight");

      let hlsInstance = null;
      let hlsLoader = null;
      let currentUrl = "";
      let currentTitle = "";
      let currentReferer = "";
      let currentOrigin = "";
      let hideTimer = null;
      let localTrackUrl = "";
      let lastTapLeft = 0;
      let lastTapRight = 0;

      function formatClock(sec) {
        if (!Number.isFinite(sec) || sec < 0) return "0:00";
        const s = Math.floor(sec);
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        const r = s % 60;
        const p = (v) => String(v).padStart(2, "0");
        return h > 0 ? `${h}:${p(m)}:${p(r)}` : `${m}:${p(r)}`;
      }

      function safeHttp(url) {
        try {
          const parsed = new URL(String(url || "").trim());
          if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || parsed.username || parsed.password) return "";
          return parsed.toString();
        } catch (_) { return ""; }
      }

      function isMkv(url, label) {
        return /\.mkv(?:$|[?#\s])/i.test(`${label || ""} ${url || ""}`);
      }

      function buildProxyUrl(url, referer, origin) {
        const safe = safeHttp(url);
        if (!safe) return "";
        const params = new URLSearchParams({ url: safe });
        if (referer && safeHttp(referer)) params.set("referer", safeHttp(referer));
        if (origin && safeHttp(origin)) params.set("origin", safeHttp(origin));
        return `/api/proxy/hls?${params.toString()}`;
      }

      function vlcUri(url) {
        const safe = safeHttp(url);
        return safe ? `vlc://${safe}` : "#";
      }

      function mxUri(url) {
        const safe = safeHttp(url);
        if (!safe) return "#";
        const parsed = new URL(safe);
        const scheme = parsed.protocol.replace(":", "");
        const rest = safe.slice(`${scheme}://`.length);
        return `intent://${rest}#Intent;package=com.mxtech.videoplayer.ad;scheme=${scheme};type=video/*;end`;
      }

      function srtToVtt(text) {
        const clean = String(text || "").replace(/^\uFEFF/, "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
        if (!clean) return "WEBVTT\n";
        if (/^WEBVTT(?:\s|$)/.test(clean)) return `${clean}\n`;
        return `WEBVTT\n\n${clean.replace(/(\d{1,2}:\d{2}:\d{2}),(\d{3})(\s*-->\s*\d{1,2}:\d{2}:\d{2}),(\d{3})/g, "$1.$2$3.$4")}\n`;
      }

      function showBanner(msg) {
        bannerMsg.textContent = msg;
        banner.classList.add("open");
      }
      function hideBanner() { banner.classList.remove("open"); }

      function bumpControls() {
        shell.classList.remove("controls-hidden");
        clearTimeout(hideTimer);
        if (!video.paused) {
          hideTimer = setTimeout(() => shell.classList.add("controls-hidden"), 3000);
        }
      }

      function flashBadge(el) {
        el.classList.add("show");
        setTimeout(() => el.classList.remove("show"), 550);
      }

      function updateTrackSelectors() {
        if (hlsInstance && Array.isArray(hlsInstance.audioTracks) && hlsInstance.audioTracks.length) {
          audioSel.style.display = "";
          audioSel.innerHTML = hlsInstance.audioTracks.map((t, i) =>
            `<option value="${i}" ${i === hlsInstance.audioTrack ? "selected" : ""}>${escapeHtml(t.name || t.lang || `Audio ${i + 1}`)}</option>`
          ).join("");
        } else {
          audioSel.style.display = "none";
        }
        const opts = ['<option value="-1">Sub: Off</option>'];
        if (hlsInstance && Array.isArray(hlsInstance.subtitleTracks)) {
          hlsInstance.subtitleTracks.forEach((t, i) => {
            opts.push(`<option value="${i}" ${i === hlsInstance.subtitleTrack ? "selected" : ""}>${escapeHtml(t.name || t.lang || `Sub ${i + 1}`)}</option>`);
          });
        }
        if (localTrackUrl) opts.push('<option value="local" selected>Local Subtitle</option>');
        subSel.innerHTML = opts.join("");
      }

      function loadHlsJs() {
        if (window.Hls) return Promise.resolve(window.Hls);
        if (hlsLoader) return hlsLoader;
        hlsLoader = new Promise((resolve, reject) => {
          const s = document.createElement("script");
          s.src = HLS_JS_CDN;
          s.async = true;
          s.onload = () => window.Hls ? resolve(window.Hls) : reject(new Error("hls.js failed to load"));
          s.onerror = () => { hlsLoader = null; reject(new Error("Could not load hls.js")); };
          document.head.appendChild(s);
        });
        return hlsLoader;
      }

      function cleanupMedia() {
        clearTimeout(hideTimer);
        if (hlsInstance) { hlsInstance.destroy(); hlsInstance = null; }
        video.pause();
        video.removeAttribute("src");
        video.querySelectorAll("track[data-local-sub]").forEach((t) => t.remove());
        if (localTrackUrl) { URL.revokeObjectURL(localTrackUrl); localTrackUrl = ""; }
        video.load();
        hideBanner();
        updateTrackSelectors();
      }

      async function startPlayback(url, title, referer, origin) {
        cleanupMedia();
        currentUrl = url;
        currentTitle = title || "Stream Player";
        currentReferer = referer || "";
        currentOrigin = origin || "";
        titleEl.textContent = currentTitle;
        const vUrl = vlcUri(url);
        const mUrl = mxUri(url);
        vlcLink.href = bannerVlc.href = vUrl;
        mxLink.href = bannerMx.href = mUrl;

        const safe = safeHttp(url);
        if (!safe) {
          showBanner("Invalid stream URL.");
          return;
        }
        if (isMkv(safe, title)) {
          modeLabel.textContent = "Direct MKV — best in VLC / MX Player";
          video.src = safe;
          showBanner("MKV files often need VLC or MX Player for full audio/codec support.");
          video.play().catch(() => {});
          return;
        }

        const proxied = buildProxyUrl(safe, currentReferer, currentOrigin);
        modeLabel.textContent = "HLS Proxy Stream";
        try {
          const HlsLib = await loadHlsJs();
          if (HlsLib.isSupported()) {
            hlsInstance = new HlsLib({ enableWorker: true, lowLatencyMode: false });
            hlsInstance.loadSource(proxied);
            hlsInstance.attachMedia(video);
            hlsInstance.on(HlsLib.Events.MANIFEST_PARSED, () => {
              hideBanner();
              updateTrackSelectors();
              video.play().catch(() => {});
            });
            hlsInstance.on(HlsLib.Events.AUDIO_TRACKS_UPDATED, updateTrackSelectors);
            hlsInstance.on(HlsLib.Events.SUBTITLE_TRACKS_UPDATED, updateTrackSelectors);
            hlsInstance.on(HlsLib.Events.ERROR, (_, data) => {
              if (!data || !data.fatal) return;
              showBanner("Stream playback failed. Try Retry, VLC, or MX Player.");
            });
            return;
          }
        } catch (_) {}

        if (video.canPlayType("application/vnd.apple.mpegurl")) {
          video.src = proxied;
          video.play().catch(() => showBanner("Tap Play or open in VLC / MX Player."));
        } else {
          video.src = safe;
          video.play().catch(() => showBanner("Browser could not play this stream. Use VLC or MX Player."));
        }
      }

      window.openStreamPlayer = (url, title = "Stream Player", referer = "", origin = "") => {
        modal.classList.add("open");
        shell.classList.remove("controls-hidden");
        startPlayback(url, title, referer, origin);
      };

      function closePlayer() {
        modal.classList.remove("open");
        cleanupMedia();
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      }

      closeBtn.addEventListener("click", closePlayer);
      modal.addEventListener("click", (e) => { if (e.target === modal) closePlayer(); });
      retryBtn.addEventListener("click", () => startPlayback(currentUrl, currentTitle, currentReferer, currentOrigin));
      playBtn.addEventListener("click", () => video.paused ? video.play().catch(() => {}) : video.pause());
      backBtn.addEventListener("click", () => { video.currentTime = Math.max(0, video.currentTime - 10); bumpControls(); });
      fwdBtn.addEventListener("click", () => { video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 10); bumpControls(); });
      muteBtn.addEventListener("click", () => { video.muted = !video.muted; muteBtn.textContent = video.muted ? "Unmute" : "Mute"; });
      volEl.addEventListener("input", () => { video.volume = Number(volEl.value); video.muted = video.volume === 0; muteBtn.textContent = video.muted ? "Unmute" : "Mute"; });
      seekEl.addEventListener("input", () => { video.currentTime = Number(seekEl.value); });
      speedSel.addEventListener("change", () => { video.playbackRate = Number(speedSel.value) || 1; });
      audioSel.addEventListener("change", () => { if (hlsInstance) hlsInstance.audioTrack = Number(audioSel.value); });
      subSel.addEventListener("change", () => {
        const val = subSel.value;
        const tracks = [...video.textTracks];
        if (val === "local") {
          if (hlsInstance) hlsInstance.subtitleTrack = -1;
          tracks.forEach((t) => { t.mode = t.label === "Local Subtitle" ? "showing" : "disabled"; });
        } else {
          if (hlsInstance) hlsInstance.subtitleTrack = Number(val);
          tracks.forEach((t) => { if (t.label === "Local Subtitle") t.mode = "disabled"; });
        }
      });
      subFile.addEventListener("change", async () => {
        const file = subFile.files?.[0];
        if (!file) return;
        const text = await file.text();
        const vtt = /\.srt$/i.test(file.name) ? srtToVtt(text) : text;
        video.querySelectorAll("track[data-local-sub]").forEach((t) => t.remove());
        if (localTrackUrl) URL.revokeObjectURL(localTrackUrl);
        localTrackUrl = URL.createObjectURL(new Blob([vtt], { type: "text/vtt" }));
        const track = document.createElement("track");
        track.kind = "subtitles";
        track.label = "Local Subtitle";
        track.src = localTrackUrl;
        track.default = true;
        track.dataset.localSub = "1";
        video.appendChild(track);
        if (hlsInstance) hlsInstance.subtitleTrack = -1;
        updateTrackSelectors();
        subFile.value = "";
      });
      pipBtn.addEventListener("click", async () => {
        if (!document.pictureInPictureEnabled) return;
        try {
          if (document.pictureInPictureElement) await document.exitPictureInPicture();
          else await video.requestPictureInPicture();
        } catch (_) {}
      });
      fsBtn.addEventListener("click", () => {
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        else shell.requestFullscreen?.().catch(() => {});
      });

      tapLeft.addEventListener("touchend", () => {
        const now = Date.now();
        if (now - lastTapLeft < 320) { video.currentTime = Math.max(0, video.currentTime - 10); flashBadge(badgeLeft); }
        lastTapLeft = now;
        bumpControls();
      });
      tapRight.addEventListener("touchend", () => {
        const now = Date.now();
        if (now - lastTapRight < 320) { video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 10); flashBadge(badgeRight); }
        lastTapRight = now;
        bumpControls();
      });

      stage.addEventListener("mousemove", bumpControls);
      stage.addEventListener("click", (e) => {
        if (e.target === video) video.paused ? video.play().catch(() => {}) : video.pause();
        bumpControls();
      });
      video.addEventListener("play", () => { playBtn.textContent = "Pause"; bumpControls(); });
      video.addEventListener("pause", () => { playBtn.textContent = "Play"; clearTimeout(hideTimer); shell.classList.remove("controls-hidden"); });
      video.addEventListener("timeupdate", () => {
        if (Number.isFinite(video.duration) && video.duration > 0) {
          seekEl.max = String(video.duration);
          seekEl.value = String(video.currentTime);
        }
        timeEl.textContent = `${formatClock(video.currentTime)} / ${formatClock(video.duration)}`;
      });

      document.addEventListener("keydown", (e) => {
        if (!modal.classList.contains("open")) return;
        const tag = (e.target?.tagName || "").toLowerCase();
        if (tag === "input" || tag === "select" || tag === "textarea") return;
        if (e.key === "Escape") { closePlayer(); return; }
        if (e.key === " ") { e.preventDefault(); video.paused ? video.play().catch(() => {}) : video.pause(); }
        else if (e.key === "ArrowLeft") { video.currentTime = Math.max(0, video.currentTime - 10); flashBadge(badgeLeft); }
        else if (e.key === "ArrowRight") { video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 10); flashBadge(badgeRight); }
        else if (e.key === "ArrowUp") { e.preventDefault(); video.volume = Math.min(1, video.volume + 0.1); volEl.value = String(video.volume); }
        else if (e.key === "ArrowDown") { e.preventDefault(); video.volume = Math.max(0, video.volume - 0.1); volEl.value = String(video.volume); }
        else if (e.key.toLowerCase() === "m") { video.muted = !video.muted; muteBtn.textContent = video.muted ? "Unmute" : "Mute"; }
        else if (e.key.toLowerCase() === "f") { document.fullscreenElement ? document.exitFullscreen().catch(() => {}) : shell.requestFullscreen?.().catch(() => {}); }
        bumpControls();
      });
    })();
  </script>
</body>
</html>
"""


def human_size(content_length: str) -> str:
    try:
        size = int(content_length)
    except (TypeError, ValueError):
        return "size unknown"
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(size)
    unit_index = 0
    while value >= 1024 and unit_index < len(units) - 1:
        value /= 1024
        unit_index += 1
    if unit_index == 0:
        return f"{int(value)} {units[unit_index]}"
    return f"{value:.2f} {units[unit_index]}"


ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
MEDIA_FILENAME_RE = re.compile(r"[^/?#]+\.(?:mkv|mp4|webm|avi|m4v|mov|ts|zip|rar|7z)(?:$|[?#])", re.IGNORECASE)


def delivery_filename(value: str) -> str:
    """Extract a readable final filename; opaque delivery paths stay hidden."""
    text = str(value or "").strip()
    match = MEDIA_FILENAME_RE.search(text)
    return match.group(0).split("?", 1)[0].split("#", 1)[0] if match else ""


def series_metadata_text(*values: str) -> str:
    """Return text safe for season/episode matching, stripping URL host/query noise.

    CDN subdomains and short mirror paths like ``s3.cdn.example`` or ``/s1/``
    must never turn a movie download into a TV season chip. Real media/archive
    filenames inside a URL are preserved, as are explicit ``season N`` or
    ``episode N`` words in a path.
    """
    parts: list[str] = []
    for raw in values:
        value = str(raw or "").strip()
        if not value:
            continue
        parsed = urlparse(value)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            filename = delivery_filename(value)
            if filename:
                parts.append(filename)
                continue
            path_text = unquote(parsed.path or "")
            parts.extend(
                re.findall(
                    r"\b(?:season|episode)[\s._-]*0*\d{1,3}\b|\bs0*\d{1,2}[-_. ]*e0*\d{1,3}\b",
                    path_text,
                    re.IGNORECASE,
                )
            )
            continue
        parts.append(value)
    return " ".join(parts)


def delivery_kind_metadata(*values: str) -> dict[str, str]:
    """Use the same episode/archive labels for every source response shape."""
    text = series_metadata_text(*values)
    combined_match = re.search(r"\bs0*(\d{1,2})[-_. ]*e0*(\d{1,3})\b", text, re.IGNORECASE)
    season_match = re.search(
        r"\bseason[\s._-]*0*(\d{1,2})\b|\bs0*(\d{1,2})\b",
        text,
        re.IGNORECASE,
    )
    episode_match = re.search(
        r"\b(?:episode|ep)[\s._-]*0*(\d{1,3})\b|\be0*(\d{1,3})\b",
        text,
        re.IGNORECASE,
    )
    # Parse each field independently: appending an opaque URL after a filename
    # would otherwise prevent the end-of-filename extension match.
    filename = next((delivery_filename(str(value or "")) for value in values if delivery_filename(str(value or ""))), "")
    lower = text.lower()
    season_number = (
        combined_match.group(1)
        if combined_match
        else ((season_match.group(1) or season_match.group(2)) if season_match else "")
    )
    episode_number = (
        combined_match.group(2)
        if combined_match
        else ((episode_match.group(1) or episode_match.group(2)) if episode_match else "")
    )
    season = f"Season {int(season_number)}" if season_number else ""
    is_zip = is_season_zip_text(text, filename, has_season=bool(season))
    if is_zip:
        return {"season": season, "kind": "Season Zip" if season else "Archive"}
    if episode_number:
        return {"season": season, "kind": f"Episode {int(episode_number):02d}"}
    return {"season": season, "kind": "Video file"}


def is_season_zip_text(text: str, filename: str = "", has_season: bool = False) -> bool:
    """Detect whole-season ZIP/pack labels and episode ranges like E01-E08."""
    lower = (text or "").lower()
    if filename and filename.lower().endswith(ARCHIVE_EXTENSIONS):
        return True
    if re.search(
        r"\b(?:season\s*(?:zip|pack|batch)|complete\s+(?:season|pack)|full\s+season|all\s+episodes?|batch|zip\s*(?:pack|file)?)\b",
        lower,
    ):
        return True
    if has_season and re.search(r"\b(?:zip|pack)\b", lower):
        return True
    if re.search(
        r"\b(?:e|ep|episode)\s*0*\d{1,3}\s*[-–—]+\s*(?:e|ep|episode)?\s*0*\d{1,3}\b",
        lower,
    ):
        return True
    return False


def safe_stream_header_url(raw: str) -> str:
    cleaned = str(raw or "").replace("\r", "").replace("\n", "").strip()
    if not cleaned or len(cleaned) > 2048:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return cleaned


def origin_for_url(raw: str) -> str:
    safe = safe_stream_header_url(raw)
    if not safe:
        return ""
    parsed = urlparse(safe)
    return f"{parsed.scheme}://{parsed.netloc}"


def enrich_delivery_link(item: dict[str, Any]) -> dict[str, Any]:
    """Make delivery cards consistent regardless of which source resolved them."""
    result = dict(item)
    filename = delivery_filename(str(result.get("filename") or "")) or delivery_filename(str(result.get("url") or ""))
    metadata_fields = tuple(str(result.get(key) or "") for key in ("filename", "variant", "page_url", "url"))
    inferred = delivery_kind_metadata(*metadata_fields)
    result["filename"] = filename
    result["season"] = str(result.get("season") or inferred["season"])
    existing_kind = str(result.get("kind") or "").strip()
    if not existing_kind or (existing_kind == "File" and inferred["kind"] not in {"", "Video file"}):
        result["kind"] = inferred["kind"]
    else:
        result["kind"] = existing_kind
    size = str(result.get("size") or "").strip()
    if size.lower() in {"", "verified", "unknown", "size unknown"}:
        header_size = human_size(str(result.get("content_length") or ""))
        result["size"] = header_size if header_size != "size unknown" else "Size unavailable"
    referer = (
        safe_stream_header_url(str(result.get("referer") or ""))
        or safe_stream_header_url(str(result.get("page_url") or ""))
        or safe_stream_header_url(str(result.get("listing") or ""))
    )
    origin = origin_for_url(str(result.get("origin") or "")) or origin_for_url(referer)
    if referer:
        result["referer"] = referer
    if origin:
        result["origin"] = origin
    return result


def sanitize_captured_manifests(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        raw_url = safe_stream_header_url(str(entry.get("url") or ""))
        status = entry.get("status")
        if not raw_url or not isinstance(status, int) or isinstance(status, bool) or not 200 <= status <= 299:
            continue
        if raw_url in seen:
            continue
        content_type = str(entry.get("contentType") or "application/octet-stream").replace("\r", "").replace("\n", "").strip()
        if not content_type:
            content_type = "application/octet-stream"
        captured_at = str(entry.get("capturedAt") or "").strip()
        if not captured_at:
            continue
        raw_headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
        headers: dict[str, str] = {}
        ref = safe_stream_header_url(str(raw_headers.get("referer") or ""))
        orig = origin_for_url(str(raw_headers.get("origin") or ""))
        ua = str(raw_headers.get("userAgent") or "").replace("\r", "").replace("\n", "").strip()
        if ref:
            headers["referer"] = ref
        if orig:
            headers["origin"] = orig
        if ua and len(ua) <= 2048:
            headers["userAgent"] = ua
        seen.add(raw_url)
        out.append({
            "url": raw_url,
            "status": status,
            "contentType": content_type,
            "headers": headers,
            "capturedAt": captured_at,
        })
    return out


def clean_movie_title_for_tmdb(title: str) -> tuple[str, str, bool]:
    cleaned = html.unescape(re.sub(r"<[^>]+>", " ", title or ""))
    is_series = bool(
        re.search(r"\b(season|episode|web\s*series|series|s\d{1,2}|e\d{1,2})\b", cleaned, flags=re.IGNORECASE)
    )
    cleaned = re.sub(r"\b(download|watch|movie|full)\b", " ", cleaned, flags=re.IGNORECASE)
    year = ""
    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", cleaned)
    if year_match:
        year = year_match.group(1)
    cleaned = re.sub(r"\[[^\]]+\]", " ", cleaned)
    cleaned = re.sub(r"\{[^}]*\}", " ", cleaned)
    cleaned = re.sub(r"\((?!\s*(?:19\d{2}|20\d{2})\s*\))[^)]*\)", " ", cleaned)
    cleaned = re.sub(r"\b(?:season|series)\s*\d+(?:\s*[-–]\s*\d+)?\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bs\d{1,2}(?:\s*[-–]\s*s?\d{1,2})?\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:episode|ep)\s*\d+(?:\s*[-–]\s*\d+)?\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\be\d{1,2}(?:\s*[-–]\s*e?\d{1,2})?\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.split(
        r"\b(?:480p|720p|1080p|2160p|4k|dual\s+audio|multi\s+audio|hindi\s+dubbed|web\s+series)\b",
        cleaned,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    cleaned = re.sub(r"\b(19\d{2}|20\d{2})\b", " ", cleaned)
    cleaned = re.sub(
        r"\b(480p|720p|1080p|2160p|4k|uhd|hd|imax|extended|directors?|theatrical|uncut|cut|hdrip|webrip|web-dl|bluray|brrip|dvdrip|x264|x265|hevc|10bit|esub|esubs|msubs|hsubs|subtitles|subbed|dubbed|anime|donghua|complete|hindi|english|dual|audio|org|multi|season|series|amazon|prime|netflix|hotstar|disney|zee5|sonyliv|jio|cinema|mx|player|bollywood|tollywood|kollywood|south)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[^A-Za-z0-9]+", " ", cleaned).strip()
    return cleaned, year, is_series


def normalized_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", html.unescape(value or "").lower()).strip()


def result_year(result: dict[str, Any]) -> str:
    value = str(result.get("release_date") or result.get("first_air_date") or "")
    match = re.match(r"(\d{4})", value)
    return match.group(1) if match else ""


def _tmdb_best_name_score(result: dict[str, Any], query: str) -> float:
    query_norm = normalized_title(query)
    names = [
        normalized_title(str(result.get(key) or ""))
        for key in ("title", "name", "original_title", "original_name")
    ]
    names = [name for name in names if name]
    if not query_norm or not names:
        return -1.0

    query_tokens = set(query_norm.split())
    best_name_score = 0.0
    for name in names:
        name_tokens = set(name.split())
        overlap = len(query_tokens & name_tokens) / max(1, len(query_tokens | name_tokens))
        if name == query_norm:
            best_name_score = max(best_name_score, 100.0)
        elif (query_norm in name or name in query_norm) and overlap >= 0.5:
            best_name_score = max(best_name_score, 78.0)
        else:
            best_name_score = max(best_name_score, overlap * 70.0)
    return best_name_score


def tmdb_result_score(result: dict[str, Any], query: str, year: str, prefer_tv: bool) -> float:
    poster_path = str(result.get("poster_path") or "")
    if not poster_path.startswith("/"):
        return -1

    best_name_score = _tmdb_best_name_score(result, query)
    if best_name_score < 0:
        return -1

    media_type = str(result.get("media_type") or "")
    if not media_type:
        media_type = "tv" if result.get("name") or result.get("first_air_date") else "movie"
    media_score = 18 if (prefer_tv and media_type == "tv") or (not prefer_tv and media_type == "movie") else -25
    year_score = 0
    if year:
        candidate_year = result_year(result)
        if candidate_year == year:
            year_score = 16
        elif candidate_year:
            year_score = -6
    popularity = min(float(result.get("popularity") or 0), 120) / 12
    return best_name_score + media_score + year_score + popularity


def tmdb_poster_url(title: str, timeout: float = 4.0, prefer_tv: bool | None = None) -> str:
    if not TMDB_API_KEY:
        return ""
    query, year, detected_series = clean_movie_title_for_tmdb(title)
    if not query:
        return ""
    is_series = detected_series if prefer_tv is None else bool(prefer_tv)
    expected_media = "tv" if is_series else "movie"
    cache_key = f"{query.lower()}|{year}|{expected_media}"
    cached = TMDB_POSTER_CACHE.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < TMDB_CACHE_SECONDS:
        return cached[1]

    base_params = f"api_key={quote_plus(TMDB_API_KEY)}&query={quote_plus(query)}&include_adult=false"
    # Strictly query the matching TMDB endpoint so a TV show (e.g. an anime
    # sharing a word with a blockbuster) never steals a movie poster and vice versa.
    if is_series:
        tv_params = base_params + (f"&first_air_date_year={quote_plus(year)}" if year else "")
        search_url = f"https://api.themoviedb.org/3/search/tv?{tv_params}"
    else:
        movie_params = base_params + (f"&year={quote_plus(year)}" if year else "")
        search_url = f"https://api.themoviedb.org/3/search/movie?{movie_params}"

    poster = ""
    try:
        request = Request(
            search_url,
            headers={"accept": "application/json", "user-agent": "EvidenceLinkHelper/1.0"},
        )
        with urlopen(request, timeout=timeout) as handle:
            payload = json.loads(handle.read(750_000).decode("utf-8", errors="replace"))
        results: list[dict[str, Any]] = []
        for result in payload.get("results") or []:
            if result.get("media_type") == "person":
                continue
            item = dict(result)
            item["media_type"] = expected_media
            results.append(item)
        best = max(results, key=lambda item: tmdb_result_score(item, query, year, is_series), default={})
        if (
            best
            and _tmdb_best_name_score(best, query) >= 45
            and tmdb_result_score(best, query, year, is_series) >= 55
        ):
            poster = f"{TMDB_IMAGE_BASE}{best['poster_path']}"
    except Exception as exc:
        safe_log_warning("TMDB poster lookup failed", exc)
    TMDB_POSTER_CACHE[cache_key] = (now, poster)
    return poster


def title_matches_search_query(title: str, search_query: str) -> bool:
    """Return true only when the search query represents most of the clean title.

    This prevents both partial-word mismatches (``Ikka`` vs ``Nikka``) and
    short-query hijacking (searching ``King`` must never apply King's movie
    poster to ``The Daily Life of the Immortal King``).
    """
    query_tokens = set(normalized_title(search_query).split())
    cleaned_title, _, _ = clean_movie_title_for_tmdb(title)
    title_tokens = set(normalized_title(cleaned_title or title).split())
    if not query_tokens or not (query_tokens <= title_tokens):
        return False
    return (len(query_tokens) / max(1, len(title_tokens))) >= 0.5


def tmdb_poster_for_candidate(title: str, search_query: str = "") -> str:
    """Prefer the release-title lookup, then safely retry the exact query.

    Source titles commonly append distributor/language words that are not part
    of the TMDB title.  The fallback is restricted to candidates whose cleaned
    title closely matches the query and keeps the candidate's own TV/movie type.
    """
    _, _, is_series = clean_movie_title_for_tmdb(title)
    poster = tmdb_poster_url(title)
    if poster or not title_matches_search_query(title, search_query):
        return poster
    return tmdb_poster_url(search_query, prefer_tv=is_series)


def tmdb_backdrop_urls(timeout: float = 4.0) -> list[str]:
    global TMDB_BACKDROP_CACHE
    if not TMDB_API_KEY:
        return []
    now = time.time()
    cached_at, cached_images = TMDB_BACKDROP_CACHE
    if cached_images and now - cached_at < TMDB_CACHE_SECONDS:
        return cached_images

    urls = [
        f"https://api.themoviedb.org/3/trending/movie/day?api_key={quote_plus(TMDB_API_KEY)}",
        f"https://api.themoviedb.org/3/movie/now_playing?api_key={quote_plus(TMDB_API_KEY)}&region=IN",
    ]
    images: list[str] = []
    seen: set[str] = set()
    try:
        for url in urls:
            request = Request(
                url,
                headers={"accept": "application/json", "user-agent": "EvidenceLinkHelper/1.0"},
            )
            with urlopen(request, timeout=timeout) as handle:
                payload = json.loads(handle.read(750_000).decode("utf-8", errors="replace"))
            for result in payload.get("results") or []:
                path = str(result.get("backdrop_path") or "")
                if not path.startswith("/") or path in seen:
                    continue
                seen.add(path)
                images.append(f"{TMDB_BACKDROP_BASE}{path}")
                if len(images) >= 10:
                    break
            if len(images) >= 10:
                break
    except Exception as exc:
        safe_log_warning("TMDB backdrop lookup failed", exc)
    TMDB_BACKDROP_CACHE = (now, images)
    return images


def tmdb_recommendations(category: str = "trending", timeout: float = 5.0) -> dict[str, Any]:
    """Return allowlisted TMDB discovery cards for the idle Search home page."""
    key = category if category in RECOMMENDATION_CATEGORIES else "trending"
    heading, endpoint, fixed_media = RECOMMENDATION_CATEGORIES[key]
    if not TMDB_API_KEY:
        return {"category": key, "heading": heading, "items": []}

    now = time.time()
    cached = TMDB_RECOMMENDATIONS_CACHE.get(key)
    if cached and now - cached[0] < RECOMMENDATION_CACHE_SECONDS:
        return cached[1]

    url = f"https://api.themoviedb.org/3{endpoint}?api_key={quote_plus(TMDB_API_KEY)}&include_adult=false&page=1"
    items: list[dict[str, Any]] = []
    try:
        request = Request(
            url,
            headers={"accept": "application/json", "user-agent": "EvidenceLinkHelper/1.0"},
        )
        with urlopen(request, timeout=timeout) as handle:
            payload = json.loads(handle.read(750_000).decode("utf-8", errors="replace"))
        for result in payload.get("results") or []:
            media_type = fixed_media or str(result.get("media_type") or "")
            if media_type not in {"movie", "tv"}:
                continue
            poster_path = str(result.get("poster_path") or "").strip()
            if not poster_path.startswith("/"):
                continue
            title = str(result.get("title") or result.get("name") or "").strip()
            if not title:
                continue
            rating_val = result.get("vote_average")
            rating = f"{float(rating_val):.1f}" if isinstance(rating_val, (int, float)) and rating_val > 0 else ""
            items.append({
                "id": int(result.get("id") or 0),
                "title": title,
                "mediaType": media_type,
                "year": result_year(result),
                "language": str(result.get("original_language") or "").upper(),
                "rating": rating,
                "posterUrl": f"{APP_BASE_PATH}/api/tmdb-image?path=w342/{poster_path.lstrip('/')}",
            })
            if len(items) >= 18:
                break
    except Exception as exc:
        safe_log_warning("TMDB recommendations lookup failed", exc)
    data = {"category": key, "heading": heading, "items": items}
    if items:
        TMDB_RECOMMENDATIONS_CACHE[key] = (now, data)
    return data


def language_label(title: str) -> str:
    text = html.unescape(title or "")
    languages = [
        name for name, pattern in (
            ("Hindi", r"\bhindi\b"),
            ("English", r"\benglish\b"),
            ("Tamil", r"\btamil\b"),
            ("Telugu", r"\btelugu\b"),
            ("Malayalam", r"\bmalayalam\b"),
            ("Kannada", r"\bkannada\b"),
            ("Punjabi", r"\bpunjabi\b"),
            ("Bengali", r"\bbengali\b"),
            ("Marathi", r"\bmarathi\b"),
        )
        if re.search(pattern, text, flags=re.IGNORECASE)
    ]
    if re.search(r"\bmulti[\s-]*audio\b", text, flags=re.IGNORECASE):
        return "-".join(languages) if languages else "Multi Audio"
    if re.search(r"\bdual[\s-]*audio\b|\bdualaudio\b", text, flags=re.IGNORECASE):
        return "-".join(languages) if languages else "Hindi-English"
    return "-".join(languages) if languages else "Language unknown"


def media_identity(title: str) -> tuple[str, str]:
    cleaned, year, _ = clean_movie_title_for_tmdb(title)
    if not year:
        year_match = re.search(r"\b(19\d{2}|20\d{2})\b", title or "")
        year = year_match.group(1) if year_match else ""
    return normalized_title(cleaned), year


def media_key(title: str, year: str = "") -> str:
    title_norm = normalized_title(title)
    return f"{title_norm}|{year}" if year else title_norm


def jellyfin_api_key_from_db(db_path: str = DEFAULT_JELLYFIN_API_KEY_DB) -> str:
    try:
        with sqlite3.connect(db_path) as connection:
            row = connection.execute(
                "SELECT AccessToken FROM ApiKeys WHERE AccessToken IS NOT NULL AND length(AccessToken) > 10 LIMIT 1"
            ).fetchone()
    except (OSError, sqlite3.Error):
        return ""
    return str(row[0]).strip() if row else ""


def _config_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    return [str(item).strip() for item in (value or []) if str(item).strip()]


def apply_persisted_configuration() -> None:
    """Load Admin Setup values into the running process without a restart."""
    global TMDB_API_KEY, JELLYFIN_URL, JELLYFIN_API_KEY, JELLYFIN_LIBRARY_IDS, MEDIA_LIBRARY_PATHS
    if LIBRARY is None:
        return
    settings = LIBRARY.settings()
    # Existing environment-based deployments are migrated as defaults on their
    # first boot; later Admin Setup saves take precedence.
    if not settings:
        settings = {
            "jellyfin_url": JELLYFIN_URL,
            "jellyfin_api_key": JELLYFIN_API_KEY,
            "tmdb_api_key": TMDB_API_KEY,
            "movie_paths": _config_list(os.environ.get("MOVIES_PATHS", "")),
            "tv_paths": _config_list(os.environ.get("TV_SHOWS_PATHS", "")),
            "min_file_size_mb": os.environ.get("LIBRARY_MIN_FILE_SIZE_MB", "30"),
            "auto_sync_minutes": 0,
            "jellyfin_library_ids": [],
            "path_mappings": [],
        }
        LIBRARY.update_settings(settings)
    TMDB_API_KEY = str(settings.get("tmdb_api_key") or TMDB_API_KEY).strip()
    LIBRARY.tmdb_key = TMDB_API_KEY
    JELLYFIN_URL = str(settings.get("jellyfin_url") or JELLYFIN_URL).strip().rstrip("/")
    JELLYFIN_API_KEY = str(settings.get("jellyfin_api_key") or JELLYFIN_API_KEY).strip()
    JELLYFIN_LIBRARY_IDS = set(_config_list(settings.get("jellyfin_library_ids")))
    movie_paths = _config_list(settings.get("movie_paths"))
    tv_paths = _config_list(settings.get("tv_paths"))
    if movie_paths:
        os.environ["MOVIES_PATHS"] = ",".join(movie_paths)
    if tv_paths:
        os.environ["TV_SHOWS_PATHS"] = ",".join(tv_paths)
    MEDIA_LIBRARY_PATHS = [str(Path(path).expanduser()) for path in [*movie_paths, *tv_paths] if Path(path).expanduser().exists()]
    if settings.get("min_file_size_mb") not in (None, ""):
        os.environ["LIBRARY_MIN_FILE_SIZE_MB"] = str(settings["min_file_size_mb"])
    # The legacy finder only understands its original compatible layout.  Do
    # not send generic selector-configured sources through it.
    sources = [source["base_url"] for source in LIBRARY.list_sources() if source["enabled"] and source.get("parser_type") == "compatible-search"]
    if not sources:
        for url in _config_list(os.environ.get("BOLLYFLIX_SITES", "")) or ["https://new.bollyflix.ng"]:
            try:
                LIBRARY.save_source({"name": urlparse(url).netloc or url, "base_url": url, "enabled": True})
            except ValueError:
                pass
        sources = [source["base_url"] for source in LIBRARY.list_sources() if source["enabled"]]
    if sources:
        os.environ["BOLLYFLIX_SITES"] = ",".join(sources)


def migrate_verified_onboarding_adapters() -> int:
    """Enable internal workflow fallback for already verified Sources entries."""
    migrated = 0
    for adapter in ADAPTERS.list():
        if enable_workflow_fallback_for_verified_onboarding(adapter):
            ADAPTERS.replace(adapter)
            migrated += 1
    if migrated:
        print(f"Enabled workflow fallback for {migrated} verified onboarding adapter(s)")
    ENABLED_ADAPTERS[:] = ADAPTERS.list()
    return migrated


def public_setup_configuration() -> dict[str, Any]:
    if LIBRARY is None:
        return {}
    settings = LIBRARY.settings()
    return {
        "jellyfinUrl": settings.get("jellyfin_url") or JELLYFIN_URL,
        "jellyfinApiKeyConfigured": bool(settings.get("jellyfin_api_key") or JELLYFIN_API_KEY),
        "tmdbApiKeyConfigured": bool(settings.get("tmdb_api_key") or TMDB_API_KEY),
        "moviePaths": _config_list(settings.get("movie_paths") or os.environ.get("MOVIES_PATHS", "")),
        "tvPaths": _config_list(settings.get("tv_paths") or os.environ.get("TV_SHOWS_PATHS", "")),
        "jellyfinLibraryIds": _config_list(settings.get("jellyfin_library_ids")),
        "pathMappings": settings.get("path_mappings") or [],
        "minFileSizeMb": settings.get("min_file_size_mb") or os.environ.get("LIBRARY_MIN_FILE_SIZE_MB", "30"),
        "autoSyncMinutes": settings.get("auto_sync_minutes") or 0,
        "adminPasswordConfigured": bool(settings.get("admin_password_hash")),
        "sources": LIBRARY.list_sources(),
    }


def media_browser_roots() -> list[Path]:
    """Return canonical, mounted roots that an administrator may browse.

    This deliberately is not a container file browser.  Docker mounts are
    supplied by deployment configuration; the UI may only descend from the
    explicit MEDIA_BROWSER_ROOTS list (or the established Cloud media mount).
    """
    configured = _config_list(os.environ.get("MEDIA_BROWSER_ROOTS", ""))
    if not configured and Path("/home/ubuntu/Cloud").is_dir():
        configured = ["/home/ubuntu/Cloud"]
    roots: list[Path] = []
    for raw in configured:
        try:
            root = Path(raw).resolve(strict=True)
        except OSError:
            continue
        if root.is_dir() and root not in roots:
            roots.append(root)
    return roots


def resolve_media_browser_path(value: str | None) -> Path:
    """Resolve one allowed directory without permitting traversal or escapes."""
    raw = unquote(str(value or "").strip())
    if not raw or "%" in raw or any(part == ".." for part in Path(raw).parts):
        raise ValueError("Invalid folder path")
    roots = media_browser_roots()
    if not roots:
        raise ValueError("No mounted media folders are available. Add a Docker volume mount first.")
    try:
        path = Path(raw).resolve(strict=True)
    except OSError:
        raise ValueError("Folder is unavailable") from None
    if not path.is_dir() or not any(path == root or root in path.parents for root in roots):
        raise ValueError("Folder is outside configured mounted media roots")
    return path


def media_browser_listing(value: str | None = None) -> dict[str, Any]:
    roots = media_browser_roots()
    if not roots:
        return {"roots": [], "path": "", "breadcrumbs": [], "directories": [], "empty": True}
    path = resolve_media_browser_path(value or str(roots[0]))
    directories = []
    try:
        for child in sorted(path.iterdir(), key=lambda item: item.name.casefold()):
            # resolve() makes symlink escapes fail the same containment check.
            try:
                resolved = child.resolve(strict=True)
            except OSError:
                continue
            if child.is_dir() and any(resolved == root or root in resolved.parents for root in roots):
                directories.append({"name": child.name, "path": str(resolved)})
    except OSError as exc:
        raise ValueError("Folder is not readable") from exc
    root = next(root for root in roots if path == root or root in path.parents)
    # Reconstruct a predictable clickable path rather than exposing arbitrary
    # filesystem parents.
    breadcrumbs = [{"name": root.name or str(root), "path": str(root)}]
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        breadcrumbs.append({"name": part, "path": str(current)})
    parent = str(path.parent) if path != root else ""
    return {"roots": [str(item) for item in roots], "path": str(path), "parent": parent, "breadcrumbs": breadcrumbs, "directories": directories, "empty": False}


def configured_media_roots() -> list[dict[str, Any]]:
    setup = public_setup_configuration()
    rows: list[dict[str, Any]] = []
    for media_type, paths in (("movie", setup.get("moviePaths") or []), ("tv", setup.get("tvPaths") or [])):
        for raw in paths:
            path = Path(str(raw)).expanduser()
            rows.append({"path": str(path), "mediaType": media_type, "exists": path.is_dir(), "readable": path.is_dir() and os.access(path, os.R_OK)})
    return rows


def add_media_index_entry(index: dict[str, list[dict[str, str]]], title: str, year: str, path: Path, root: Path) -> None:
    title_norm = normalized_title(title)
    if not title_norm or title_norm in {"attachments", "subs", "subtitles", "sample"}:
        return
    item = {
        "title": title.strip(),
        "year": year,
        "path": str(path),
        "root": str(root),
    }
    keys = {media_key(title_norm), media_key(title_norm, year)}
    for key in keys:
        bucket = index.setdefault(key, [])
        if not any(existing.get("path") == item["path"] for existing in bucket):
            bucket.append(item)


def add_library_item_entry(index: dict[str, list[dict[str, str]]], item: dict[str, Any], source: str) -> None:
    year = str(item.get("ProductionYear") or item.get("year") or "")
    names = [
        str(item.get(key) or "").strip()
        for key in ("Name", "OriginalTitle", "SortName", "title")
    ]
    names = [name for name in names if name]
    if not names:
        return
    path = str(item.get("Path") or item.get("path") or "")
    provider_ids = item.get("ProviderIds") or {}
    library_item = {
        "title": names[0],
        "year": year,
        "path": path,
        "root": source,
        "source": source,
        "type": str(item.get("Type") or ""),
        "jellyfin_id": str(item.get("Id") or ""),
        "tmdb_id": str(provider_ids.get("Tmdb") or provider_ids.get("TmdbCollection") or ""),
        "imdb_id": str(provider_ids.get("Imdb") or ""),
    }
    for name in names:
        title_norm = normalized_title(name)
        if not title_norm:
            continue
        for key in {media_key(title_norm), media_key(title_norm, year)}:
            bucket = index.setdefault(key, [])
            if not any(existing.get("jellyfin_id") == library_item["jellyfin_id"] for existing in bucket):
                bucket.append(library_item)


def scan_jellyfin_library(timeout: float = 12.0) -> dict[str, list[dict[str, str]]]:
    global JELLYFIN_LIBRARY_CACHE, JELLYFIN_LIBRARY_FAILURE_UNTIL
    if not JELLYFIN_URL or not JELLYFIN_API_KEY:
        return {}
    now = time.time()
    cached_at, cached_index = JELLYFIN_LIBRARY_CACHE
    if cached_index and now - cached_at < MEDIA_LIBRARY_CACHE_SECONDS:
        return cached_index
    if now < JELLYFIN_LIBRARY_FAILURE_UNTIL:
        return {}

    base_url = JELLYFIN_URL.rstrip("/")
    index: dict[str, list[dict[str, str]]] = {}
    try:
        library_ids = JELLYFIN_LIBRARY_IDS or {""}
        for library_id in library_ids:
            params = {
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Series",
                "Fields": "Path,ProviderIds,ProductionYear,OriginalTitle,SortName",
                "Limit": "10000",
            }
            if library_id:
                params["ParentId"] = library_id
            request = Request(
                f"{base_url}/Items?{urlencode(params)}",
                headers={
                    "accept": "application/json",
                    "user-agent": "EvidenceLinkHelper/1.0",
                    "X-Emby-Token": JELLYFIN_API_KEY,
                },
            )
            with urlopen(request, timeout=timeout) as handle:
                payload = json.loads(handle.read(20_000_000).decode("utf-8", errors="replace"))
            for item in payload.get("Items") or []:
                add_library_item_entry(index, item, "jellyfin")
    except Exception as exc:
        safe_log_warning("Jellyfin library scan failed", exc)
        JELLYFIN_LIBRARY_FAILURE_UNTIL = now + JELLYFIN_FAILURE_BACKOFF_SECONDS
        return {}
    JELLYFIN_LIBRARY_FAILURE_UNTIL = 0.0
    JELLYFIN_LIBRARY_CACHE = (now, index)
    return index


def trigger_jellyfin_library_refresh(timeout: float = 12.0) -> dict[str, Any]:
    """Start Jellyfin's own library refresh alongside a local library scan.

    Jellyfin performs this refresh asynchronously, so a successful request only
    means its scanner accepted the job; it does not wait for all media paths to
    finish indexing.  Local-library scanning deliberately remains independent
    so a temporary Jellyfin outage never blocks the dashboard's scan.
    """
    global JELLYFIN_LIBRARY_CACHE, JELLYFIN_LIBRARY_FAILURE_UNTIL, JELLYFIN_SHOW_DETAIL_CACHE
    configured = bool(JELLYFIN_URL and JELLYFIN_API_KEY)
    if not configured:
        return {
            "configured": False,
            "started": False,
            "message": "Jellyfin API is not configured.",
        }
    request = Request(
        f"{JELLYFIN_URL.rstrip('/')}/Library/Refresh",
        data=b"",
        method="POST",
        headers={
            "accept": "application/json",
            "user-agent": "EvidenceLinkHelper/1.0",
            "X-Emby-Token": JELLYFIN_API_KEY,
        },
    )
    try:
        with urlopen(request, timeout=timeout):
            pass
    except Exception as exc:
        safe_log_warning("Jellyfin refresh could not be started", exc)
        return {
            "configured": True,
            "started": False,
            "message": "Jellyfin refresh is temporarily unavailable.",
        }
    # The following library reads must not use a pre-refresh snapshot.
    JELLYFIN_LIBRARY_CACHE = (0, {})
    JELLYFIN_LIBRARY_FAILURE_UNTIL = 0.0
    JELLYFIN_SHOW_DETAIL_CACHE.clear()
    return {
        "configured": True,
        "started": True,
        "message": "Jellyfin library refresh started.",
    }


def scan_media_library() -> dict[str, list[dict[str, str]]]:
    global MEDIA_LIBRARY_CACHE
    now = time.time()
    cached_at, cached_index = MEDIA_LIBRARY_CACHE
    if cached_index and now - cached_at < MEDIA_LIBRARY_CACHE_SECONDS:
        return cached_index

    index: dict[str, list[dict[str, str]]] = {}
    for root_text in MEDIA_LIBRARY_PATHS:
        root = Path(root_text).expanduser()
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError as exc:
            print(f"Media library scan skipped {root}: {exc}")
            continue
        for entry in entries:
            name = entry.stem if entry.is_file() else entry.name
            if entry.is_file() and entry.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            title, year, _ = clean_movie_title_for_tmdb(name)
            if not title:
                title = re.sub(r"\b(19\d{2}|20\d{2})\b", " ", name).strip()
            if not year:
                year_match = re.search(r"\b(19\d{2}|20\d{2})\b", name)
                year = year_match.group(1) if year_match else ""
            add_media_index_entry(index, title, year, entry, root)
    MEDIA_LIBRARY_CACHE = (now, index)
    return index


def library_status_for_title(title: str) -> dict[str, str]:
    if not MEDIA_LIBRARY_PATHS and not (JELLYFIN_URL and JELLYFIN_API_KEY):
        return {}
    title_norm, year = media_identity(title)
    _, _, is_series = clean_movie_title_for_tmdb(title)
    if not title_norm:
        return {"library_status": "missing"}

    index = scan_jellyfin_library()
    source = "jellyfin" if index else "filesystem"
    if not index:
        index = scan_media_library()

    matches = index.get(media_key(title_norm, year)) if year else None
    if not matches:
        matches = index.get(media_key(title_norm))
    # A title can exist as both a movie and a TV show.  TV search cards must
    # only be matched against Jellyfin Series items, otherwise a same-named
    # movie can give a misleading availability badge.
    expected_type = "Series" if is_series else "Movie"
    if matches:
        typed_matches = [item for item in matches if not item.get("type") or item.get("type") == expected_type]
        # Search results for some TV pages omit words such as "Season" or
        # "Series". In that case an exact Jellyfin title is still reliable;
        # use it only when there is no same-titled item of the expected type.
        if typed_matches:
            matches = typed_matches
        elif is_series:
            matches = None
    if not matches and year:
        query_tokens = set(title_norm.split())
        best: dict[str, str] | None = None
        best_score = 0.0
        for bucket in index.values():
            for item in bucket:
                if item.get("type") and item.get("type") != expected_type:
                    continue
                if item.get("year") and item.get("year") != year:
                    continue
                item_norm = normalized_title(item.get("title", ""))
                item_tokens = set(item_norm.split())
                if not query_tokens or not item_tokens:
                    continue
                score = len(query_tokens & item_tokens) / max(1, len(query_tokens | item_tokens))
                if score > best_score:
                    best = item
                    best_score = score
        if best and best_score >= 0.92:
            matches = [best]
    if not matches:
        return {"library_status": "missing"}
    match = matches[0]
    return {
        "library_status": "available",
        "library_source": source,
        "library_title": match.get("title", ""),
        "library_year": match.get("year", ""),
        "library_path": match.get("path", ""),
        "library_root": match.get("root", ""),
        "jellyfin_id": match.get("jellyfin_id", ""),
        "tmdb_id": match.get("tmdb_id", ""),
        "library_type": match.get("type", ""),
    }


def jellyfin_show_availability(jellyfin_id: str, tmdb_id: str = "", timeout: float = 12.0) -> dict[str, Any]:
    """Return actual Jellyfin episode presence, compared with TMDB's episode totals."""
    if not JELLYFIN_URL or not JELLYFIN_API_KEY:
        return {"error": "Jellyfin API is unavailable."}
    cache_key = f"{jellyfin_id}|{tmdb_id}"
    cached = JELLYFIN_SHOW_DETAIL_CACHE.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < MEDIA_LIBRARY_CACHE_SECONDS:
        return cached[1]

    params = urlencode(
        {
            "ParentId": jellyfin_id,
            "Recursive": "true",
            "IncludeItemTypes": "Episode",
            "Fields": "ParentIndexNumber,IndexNumber,Path",
            "Limit": "10000",
        }
    )
    request = Request(
        f"{JELLYFIN_URL.rstrip('/')}/Items?{params}",
        headers={"accept": "application/json", "user-agent": "EvidenceLinkHelper/1.0", "X-Emby-Token": JELLYFIN_API_KEY},
    )
    try:
        with urlopen(request, timeout=timeout) as handle:
            items = json.loads(handle.read(10_000_000).decode("utf-8", errors="replace")).get("Items") or []
    except Exception as exc:
        safe_log_warning("Jellyfin episode lookup failed", exc)
        return {"error": "Jellyfin episode details are temporarily unavailable."}

    available_by_season: dict[int, set[int]] = {}
    for item in items:
        try:
            season = int(item.get("ParentIndexNumber"))
            episode = int(item.get("IndexNumber"))
        except (TypeError, ValueError):
            continue
        if season < 1 or episode < 1:  # Skip specials; their numbering differs by metadata source.
            continue
        available_by_season.setdefault(season, set()).add(episode)

    expected_by_season: dict[int, int] = {}
    if tmdb_id and TMDB_API_KEY:
        tmdb_url = f"https://api.themoviedb.org/3/tv/{quote_plus(str(tmdb_id))}?api_key={quote_plus(TMDB_API_KEY)}"
        try:
            request = Request(tmdb_url, headers={"accept": "application/json", "user-agent": "EvidenceLinkHelper/1.0"})
            with urlopen(request, timeout=timeout) as handle:
                tmdb_show = json.loads(handle.read(750_000).decode("utf-8", errors="replace"))
            for season in tmdb_show.get("seasons") or []:
                number = season.get("season_number")
                count = season.get("episode_count")
                if isinstance(number, int) and isinstance(count, int) and number >= 1 and count >= 0:
                    expected_by_season[number] = count
        except Exception as exc:
            safe_log_warning("TMDB episode catalog lookup failed", exc)

    season_numbers = sorted(set(available_by_season) | set(expected_by_season))
    seasons: list[dict[str, Any]] = []
    for season in season_numbers:
        available_episodes = sorted(available_by_season.get(season, set()))
        expected_episodes = expected_by_season.get(season, 0)
        missing_episodes = (
            [episode for episode in range(1, expected_episodes + 1) if episode not in available_by_season.get(season, set())]
            if expected_episodes
            else []
        )
        seasons.append(
            {
                "season": season,
                "available_count": len(available_episodes),
                "expected_episodes": expected_episodes,
                "available_episodes": available_episodes,
                "missing_episodes": missing_episodes,
            }
        )
    detail: dict[str, Any] = {
        "seasons": seasons,
        "summary": {
            "available_seasons": sum(1 for season in seasons if season["available_count"]),
            "expected_seasons": len(expected_by_season),
            "available_episodes": sum(season["available_count"] for season in seasons),
            "expected_episodes": sum(expected_by_season.values()),
        },
    }
    JELLYFIN_SHOW_DETAIL_CACHE[cache_key] = (now, detail)
    return detail


def jellyfin_library_item_by_id(jellyfin_id: str) -> dict[str, str] | None:
    seen: set[str] = set()
    for bucket in scan_jellyfin_library().values():
        for item in bucket:
            item_id = item.get("jellyfin_id", "")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            if item_id == jellyfin_id:
                return item
    return None


def candidates_with_posters(candidates: list[Candidate | dict[str, Any]], search_query: str = "") -> list[dict[str, Any]]:
    rows = [dict(candidate) if isinstance(candidate, dict) else asdict(candidate) for candidate in candidates]
    for row in rows:
        # Generated adapters already attach their human-readable source name.
        # Do not overwrite it with the synthetic ``adapter:<id>`` URL.
        row["source_name"] = str(row.get("source_name") or source_name_for_url(str(row.get("source") or "")))
        row["language"] = language_label(row.get("title", ""))
        row.update(library_status_for_title(row.get("title", "")))
    if not TMDB_API_KEY or not rows:
        return rows
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(tmdb_poster_for_candidate, row["title"], search_query) for row in rows]
        for row, future in zip(rows, futures):
            try:
                poster_url = future.result(timeout=5)
                # Serve TMDB artwork through the app. This avoids posters
                # disappearing on clients/networks that cannot reach
                # image.tmdb.org directly.
                row["poster_url"] = (
                    f"{APP_BASE_PATH}/api/tmdb-image?url={quote_plus(poster_url)}"
                    if poster_url
                    else ""
                )
            except Exception:
                row["poster_url"] = ""
    return rows


def custom_authorized_search(query: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Run configured custom sources independently; a failure never affects legacy sources."""
    if LIBRARY is None:
        return [], {}
    sources = [item for item in LIBRARY.list_sources() if item["enabled"] and item.get("parser_type") == "custom-authorized"]
    results: list[dict[str, Any]] = []
    diagnostics: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(sources))) as executor:
        futures = {executor.submit(search_authorized_source, source, query): source for source in sources}
        for future in concurrent.futures.as_completed(futures):
            source = futures[future]
            try:
                rows, detail = future.result()
            except Exception as exc:
                rows, detail = [], {"sourceMatched": True, "parserStatus": "needs-adapter", "errorStage": "configuration", "rejectedResults": [{"reason": str(exc)[:300]}], "finalRenderedResults": 0}
            diagnostics[source["id"]] = detail
            for row in rows:
                # A generic source parser has already identified the actual
                # result URL in ``publicUrl``.  Passing the search page here
                # made the UI look as if the new source had no results and
                # sent Find Links back to the listing page.  Keep pageUrl as
                # provenance/evidence, but select the detected result URL.
                result_url = str(row.get("publicUrl") or row.get("pageUrl") or "")
                results.append({
                    "title": row["title"], "url": result_url, "source": source["base_url"], "source_id": source["id"],
                    "source_name": source["name"], "adapter_type": "custom-authorized", "custom_result": row,
                })
    return results, diagnostics


def enabled_saved_adapters() -> list[dict[str, Any]]:
    """Startup-loaded adapter extension layer. Invalid or untested files never enter search."""
    return [item for item in ENABLED_ADAPTERS if item.get("enabled") and item.get("health", {}).get("last_test_status") == "passed" and item.get("search", {}).get("url_template") and item.get("domains")]


def saved_adapter_search(query: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    adapters = enabled_saved_adapters()
    rows: list[dict[str, Any]] = []; failures: list[dict[str, str]] = []
    now = time.time()
    eligible = [
        adapter for adapter in adapters
        if now >= float(SEARCH_ADAPTER_FAILURE_UNTIL.get(str(adapter["id"]), 0.0))
    ]
    for adapter in adapters:
        retry_at = float(SEARCH_ADAPTER_FAILURE_UNTIL.get(str(adapter["id"]), 0.0))
        if retry_at > now:
            failures.append({"id": adapter["id"], "name": adapter["name"], "error": "Temporarily paused after a timeout", "reason": "Temporarily paused after a timeout"})
    if not eligible:
        return rows, failures

    # Public search is fail-open: one upstream site may be unavailable, but it
    # must not make the whole search spinner wait for its network timeout.
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(eligible)))
    futures = {executor.submit(SiteAdapter(adapter).search, query): adapter for adapter in eligible}
    done, pending = concurrent.futures.wait(futures, timeout=SEARCH_ADAPTER_TIMEOUT_SECONDS)
    for future, adapter in futures.items():
        if future in pending:
            future.cancel()
            SEARCH_ADAPTER_FAILURE_UNTIL[str(adapter["id"])] = now + SEARCH_ADAPTER_FAILURE_BACKOFF_SECONDS
            failures.append({"id": adapter["id"], "name": adapter["name"], "error": "Search timed out", "reason": "Search timed out"})
            continue
        try:
            for candidate in future.result():
                rows.append({"title": candidate["title"], "url": candidate["url"], "source": f"adapter:{adapter['id']}", "source_id": adapter["id"], "source_name": adapter["name"], "adapter_type": "generated-adapter"})
        except Exception as exc:
            failures.append({"id": adapter["id"], "name": adapter["name"], "error": str(exc)[:160], "reason": str(exc)[:160] or "Adapter failed"})
    # Do not wait for a timed-out third-party request. Its result is discarded,
    # while the short per-adapter backoff prevents repeated requests piling up.
    executor.shutdown(wait=False, cancel_futures=True)
    return rows, failures


def search_all_configured_sources(query: str) -> tuple[list[Any], dict[str, dict[str, Any]], list[dict[str, str]]]:
    """Search independent source types concurrently without changing result order.

    A slow compatible source must not postpone starting a saved adapter search.
    We still merge in the established source order, so an adapter completing
    first never changes which source is shown first in the UI.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        legacy_future = executor.submit(search_movie, query, 10, 20, 2_000_000)
        custom_future = executor.submit(custom_authorized_search, query)
        adapter_future = executor.submit(saved_adapter_search, query)

        legacy_candidates = legacy_future.result()
        custom_candidates, custom_diagnostics = custom_future.result()
        adapter_candidates, adapter_failures = adapter_future.result()
    return [*legacy_candidates, *custom_candidates, *adapter_candidates], custom_diagnostics, adapter_failures


def merge_search_candidates(rows: list[Any]) -> list[Any]:
    """Keep same title/source variants while removing duplicate URL/title rows."""
    seen: set[tuple[str, str, str]] = set(); merged=[]
    for row in rows:
        title = row.get("title", "") if isinstance(row, dict) else row.title
        url = row.get("url", "") if isinstance(row, dict) else row.url
        source = row.get("source", "") if isinstance(row, dict) else row.source
        key=(normalized_title(title), str(source), str(url))
        if key not in seen: seen.add(key); merged.append(row)
    return merged


def aggregate_search_response(rows: list[Any], search_query: str) -> tuple[list[Any], list[dict[str, Any]]]:
    """Build the phase-one content contract and its temporary legacy view.

    Adapters continue to return their current row shape.  This boundary is the
    only place those rows become normalized content/release/source models.
    The flattened projection keeps the existing UI and its selected-candidate
    `/api/find` call working until the release UI is introduced.
    """
    decorated = candidates_with_posters(rows, search_query)
    contents = aggregate_candidates(decorated)
    for content in contents:
        CONTENT_VARIANT_CACHE[content.contentId] = (time.time(), [content])
    return contents, compatibility_candidates(contents)


def candidate_for_content_variant(content_id: str, variant_id: str) -> dict[str, Any] | None:
    """Resolve a Get Link identity to the source candidates in priority order."""
    cached = CONTENT_VARIANT_CACHE.get(content_id)
    if not cached or time.time() - cached[0] >= CONTENT_VARIANT_CACHE_SECONDS:
        return None
    variant = find_variant(cached[1], content_id, variant_id)
    if not variant or not variant.sources:
        return None
    # The current resolver accepts the pre-aggregation candidate shape.  Keep
    # that adapter here rather than leaking it back into the frontend.
    selected = dict(variant.sources[0].workflowMetadata["candidate"])
    available_qualities = variant_available_qualities(variant)
    selected.update({
        "contentId": content_id,
        "variantId": variant_id,
        "sourceId": variant.sources[0].sourceId,
        "failoverSourceIds": [source.sourceId for source in variant.sources],
        "failoverCandidates": [
            dict(source.workflowMetadata["candidate"])
            for source in variant.sources[1:]
        ],
        # Identity-only callers remain compatible, but never trigger an
        # all-quality scan. The current workspace supplies an explicit choice
        # whenever this variant contains more than one quality.
        "availableQualities": list(available_qualities),
        "selected_quality": preferred_variant_quality(variant),
    })
    return selected


def source_name_for_url(source_url: str) -> str:
    """Return the admin-facing source name for a configured source URL."""
    normalized = source_url.rstrip("/")
    source_names = {
        item["base_url"].rstrip("/"): item["name"]
        for item in (LIBRARY.list_sources() if LIBRARY else [])
    }
    return source_names.get(normalized) or urlparse(normalized).netloc or "Unknown source"


SIZE_PATTERN = re.compile(r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*(kb|mb|gb|tb)(?![a-z0-9])", re.IGNORECASE)


def normalize_size_label(value: str, unit: str, suffix: str = "") -> str:
    number = float(value)
    number_label = str(int(number)) if number.is_integer() else f"{number:g}"
    return f"{number_label} {unit.upper()}{suffix}"


def size_label_bytes(label: str) -> float:
    match = SIZE_PATTERN.search(label or "")
    if not match:
        return float("inf")
    unit_factor = {
        "kb": 1024,
        "mb": 1024**2,
        "gb": 1024**3,
        "tb": 1024**4,
    }
    return float(match.group(1)) * unit_factor[match.group(2).lower()]


def quality_terms(quality: str) -> tuple[str, ...]:
    normalized = quality.lower()
    if normalized in {"2160p", "4k"}:
        return ("2160p", "4k", "uhd")
    return (normalized,)


def size_from_text(text: str, quality: str) -> str:
    if not text:
        return ""
    matches = list(SIZE_PATTERN.finditer(text))
    if not matches:
        return ""

    lower_text = text.lower()
    preferred_windows: list[tuple[int, int]] = []
    for term in quality_terms(quality):
        start = 0
        while True:
            index = lower_text.find(term, start)
            if index < 0:
                break
            preferred_windows.append((max(0, index - 90), min(len(text), index + 140)))
            start = index + len(term)

    nearest: tuple[int, re.Match[str]] | None = None
    for window_start, window_end in preferred_windows:
        center = window_start + 90
        for match in matches:
            if window_start <= match.start() <= window_end:
                distance = abs(match.start() - center)
                if nearest is None or distance < nearest[0]:
                    nearest = (distance, match)
    if nearest is not None:
        match = nearest[1]
        suffix = "/E" if re.match(r"\s*/\s*e\b", text[match.end() : match.end() + 6], flags=re.IGNORECASE) else ""
        return normalize_size_label(match.group(1), match.group(2), suffix)

    match = matches[0]
    suffix = "/E" if re.match(r"\s*/\s*e\b", text[match.end() : match.end() + 6], flags=re.IGNORECASE) else ""
    return normalize_size_label(match.group(1), match.group(2), suffix)


def size_from_url_bytes(*urls: str) -> str:
    for url in urls:
        try:
            bytes_value = parse_qs(urlparse(url or "").query).get("bytes", [""])[0]
            if bytes_value:
                return human_size(bytes_value)
        except Exception:
            continue
    return ""


def best_size_label(row: Any, quality: str, resolved_url: str = "") -> str:
    text = " ".join(
        str(value or "")
        for value in (
            row.section,
            row.title,
            row.listing_link,
            row.landing_page,
            row.instant_link,
            row.final_wrapper,
            row.final_inner_url,
        )
    )
    url_size = size_from_url_bytes(resolved_url, row.final_inner_url, row.final_wrapper, row.instant_link, row.landing_page)
    if url_size:
        return url_size
    if resolved_url in RESOLVED_SIZE_CACHE:
        return RESOLVED_SIZE_CACHE[resolved_url]
    text_size = size_from_text(text, quality)
    try:
        content_length = int(row.content_length)
    except (TypeError, ValueError):
        content_length = 0
    if content_length >= 1024 * 1024:
        return human_size(row.content_length)
    return text_size or human_size(row.content_length)


def is_gdflix_file_url(url: str) -> bool:
    parsed = urlparse(url or "")
    return "gdflix" in parsed.netloc.lower() and parsed.path.startswith("/file/")


def is_fxlinks_url(url: str) -> bool:
    parsed = urlparse(url or "")
    return "fxlinks." in parsed.netloc.lower() and "/elinks/" in parsed.path.lower()


def is_intermediate_url(url: str) -> bool:
    lower_url = (url or "").lower()
    return any(marker in lower_url for marker in INTERMEDIATE_HOST_MARKERS)


def is_copyable_url(url: str) -> bool:
    lower_url = (url or "").lower()
    return bool(url) and not is_intermediate_url(url) and any(
        marker in lower_url for marker in COPYABLE_HOST_MARKERS
    )


def is_expired_quick_cloudpaglu(url: str, timeout: int = 8) -> bool:
    if "quick.cloudpaglu" not in (url or "").lower():
        return False
    headers = {"user-agent": "Mozilla/5.0", "range": "bytes=0-0"}
    try:
        request = Request(url, headers=headers)
        with urlopen(request, timeout=timeout) as handle:
            sample = handle.read(700)
            content_type = (handle.headers.get("content-type") or "").lower()
    except Exception:
        return True
    text = sample.decode("utf-8", errors="ignore").lower()
    if "download link expired" in text or "invalid api response" in text:
        return True
    if "application/json" in content_type and ("error" in text or "expired" in text):
        return True
    return False


def is_usable_copyable_url(url: str) -> bool:
    return is_copyable_url(url) and not is_expired_quick_cloudpaglu(url)


def gdflix_inner_link(file_url: str, timeout: int = 12) -> str:
    if not is_gdflix_file_url(file_url):
        return ""
    now = time.time()
    cached = GDFLIX_LINK_CACHE.get(file_url)
    if cached and now - cached[0] < GDFLIX_CACHE_SECONDS:
        return cached[1]

    resolved = ""
    try:
        file_html = fetch_html(file_url, 1_000_000, timeout)
        file_parser = LinkParser(file_url)
        file_parser.feed(file_html)
        cloud_url = ""
        for link in file_parser.links:
            text = f"{link.text} {link.href}".lower()
            if "instant" in text and "busycdn" in text:
                resolved = busycdn_inner_link(link.href, timeout)
                break
            if "fast cloud" in text or "zipdisk" in text or "/cloud/" in urlparse(link.href).path:
                cloud_url = link.href
                break
        if not resolved and cloud_url:
            cloud_html = fetch_html(cloud_url, 1_000_000, timeout)
            cloud_parser = LinkParser(cloud_url)
            cloud_parser.feed(cloud_html)
            fallback = ""
            for link in cloud_parser.links:
                text = link.text.lower()
                if "quick download" in text:
                    resolved = quick_cloudpaglu_inner_link(link.href, timeout) if "quick.cloudpaglu" in link.href else link.href
                    if resolved:
                        break
                if not fallback and ("cloud resume" in text or "download" in text):
                    fallback = link.href
            resolved = resolved or fallback
    except Exception as exc:
        print(f"GDFlix inner lookup failed for {file_url!r}: {exc}")

    if resolved:
        GDFLIX_LINK_CACHE[file_url] = (now, resolved)
    return resolved


def dl_fast_inner_link(url: str, timeout: int = 12) -> str:
    if "fastdlserver" not in (url or "").lower():
        return ""
    now = time.time()
    cached = DFAST_LINK_CACHE.get(url)
    if cached and now - cached[0] < GDFLIX_CACHE_SECONDS:
        return cached[1]

    resolved = ""
    try:
        html = fetch_html(url, 1_000_000, timeout)
        parser = LinkParser(url)
        parser.feed(html)
        cloud_url = ""
        for link in parser.links:
            text = f"{link.text} {link.href}".lower()
            if "instant" in text and "busycdn" in text:
                resolved = busycdn_inner_link(link.href, timeout)
                break
            if "foxcloud" in link.href or ("instant" in text and "foxcloud" in text):
                resolved = foxcloud_inner_link(link.href, timeout)
                if resolved:
                    break
            if "quick download" in text or "cloud-dl." in text or "quick.cloudpaglu" in text:
                resolved = quick_cloudpaglu_inner_link(link.href, timeout) if "quick.cloudpaglu" in link.href else link.href
                if resolved:
                    break
            if not cloud_url and ("fast cloud" in text or "zipdisk" in text or "/cloud/" in urlparse(link.href).path):
                cloud_url = link.href
        if not resolved and cloud_url:
            cloud_html = fetch_html(cloud_url, 1_000_000, timeout)
            cloud_parser = LinkParser(cloud_url)
            cloud_parser.feed(cloud_html)
            fallback = ""
            for link in cloud_parser.links:
                text = link.text.lower()
                if "quick download" in text:
                    resolved = quick_cloudpaglu_inner_link(link.href, timeout) if "quick.cloudpaglu" in link.href else link.href
                    if resolved:
                        break
                if not fallback and ("cloud resume" in text or "download" in text):
                    fallback = link.href
            resolved = resolved or fallback
        if resolved:
            DFAST_LINK_CACHE[url] = (now, resolved)
            return resolved

        final = final_or_next_url(follow_redirects(url, 8, timeout)) or ""
        if is_gdflix_file_url(final):
            resolved = gdflix_inner_link(final, timeout)
        elif is_usable_copyable_url(final):
            resolved = final
    except Exception as exc:
        print(f"dl.fast inner lookup failed for {url!r}: {exc}")

    if resolved:
        DFAST_LINK_CACHE[url] = (now, resolved)
    return resolved


def resolve_inner_link(url: str, timeout: int = 12) -> str:
    if not url:
        return ""
    if is_usable_copyable_url(url):
        return url

    # TV series fallback cards keep an fxlinks /elinks/ URL as resolve_url;
    # resolve it through fxlinks_inner_options instead of returning 502.
    if is_fxlinks_url(url):
        for option in fxlinks_inner_options(url, timeout=timeout):
            candidate_url = str(option.get("url") or "").strip()
            if candidate_url and is_usable_copyable_url(candidate_url):
                return candidate_url
        return ""

    for resolver in (busycdn_inner_link, foxcloud_inner_link, quick_cloudpaglu_inner_link, gdflix_inner_link, dl_fast_inner_link):
        resolved = resolver(url, timeout)
        if resolved and not is_intermediate_url(resolved):
            if is_usable_copyable_url(resolved):
                return resolved
            nested = resolve_inner_link(resolved, timeout)
            if nested:
                return nested

    try:
        final = final_or_next_url(follow_redirects(url, 8, timeout)) or ""
    except Exception:
        final = ""
    if final and final != url:
        if is_usable_copyable_url(final):
            return final
        if is_gdflix_file_url(final) or "instant.busycdn.xyz" in final or "dl.fastdlserver.site" in final or "quick.cloudpaglu" in final:
            return resolve_inner_link(final, timeout)
    return ""


def fxlinks_inner_options(url: str, timeout: int = 12) -> list[dict[str, str]]:
    if not is_fxlinks_url(url):
        return []
    now = time.time()
    cached = FXLINKS_LINK_CACHE.get(url)
    if cached and now - cached[0] < GDFLIX_CACHE_SECONDS:
        return cached[1]

    options: list[dict[str, str]] = []
    try:
        page_html = fetch_html(url, 2_000_000, timeout)
        parser = LinkParser(url)
        parser.feed(page_html)
        dl_links = [
            link for link in parser.links
            if link.href != url and (
                "fastdlserver" in link.href.lower()
                or is_gdflix_file_url(link.href)
            )
        ]
        resolved_hrefs: set[str] = set()
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, max(1, len(dl_links)))) as executor:
            future_map = {
                executor.submit(resolve_inner_link, link.href, timeout): link
                for link in dl_links
            }
            for future in concurrent.futures.as_completed(future_map):
                link = future_map[future]
                try:
                    resolved = future.result()
                except Exception:
                    resolved = ""
                if not resolved or is_intermediate_url(resolved):
                    continue
                resolved_hrefs.add(link.href)
                label = compact_label(link.text) or compact_label(link.section)
                options.append(
                    {
                        "url": resolved,
                        "listing": link.href,
                        "label": label or link.text or link.section,
                        "source": url,
                    }
                )
        for link in dl_links:
            if link.href in resolved_hrefs:
                continue
            resolved = resolve_inner_link(link.href, timeout)
            if not resolved or is_intermediate_url(resolved):
                continue
            label = compact_label(link.text) or compact_label(link.section)
            options.append(
                {
                    "url": resolved,
                    "listing": link.href,
                    "label": label or link.text or link.section,
                    "source": url,
                }
            )
    except Exception as exc:
        print(f"FXLinks inner lookup failed for {url!r}: {exc}")

    if options:
        FXLINKS_LINK_CACHE[url] = (now, options)
    return options


def fxlinks_listing_options(url: str, timeout: int = 8) -> list[dict[str, str]]:
    if not is_fxlinks_url(url):
        return []
    now = time.time()
    cached = FXLINKS_LISTING_CACHE.get(url)
    if cached and now - cached[0] < GDFLIX_CACHE_SECONDS:
        return cached[1]

    options: list[dict[str, str]] = []
    try:
        page_html = fetch_html(url, 2_000_000, timeout)
        parser = LinkParser(url)
        parser.feed(page_html)
        for link in parser.links:
            if link.href == url or ("fastdlserver" not in link.href.lower() and not is_gdflix_file_url(link.href)):
                continue
            label = compact_label(link.text) or compact_label(link.section)
            options.append(
                {
                    "url": "",
                    "listing": link.href,
                    "label": label or link.text or link.section,
                    "source": url,
                    "pending": True,
                }
            )
    except Exception as exc:
        print(f"FXLinks listing lookup failed for {url!r}: {exc}")

    if options:
        FXLINKS_LISTING_CACHE[url] = (now, options)
    return options


def busycdn_inner_link(url: str, timeout: int = 12) -> str:
    if "instant.busycdn.xyz" not in (url or ""):
        return ""
    wrapper_size = size_from_url_bytes(url)
    try:
        hops = follow_redirects(url, 8, timeout)
        for hop in hops:
            for candidate in (hop.location, hop.url):
                parsed = urlparse(candidate or "")
                inner = parse_qs(parsed.query).get("url", [""])[0]
                if inner.startswith("http"):
                    if wrapper_size:
                        RESOLVED_SIZE_CACHE[inner] = wrapper_size
                    return inner
                if "video-downloads.googleusercontent.com" in (candidate or ""):
                    if wrapper_size:
                        RESOLVED_SIZE_CACHE[candidate or ""] = wrapper_size
                    return candidate or ""
    except Exception as exc:
        print(f"BusyCDN inner lookup failed for {url!r}: {exc}")
    return ""


def foxcloud_inner_link(url: str, timeout: int = 12) -> str:
    """Resolve FoxCloud's JavaScript landing page to its direct download URL."""
    if "cdn.foxcloud.rest" not in (url or "").lower():
        return ""
    wrapper_size = size_from_url_bytes(url)
    try:
        landing_html = fetch_html(url, 750_000, timeout)
        target_match = re.search(
            r"(?:window\.)?location(?:\.href)?\s*=\s*[\"']([^\"']+)",
            landing_html,
            flags=re.IGNORECASE,
        )
        upload_url = urljoin(url, target_match.group(1)) if target_match else url
        upload_html = fetch_html(upload_url, 750_000, timeout)
        parser = LinkParser(upload_url)
        parser.feed(upload_html)
        for link in parser.links:
            direct = link.href.strip()
            if "video-downloads.googleusercontent.com" not in direct.lower():
                continue
            if wrapper_size:
                RESOLVED_SIZE_CACHE[direct] = wrapper_size
            return direct
    except Exception as exc:
        print(f"FoxCloud inner lookup failed for {url!r}: {exc}")
    return ""


def quick_cloudpaglu_inner_link(url: str, timeout: int = 12) -> str:
    if "quick.cloudpaglu" not in (url or ""):
        return ""
    wrapper_size = size_from_url_bytes(url)
    try:
        final = final_or_next_url(follow_redirects(url, 8, timeout)) or ""
        if final and final != url:
            if wrapper_size:
                RESOLVED_SIZE_CACHE[final] = wrapper_size
            if is_usable_copyable_url(final):
                return final
            if not is_intermediate_url(final):
                nested = resolve_inner_link(final, timeout)
                if nested:
                    return nested

        page_html = fetch_html(url, 750_000, timeout)
        parser = LinkParser(url)
        parser.feed(page_html)
        for link in parser.links:
            if not link.href.startswith("http"):
                continue
            if wrapper_size:
                RESOLVED_SIZE_CACHE[link.href] = wrapper_size
            if is_usable_copyable_url(link.href):
                return link.href
            if "video-downloads.googleusercontent.com" in link.href or "cloud-dl." in link.href:
                return link.href
    except Exception as exc:
        print(f"Quick CloudPaglu lookup failed for {url!r}: {exc}")
    return ""


def find_best_link(row: Any) -> str:
    for url in (row.final_inner_url, row.final_wrapper, row.instant_link):
        if is_usable_copyable_url(url):
            return url
    for url in (row.final_inner_url, row.final_wrapper, row.instant_link):
        resolved = resolve_inner_link(url)
        if resolved and not is_intermediate_url(resolved):
            return resolved
    return ""


def fast_listing_options(candidate: Candidate, quality: str, timeout: int = 6, max_options: int = 3) -> list[dict[str, str]]:
    try:
        listing_links = find_listing_links(candidate.url, quality, timeout, 2_000_000)
    except Exception as exc:
        print(f"Fast listing lookup failed for {candidate.url!r}: {exc}")
        return []
    if not listing_links:
        return []

    options: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(listing_links))) as executor:
        future_map = {
            executor.submit(resolve_inner_link, link.href, timeout): link
            for link in listing_links
        }
        for future in concurrent.futures.as_completed(future_map):
            link = future_map[future]
            try:
                best = future.result()
            except Exception:
                best = ""
            if not best or is_intermediate_url(best) or best in seen_urls:
                continue
            seen_urls.add(best)
            label = compact_label(link.section, link.text, link.href)
            size_label = size_from_url_bytes(best, link.href) or size_from_text(label, quality) or "unknown"
            options.append(
                {
                    "quality": quality,
                    "size": size_label,
                    "url": best,
                    "source": candidate.url,
                    "listing": link.href,
                    "variant": compact_label(link.section, link.text),
                }
            )
            if len(options) >= max_options:
                break
    return sort_links(options)


def link_resolution_score(url: str) -> int:
    if is_usable_copyable_url(url):
        return 2
    if is_intermediate_url(url):
        return 1
    return 0


def series_meta(row: Any) -> dict[str, str]:
    text = series_metadata_text(row.section, row.listing_link, row.instant_link)
    season = ""
    season_match = re.search(r"\bSeason\s*0*(\d+)\b|\bS0*(\d+)\b", text, flags=re.IGNORECASE)
    if season_match:
        season = season_match.group(1) or season_match.group(2) or ""

    episode = ""
    episode_match = re.search(r"\bEpisode\s*0*(\d+)\b|\bE0*(\d+)\b", text, flags=re.IGNORECASE)
    if episode_match:
        episode = episode_match.group(1) or episode_match.group(2) or ""

    filename = delivery_filename(row.listing_link or "") or delivery_filename(row.instant_link or "")
    if is_season_zip_text(text, filename, has_season=bool(season)):
        kind = "Season Zip"
        episode = ""
    elif episode:
        kind = f"Episode {int(episode):02d}"
    elif not season:
        kind = ""
    else:
        kind = "File"

    return {
        "season": f"Season {int(season)}" if season else "",
        "kind": kind,
        "episode": episode,
    }


def episode_target_from_query(value: str) -> dict[str, int] | None:
    """Parse a requested TV episode without treating a season pack as that episode."""
    text = str(value or "")
    patterns = (
        r"\bS(?:eason)?\s*0*(\d{1,2})\s*[-_. ]*E(?:pisode)?\s*0*(\d{1,3})\b",
        r"\b(\d{1,2})\s*[xX]\s*0*(\d{1,3})\b",
        r"\bSeason\s*0*(\d{1,2})\s*Episode\s*0*(\d{1,3})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return {"season": int(match.group(1)), "episode": int(match.group(2))}
    return None


def episode_search_fallback(value: str) -> str:
    """Sites index a show/season page, not the individual episode query."""
    cleaned = re.sub(
        r"\bS(?:eason)?\s*0*\d{1,2}\s*[-_. ]*E(?:pisode)?\s*0*\d{1,3}\b|"
        r"\b\d{1,2}\s*[xX]\s*0*\d{1,3}\b|"
        r"\bSeason\s*0*\d{1,2}\s*Episode\s*0*\d{1,3}\b",
        " ",
        str(value or ""),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(?:480p|720p|1080p|2160p|4k|uhd|hindi|english|tamil|telugu|"
        r"malayalam|kannada|multi(?:\s*audio)?|dual(?:\s*audio)?)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def season_number_from_meta(meta: dict[str, str]) -> int | None:
    """Return the parsed season number from a listing's compact metadata."""
    match = re.search(r"\d+", str(meta.get("season") or ""))
    return int(match.group(0)) if match else None


def explicit_season_in_candidate(title: str, url: str) -> int | None:
    """Read an explicitly-labelled season from a search candidate, if any."""
    match = re.search(
        r"\b(?:season\s*|s)0*(\d{1,2})\b",
        f"{title} {url}",
        flags=re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def is_exact_episode_link(meta: dict[str, str], target: dict[str, int] | None) -> bool:
    if not target:
        return False
    try:
        return season_number_from_meta(meta) == target["season"] and int(meta.get("episode") or 0) == target["episode"]
    except (TypeError, ValueError, IndexError):
        return False


def link_variant_label(row: Any) -> str:
    text = str(row.section or row.listing_link or "").strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > 90:
        return f"{text[:87]}..."
    return text


def compact_label(*values: str) -> str:
    text = " ".join(str(value or "") for value in values)
    text = re.sub(r"\s+", " ", text)
    return html.unescape(text).strip()


def media_quality_label(*values: str) -> str:
    """Build a compact, honest quality label from a source listing's text."""
    text = compact_label(*values).lower()
    tags: list[str] = []

    resolution = re.search(r"\b(2160p|4k|1080p|720p|480p)\b", text)
    if resolution:
        raw = resolution.group(1).lower()
        tags.append("4K" if raw in {"2160p", "4k"} else raw)

    for pattern, label in (
        (r"\bweb[ .-]?dl\b", "WEB-DL"),
        (r"\bweb[ .-]?rip\b", "WEBRip"),
        (r"\bblu[ .-]?ray\b|\bbrrip\b", "BluRay"),
        (r"\bhdtv\b", "HDTV"),
        (r"\bhd[ .-]?rip\b", "HDRip"),
        (r"\b(?:x265|h[ .-]?265|hevc)\b", "HEVC"),
        (r"\b(?:x264|h[ .-]?264|avc)\b", "x264"),
        (r"\b10[ .-]?bit\b", "10-bit"),
        (r"\bdv\b|\bdolby[ .-]?vision\b", "Dolby Vision"),
        (r"\bhdr10\+?\b", "HDR10"),
        (r"\bhdr\b", "HDR"),
    ):
        if re.search(pattern, text, flags=re.IGNORECASE) and label not in tags:
            tags.append(label)
    return " · ".join(tags)


def sort_links(links: list[dict[str, str]]) -> list[dict[str, str]]:
    quality_order = {quality: index for index, quality in enumerate(DEFAULT_QUALITIES)}
    kind_order = {"Season Zip": 0, "File": 1}

    def season_number(item: dict[str, str]) -> int:
        match = re.search(r"\d+", item.get("season", ""))
        return int(match.group(0)) if match else 999

    def episode_number(item: dict[str, str]) -> int:
        if item.get("episode"):
            return int(item["episode"])
        match = re.search(r"\d+", item.get("kind", ""))
        return int(match.group(0)) if match else 999

    return sorted(
        links,
        key=lambda item: (
            quality_order.get(item.get("quality", "").lower(), len(quality_order)),
            season_number(item),
            kind_order.get(item.get("kind", ""), 2),
            episode_number(item),
            size_label_bytes(item.get("size", "")),
            item.get("variant", ""),
        ),
    )


def is_series_candidate(candidate: Candidate) -> bool:
    text = f"{candidate.title} {candidate.url}".lower()
    return any(term in text for term in ("season", "web series", "series", "episode"))


def response(handler: BaseHTTPRequestHandler, status: HTTPStatus, payload: Any) -> None:
    # Keep API responses backward compatible (`ok`) while providing one
    # unambiguous transport-success field for new clients. A 2xx response is
    # never turned into a failure merely because an optional parser found no
    # matches.
    if isinstance(payload, dict):
        transport_success = 200 <= int(status) < 300
        application_success = payload.get("ok", True) is not False
        payload = {
            **payload,
            "ok": application_success,
            "success": transport_success and application_success,
            "code": str(payload.get("code") or ("ok" if transport_success and application_success else "request_failed")),
        }
        if not payload["success"] and not (payload.get("error") or payload.get("message")):
            payload["error"] = "Request failed"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("content-type", "application/json; charset=utf-8")
        handler.send_header("content-length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
    except (BrokenPipeError, ConnectionResetError):
        # A browser/proxy may abandon a long-running request. The handler must
        # not try to send a second error response, which only creates a noisy
        # traceback and obscures the actual analyzer outcome.
        return


def normalized_app_path(path: str) -> str:
    if path == APP_BASE_PATH:
        return "/"
    if path.startswith(f"{APP_BASE_PATH}/"):
        stripped = path[len(APP_BASE_PATH):]
        return stripped or "/"
    return path


def is_authorized(handler: BaseHTTPRequestHandler, parsed: Any | None = None) -> bool:
    if not ACCESS_TOKEN:
        return True
    query_token = ""
    if parsed is not None:
        query_token = parse_qs(parsed.query).get("token", [""])[0]
    header_token = handler.headers.get("x-app-token", "")
    return ACCESS_TOKEN in {query_token, header_token}


def admin_password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1).hex()
    return f"{salt.hex()}:{digest}"


def matches_admin_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest = stored.split(":", 1)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1).hex()
        return hmac.compare_digest(actual, digest)
    except (ValueError, TypeError):
        return False


def is_admin(handler: BaseHTTPRequestHandler, parsed: Any | None = None) -> bool:
    """Admin APIs are never less protected than normal app APIs.

    Deployments can set ADMIN_TOKEN for a second credential.  On the existing
    token-protected install, the application token remains the admin boundary
    until a separate token is configured.
    """
    if not is_authorized(handler, parsed):
        return False
    if ADMIN_TOKEN:
        query_token = parse_qs(parsed.query).get("admin_token", [""])[0] if parsed else ""
        if ADMIN_TOKEN in {handler.headers.get("x-admin-token", ""), query_token}:
            return True
    stored_password = str(LIBRARY.settings().get("admin_password_hash") or "") if LIBRARY else ""
    if stored_password:
        return matches_admin_password(handler.headers.get("x-admin-password", ""), stored_password)
    if not ADMIN_TOKEN:
        return True
    return False


def query_params(parsed: Any) -> dict[str, str]:
    return {key: values[-1] for key, values in parse_qs(parsed.query).items() if values}


def library_response(handler: BaseHTTPRequestHandler, parsed: Any, route_path: str) -> bool:
    """Serve read-only library routes. Returns whether a route was handled."""
    if not route_path.startswith("/api/library"):
        return False
    if not is_authorized(handler, parsed):
        response(handler, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
        return True
    if LIBRARY is None:
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library service is unavailable."})
        return True
    parts = [part for part in route_path.split("/") if part]
    params = query_params(parsed)
    try:
        if route_path == "/api/library/stats":
            response(handler, HTTPStatus.OK, {"ok": True, **LIBRARY.stats()})
        elif route_path == "/api/library/movies":
            response(handler, HTTPStatus.OK, {"ok": True, **LIBRARY.list_items("movie", params)})
        elif route_path == "/api/library/tv":
            response(handler, HTTPStatus.OK, {"ok": True, **LIBRARY.list_items("tv", params)})
        elif route_path == "/api/library/missing":
            kind = params.get("type", "movies")
            mapped = "unmatched" if kind == "unmatched" else "missing"
            response(handler, HTTPStatus.OK, {"ok": True, "items": LIBRARY.missing(mapped)})
        elif route_path == "/api/library/recent":
            response(handler, HTTPStatus.OK, {"ok": True, "items": LIBRARY.recent(min(50, max(1, int(params.get("limit", "40")))))})
        elif len(parts) == 4 and parts[:3] == ["api", "library", "movies"]:
            item = LIBRARY.get_item(parts[3])
            response(handler, HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, {"ok": bool(item), "item": item} if item else {"ok": False, "error": "Movie not found"})
        elif len(parts) == 4 and parts[:3] == ["api", "library", "tv"]:
            item = LIBRARY.get_item(parts[3])
            response(handler, HTTPStatus.OK if item else HTTPStatus.NOT_FOUND, {"ok": bool(item), "item": item} if item else {"ok": False, "error": "TV show not found"})
        elif len(parts) == 5 and parts[:3] == ["api", "library", "tv"] and parts[4] == "seasons":
            response(handler, HTTPStatus.OK, {"ok": True, "items": LIBRARY.seasons(parts[3])})
        elif len(parts) == 6 and parts[:3] == ["api", "library", "tv"] and parts[4] == "seasons" and parts[5].isdigit():
            response(handler, HTTPStatus.OK, {"ok": True, "items": LIBRARY.seasons(parts[3], int(parts[5]))})
        elif len(parts) == 5 and parts[:4] == ["api", "library", "scan", "status"]:
            job = LIBRARY.get_job(parts[4])
            if not job:
                with LIBRARY._connection() as db:
                    row = db.execute("SELECT * FROM scan_jobs WHERE id=?", (parts[4],)).fetchone()
                job = dict(row) if row else None
                if job and isinstance(job.get("progress"), str): job["progress"] = json.loads(job["progress"])
            response(handler, HTTPStatus.OK if job else HTTPStatus.NOT_FOUND, {"ok": bool(job), "job": job} if job else {"ok": False, "error": "Scan job not found"})
        else:
            response(handler, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Library route not found"})
    except (ValueError, TypeError) as exc:
        response(handler, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    except sqlite3.Error:
        safe_log_warning("Library database read failed")
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library database is temporarily unavailable."})
    return True


def library_admin_dashboard_response(handler: BaseHTTPRequestHandler, parsed: Any, route_path: str) -> bool:
    if route_path != "/api/admin/library/dashboard":
        return False
    if not is_admin(handler, parsed):
        response(handler, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
        return True
    if LIBRARY is None:
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library service is unavailable."})
        return True
    try:
        response(handler, HTTPStatus.OK, {"ok": True, **LIBRARY.admin_dashboard()})
    except sqlite3.Error:
        safe_log_warning("Library dashboard database read failed")
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library database is temporarily unavailable."})
    return True


def library_root_folder_response(handler: BaseHTTPRequestHandler, parsed: Any, route_path: str) -> bool:
    """Admin-only read access for the mounted-media folder picker."""
    if route_path not in {"/api/admin/library/roots", "/api/admin/library/folders"}:
        return False
    if not is_admin(handler, parsed):
        response(handler, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
        return True
    try:
        if route_path.endswith("/roots"):
            response(handler, HTTPStatus.OK, {"ok": True, "items": configured_media_roots(), "browserRoots": [str(root) for root in media_browser_roots()]})
        else:
            requested = query_params(parsed).get("path", "")
            response(handler, HTTPStatus.OK, {"ok": True, **media_browser_listing(requested)})
    except ValueError as exc:
        response(handler, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    return True


def jellyfin_connection_data(base_url: str, api_key: str, endpoint: str) -> dict[str, Any]:
    base_url = base_url.strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")) or not urlparse(base_url).hostname:
        raise ValueError("Enter a valid Jellyfin URL")
    if not api_key.strip():
        raise ValueError("Jellyfin API key is required")
    request = Request(
        f"{base_url}{endpoint}",
        headers={"accept": "application/json", "user-agent": "FreemiumIndex/1.0", "X-Emby-Token": api_key.strip()},
    )
    with urlopen(request, timeout=12) as handle:
        return json.loads(handle.read(5_000_000).decode("utf-8", errors="replace"))


def jellyfin_libraries() -> list[dict[str, Any]]:
    payload = jellyfin_connection_data(JELLYFIN_URL, JELLYFIN_API_KEY, "/Library/VirtualFolders")
    return [
        {
            "id": str(item.get("ItemId") or ""), "name": str(item.get("Name") or "Unnamed library"),
            "type": str(item.get("CollectionType") or "other"), "paths": item.get("Locations") or [],
        }
        for item in payload if item.get("ItemId")
    ]


def admin_setup_get(handler: BaseHTTPRequestHandler, parsed: Any, route_path: str) -> bool:
    if route_path not in {"/api/admin/setup", "/api/admin/setup/jellyfin/libraries"}:
        return False
    if not is_admin(handler, parsed):
        response(handler, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
        return True
    if LIBRARY is None:
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library service is unavailable."})
        return True
    try:
        if route_path.endswith("/libraries"):
            response(handler, HTTPStatus.OK, {"ok": True, "items": jellyfin_libraries()})
        else:
            response(handler, HTTPStatus.OK, {"ok": True, "setup": public_setup_configuration()})
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        safe_log_warning("Jellyfin setup request failed", exc)
        response(handler, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "Jellyfin is temporarily unavailable."})
    return True


def admin_setup_post(handler: BaseHTTPRequestHandler, parsed: Any, route_path: str, payload: dict[str, Any]) -> bool:
    if not route_path.startswith("/api/admin/setup/"):
        return False
    if not is_admin(handler, parsed):
        response(handler, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
        return True
    if LIBRARY is None:
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library service is unavailable."})
        return True
    try:
        if route_path == "/api/admin/setup/security":
            password = str(payload.get("password") or "")
            if len(password) < 10:
                raise ValueError("Admin password must have at least 10 characters")
            LIBRARY.update_settings({"admin_password_hash": admin_password_hash(password)})
            response(handler, HTTPStatus.OK, {"ok": True})
        elif route_path == "/api/admin/setup/test-jellyfin":
            data = jellyfin_connection_data(str(payload.get("url") or ""), str(payload.get("apiKey") or ""), "/System/Info")
            response(handler, HTTPStatus.OK, {"ok": True, "server": data.get("ServerName") or data.get("Name") or "Jellyfin", "version": data.get("Version") or ""})
        elif route_path == "/api/admin/setup/load-jellyfin-libraries":
            data = jellyfin_connection_data(str(payload.get("url") or ""), str(payload.get("apiKey") or ""), "/Library/VirtualFolders")
            items = [{"id": str(item.get("ItemId") or ""), "name": str(item.get("Name") or "Unnamed library"), "type": str(item.get("CollectionType") or "other"), "paths": item.get("Locations") or []} for item in data if item.get("ItemId")]
            response(handler, HTTPStatus.OK, {"ok": True, "items": items})
        elif route_path == "/api/admin/setup/validate-paths":
            values = _config_list(payload.get("paths"))
            checked = []
            for raw in values:
                path = Path(raw).expanduser().resolve()
                checked.append({"path": str(path), "exists": path.is_dir(), "readable": path.is_dir() and os.access(path, os.R_OK)})
            response(handler, HTTPStatus.OK, {"ok": True, "items": checked})
        elif route_path == "/api/admin/setup/save":
            mappings = payload.get("pathMappings") or []
            if not isinstance(mappings, list):
                raise ValueError("Path mappings must be a list")
            movie_paths, tv_paths = _config_list(payload.get("moviePaths")), _config_list(payload.get("tvPaths"))
            for mapping in mappings:
                if not isinstance(mapping, dict):
                    continue
                local_path = str(mapping.get("localPath") or "").strip()
                if not local_path:
                    continue
                if str(mapping.get("mediaType") or "").lower() == "movie": movie_paths.append(local_path)
                elif str(mapping.get("mediaType") or "").lower() == "tv": tv_paths.append(local_path)
            min_size = int(payload.get("minFileSizeMb") or 30)
            if not 0 <= min_size <= 100000: raise ValueError("Minimum file size must be between 0 and 100000 MB")
            auto_sync = int(payload.get("autoSyncMinutes") or 0)
            if not 0 <= auto_sync <= 10080: raise ValueError("Auto-sync must be between 0 and 10080 minutes")
            existing = LIBRARY.settings()
            LIBRARY.update_settings({
                "jellyfin_url": str(payload.get("jellyfinUrl") or existing.get("jellyfin_url") or "").strip(),
                "jellyfin_api_key": str(payload.get("jellyfinApiKey") or existing.get("jellyfin_api_key") or "").strip(),
                "tmdb_api_key": str(payload.get("tmdbApiKey") or existing.get("tmdb_api_key") or "").strip(),
                "jellyfin_library_ids": _config_list(payload.get("jellyfinLibraryIds")),
                "movie_paths": list(dict.fromkeys(movie_paths)), "tv_paths": list(dict.fromkeys(tv_paths)),
                "path_mappings": mappings, "min_file_size_mb": min_size, "auto_sync_minutes": auto_sync,
            })
            apply_persisted_configuration()
            response(handler, HTTPStatus.OK, {"ok": True, "setup": public_setup_configuration()})
        elif route_path == "/api/admin/setup/sources/save":
            raw_url = str(payload.get("baseUrl") or "").strip()
            parsed_url = urlparse(raw_url if "://" in raw_url else f"https://{raw_url}")
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
                raise ValueError("Enter a valid source URL")
            source_id = str(payload.get("id") or "")
            existing_source = next((item for item in LIBRARY.list_sources() if item["id"] == source_id), {})
            parser_type = str(payload.get("parserType") or existing_source.get("parser_type") or "compatible-search")
            config = payload.get("config", existing_source.get("config") or {})
            if parser_type == "custom-authorized":
                config = validate_authorized_config(config if isinstance(config, dict) else {})
                allowed = config["allowedDomain"]
                if parsed_url.hostname != allowed:
                    raise ValueError("Source URL host must exactly match the allowed domain")
            elif parser_type != "compatible-search":
                raise ValueError("Unknown source adapter type")
            source = LIBRARY.save_source({"id": payload.get("id"), "name": payload.get("name") or parsed_url.hostname, "base_url": parsed_url.geturl().rstrip("/"), "enabled": payload.get("enabled", True), "priority": payload.get("priority", 100), "parser_type": parser_type, "config": config})
            apply_persisted_configuration()
            response(handler, HTTPStatus.OK, {"ok": True, "source": source})
        elif route_path == "/api/admin/setup/sources/preview":
            config = validate_authorized_config(payload.get("config") if isinstance(payload.get("config"), dict) else {})
            sample_html = str(payload.get("sampleHtml") or "")
            if not sample_html or len(sample_html) > 1_000_000:
                raise ValueError("Paste between 1 and 1,000,000 characters of sample HTML")
            items, diagnostics = parse_authorized_sample(sample_html, config, "preview", str(payload.get("sourceName") or "Custom Authorized Source"), config["searchUrlTemplate"].replace("{query}", "preview"))
            response(handler, HTTPStatus.OK, {"ok": True, "items": items, "diagnostics": diagnostics, "preview": preview_selectors(sample_html, config)})
        elif route_path == "/api/admin/setup/sources/auto-detect":
            sample_html = str(payload.get("sampleHtml") or "")
            if not sample_html or len(sample_html) > 1_000_000:
                raise ValueError("Paste between 1 and 1,000,000 characters of sample HTML")
            # This endpoint deliberately operates only on text supplied in the
            # form; it does not fetch a URL or execute page JavaScript.
            response(handler, HTTPStatus.OK, {"ok": True, **detect_selectors(sample_html)})
        elif route_path == "/api/admin/setup/sources/ai-review":
            sample_html = str(payload.get("sampleHtml") or "")
            if not sample_html or len(sample_html) > 100_000:
                raise ValueError("Paste between 1 and 100,000 characters of sample HTML")
            advice = review_source_html(sample_html, payload.get("config") if isinstance(payload.get("config"), dict) else {})
            response(handler, HTTPStatus.OK, {"ok": True, **advice})
        elif route_path == "/api/admin/setup/sources/fetch-auto-detect":
            # Credentials are passed directly to the fetch service and are never
            # persisted, included in diagnostics, or written to source checks.
            live = live_auto_detect(
                payload.get("livePageUrl"), timeout=payload.get("requestTimeout"),
                allow_private_network=bool(payload.get("allowPrivateNetwork")),
                auth=payload.get("auth") if isinstance(payload.get("auth"), dict) else {},
                render_mode=str(payload.get("renderMode") or "auto"),
            )
            response(handler, HTTPStatus.OK, live)
        elif route_path == "/api/admin/setup/sources/guided-auto-setup":
            guided = guided_source_setup(
                payload.get("searchPageUrl"), payload.get("exampleResultUrl"),
                timeout=payload.get("requestTimeout"),
                allow_private_network=bool(payload.get("allowPrivateNetwork")),
                auth=payload.get("auth") if isinstance(payload.get("auth"), dict) else {},
                render_mode=str(payload.get("renderMode") or "auto"),
            )
            states = ["fetching-search-page", "inspecting-example-url", "learning-url-pattern", "detecting-containers", "detecting-fields", "validating-results"]
            if guided.get("detectionStatus") != "working" or not isinstance(guided.get("config"), dict) or int((guided.get("diagnostics") or {}).get("validResults") or 0) < 1:
                guided.update({"sourceActive": False, "states": [*states, "failed"]})
                response(handler, HTTPStatus.OK, guided)
                return True
            name = str(payload.get("sourceName") or "").strip()
            if not name:
                raise ValueError("Source Name is required")
            config = validate_authorized_config(guided["config"])
            # `base_url` is intentionally unique.  A user can first add a
            # source by its domain and later run Auto Setup for that same
            # domain; that must upgrade/update the existing source, not fail
            # with a database unique-constraint error while appearing to have
            # completed detection successfully.
            base_url = f"https://{config['allowedDomain']}"
            existing_source = next(
                (item for item in LIBRARY.list_sources()
                 if urlparse(str(item.get("base_url") or "")).hostname == config["allowedDomain"]),
                None,
            )
            source = LIBRARY.save_source({
                "id": existing_source["id"] if existing_source else None,
                "name": name,
                "base_url": base_url,
                "enabled": True,
                "priority": int(payload.get("priority") or (existing_source or {}).get("priority") or 100),
                "parser_type": "custom-authorized",
                "config": config,
            })
            # The detected cards are the source test: at least one already
            # matched the learned URL pattern and normalized required fields.
            LIBRARY.record_source_check(source["id"], "Working", json.dumps({"validResults": guided["diagnostics"]["validResults"], "mode": "guided-auto-setup"}))
            apply_persisted_configuration()
            guided.update({"source": source, "sourceActive": True, "states": [*states, "saving-source", "testing-source", "active"]})
            response(handler, HTTPStatus.OK, guided)
        elif route_path == "/api/admin/setup/sources/site-auto-setup":
            guided = auto_setup_from_site_url(
                payload.get("siteUrl"), timeout=payload.get("requestTimeout"),
                allow_private_network=bool(payload.get("allowPrivateNetwork")),
                auth=payload.get("auth") if isinstance(payload.get("auth"), dict) else {},
                render_mode=str(payload.get("renderMode") or "auto"),
            )
            states = ["finding-search-page", "fetching-search-page", "detecting-containers", "detecting-fields", "validating-results"]
            if guided.get("detectionStatus") != "working" or not isinstance(guided.get("config"), dict) or int((guided.get("diagnostics") or {}).get("validResults") or 0) < 1:
                guided.update({"sourceActive": False, "states": [*states, "failed"]})
                response(handler, HTTPStatus.OK, guided)
                return True
            name = str(payload.get("sourceName") or urlparse(str(payload.get("siteUrl") or "")).hostname or "Custom source").strip()
            config = validate_authorized_config(guided["config"])
            base_url = f"https://{config['allowedDomain']}"
            existing_source = next((item for item in LIBRARY.list_sources() if urlparse(str(item.get("base_url") or "")).hostname == config["allowedDomain"]), None)
            source = LIBRARY.save_source({"id": existing_source["id"] if existing_source else None, "name": name, "base_url": base_url, "enabled": True, "priority": int(payload.get("priority") or (existing_source or {}).get("priority") or 100), "parser_type": "custom-authorized", "config": config})
            LIBRARY.record_source_check(source["id"], "Working", json.dumps({"validResults": guided["diagnostics"]["validResults"], "mode": "site-auto-setup"}))
            apply_persisted_configuration()
            guided.update({"source": source, "sourceActive": True, "states": [*states, "saving-source", "testing-source", "active"]})
            response(handler, HTTPStatus.OK, guided)
        elif route_path == "/api/admin/setup/sources/live-preview":
            preview = live_preview(
                payload.get("livePageUrl"), payload.get("config") if isinstance(payload.get("config"), dict) else {},
                str(payload.get("sourceName") or "Custom Authorized Source"), timeout=payload.get("requestTimeout"),
                allow_private_network=bool(payload.get("allowPrivateNetwork")),
                auth=payload.get("auth") if isinstance(payload.get("auth"), dict) else {},
                render_mode=str(payload.get("renderMode") or "auto"),
            )
            response(handler, HTTPStatus.OK, preview)
        elif route_path == "/api/admin/setup/sources/delete":
            source_id = str(payload.get("id") or "")
            if not source_id: raise ValueError("Source id is required")
            LIBRARY.delete_source(source_id); apply_persisted_configuration()
            response(handler, HTTPStatus.OK, {"ok": True})
        elif route_path == "/api/admin/setup/sources/test":
            source_id = str(payload.get("id") or "")
            source = next((item for item in LIBRARY.list_sources() if item["id"] == source_id), None)
            if not source: raise ValueError("Source not found")
            if source.get("parser_type") == "custom-authorized":
                items, diagnostics = search_authorized_source(source, str(payload.get("query") or "test"))
                status_map = {"working": "Working", "parser-mismatch": "Parser mismatch", "invalid-normalized-output": "Invalid normalized output", "timed-out": "Timed out", "access-restricted": "Access restricted", "needs-adapter": "Needs adapter"}
                status = "Working" if items else status_map.get(diagnostics.get("parserStatus"), "Reachable but no results")
                LIBRARY.record_source_check(source_id, status, json.dumps(diagnostics, ensure_ascii=False))
                response(handler, HTTPStatus.OK, {"ok": bool(items), "status": status, "diagnostics": diagnostics})
            else:
                try:
                    candidates = search_movie_on_site("test", limit=1, timeout=10, max_html_bytes=1_000_000, site=source["base_url"])
                    if not candidates:
                        raise ValueError("Site is reachable, but its search-page layout is not compatible with this source adapter.")
                    LIBRARY.record_source_check(source_id, "Working")
                    response(handler, HTTPStatus.OK, {"ok": True, "status": "Working"})
                except Exception as exc:
                    LIBRARY.record_source_check(source_id, "Needs adapter", str(exc))
                    response(handler, HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": str(exc)})
        else:
            response(handler, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Admin setup route not found"})
    except LiveFetchError as exc:
        status_code = HTTPStatus.GATEWAY_TIMEOUT if exc.status == "timed-out" else HTTPStatus.UNPROCESSABLE_ENTITY
        response(handler, status_code, {"ok": False, "status": exc.status, "error": str(exc)})
    except (ValueError, OSError, json.JSONDecodeError, LocalAIError) as exc:
        response(handler, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    except sqlite3.Error:
        safe_log_warning("Admin setup database write failed")
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library database is temporarily unavailable."})
    return True


def library_admin_post(handler: BaseHTTPRequestHandler, parsed: Any, route_path: str, payload: dict[str, Any]) -> bool:
    if not route_path.startswith("/api/admin/library/"):
        return False
    if not is_admin(handler, parsed):
        response(handler, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
        return True
    if LIBRARY is None:
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library service is unavailable."})
        return True
    try:
        if route_path in {"/api/admin/library/roots/add", "/api/admin/library/roots/remove"}:
            raw_path = str(payload.get("path") or "")
            media_type = str(payload.get("mediaType") or "").lower()
            if media_type not in {"movie", "tv"}:
                raise ValueError("Choose Movies or TV Shows for this root folder")
            settings = LIBRARY.settings()
            movie_paths = _config_list(settings.get("movie_paths"))
            tv_paths = _config_list(settings.get("tv_paths"))
            if route_path.endswith("/add"):
                target = str(resolve_media_browser_path(raw_path))
                if target in {*movie_paths, *tv_paths}:
                    raise ValueError("This root folder is already configured")
                (movie_paths if media_type == "movie" else tv_paths).append(target)
            else:
                # This only removes the path from the existing configuration;
                # it never deletes or edits a real folder or its files.
                movie_paths = [item for item in movie_paths if item != raw_path]
                tv_paths = [item for item in tv_paths if item != raw_path]
            LIBRARY.update_settings({"movie_paths": movie_paths, "tv_paths": tv_paths})
            apply_persisted_configuration()
            response(handler, HTTPStatus.OK, {"ok": True, "items": configured_media_roots()})
        elif route_path == "/api/admin/library/scan":
            kind = str(payload.get("kind") or "full")
            if kind not in {"full", "quick"}: raise ValueError("Invalid scan type")
            job_id = LIBRARY.start_scan(kind)
            # Launch Jellyfin's asynchronous index refresh at the same time as
            # the local scan.  It is intentionally best-effort: the dashboard
            # still has a useful local result if Jellyfin is restarting.
            jellyfin = trigger_jellyfin_library_refresh()
            response(handler, HTTPStatus.ACCEPTED, {"ok": True, "jobId": job_id, "jellyfin": jellyfin})
        elif route_path.startswith("/api/admin/library/scan/"):
            item_id = route_path.rsplit("/", 1)[-1]
            response(handler, HTTPStatus.ACCEPTED, {"ok": True, "jobId": LIBRARY.start_scan("single", item_id=item_id)})
        elif route_path.startswith("/api/admin/library/refresh/"):
            item_id = route_path.rsplit("/", 1)[-1]
            response(handler, HTTPStatus.ACCEPTED, {"ok": True, "jobId": LIBRARY.start_scan("refresh", item_id=item_id, refresh_metadata=True)})
        elif route_path == "/api/admin/library/manual-match":
            item_id, tmdb_id = str(payload.get("itemId") or ""), int(payload.get("tmdbId") or 0)
            if not item_id or not tmdb_id: raise ValueError("itemId and tmdbId are required")
            LIBRARY.manual_match(item_id, tmdb_id)
            response(handler, HTTPStatus.OK, {"ok": True})
        elif route_path == "/api/admin/library/tmdb-search":
            media_type = str(payload.get("type") or "")
            query = str(payload.get("query") or "").strip()
            if media_type not in {"movie", "tv"} or not query: raise ValueError("type and query are required")
            response(handler, HTTPStatus.OK, {"ok": True, "items": LIBRARY.search_tmdb(media_type, query)})
        elif route_path == "/api/admin/library/rename-preview":
            item_id = str(payload.get("itemId") or "")
            if not item_id: raise ValueError("itemId is required")
            response(handler, HTTPStatus.OK, {"ok": True, "plan": LIBRARY.rename_preview(item_id)})
        elif route_path == "/api/admin/library/rename":
            item_id = str(payload.get("itemId") or "")
            if not item_id or payload.get("confirmed") is not True: raise ValueError("itemId and rename confirmation are required")
            response(handler, HTTPStatus.OK, {"ok": True, **LIBRARY.rename_matched_files(item_id)})
        elif route_path.startswith("/api/admin/library/ignore/"):
            item_id = route_path.rsplit("/", 1)[-1]
            with LIBRARY._connection() as db: db.execute("UPDATE media_items SET ignored=1 WHERE id=?", (item_id,))
            response(handler, HTTPStatus.OK, {"ok": True})
        else:
            response(handler, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Admin library route not found"})
    except (ValueError, RuntimeError) as exc:
        response(handler, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
    except sqlite3.Error:
        safe_log_warning("Library admin database write failed")
        response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "Library database is temporarily unavailable."})
    return True


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Reject overload instead of creating an unbounded handler thread."""

    def __init__(self, *args: Any, max_workers: int = 32, **kwargs: Any) -> None:
        self._request_slots = threading.BoundedSemaphore(max(1, max_workers))
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\nConnection: close\r\n"
                    b"Content-Length: 53\r\n\r\n"
                    b'{"ok":false,"error":"Server is busy; retry shortly."}'
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


class AppHandler(BaseHTTPRequestHandler):
    server_version = "EvidenceLinkWeb/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        message = fmt % args
        message = re.sub(r"https?://[^\s\"']+", lambda match: redact_url(match.group(0)), message)
        # HTTP request logging is useful for status diagnostics, but query
        # strings may contain short-lived signed URLs or access tokens.
        message = re.sub(r'("(?:GET|POST|PUT|DELETE|HEAD)\s+)([^\s?]+)\?[^\s]+', r"\1\2?[redacted]", message)
        LOG.info("%s - %s", self.address_string(), message)

    def do_OPTIONS(self) -> None:
        parsed = urlparse(self.path)
        route_path = normalized_app_path(parsed.path)
        if route_path == HLS_PROXY_PATH:
            handle_hls_proxy_options(self)
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route_path = normalized_app_path(parsed.path)
        if route_path == HLS_PROXY_PATH:
            handle_hls_proxy_get(self, parsed)
            return
        if route_path == "/stream":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            raw = STREAM_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("cache-control", "no-store")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if route_path == "/api/stream/search":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            q = parse_qs(parsed.query).get("q", [""])[0].strip()
            try:
                response(self, HTTPStatus.OK, search_hdplay4u(q))
            except StreamAdapterError as exc:
                response(self, HTTPStatus(exc.status), {"ok": False, "code": exc.code, "error": str(exc)})
            return
        if route_path == "/api/stream/download":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            params = parse_qs(parsed.query)
            stream_url = params.get("url", [""])[0].strip()
            referer = params.get("referer", [DEFAULT_STREAM_REFERER])[0].strip()
            origin = params.get("origin", [DEFAULT_STREAM_ORIGIN])[0].strip()
            title = params.get("title", ["stream"])[0].strip()
            ua = self.headers.get("User-Agent") or DEFAULT_STREAM_USER_AGENT
            stream_mp4_remux(self, stream_url, referer=referer, origin=origin, user_agent=ua, title=title)
            return
        # Admin setup and adapter setup are intentionally unavailable for now.
        # Redirect old bookmarks to the main index instead of rendering its SPA view.
        if route_path in {"/setup", "/adapters"}:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", f"{APP_BASE_PATH}/")
            self.send_header("cache-control", "no-store")
            self.end_headers()
            return
        if route_path == "/":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            raw = HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("cache-control", "no-store")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if route_path == "/health":
            response(self, HTTPStatus.OK, {"ok": True})
            return
        if route_path == "/api/wallpapers":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            response(self, HTTPStatus.OK, {"ok": True, "images": tmdb_backdrop_urls()})
            return
        if route_path == "/api/recommendations":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            category = parse_qs(parsed.query).get("category", ["trending"])[0].strip().lower()
            response(self, HTTPStatus.OK, {"ok": True, **tmdb_recommendations(category)})
            return
        if route_path == "/api/tmdb-image":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            image_url = parse_qs(parsed.query).get("url", [""])[0].strip()
            image_path = parse_qs(parsed.query).get("path", [""])[0].strip()
            # Library cards send only an image path.  Constructing the host
            # here keeps clients from receiving TMDB credentials or raw URLs.
            if image_path and re.fullmatch(r"w(?:154|342|500|780|1280)/[-A-Za-z0-9_.]+", image_path):
                image_url = f"https://image.tmdb.org/t/p/{image_path}"
            image_host = urlparse(image_url).hostname or ""
            if not image_url.startswith("https://") or image_host != "image.tmdb.org":
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid poster URL"})
                return
            try:
                request = Request(image_url, headers={"user-agent": "EvidenceLinkHelper/1.0"})
                with urlopen(request, timeout=10) as handle:
                    content_type = str(handle.headers.get("content-type") or "").split(";", 1)[0]
                    raw = handle.read(5_000_000)
                if not content_type.startswith("image/"):
                    raise ValueError("TMDB response was not an image")
            except Exception as exc:
                safe_log_warning("TMDB image fetch failed", exc)
                response(self, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "Poster is temporarily unavailable."})
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(raw)))
            self.send_header("cache-control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(raw)
            return
        if route_path == "/api/search":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            query = parse_qs(parsed.query).get("q", [""])[0].strip()
            if not query:
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Name required"})
                return
            episode_target = episode_target_from_query(query)
            # Index sites commonly only expose the show page, not an SxxExx result.
            # A title year is useful for matching, but many such indexes omit it from
            # their search index (for example: "The Boys", not "The Boys 2019").
            search_query = episode_search_fallback(query) if episode_target else query
            try:
                candidates: list[Any] = []; custom_diagnostics: dict[str, dict[str, Any]] = {}; adapter_failures: list[dict[str, str]] = []
                candidates, custom_diagnostics, adapter_failures = search_all_configured_sources(search_query)
                candidates = merge_search_candidates(candidates)
                # Most index sites have one show page, not a page per episode. Retry
                # the title alone if its year was not indexed by the source.
                if not candidates and episode_target:
                    title_only = re.sub(r"\b(?:19|20)\d{2}\b", " ", search_query)
                    title_only = re.sub(r"\s+", " ", title_only).strip()
                    if title_only and title_only != search_query:
                        candidates, custom_diagnostics, adapter_failures = search_all_configured_sources(title_only)
                        candidates = merge_search_candidates(candidates)
                        if candidates:
                            search_query = title_only
            except Exception as exc:
                response(self, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return
            first_url = (candidates[0].get("url", "") if candidates and isinstance(candidates[0], dict) else (candidates[0].url if candidates else ""))
            source_host = urlparse(first_url).netloc if first_url else ""
            source_rows = LIBRARY.list_sources() if LIBRARY else []
            source_summary = [
                {
                    "name": source["name"], "url": source["base_url"], "enabled": source["enabled"],
                    "results": sum(1 for candidate in candidates if (candidate.get("source", "") if isinstance(candidate, dict) else candidate.source).rstrip("/") == source["base_url"].rstrip("/")),
                    "diagnostics": custom_diagnostics.get(source["id"]) if source.get("parser_type") == "custom-authorized" else None,
                }
                for source in source_rows
            ]
            source_summary.extend([{"id": adapter["id"], "name": adapter["name"], "url": "https://"+adapter["domains"][0], "enabled": adapter["enabled"], "results": sum(1 for candidate in candidates if isinstance(candidate, dict) and candidate.get("source_id") == adapter["id"]), "health": adapter.get("health", {}).get("status", "Working")} for adapter in ENABLED_ADAPTERS])
            # Quality is now chosen within a release card. Do not start a
            # speculative 1080p workflow while the user may choose another
            # quality; it would compete with the focused lookup.
            contents, legacy_candidates = aggregate_search_response(candidates, query)
            response(
                self,
                HTTPStatus.OK,
                {
                    "ok": True,
                    # `contents` is the new backend contract. `candidates` is
                    # intentionally a compatibility adapter for the current UI.
                    "contents": serialize_contents(contents),
                    "candidates": legacy_candidates,
                    "source": source_host,
                    "sources": source_summary,
                    "adapterFailures": adapter_failures,
                    "episodeTarget": episode_target,
                    "searchedAsShow": bool(episode_target and search_query != query),
                },
            )
            return
        response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route_path = normalized_app_path(parsed.path)
        length = int(self.headers.get("content-length") or "0")
        if length > 16_384:
            response(self, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Request too large"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON"})
            return

        if route_path == "/api/stream/capture":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            target_url = str(payload.get("url") or "").strip()
            referer = str(payload.get("referer") or DEFAULT_STREAM_REFERER).strip()
            origin = str(payload.get("origin") or DEFAULT_STREAM_ORIGIN).strip()
            ua = str(payload.get("user_agent") or self.headers.get("User-Agent") or DEFAULT_STREAM_USER_AGENT).strip()
            try:
                captured = capture_stream_manifest(target_url, referer=referer, origin=origin, user_agent=ua)
                response(self, HTTPStatus.OK, captured)
            except StreamAdapterError as exc:
                response(self, HTTPStatus(exc.status), {"ok": False, "code": exc.code, "error": str(exc)})
            return

        if route_path.startswith("/api/adapters/"):
            if not is_admin(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
                return
            try:
                if route_path == "/api/adapters/analyze":
                    response(self, HTTPStatus.OK, {"ok": True, **analyze_adapter(payload)})
                elif route_path in {"/api/adapters/test", "/api/adapters/retest"}:
                    adapter = payload.get("adapter")
                    if not isinstance(adapter, dict): raise ValueError("Adapter JSON required")
                    # Retest reuses the supplied example URL but does not persist or contact any adapter domain not explicitly supplied.
                    test_payload = {"siteName": adapter.get("name", "Adapter"), "mainSiteUrl": "https://" + str((adapter.get("domains") or [""])[0]), "examplePageUrl": payload.get("examplePageUrl"), "expectedQuality": payload.get("expectedQuality", "")}
                    result = analyze_adapter(test_payload)
                    if route_path == "/api/adapters/retest" and payload.get("adapterId"):
                        stored = ADAPTERS.get(str(payload["adapterId"]))
                        if stored:
                            passed = bool(result.get("report", {}).get("ready_to_save"))
                            stored["maker"] = result.get("adapter", {}).get("maker", stored.get("maker", {}))
                            stored["health"] = {"status": "Working" if passed else "Failed", "last_test_status": "passed" if passed else "failed", "last_tested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
                            ADAPTERS.replace(stored); ENABLED_ADAPTERS[:] = ADAPTERS.list()
                    response(self, HTTPStatus.OK, {"ok": True, **result})
                elif route_path == "/api/adapters/save":
                    adapter = payload.get("adapter")
                    if not isinstance(adapter, dict): raise ValueError("Adapter JSON required")
                    mode = str(payload.get("saveMode") or "")
                    ident = adapter_id(str(adapter.get("id") or adapter.get("name") or ""))
                    exists = ADAPTERS.get(ident)
                    if exists and not mode:
                        response(self, HTTPStatus.CONFLICT, {"ok": False, "error": "Adapter ID already exists", "adapterId": ident, "existing": {"name": exists.get("name"), "file_name": f"{ident}.json"}})
                        return
                    if mode == "new" and exists:
                        base, suffix = ident, 2
                        while ADAPTERS.get(f"{base}_{suffix}"):
                            suffix += 1
                        adapter["id"] = f"{base}_{suffix}"
                    ready = bool(adapter.get("maker", {}).get("ready_to_save"))
                    if adapter.get("maker", {}).get("workflow_verified") is False:
                        raise ValueError("A verified final file workflow is required before saving this source")
                    requested_enabled = bool(adapter.get("enabled", True))
                    enabled = requested_enabled and ready
                    adapter["enabled"] = enabled
                    adapter["health"] = {
                        "status": "Working" if enabled else ("Disabled" if not requested_enabled else "Needs retest"),
                        "last_test_status": "passed" if ready else "needs_retest",
                        "last_tested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    saved = ADAPTERS.replace(adapter) if exists and mode == "update" else ADAPTERS.save(adapter)
                    ENABLED_ADAPTERS[:] = ADAPTERS.list()
                    response(self, HTTPStatus.CREATED, {"ok": True, "adapter": saved, "file_name": f"{saved['id']}.json", "storage_location": f"adapters/{saved['id']}.json", "main_search_enabled": bool(saved.get("enabled"))})
                elif route_path == "/api/adapters/toggle":
                    stored = ADAPTERS.get(str(payload.get("adapterId") or ""))
                    if not stored: raise ValueError("Adapter not found")
                    stored["enabled"] = bool(payload.get("enabled"))
                    health = stored.setdefault("health", {}); health["status"] = "Working" if stored["enabled"] and health.get("last_test_status") == "passed" else "Disabled"
                    ADAPTERS.replace(stored); ENABLED_ADAPTERS[:] = ADAPTERS.list()
                    response(self, HTTPStatus.OK, {"ok": True, "adapter": stored})
                elif route_path == "/api/adapters/delete":
                    ADAPTERS.delete(str(payload.get("adapterId") or "")); ENABLED_ADAPTERS[:] = ADAPTERS.list()
                    response(self, HTTPStatus.OK, {"ok": True})
                else:
                    response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Adapter route not found"})
            except (ValueError, RuntimeError) as exc:
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        if route_path not in {"/api/find", "/api/resolve"}:
            response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
            return
        if not is_authorized(self, parsed):
            response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
            return

        if route_path == "/api/resolve":
            url = str(payload.get("url") or payload.get("resolve_url") or "").strip()
            quality = str(payload.get("quality") or "").strip()
            label = str(payload.get("label") or payload.get("variant") or "").strip()
            kind = str(payload.get("kind") or "").strip()
            if not url.startswith("http"):
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing link source"})
                return
            try:
                best = resolve_inner_link(url, timeout=12)
            except Exception as exc:
                if LIBRARY is not None:
                    LIBRARY.log_admin_event("resolver_failure", "Resolver request failed", url, str(exc))
                response(self, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return
            if not best or is_intermediate_url(best):
                if LIBRARY is not None:
                    LIBRARY.log_admin_event("broken_link", "Direct link could not be resolved", url, "Direct link not found")
                response(self, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "Direct link not found"})
                return
            size_label = size_from_url_bytes(best, url) or size_from_text(label, quality) or "unknown"
            # A "GB/E" label describes an individual episode, not the ZIP
            # archive.  Do not relabel a season pack as an episode-sized file
            # when its host does not expose a total byte count.
            if kind == "Season Zip" and size_label.endswith("/E"):
                size_label = "ZIP size unavailable"
            resolved_referer = safe_stream_header_url(url)
            resolved_origin = origin_for_url(resolved_referer)
            resolve_payload: dict[str, Any] = {"ok": True, "url": best, "size": size_label}
            if resolved_referer:
                resolve_payload["referer"] = resolved_referer
            if resolved_origin:
                resolve_payload["origin"] = resolved_origin
            response(self, HTTPStatus.OK, resolve_payload)
            return

        content_id = str(payload.get("contentId") or "").strip()
        variant_id = str(payload.get("variantId") or "").strip()
        query = str(payload.get("query") or "").strip()
        requested_episode = payload.get("episodeTarget") or episode_target_from_query(query)
        requested_season = payload.get("seasonTarget")
        if not isinstance(requested_episode, dict):
            requested_episode = None
        elif not isinstance(requested_episode.get("season"), (int, float, str)) or not isinstance(requested_episode.get("episode"), (int, float, str)):
            requested_episode = None
        else:
            try:
                requested_episode = {"season": int(requested_episode["season"]), "episode": int(requested_episode["episode"])}
            except (TypeError, ValueError):
                requested_episode = None
        if not isinstance(requested_season, (int, float, str)):
            requested_season = None
        else:
            try:
                requested_season = int(requested_season)
                if not 1 <= requested_season <= 99:
                    requested_season = None
            except (TypeError, ValueError):
                requested_season = None
        candidate_payload = payload.get("candidate") or {}
        content_variant_request = bool(content_id or variant_id)
        if content_variant_request:
            if not content_id or not variant_id:
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "contentId and variantId are required together"})
                return
            candidate_payload = candidate_for_content_variant(content_id, variant_id) or {}
            if not candidate_payload:
                response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Content variant has expired; search again"})
                return
        if content_variant_request:
            try:
                quality = selected_content_variant_quality(payload.get("quality"), candidate_payload)
            except ValueError as exc:
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
        else:
            quality = str(payload.get("quality") or candidate_payload.get("selected_quality") or "1080p").strip()
        title = str(candidate_payload.get("title") or "").strip()
        url = str(candidate_payload.get("url") or "").strip()
        # New callers identify a normalized content/variant; the legacy UI
        # still supplies a query plus a candidate during the transition.
        if not query and content_id:
            query = title
        if not query or not title or not url.startswith("http"):
            response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing selected result"})
            return
        if candidate_payload.get("adapter_type") == "generated-adapter":
            adapter = next((item for item in enabled_saved_adapters() if item["id"] == candidate_payload.get("source_id")), None)
            if not adapter:
                response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": "Adapter is disabled, invalid, or needs retesting"}); return
            try:
                prefetch_key = workflow_prefetch_key(adapter["id"], url, quality)
                cached_workflow = WORKFLOW_PREFETCH_CACHE.get(prefetch_key)
                if cached_workflow and time.time() - cached_workflow[0] < WORKFLOW_PREFETCH_CACHE_SECONDS:
                    cached_payload = dict(cached_workflow[1])
                    cached_payload["cached"] = True
                    response(self, HTTPStatus.OK, cached_payload)
                    return
                adapter_runtime = SiteAdapter(adapter)
                links = adapter_runtime.find_links(url, quality)
                for link in links:
                    link.update({"source": f"adapter:{adapter['id']}", "source_name": adapter["name"], "temporary": True})
                # Preserve the existing configuration-driven adapter response
                # whenever it produced verified links.  The internal workflow
                # engine is an explicit, configured fallback—not a replacement
                # for the working Find Links path and never a local HTTP call.
                if not links and analyzer_enabled_for(url, adapter):
                    workflow = analyze_movie_workflow(
                        "https://" + str((adapter.get("domains") or [urlparse(url).hostname or ""])[0]),
                        url,
                        None if quality.lower() in {"all", "*"} else quality,
                    )
                    response(self, HTTPStatus.OK, normalize_workflow_result(
                        workflow, f"adapter:{adapter['id']}", adapter["name"], is_admin(self, parsed)
                    ))
                    return
                response(self, HTTPStatus.OK, {
                    "ok": True,
                    "links": [enrich_delivery_link(link) for link in links],
                    "message": "" if links else adapter_runtime.last_find_reason,
                    "debug": [],
                    "cached": False,
                    "temporary": True,
                })
            except Exception as exc:
                response(self, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": f"{adapter['name']} adapter failed: {exc}"})
            return
        # Generic authorized sources already normalize a public URL during
        # search.  Their result must not be sent through the legacy resolver.
        custom_result = candidate_payload.get("custom_result")
        if candidate_payload.get("adapter_type") == "custom-authorized":
            if not isinstance(custom_result, dict):
                response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": "Invalid normalized output"})
                return
            public_url = str(custom_result.get("publicUrl") or "")
            parsed_public = urlparse(public_url)
            if parsed_public.scheme not in {"http", "https"} or not parsed_public.hostname:
                response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": "Invalid URL in custom source result"})
                return
            source_name = str(custom_result.get("sourceBadge") or candidate_payload.get("source_name") or "Custom Authorized Source")
            source_id = str(candidate_payload.get("source_id") or custom_result.get("sourceId") or "")
            source = next((item for item in (LIBRARY.list_sources() if LIBRARY else []) if str(item.get("id")) == source_id), None)
            if not source:
                response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": "Configured source was not found"})
                return
            resolved = resolve_authorized_result(source, public_url)
            if not resolved.get("success"):
                if LIBRARY:
                    LIBRARY.log_admin_event("resolver_failure", "Authorized source delivery path was not found", public_url, json.dumps({"sourceId": source_id, "trail": resolved.get("trail", [])})[:2000])
                response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": resolved.get("message") or "Delivery path could not be resolved"})
                return
            public_url = str(resolved["url"])
            response(self, HTTPStatus.OK, {"ok": True, "links": [enrich_delivery_link({
                "quality": str(custom_result.get("quality") or "Unknown"), "quality_label": str(custom_result.get("quality") or "Unknown"),
                "size": str(custom_result.get("fileSize") or "Unknown"), "url": public_url,
                "source": str(candidate_payload.get("source") or ""), "source_name": source_name,
                "variant": str(custom_result.get("filename") or ""), "provider": str(custom_result.get("providerName") or ""),
                "page_url": str(custom_result.get("pageUrl") or ""), "confidence": str(custom_result.get("confidence") or "low"),
            })], "debug": [], "cached": False, "episodeTarget": requested_episode, "seasonTarget": requested_season, "episodeFallback": False})
            return
        # The Season ZIP action is scoped to one season. A source result that
        # explicitly names another season must never be resolved as a fallback.
        # This also protects direct API callers from bypassing the UI filter.
        candidate_season = explicit_season_in_candidate(title, url)
        if requested_season and candidate_season is not None and candidate_season != requested_season:
            response(
                self,
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": (
                        f"Source result is Season {candidate_season}, not requested "
                        f"Season {requested_season}."
                    ),
                },
            )
            return

        cache_key = json.dumps(
            {
                "query": query.lower(),
                "quality": quality.lower(),
                "title": title,
                "url": url,
                "episode": requested_episode,
                "season": requested_season,
            },
            sort_keys=True,
        )
        cached = FIND_RESULT_CACHE.get(cache_key)
        now = time.time()
        if cached and now - cached[0] < FIND_CACHE_SECONDS:
            payload = dict(cached[1])
            payload["cached"] = True
            response(self, HTTPStatus.OK, payload)
            return

        qualities = quality_targets(quality)
        links_by_key: dict[str, dict[str, str]] = {}
        debug: list[dict[str, str]] = []
        # ``candidate.source`` is the configured index site, while ``url`` is
        # its individual result page.  Keep both: the former is what a user
        # needs to identify in the Delivery Links panel.
        candidate_source = str(candidate_payload.get("source") or "").strip().rstrip("/")
        candidate = Candidate(title=title, url=url, source=candidate_source)
        delivery_source_url = candidate.source or candidate.url
        delivery_source_name = source_name_for_url(delivery_source_url)
        series_mode = is_series_candidate(candidate)
        try:
            for item_quality in qualities:
                if series_mode:
                    if is_fxlinks_url(candidate.url):
                        listing_links = [
                            type(
                                "ListingLink",
                                (),
                                {"href": candidate.url, "section": title, "text": title},
                            )()
                        ]
                    else:
                        listing_links = find_listing_links(candidate.url, item_quality, 12, 2_000_000)
                    if listing_links:
                        def _fetch_series_options(item_link: Any) -> list[dict[str, str]]:
                            opts = fxlinks_listing_options(item_link.href, timeout=6)
                            if not opts:
                                return [
                                    {
                                        "url": "",
                                        "listing": item_link.href,
                                        "label": compact_label(item_link.section, item_link.text),
                                        "source": delivery_source_url,
                                        "pending": True,
                                    }
                                ]
                            return opts

                        with concurrent.futures.ThreadPoolExecutor(
                            max_workers=min(6, max(1, len(listing_links)))
                        ) as executor:
                            results_by_link = list(executor.map(_fetch_series_options, listing_links))

                        for link, listing_options in zip(listing_links, results_by_link):
                            for option in listing_options:
                                row = type(
                                    "MetaRow",
                                    (),
                                    {
                                        "section": compact_label(link.section, option.get("label", "")),
                                        "listing_link": option.get("listing") or link.href,
                                        "landing_page": link.href,
                                        "instant_link": option.get("listing", ""),
                                        "final_wrapper": option.get("listing", ""),
                                        "final_inner_url": option.get("url", ""),
                                        "content_length": "",
                                        "title": title,
                                    },
                                )()
                                best = option.get("url", "")
                                meta = series_meta(row)
                                size_label = size_from_text(
                                    compact_label(link.section, option.get("label", "")),
                                    item_quality,
                                ) or "unknown"
                                if size_label.endswith("/E"):
                                    if meta.get("kind") == "Season Zip":
                                        size_label = "tap for size"
                                    else:
                                        size_label = f"approx {size_label}"
                                link_key = "|".join(
                                    str(value)
                                    for value in (
                                        item_quality.lower(),
                                        meta.get("season") or "",
                                        meta.get("kind") or "",
                                        size_label,
                                        option.get("listing") or link.href,
                                    )
                                )
                                links_by_key[link_key] = {
                                    "quality": item_quality,
                                    "size": size_label,
                                    "url": best,
                                    "resolve_url": option.get("listing") or link.href,
                                    "pending": True,
                                    "source": delivery_source_url,
                                    "listing": option.get("listing") or link.href,
                                    "variant": compact_label(link.section, option.get("label", "")),
                                    "episode_exact": is_exact_episode_link(meta, requested_episode),
                                    **meta,
                                }
                        continue
                fast_options = fast_listing_options(candidate, item_quality, timeout=6, max_options=3)
                if fast_options:
                    for item in fast_options:
                        item["source"] = delivery_source_url
                        link_key = item["url"]
                        links_by_key[link_key] = item
                    continue
                rows = build_evidence(
                    query=query,
                    candidate=candidate,
                    quality=item_quality,
                    timeout=5,
                    max_hops=8,
                    max_html_bytes=2_000_000,
                    max_direct_links=0 if series_mode else 3,
                    max_listing_workers=0 if series_mode else 8,
                    listing_delay=2.5 if series_mode else 0,
                )
                debug.extend(asdict(row) for row in rows)
                for row in rows:
                    best = find_best_link(row)
                    if not best:
                        continue
                    if is_intermediate_url(best):
                        continue
                    size_label = best_size_label(row, item_quality, best)
                    meta = series_meta(row)
                    link_key = "|".join(
                        str(value)
                        for value in (
                            item_quality.lower(),
                            meta.get("season") or "",
                            meta.get("kind") or "",
                            size_label,
                        )
                    )
                    if not meta.get("season") and not meta.get("kind"):
                        link_key = best
                    item = {
                        "quality": item_quality,
                        "size": size_label,
                        "url": best,
                        "source": delivery_source_url,
                        "listing": row.listing_link,
                        "variant": link_variant_label(row),
                        "episode_exact": is_exact_episode_link(meta, requested_episode),
                        **meta,
                    }
                    existing = links_by_key.get(link_key)
                    if existing and link_resolution_score(existing["url"]) >= link_resolution_score(best):
                        continue
                    links_by_key[link_key] = item
        except Exception as exc:
            # A source failure is not a user decision.  Keep its diagnostic
            # server-side and continue with the next aggregated source below.
            debug.append({"source": delivery_source_url, "error": str(exc)})
        links = list(links_by_key.values())
        # Content/variant is the only client-side choice. If the primary
        # generic source cannot produce a verified file, automatically try
        # the remaining sources in their aggregation priority order.
        for fallback_payload in candidate_payload.get("failoverCandidates") or []:
            if links:
                break
            fallback_url = str(fallback_payload.get("url") or "").strip()
            fallback_title = str(fallback_payload.get("title") or title).strip()
            if not fallback_url.startswith("http"):
                continue
            fallback_source_url = str(fallback_payload.get("source") or "").strip().rstrip("/")
            fallback_candidate = Candidate(title=fallback_title, url=fallback_url, source=fallback_source_url)
            if is_series_candidate(fallback_candidate):
                continue
            try:
                for item_quality in qualities:
                    options = fast_listing_options(fallback_candidate, item_quality, timeout=6, max_options=3)
                    if options:
                        for item in options:
                            item["source"] = fallback_source_url or fallback_url
                            links_by_key[item["url"]] = item
                        continue
                    rows = build_evidence(
                        query=query, candidate=fallback_candidate, quality=item_quality,
                        timeout=5, max_hops=8, max_html_bytes=2_000_000,
                        max_direct_links=3, max_listing_workers=8,
                    )
                    debug.extend(asdict(row) for row in rows)
                    for row in rows:
                        best = find_best_link(row)
                        if not best or is_intermediate_url(best):
                            continue
                        item = {
                            "quality": item_quality,
                            "size": best_size_label(row, item_quality, best),
                            "url": best,
                            "source": fallback_source_url or fallback_url,
                            "listing": row.listing_link,
                            "variant": link_variant_label(row),
                            "episode_exact": is_exact_episode_link(series_meta(row), requested_episode),
                            **series_meta(row),
                        }
                        links_by_key[best] = item
            except Exception as exc:
                debug.append({"source": fallback_source_url or fallback_url, "error": str(exc)})
            links = list(links_by_key.values())
            if links:
                delivery_source_url = fallback_source_url or fallback_url
                delivery_source_name = source_name_for_url(delivery_source_url)
        for item in links:
            # Do not use the final file host (for example Google Drive) here:
            # this badge identifies the content source selected before Find
            # Links was pressed.
            item["source"] = delivery_source_url
            item["source_name"] = delivery_source_name
            item["quality_label"] = media_quality_label(
                item.get("quality", ""), item.get("variant", ""), title
            ) or item.get("quality", "")
        exact_episode_links = [item for item in links if item.get("episode_exact")]
        # Never label a season zip/show page as a direct episode result. If the
        # source does not publish individual episode entries, retain its usable
        # pack/show links as an explicitly labelled fallback.
        episode_fallback = bool(requested_episode and not exact_episode_links)
        if exact_episode_links:
            links = exact_episode_links
        if requested_season:
            # A season button must never return a mixed bundle of episode links,
            # whole-show packs, or another season's ZIP.
            links = [
                item for item in links
                if item.get("kind") == "Season Zip"
                and season_number_from_meta(item) == requested_season
            ]
        captured_manifests = sanitize_captured_manifests(
            payload.get("capturedManifests") or candidate_payload.get("capturedManifests")
        )
        find_payload: dict[str, Any] = {
            "ok": True,
            "links": [enrich_delivery_link(item) for item in sort_links(links)],
            "debug": debug,
            "cached": False,
            "episodeTarget": requested_episode,
            "seasonTarget": requested_season,
            "episodeFallback": episode_fallback,
        }
        if captured_manifests:
            find_payload["capturedManifests"] = captured_manifests
        FIND_RESULT_CACHE[cache_key] = (time.time(), find_payload)
        response(self, HTTPStatus.OK, find_payload)


def main() -> int:
    global ACCESS_TOKEN, TMDB_API_KEY, MEDIA_LIBRARY_PATHS, JELLYFIN_URL, JELLYFIN_API_KEY, LIBRARY, ADMIN_TOKEN
    parser = argparse.ArgumentParser(description="Run the Evidence Link Helper web UI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token", default="", help="Optional access token for public hosting.")
    parser.add_argument(
        "--tmdb-api-key",
        default=os.environ.get("TMDB_API_KEY", ""),
        help="Optional TMDB API key for search result posters.",
    )
    parser.add_argument(
        "--media-paths",
        default=os.environ.get("JELLYFIN_MEDIA_PATHS", ",".join(DEFAULT_MEDIA_LIBRARY_PATHS)),
        help="Comma-separated Jellyfin/rclone media roots used to mark search results available or missing.",
    )
    parser.add_argument(
        "--jellyfin-url",
        default=os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096"),
        help="Jellyfin server URL used for accurate library availability checks.",
    )
    parser.add_argument(
        "--jellyfin-api-key",
        default=os.environ.get("JELLYFIN_API_KEY", ""),
        help="Jellyfin API key. If omitted, the app tries the local Jellyfin ApiKeys database.",
    )
    args = parser.parse_args()
    migrate_verified_onboarding_adapters()
    ACCESS_TOKEN = args.token.strip()
    ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()
    configure_analyzer_domains(os.environ.get("WORKFLOW_ANALYZER_DOMAINS", ""))
    TMDB_API_KEY = args.tmdb_api_key.strip()
    JELLYFIN_URL = args.jellyfin_url.strip().rstrip("/")
    JELLYFIN_API_KEY = args.jellyfin_api_key.strip() or jellyfin_api_key_from_db()
    MEDIA_LIBRARY_PATHS = [
        path.strip()
        for path in args.media_paths.split(",")
        if path.strip() and Path(path.strip()).expanduser().exists()
    ]
    LIBRARY = LibraryService(TMDB_API_KEY)
    apply_persisted_configuration()
    def auto_sync_loop() -> None:
        global AUTO_SYNC_LAST_RUN
        while True:
            try:
                interval = int((LIBRARY.settings().get("auto_sync_minutes") if LIBRARY else 0) or 0)
                if interval and time.time() - AUTO_SYNC_LAST_RUN >= interval * 60:
                    if LIBRARY is not None:
                        LIBRARY.start_scan("quick")
                        trigger_jellyfin_library_refresh()
                        AUTO_SYNC_LAST_RUN = time.time()
            except RuntimeError:
                # An admin-started scan is already running; try again on the
                # next interval without creating a second concurrent scan.
                pass
            except Exception as exc:
                print(f"Scheduled library sync failed: {exc}")
            time.sleep(30)
    threading.Thread(target=auto_sync_loop, daemon=True).start()
    httpd = BoundedThreadingHTTPServer(
        (args.host, args.port), AppHandler,
        max_workers=max(1, int(os.environ.get("MAX_HTTP_WORKERS", "32"))),
    )
    print(f"Serving on http://{args.host}:{args.port}")
    if MEDIA_LIBRARY_PATHS:
        print("Media library paths: " + ", ".join(MEDIA_LIBRARY_PATHS))
    if JELLYFIN_URL and JELLYFIN_API_KEY:
        print(f"Jellyfin API enabled: {JELLYFIN_URL}")
    if os.environ.get("LIBRARY_AUTO_SCAN", "false").lower() in {"1", "true", "yes"}:
        try:
            LIBRARY.start_scan("quick")
            print("Started scheduled startup library scan")
        except RuntimeError:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
