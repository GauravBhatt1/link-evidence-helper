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
    "fxlinks.rest",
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
      --rail-w: 236px;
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
       App Shell: Fixed Left Rail (Desktop) + Spacious Stage
       ===================================================================== */
    .shell {
      min-height: 100vh;
      padding: 0 0 0 var(--rail-w);
    }

    .topbar {
      position: fixed;
      inset: 0 auto 0 0;
      z-index: 30;
      width: var(--rail-w);
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      align-items: stretch;
      padding: 24px 18px 20px;
      background: var(--rail);
      border-right: 1px solid var(--line);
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
      border: 1px solid rgba(229, 169, 60, 0.34);
      color: var(--amber);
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

    .status {
      display: inline-flex;
      align-items: flex-start;
      gap: 8px;
      width: 100%;
      min-height: 34px;
      padding: 8px 11px;
      border-radius: var(--r-sm);
      border: 1px solid var(--line);
      background: var(--surface);
      color: var(--ink-secondary);
      font-size: 12px;
      font-weight: 500;
      line-height: 1.35;
      font-variant-numeric: tabular-nums;
      overflow-wrap: anywhere;
    }

    .status::before {
      content: "";
      flex: 0 0 7px;
      width: 7px;
      height: 7px;
      margin-top: 4px;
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

    /* Desktop Left Navigation Rail */
    .app-nav {
      position: fixed;
      top: 86px;
      left: 0;
      z-index: 35;
      width: var(--rail-w);
      display: flex;
      flex-direction: column;
      gap: 3px;
      padding: 0 12px;
    }

    .app-nav button {
      display: flex;
      align-items: center;
      gap: 11px;
      width: 100%;
      min-height: 40px;
      padding: 8px 12px;
      border: 0;
      border-radius: 9px;
      background: transparent;
      color: var(--ink-secondary);
      font-size: 13.5px;
      font-weight: 500;
      text-align: left;
      transition: background-color 140ms var(--ease), color 140ms var(--ease);
    }

    .app-nav button::before {
      content: "";
      flex: 0 0 16px;
      width: 16px;
      height: 16px;
      background-color: currentColor;
      opacity: 0.72;
      -webkit-mask-size: contain;
      mask-size: contain;
      -webkit-mask-repeat: no-repeat;
      mask-repeat: no-repeat;
      -webkit-mask-position: center;
      mask-position: center;
    }

    .app-nav button[data-view="search"]::before {
      -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='11' cy='11' r='7'/%3E%3Cpath d='m21 21-4.3-4.3'/%3E%3C/svg%3E");
      mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='11' cy='11' r='7'/%3E%3Cpath d='m21 21-4.3-4.3'/%3E%3C/svg%3E");
    }
    .app-nav button[data-view="movies"]::before {
      -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect width='18' height='18' x='3' y='3' rx='2'/%3E%3Cpath d='M7 3v18M17 3v18M3 12h18M3 7.5h4M3 16.5h4M17 7.5h4M17 16.5h4'/%3E%3C/svg%3E");
      mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect width='18' height='18' x='3' y='3' rx='2'/%3E%3Cpath d='M7 3v18M17 3v18M3 12h18M3 7.5h4M3 16.5h4M17 7.5h4M17 16.5h4'/%3E%3C/svg%3E");
    }
    .app-nav button[data-view="tv"]::before {
      -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect width='20' height='14' x='2' y='7' rx='2'/%3E%3Cpath d='m17 2-5 5-5-5'/%3E%3C/svg%3E");
      mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Crect width='20' height='14' x='2' y='7' rx='2'/%3E%3Cpath d='m17 2-5 5-5-5'/%3E%3C/svg%3E");
    }
    .app-nav button[data-view="missing"]::before {
      -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='12' cy='12' r='9'/%3E%3Cpath d='M12 8v4M12 16h.01'/%3E%3C/svg%3E");
      mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='12' cy='12' r='9'/%3E%3Cpath d='M12 8v4M12 16h.01'/%3E%3C/svg%3E");
    }
    .app-nav button[data-view="recent"]::before {
      -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='12' cy='12' r='9'/%3E%3Cpath d='M12 7v5l3 2'/%3E%3C/svg%3E");
      mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Ccircle cx='12' cy='12' r='9'/%3E%3Cpath d='M12 7v5l3 2'/%3E%3C/svg%3E");
    }
    .app-nav button[data-view="admin"]::before {
      -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M12.2 2h-.4a2 2 0 0 0-2 2v.2a2 2 0 0 1-1 1.7l-.4.3a2 2 0 0 1-2 0l-.2-.1a2 2 0 0 0-2.7.7l-.2.4a2 2 0 0 0 .7 2.7l.2.1a2 2 0 0 1 1 1.7v.6a2 2 0 0 1-1 1.7l-.2.1a2 2 0 0 0-.7 2.7l.2.4a2 2 0 0 0 2.7.7l.2-.1a2 2 0 0 1 2 0l.4.3a2 2 0 0 1 1 1.7v.2a2 2 0 0 0 2 2h.4a2 2 0 0 0 2-2v-.2a2 2 0 0 1 1-1.7l.4-.3a2 2 0 0 1 2 0l.2.1a2 2 0 0 0 2.7-.7l.2-.4a2 2 0 0 0-.7-2.7l-.2-.1a2 2 0 0 1-1-1.7v-.6a2 2 0 0 1 1-1.7l.2-.1a2 2 0 0 0 .7-2.7l-.2-.4a2 2 0 0 0-2.7-.7l-.2.1a2 2 0 0 1-2 0l-.4-.3a2 2 0 0 1-1-1.7V4a2 2 0 0 0-2-2Z'/%3E%3Ccircle cx='12' cy='12' r='3'/%3E%3C/svg%3E");
      mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M12.2 2h-.4a2 2 0 0 0-2 2v.2a2 2 0 0 1-1 1.7l-.4.3a2 2 0 0 1-2 0l-.2-.1a2 2 0 0 0-2.7.7l-.2.4a2 2 0 0 0 .7 2.7l.2.1a2 2 0 0 1 1 1.7v.6a2 2 0 0 1-1 1.7l-.2.1a2 2 0 0 0-.7 2.7l.2.4a2 2 0 0 0 2.7.7l.2-.1a2 2 0 0 1 2 0l.4.3a2 2 0 0 1 1 1.7v.2a2 2 0 0 0 2 2h.4a2 2 0 0 0 2-2v-.2a2 2 0 0 1 1-1.7l.4-.3a2 2 0 0 1 2 0l.2.1a2 2 0 0 0 2.7-.7l.2-.4a2 2 0 0 0-.7-2.7l-.2-.1a2 2 0 0 1-1-1.7v-.6a2 2 0 0 1 1-1.7l.2-.1a2 2 0 0 0 .7-2.7l-.2-.4a2 2 0 0 0-2.7-.7l-.2.1a2 2 0 0 1-2 0l-.4-.3a2 2 0 0 1-1-1.7V4a2 2 0 0 0-2-2Z'/%3E%3Ccircle cx='12' cy='12' r='3'/%3E%3C/svg%3E");
    }

    .app-nav button[data-view="admin"] {
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px solid var(--line);
      border-radius: 0 0 9px 9px;
    }

    .app-nav button:hover {
      background: rgba(255, 255, 255, 0.05);
      color: var(--ink);
    }

    .app-nav button.active {
      background: var(--surface-elevated);
      color: var(--ink);
      font-weight: 600;
      box-shadow: inset 0 0 0 1px var(--line-strong);
    }

    .app-nav button.active::before {
      color: var(--amber);
      opacity: 1;
    }

    .bottom-nav,
    .mobile-more-menu { display: none; }

    /* =====================================================================
       Main Content Stage
       ===================================================================== */
    .search-workspace,
    .library-view {
      width: 100%;
      max-width: 1080px;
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

    /* Idle Hero Spotlight Layout */
    .search-workspace:has(#welcomePanel:not(.is-hidden)) {
      min-height: 100vh;
      max-width: 820px;
      align-content: center;
      gap: 32px;
      padding-top: 24px;
      padding-bottom: 56px;
    }

    .search-workspace:has(#welcomePanel:not(.is-hidden)) .welcome-panel {
      display: contents;
    }

    .search-workspace:has(#welcomePanel:not(.is-hidden)) .welcome-copy {
      order: -2;
    }

    .search-workspace:has(#welcomePanel:not(.is-hidden)) .search-panel {
      order: -1;
    }

    .search-workspace:has(#welcomePanel:not(.is-hidden)) .workflow-steps {
      order: 0;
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
       Library Poster Wall & Detail Modal
       ===================================================================== */
    .library-view { display: none; }
    .library-view.active { display: block; }

    .library-toolbar {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 18px;
    }

    .library-toolbar h2 {
      margin: 0 auto 0 0;
      font-size: 24px;
      font-weight: 700;
      letter-spacing: -0.03em;
      color: var(--ink);
    }

    .library-stats { display: flex; gap: 6px; flex-wrap: wrap; }

    .library-stat {
      padding: 4px 10px;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: var(--surface);
      color: var(--ink-secondary);
      font-size: 12px;
      font-variant-numeric: tabular-nums;
    }

    .library-filters {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 20px;
      padding: 10px;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
    }

    .library-filters input,
    .library-filters select {
      flex: 0 0 auto;
      width: auto;
      min-width: 140px;
      max-width: 220px;
      min-height: 36px;
      padding: 6px 10px;
      font-size: 13px;
    }

    .library-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
      gap: 18px;
    }

    .library-card {
      min-width: 0;
      padding: 0;
      overflow: hidden;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
      text-align: left;
      transition: transform 200ms var(--ease), border-color 180ms var(--ease), box-shadow 200ms var(--ease);
    }

    .library-card:hover {
      transform: translateY(-4px);
      border-color: var(--line-strong);
      box-shadow: var(--shadow-card);
    }

    .library-poster {
      position: relative;
      width: 100%;
      aspect-ratio: 2 / 3;
      display: grid;
      overflow: hidden;
      background: linear-gradient(155deg, #181c26, #0d0f14);
    }

    .library-card img {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: cover;
      transition: transform 320ms var(--ease);
    }

    .library-card:hover img { transform: scale(1.04); }

    .library-placeholder {
      display: grid;
      place-items: center;
      align-content: center;
      gap: 6px;
      padding: 12px;
      color: var(--ink-muted);
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      text-align: center;
    }

    .library-card-copy {
      display: grid;
      gap: 5px;
      padding: 11px 12px 12px;
    }

    .library-card-title {
      overflow: hidden;
      white-space: nowrap;
      text-overflow: ellipsis;
      font-size: 13.5px;
      font-weight: 650;
      color: var(--ink);
    }

    .library-card-meta {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      color: var(--ink-muted);
      font-size: 11.5px;
      font-variant-numeric: tabular-nums;
    }

    .status-badge {
      display: inline-flex;
      width: max-content;
      padding: 2px 7px;
      border-radius: 5px;
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.05em;
      text-transform: uppercase;
    }
    .status-badge.available, .status-badge.complete { background: var(--emerald-soft); color: #a7f3d0; }
    .status-badge.partial { background: var(--amber-soft); color: #fde68a; }
    .status-badge.missing { background: var(--coral-soft); color: #fecaca; }
    .status-badge.match { background: rgba(255, 255, 255, 0.08); color: var(--ink-secondary); }

    #loadMore { grid-column: 1 / -1; min-height: 46px; }

    .library-empty {
      padding: 56px 20px;
      border: 1px dashed var(--line-strong);
      border-radius: var(--r-md);
      background: var(--surface-sunken);
      color: var(--ink-muted);
      text-align: center;
    }

    /* Detail Modal */
    .library-detail {
      position: fixed;
      inset: 0;
      z-index: 90;
      display: none;
      padding: 28px;
      overflow: auto;
      background: rgba(4, 5, 8, 0.84);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
    }
    .library-detail.open { display: block; }

    .detail-sheet {
      width: min(1020px, 100%);
      margin: 0 auto;
      overflow: hidden;
      border: 1px solid var(--line-strong);
      border-radius: 18px;
      background: var(--surface);
      box-shadow: var(--shadow-pop);
    }

    .detail-hero {
      position: relative;
      min-height: 280px;
      display: grid;
      grid-template-columns: 156px 1fr;
      gap: 24px;
      align-items: center;
      padding: 28px 30px;
      background: #101218 center / cover no-repeat;
    }

    .detail-hero::before {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(180deg, rgba(16, 18, 24, 0.72), rgba(21, 23, 32, 0.98));
    }

    .detail-hero > * { position: relative; }

    .detail-poster {
      width: 156px;
      border-radius: 12px;
      border: 1px solid var(--line-strong);
      box-shadow: 0 18px 44px rgba(0, 0, 0, 0.65);
    }

    .detail-title {
      margin: 0 0 8px;
      font-size: 32px;
      font-weight: 800;
      letter-spacing: -0.03em;
      line-height: 1.08;
      color: var(--ink);
    }

    .detail-hero .library-card-meta {
      color: var(--amber);
      font-size: 13px;
      font-weight: 550;
    }

    .detail-overview {
      max-width: 640px;
      margin: 12px 0 18px;
      color: var(--ink-secondary);
      font-size: 14px;
      line-height: 1.62;
    }

    .detail-actions { display: flex; gap: 10px; flex-wrap: wrap; }
    .detail-actions .btn { min-height: 40px; padding: 8px 18px; border-radius: 10px; font-size: 13.5px; }

    .detail-body { padding: 24px; }
    .detail-section { margin: 0 0 22px; }
    .detail-section h3 { margin: 0 0 10px; font-size: 13px; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; color: var(--ink-secondary); }

    .file-list, .episode-list { display: grid; gap: 6px; }
    .episode-entry { display: grid; gap: 6px; }

    .file-row, .episode-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 12px;
      border: 1px solid var(--line);
      border-radius: var(--r-sm);
      background: var(--surface-elevated);
      font-size: 12.5px;
    }

    .episode-row.available { border-color: rgba(52, 211, 153, 0.34); background: linear-gradient(90deg, rgba(16, 185, 129, 0.14), var(--surface-elevated)); }
    .episode-row.missing { border-color: rgba(229, 169, 60, 0.34); background: linear-gradient(90deg, rgba(229, 169, 60, 0.13), var(--surface-elevated)); }
    .episode-row-actions { display: flex; gap: 6px; }
    .episode-row-actions button { min-height: 32px; padding: 5px 10px; font-size: 12px; }
    .episode-link-result:empty { display: none; }

    .season-accordion {
      margin-bottom: 8px;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface-sunken);
      overflow: hidden;
    }
    .season-accordion summary { padding: 12px 14px; cursor: pointer; font-weight: 600; font-size: 13.5px; }
    .season-accordion .episode-list { padding: 0 12px 12px; }
    .season-zip-tools { display: grid; gap: 6px; padding: 0 12px 12px; border-bottom: 1px solid var(--line); }
    .season-zip-find { justify-self: start; min-height: 32px; padding: 5px 10px; font-size: 12px; }
    .season-zip-result:empty { display: none; }

    .import-match { padding: 16px; border: 1px solid var(--line-strong); border-radius: var(--r-md); background: var(--surface-sunken); }
    .import-match-copy { margin: 0 0 10px; color: var(--ink-secondary); font-size: 12.5px; }
    .match-search { display: flex; gap: 8px; }
    .tmdb-results, .rename-preview { display: grid; gap: 8px; margin-top: 10px; }
    .tmdb-choice { display: grid; grid-template-columns: 36px 1fr auto; align-items: center; gap: 10px; width: 100%; min-height: 52px; padding: 6px; border: 1px solid var(--line); border-radius: var(--r-sm); background: var(--surface); text-align: left; }
    .tmdb-choice:hover { border-color: var(--amber); background: var(--surface-elevated); }
    .tmdb-choice img, .tmdb-poster-placeholder { width: 34px; height: 46px; border-radius: 4px; object-fit: cover; background: var(--surface-elevated); }
    .tmdb-choice small { color: var(--ink-muted); }
    .rename-preview { padding: 12px; border: 1px solid var(--line-strong); border-radius: var(--r-sm); background: var(--surface); }
    .rename-move { display: grid; grid-template-columns: 1fr auto 1fr; gap: 8px; align-items: center; color: var(--ink-secondary); font-size: 12px; word-break: break-word; }
    .rename-confirm { display: flex; gap: 8px; align-items: flex-start; color: #fde68a; font-size: 12.5px; }
    .rename-confirm input { width: auto; min-height: 18px; margin-top: 2px; }

    /* =====================================================================
       Admin Console & Sources
       ===================================================================== */
    .admin-tabs {
      display: flex;
      gap: 4px;
      overflow-x: auto;
      padding: 4px;
      margin-bottom: 20px;
      width: max-content;
      max-width: 100%;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
    }

    .admin-tabs button {
      flex: 0 0 auto;
      min-height: 34px;
      padding: 6px 13px;
      border: 0;
      border-radius: 7px;
      background: transparent;
      color: var(--ink-secondary);
      font-size: 13px;
      font-weight: 550;
      transition: background-color 140ms var(--ease), color 140ms var(--ease);
    }

    .admin-tabs button:hover { color: var(--ink); background: rgba(255, 255, 255, 0.05); }
    .admin-tabs button.active { background: var(--primary); color: var(--primary-ink); font-weight: 650; }

    .admin-kpi {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 18px;
    }

    .admin-kpi span {
      padding: 16px;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
      color: var(--ink-secondary);
      font-size: 12px;
      font-weight: 500;
    }

    .admin-kpi b {
      display: block;
      margin-top: 6px;
      color: var(--ink);
      font-size: 26px;
      font-weight: 700;
      letter-spacing: -0.03em;
      font-variant-numeric: tabular-nums;
    }

    .admin-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
    }

    .admin-panel {
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
      overflow: hidden;
    }

    .admin-panel h3 {
      margin: 0;
      padding: 13px 16px;
      border-bottom: 1px solid var(--line);
      background: var(--surface-elevated);
      color: var(--ink);
      font-size: 13px;
      font-weight: 650;
    }

    .admin-panel .panel-body { padding: 16px; }
    .admin-list { display: grid; }
    .admin-row { padding: 12px 16px; border-bottom: 1px solid var(--line); font-size: 13px; }
    .admin-row:last-child { border-bottom: 0; }
    .admin-row strong, .admin-row small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .admin-row small { margin-top: 3px; color: var(--ink-muted); }

    .admin-lock {
      width: min(420px, 100%);
      margin: 64px auto;
      padding: 28px;
      border: 1px solid var(--line-strong);
      border-radius: var(--r-lg);
      background: var(--surface);
      box-shadow: var(--shadow-card);
    }
    .admin-lock .actions { margin-top: 14px; }
    .admin-error { min-height: 20px; margin-top: 8px; color: #fecaca; font-size: 13px; }

    .source-list { display: grid; gap: 10px; }
    .source-card {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 16px;
      align-items: center;
      padding: 16px 18px;
      border: 1px solid var(--line);
      border-radius: var(--r-md);
      background: var(--surface);
      transition: border-color 140ms var(--ease);
    }
    .source-card:hover { border-color: var(--line-strong); }
    .source-title { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
    .source-title strong { font-size: 15px; }
    .source-state { padding: 2px 8px; border-radius: 999px; background: var(--emerald-soft); color: var(--emerald); font-size: 11px; font-weight: 700; }
    .source-state.off { background: rgba(255, 255, 255, 0.08); color: var(--ink-secondary); }
    .source-details { display: flex; flex-wrap: wrap; gap: 6px 16px; color: var(--ink-muted); font-size: 12px; }
    .source-actions { display: flex; flex-wrap: wrap; gap: 6px; justify-content: flex-end; }
    .source-actions .btn { min-height: 34px; padding: 6px 11px; font-size: 12px; }
    .source-actions .source-delete { border-color: rgba(248, 113, 113, 0.35); color: #fecaca; }

    .root-list { display: grid; gap: 8px; }
    .root-row { display: flex; gap: 10px; align-items: center; justify-content: space-between; padding: 10px 12px; border: 1px solid var(--line); border-radius: var(--r-sm); background: var(--surface-sunken); }
    .root-row small { display: block; color: var(--ink-muted); }

    .folder-picker { position: fixed; inset: 0; z-index: 110; display: grid; place-items: center; padding: 20px; background: rgba(4, 5, 8, 0.86); backdrop-filter: blur(8px); }
    .folder-picker[hidden] { display: none; }
    .folder-picker-sheet { width: min(680px, 100%); max-height: calc(100vh - 40px); overflow: auto; padding: 20px; border: 1px solid var(--line-strong); border-radius: var(--r-lg); background: var(--surface); box-shadow: var(--shadow-pop); }
    .folder-path, .folder-breadcrumbs { display: flex; gap: 6px; flex-wrap: wrap; margin: 10px 0; }
    .folder-rows { display: grid; gap: 4px; max-height: 45vh; overflow: auto; }
    .folder-row { width: 100%; min-height: 40px; padding: 8px 12px; border: 1px solid var(--line); border-radius: var(--r-sm); background: var(--surface-sunken); text-align: left; }
    .folder-row:hover { border-color: var(--line-strong); background: var(--surface-elevated); }
    .folder-actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 14px; }

    /* =====================================================================
       Overlays: Progress, Toast, Back-to-top
       ===================================================================== */
    .progress-wrap { display: none; }
    .progress-wrap.active {
      display: block;
      position: fixed;
      left: calc(var(--rail-w) + (100% - var(--rail-w)) / 2);
      bottom: 20px;
      z-index: 60;
      width: min(560px, calc(100% - var(--rail-w) - 48px));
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
      left: calc(var(--rail-w) + (100% - var(--rail-w)) / 2);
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
    @media (max-width: 900px) {
      .admin-grid { grid-template-columns: 1fr; }
      .workflow-steps { grid-template-columns: 1fr; gap: 16px; }
    }

    @media (max-width: 760px) {
      .shell { padding: 0 0 calc(84px + env(safe-area-inset-bottom)); }

      .topbar {
        position: sticky;
        top: 0;
        inset: auto;
        width: 100%;
        height: 58px;
        flex-direction: row;
        align-items: center;
        justify-content: space-between;
        padding: 0 14px;
        border-right: 0;
        border-bottom: 1px solid var(--line);
        background: rgba(8, 9, 12, 0.92);
        backdrop-filter: blur(14px);
        -webkit-backdrop-filter: blur(14px);
      }

      .status { width: auto; max-width: 58vw; align-items: center; min-height: 28px; padding: 4px 10px; font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .status::before { margin-top: 0; }
      .app-nav { display: none; }

      /* Native Fixed Bottom Tab Bar */
      .bottom-nav {
        position: fixed;
        right: 0;
        bottom: 0;
        left: 0;
        z-index: 50;
        display: grid;
        grid-template-columns: repeat(5, 1fr);
        gap: 2px;
        padding: 6px 6px calc(6px + env(safe-area-inset-bottom));
        border-top: 1px solid var(--line);
        background: rgba(12, 14, 19, 0.96);
        backdrop-filter: blur(16px);
        -webkit-backdrop-filter: blur(16px);
      }

      .bottom-nav button {
        min-height: 44px;
        padding: 6px 2px;
        border: 0;
        border-radius: 8px;
        background: transparent;
        color: var(--ink-muted);
        font-size: 11px;
        font-weight: 600;
      }

      .bottom-nav button.active {
        background: var(--surface-elevated);
        color: var(--amber);
      }

      .mobile-more-menu {
        position: fixed;
        right: 12px;
        bottom: calc(68px + env(safe-area-inset-bottom));
        z-index: 55;
        display: grid;
        gap: 4px;
        min-width: 176px;
        padding: 6px;
        border: 1px solid var(--line-strong);
        border-radius: var(--r-md);
        background: var(--surface-elevated);
        box-shadow: var(--shadow-pop);
      }
      .mobile-more-menu[hidden] { display: none; }
      .mobile-more-menu button {
        min-height: 44px;
        padding: 8px 12px;
        border: 0;
        border-radius: var(--r-sm);
        background: transparent;
        color: var(--ink);
        font-size: 13.5px;
        font-weight: 600;
        text-align: left;
      }
      .mobile-more-menu button.active { background: var(--amber-soft); color: var(--amber); }

      .search-workspace,
      .library-view { padding: 18px 14px 28px; }

      .search-workspace:has(#welcomePanel:not(.is-hidden)) {
        min-height: auto;
        padding-top: 32px;
        gap: 24px;
      }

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
      .link-index { right: 7px; top: 7px; min-width: 22px; height: 20px; font-size: 10px; }
      .link-card-body { padding: 8px 9px 9px; gap: 6px; }
      .link-meta { align-items: center; flex-wrap: wrap; gap: 4px; }
      .link-actions { width: 100%; gap: 4px; }
      .link-actions .btn { min-height: 36px; padding: 4px 8px; font-size: 11.5px; }
      .link-actions .btn.copy { flex: 1 1 auto; }
      .link-actions .btn.icon-btn { flex: 0 0 32px; width: 32px; min-width: 32px; min-height: 36px; }

      .library-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
      .library-toolbar h2 { flex-basis: 100%; font-size: 20px; }
      .library-filters input, .library-filters select { flex: 1 1 140px; max-width: none; }

      .library-detail { padding: 0; }
      .detail-sheet { min-height: 100%; border-radius: 0; border: 0; }
      .detail-hero { grid-template-columns: 92px 1fr; min-height: 210px; padding: 16px; gap: 14px; }
      .detail-poster { width: 92px; }
      .detail-title { font-size: 22px; }
      .detail-body { padding: 16px; }
      .file-row, .episode-row { flex-direction: column; align-items: flex-start; }
      .episode-row-actions { width: 100%; }
      .episode-row-actions .btn { flex: 1; min-height: 38px; }

      .admin-kpi { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .source-card { grid-template-columns: 1fr; }
      .source-actions { justify-content: flex-start; }
      .source-actions .btn { min-height: 40px; }
      .match-search { flex-direction: column; }
      .rename-move { grid-template-columns: 1fr; }

      .progress-wrap.active { left: 50%; bottom: calc(74px + env(safe-area-inset-bottom)); width: calc(100% - 24px); }
      .toast { left: 50%; bottom: calc(76px + env(safe-area-inset-bottom)); }
      .back-to-top { right: 14px; bottom: calc(74px + env(safe-area-inset-bottom)); }
    }
  </style>
</head>
<body>
  <div class="wallpaper-bg" id="wallpaperBg" aria-hidden="true"></div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>

  <main class="shell">
    <header class="topbar">
      <div class="brand">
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
      <div class="status" id="status">Ready</div>
    </header>

    <nav class="app-nav" aria-label="Main navigation" id="appNav">
      <button data-view="search" class="active">Search</button>
      <button data-view="movies">Movies</button>
      <button data-view="tv">TV Shows</button>
      <button data-view="missing">Missing</button>
      <button data-view="recent">Recently Added</button>
      <button data-view="admin">Admin</button>
    </nav>

    <nav class="bottom-nav" aria-label="Mobile navigation" id="bottomNav">
      <button data-view="search">Search</button>
      <button data-view="movies">Movies</button>
      <button data-view="tv">TV Shows</button>
      <button data-view="missing">Missing</button>
      <button id="mobileMoreBtn" aria-expanded="false" aria-controls="mobileMoreMenu">More</button>
    </nav>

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

      <section class="welcome-panel" id="welcomePanel" aria-labelledby="welcomeTitle">
        <div class="welcome-copy">
          <h2 id="welcomeTitle">Find the right release.</h2>
          <p>Search across your configured sources, pick the exact language and quality, and retrieve verified links in one place.</p>
        </div>
        <div class="workflow-steps" aria-label="How search works">
          <div class="workflow-step"><b>01</b><span><strong>Search</strong><br>Enter a movie or series title.</span></div>
          <div class="workflow-step"><b>02</b><span><strong>Choose</strong><br>Pick the release and quality.</span></div>
          <div class="workflow-step"><b>03</b><span><strong>Retrieve</strong><br>Copy or open verified links.</span></div>
        </div>
      </section>
    </section>

    <section class="library-view" id="libraryView" aria-live="polite"></section>
  </main>

  <div class="library-detail" id="libraryDetail" aria-modal="true" role="dialog"></div>
  <button class="back-to-top" id="backToTop" aria-label="Back to top">↑</button>
  <div class="mobile-more-menu" id="mobileMoreMenu" hidden>
    <button data-view="recent">Recently Added</button>
    <button data-view="admin">Admin</button>
  </div>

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
      libraryDetail: null,
      libraryDetailId: "",
      episodeTarget: null,
      episodeFallback: false,
      hasSearched: false,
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
        if (state.hasSearched) {
          welcomePanelEl.innerHTML = `<div class="welcome-copy"><h2>No matching releases.</h2><p>Try a shorter title, a different spelling, or choose another source.</p></div><div class="workflow-steps"><div class="workflow-step"><b>↗</b><span><strong>Try another query</strong><br>Remove year, language, or extra words.</span></div><div class="workflow-step"><b>⌘</b><span><strong>Change source</strong><br>Some titles are only available on one source.</span></div></div>`;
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
          state.libraryDetail = null;
          state.libraryDetailId = "";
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
      if (kind === "Season Zip") return "zip";
      if (kind.startsWith("Episode")) return "episode";
      return "file";
    }

    function renderLinkFilters(items) {
      const activeContent = state.contents[state.selectedContent] || null;
      const isEpisodic =
        activeContent?.mediaType === "tv"
        || Boolean(state.episodeTarget)
        || items.some((item) => {
          const kind = String(item.kind || "");
          return kind === "Season Zip" || kind.startsWith("Episode");
        });
      const seasons = isEpisodic
        ? [...new Set(items.map((item) => item.season).filter(Boolean))].sort((a, b) => {
            const num = (label) => Number((String(label).match(/\d+/) || [999])[0]);
            return num(a) - num(b);
          })
        : [];
      if (!seasons.length) state.seasonFilter = "all";
      const types = [...new Set(items.map(linkType).filter((type) => type !== "file" || items.length > 1))];
      if (!seasons.length && types.length <= 1) {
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
      const typeLabels = { all: "All Types", zip: "Season Zip", episode: "Episodes", file: "Files" };
      const typeValues = ["all", ...types.filter((value, index, list) => list.indexOf(value) === index)];
      const typeButtons = types.length > 1 ? `
        <div class="filter-row">
          ${typeValues.map((type) => `
            <button class="filter-chip ${state.typeFilter === type ? "active" : ""}" data-filter="type" data-value="${escapeHtml(type)}">
              ${escapeHtml(typeLabels[type] || type)}
            </button>
          `).join("")}
        </div>
      ` : "";
      linkFiltersEl.innerHTML = seasonButtons + typeButtons;
      linkFiltersEl.querySelectorAll(".filter-chip").forEach((button) => {
        button.addEventListener("click", () => {
          if (button.dataset.filter === "season") state.seasonFilter = button.dataset.value || "all";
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
        const itemKey = item.resolve_url || item.url || `${item.quality}-${item.variant}-${index}`;
        return `
        <div class="link-card">
          <div class="link-card-poster">
            ${activePoster
              ? `<img src="${escapeHtml(activePoster)}" alt="" loading="lazy">`
              : `<span class="link-poster-empty">${escapeHtml(qualityLabel)}</span>`}
            <span class="link-index">${String(index + 1).padStart(2, "0")}</span>
            <span class="pill">${escapeHtml(qualityLabel)}</span>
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
                data-pending="${pending ? "1" : "0"}"
              >${buttonText}</button>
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
                  quality: state.quality,
                  label: button.closest(".link-card")?.querySelector(".link-variant")?.textContent || "",
                  kind: button.closest(".link-card")?.querySelector(".link-tags .tag:last-child")?.textContent || "",
                }),
              });
              url = body.url || "";
              const key = button.dataset.key || resolveUrl;
              state.links = state.links.map((item) => {
                const itemKey = item.resolve_url || item.url || "";
                if (itemKey !== key && item.resolve_url !== resolveUrl) return item;
                return {
                  ...item,
                  url,
                  size: body.size || item.size,
                  pending: false,
                };
              });
              card?.querySelectorAll("[data-resolve]").forEach((action) => {
                action.dataset.url = url;
                action.dataset.pending = "0";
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

    searchBtn.addEventListener("click", search);
    $("clearBtn").addEventListener("click", () => {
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
      state.episodeTarget = null;
      state.episodeFallback = false;
      renderCandidates();
      renderLinks([]);
      setStatus("Ready");
      stopProgress(false);
      progressWrapEl.classList.remove("active");
    });
    queryEl.addEventListener("keydown", (event) => {
      if (event.key === "Enter") search();
    });
    /* Separate local-library SPA. Search/link functions above remain intact. */
    const libraryState = { view: "search", page: 1, loading: false, scroll: {}, stats: null, detail: null, renderId: 0, controller: null };
    const libraryViewEl = $("libraryView"), searchWorkspaceEl = $("searchWorkspace"), libraryDetailEl = $("libraryDetail"), backToTopEl = $("backToTop");
    const basePrefix = () => location.pathname.startsWith("/index") ? "/index" : "";
    const libraryImage = (path) => path ? `${basePrefix()}${path}` : "";
    const bytes = (size) => { const n=Number(size||0); if(!n) return "—"; const units=["B","KB","MB","GB","TB"]; const i=Math.min(units.length-1,Math.floor(Math.log(n)/Math.log(1024))); return `${(n/1024**i).toFixed(i?1:0)} ${units[i]}`; };
    const statusBadge = (value) => { const text=String(value||"NEEDS MATCH").toUpperCase(); const key=text.toLowerCase().replace("needs match","match"); return `<span class="status-badge ${escapeHtml(key)}">${escapeHtml(text)}</span>`; };
    const isLibraryRoute = () => location.pathname.includes("/library/") || /\/admin(?:\/sources)?$/.test(location.pathname);
    function libraryRoute(view) { const prefix=basePrefix()||"/index"; return { search:`${prefix}/`, movies:`${prefix}/library/movies`, tv:`${prefix}/library/tv`, missing:`${prefix}/library/missing`, recent:`${prefix}/library/recent`, admin:`${prefix}/admin${adminState?.section==="sources"?"/sources":""}` }[view] || `${prefix}/`; }
    function libraryViewFromPath() { const parts=location.pathname.split("/").filter(Boolean); if(parts.at(-1)==="sources"){adminState.section="sources";return "admin";} return ({movies:"movies",tv:"tv",missing:"missing",recent:"recent",admin:"admin"})[parts.at(-1)] || "search"; }
    function libraryDetailFromUrl() { const params=new URLSearchParams(location.search), id=params.get("item"), kind=params.get("kind"), season=Number(params.get("season")); return id && (kind==="movie" || kind==="tv") ? {id,kind,season:Number.isFinite(season)&&season>0?season:null} : null; }
    function libraryDetailUrl(kind,id,season=null) { const params=new URLSearchParams({item:id,kind}); if(season) params.set("season",String(season)); return `${libraryRoute(kind==="movie"?"movies":"tv")}?${params}`; }
    function saveLibraryScroll() { try { sessionStorage.setItem(`jobinfo:library-scroll:${location.pathname}${location.search}`, String(window.scrollY)); } catch (_) {} }
    function restoreLibraryScroll() { try { const saved=Number(sessionStorage.getItem(`jobinfo:library-scroll:${location.pathname}${location.search}`)||0); if(saved) requestAnimationFrame(()=>window.scrollTo({top:saved,behavior:"instant"})); } catch (_) {} }
    function setActiveNav(view) { document.querySelectorAll("[data-view]").forEach(b=>b.classList.toggle("active", b.dataset.view===view)); }
    function closeMobileMore(){ const menu=$("mobileMoreMenu"),button=$("mobileMoreBtn"); if(menu)menu.hidden=true; if(button)button.setAttribute("aria-expanded","false"); }
    function beginLibraryRender() {
      libraryState.controller?.abort();
      const controller=new AbortController(), id=++libraryState.renderId;
      libraryState.controller=controller;
      return {id,signal:controller.signal};
    }
    const libraryRenderIsCurrent=request=>Boolean(request)&&libraryState.renderId===request.id&&!request.signal.aborted;
    function navigate(view, push=true) {
      closeMobileMore();
      libraryState.view=view; setActiveNav(view);
      const library = view !== "search";
      searchWorkspaceEl.classList.toggle("hidden", library); libraryViewEl.classList.toggle("active", library);
      if(push && `${location.pathname}${location.search}` !== libraryRoute(view)) history.pushState({view}, "", libraryRoute(view));
      if(library) return renderLibrary(beginLibraryRender());
      libraryState.controller?.abort(); libraryState.controller=null; ++libraryState.renderId;
      libraryViewEl.innerHTML=""; window.scrollTo({top:0,behavior:"instant"}); return Promise.resolve();
    }
    async function libraryStats(request) { try { const stats=await api("/api/library/stats",request?{signal:request.signal}:{}); if(libraryRenderIsCurrent(request)) libraryState.stats=stats; return stats; } catch(error) { if(requestWasCancelled(error)) throw error; return {movies:{count:0,available:0,totalSize:0},tv:{count:0,available:0,totalSize:0},configurationErrors:[{error:error.message}]}; } }
    function libraryToolbar(title, stats, admin=false) { const errors=(stats.configurationErrors||[]).map(e=>e.error).filter(Boolean); return `<div class="library-toolbar"><h2>${title}</h2><div class="library-stats"><span class="library-stat">${stats.count||0} items</span><span class="library-stat">${stats.available||0} available</span><span class="library-stat">${bytes(stats.totalSize)}</span></div>${admin?'<button class="btn secondary" id="scanLibrary">Scan Library</button>':''}</div>${errors.length?`<div class="pending-note">${escapeHtml(errors[0])} Configure media roots in Admin, then scan.</div>`:""}`; }
    function card(item, kind) { const status=item.needsMatch?"NEEDS MATCH":(item.available?"AVAILABLE":"MISSING"); const title=escapeHtml(item.title); const poster=libraryImage(item.posterUrl); const tvMeta=kind==="tv"?(item.totalEpisodes?`${item.availableSeasons||0}/${item.totalSeasons||"?"} seasons · ${item.availableEpisodes||0}/${item.totalEpisodes} episodes${item.progress!=null?` · ${item.progress}%`:""}`:`${item.total_files||0} files`):bytes(item.total_size); const posterMarkup=`<span class="library-poster"><span class="library-placeholder" aria-hidden="true">No poster</span>${poster?`<img src="${escapeHtml(poster)}" loading="lazy" alt="" onerror="this.hidden=true">`:""}</span>`; return `<button class="library-card" data-item="${escapeHtml(item.id)}" data-kind="${kind}">${posterMarkup}<span class="library-card-copy"><span class="library-card-title">${title}</span><span class="library-card-meta"><span>${escapeHtml(item.year||"—")}</span><span>${escapeHtml((item.local_languages||[]).join(" · ")||item.original_language||"Unknown")}</span></span><span class="library-card-meta">${statusBadge(status)} <span>${escapeHtml((item.qualities||[]).join(" "))}</span><span>${tvMeta}</span></span></span></button>`; }
    async function renderCollection(kind, request) {
      const statsAll=await libraryStats(request), stats=kind==="movie"?statsAll.movies:statsAll.tv;
      if(!libraryRenderIsCurrent(request)) return;
      const endpoint=kind==="movie"?"/api/library/movies":"/api/library/tv";
      libraryViewEl.innerHTML=libraryToolbar(kind==="movie"?"Movies":"TV Shows",stats)+`<div class="library-filters"><input id="librarySearch" aria-label="Search ${kind==="movie"?"movies":"shows"}" placeholder="Search ${kind==="movie"?"movies":"shows"}"><select id="libraryStatus" aria-label="Filter by availability"><option value="">All statuses</option><option value="available">Available</option><option value="missing">Missing</option><option value="unmatched">Needs Match</option></select><select id="librarySort" aria-label="Sort library"><option value="title">Title</option><option value="year">Year</option><option value="dateAdded">Recently added</option><option value="fileSize">File size</option><option value="rating">Rating</option></select></div><div class="library-grid" id="libraryGrid"><div class="library-empty">Loading library…</div></div>`;
      let loadController=null,loadId=0;
      const load=async(page=1)=>{ loadController?.abort(); const controller=new AbortController(),id=++loadId;loadController=controller; const search=$("librarySearch")?.value||"", status=$("libraryStatus")?.value||"", sort=$("librarySort")?.value||"title"; const result=await api(`${endpoint}?page=${page}&limit=30&search=${encodeURIComponent(search)}&status=${status}&sort=${sort}`,{signal:controller.signal}); if(!libraryRenderIsCurrent(request)||id!==loadId) return; const grid=$("libraryGrid"); if(!grid)return; grid.innerHTML=result.items.length?result.items.map(i=>card(i,kind)).join(""):'<div class="library-empty">No items yet. Run Scan Library after configuring the media folders.</div>'; if(result.page<result.totalPages) grid.insertAdjacentHTML("beforeend",`<button class="btn secondary" id="loadMore">Load more (${result.total-result.page*result.limit} remaining)</button>`); grid.querySelectorAll(".library-card").forEach(b=>b.onclick=()=>openLibraryDetail(b.dataset.kind,b.dataset.item)); $("loadMore")?.addEventListener("click",()=>load(result.page+1)); };
      $("scanLibrary")?.addEventListener("click",startLibraryScan); $("librarySearch").addEventListener("input",debounce(()=>load(),300)); $("libraryStatus").addEventListener("change",()=>load()); $("librarySort").addEventListener("change",()=>load()); load().catch(e=>libraryError(e));
    }
    function debounce(fn,wait){let t;return(...args)=>{clearTimeout(t);t=setTimeout(()=>fn(...args),wait)}}
    function libraryError(error) { libraryViewEl.innerHTML=`<div class="library-empty">${escapeHtml(error.message||"Library temporarily unavailable.")}</div>`; setStatus(error.message||"Library temporarily unavailable",true); }
    async function renderMissing(request) { const stats=await libraryStats(request); if(!libraryRenderIsCurrent(request))return; libraryViewEl.innerHTML=libraryToolbar("Missing",{count:0,available:0,totalSize:0},false)+`<div class="library-filters"><select id="missingKind"><option value="movies">Missing Movies</option><option value="unmatched">Unmatched Files</option></select></div><div class="library-grid" id="libraryGrid"><div class="library-empty">Loading…</div></div>`; let loadId=0;const load=async()=>{const id=++loadId;const result=await api(`/api/library/missing?type=${$("missingKind").value}`,{signal:request.signal});if(!libraryRenderIsCurrent(request)||id!==loadId)return;const grid=$("libraryGrid");if(!grid)return;grid.innerHTML=result.items.length?result.items.map(i=>card(i,i.type)).join(""):'<div class="library-empty">Nothing to show.</div>'; grid.querySelectorAll(".library-card").forEach(b=>b.onclick=()=>openLibraryDetail(b.dataset.kind,b.dataset.item));}; $("missingKind").onchange=()=>load().catch(e=>{if(!requestWasCancelled(e))libraryError(e)}); load().catch(e=>{if(!requestWasCancelled(e))libraryError(e)}); }
    async function renderRecent(request) { const stats=await libraryStats(request); if(!libraryRenderIsCurrent(request))return; libraryViewEl.innerHTML=libraryToolbar("Recently Added",{count:0,available:0,totalSize:0},false)+`<div class="library-grid" id="libraryGrid"><div class="library-empty">Loading…</div></div>`; try {const result=await api("/api/library/recent?limit=40",{signal:request.signal});if(!libraryRenderIsCurrent(request))return;const grid=$("libraryGrid");if(!grid)return;grid.innerHTML=result.items.length?result.items.map(i=>card(i,i.type)).join(""):'<div class="library-empty">No recently detected files.</div>'; grid.querySelectorAll(".library-card").forEach(b=>b.onclick=()=>openLibraryDetail(b.dataset.kind,b.dataset.item));}catch(e){if(!requestWasCancelled(e)&&libraryRenderIsCurrent(request))libraryError(e)} }
    const displayTime=(value)=>{if(!value)return "—"; const date=new Date(value);return Number.isNaN(date.valueOf())?String(value):date.toLocaleString();};
    function adminRow(title, meta="") { return `<div class="admin-row"><strong>${escapeHtml(title||"Unknown")}</strong>${meta?`<small>${escapeHtml(meta)}</small>`:""}</div>`; }
    async function renderAdmin() { try { const data=await api("/api/admin/library/dashboard"); const stats=data.stats||{}, movies=stats.movies||{}, tv=stats.tv||{}; const events=data.events||[], scans=data.scans||[], unmatched=data.unmatched||[], duplicates=data.duplicates||[]; libraryViewEl.innerHTML=`<div class="library-toolbar"><h2>Admin Dashboard</h2><button class="btn secondary" id="scanLibrary">Scan Library</button><button class="btn secondary" id="refreshAdmin">Refresh</button></div><div class="admin-kpi"><span>Movies<b>${Number(movies.count||0)}</b></span><span>TV Shows<b>${Number(tv.count||0)}</b></span><span>Needs Match<b>${unmatched.length}</b></span><span>Possible Duplicates<b>${duplicates.length}</b></span></div><div class="admin-grid"><section class="admin-panel"><h3>Broken links & resolver failures</h3><div class="admin-list">${events.length?events.map(e=>adminRow(e.message,`${e.category.replace("_"," ")} · ${displayTime(e.created_at)}`)).join(""):'<div class="admin-row"><small>No failures logged yet. New resolver failures will appear here.</small></div>'}</div></section><section class="admin-panel"><h3>Recent scans</h3><div class="admin-list">${scans.length?scans.map(s=>{const p=s.progress||{};return adminRow(`${String(s.kind||"scan").toUpperCase()} · ${s.status||"unknown"}`,`${displayTime(s.started_at)} · ${p.filesChecked||0} files · ${p.errors?.length||0} errors`)}).join(""):'<div class="admin-row"><small>No scan history yet.</small></div>'}</div></section><section class="admin-panel"><h3>Unmatched titles</h3><div class="admin-list">${unmatched.length?unmatched.map(i=>adminRow(`${i.title}${i.year?` (${i.year})`:""}`,`${i.type} · ${i.total_files||0} file(s) · ${bytes(i.total_size)}`)).join(""):'<div class="admin-row"><small>All scanned titles are matched.</small></div>'}</div></section><section class="admin-panel"><h3>Possible duplicates</h3><div class="admin-list">${duplicates.length?duplicates.map(d=>adminRow(`${d.title}${d.year?` (${d.year})`:""}`,`${d.copies} copies across library roots · ${d.type}`)).join(""):'<div class="admin-row"><small>No same-title copies detected across configured library roots.</small></div>'}</div></section></div>`; $("scanLibrary").onclick=startLibraryScan; $("refreshAdmin").onclick=renderAdmin; } catch(error) { libraryViewEl.innerHTML=`<div class="library-empty">${escapeHtml(error.message||"Admin dashboard unavailable.")}</div>`; setStatus(error.message||"Admin dashboard unavailable",true); } }
    async function renderSources() { try { const body=await api("/api/admin/sources"), rows=body.sources||[]; const card=row=>`<div class="admin-row"><strong>${escapeHtml(row.name)}</strong><small>Domain: ${escapeHtml(row.domain)} · ${row.enabled?"Enabled":"Disabled"}<br>Search: ${escapeHtml(row.search_status)} · Link resolver: ${escapeHtml(row.resolver_status)}<br>Last test: ${escapeHtml(row.last_tested_at?displayTime(row.last_tested_at):"Never")}</small><span class="episode-row-actions"><button class="btn secondary source-test" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Test</button><button class="btn secondary source-edit" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Edit</button><button class="btn secondary source-toggle" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}" data-enabled="${row.enabled?"0":"1"}">${row.enabled?"Disable":"Enable"}</button><button class="btn secondary source-advanced" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Advanced Diagnostics</button><button class="btn secondary source-delete" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Delete</button></span></div>`; libraryViewEl.innerHTML=`<div class="library-toolbar"><h2>Sources</h2><button class="btn" id="addSource">Add New Source</button></div><div class="pending-note">Configured sources and saved adapters are managed together.</div><div class="admin-list" id="sourceRows">${rows.map(card).join("")||"<div class='pending-note'>No sources configured.</div>"}</div><section class="admin-panel" id="sourceWizard" hidden></section>`; const request=(action,data)=>api(`/api/admin/sources/${action}`,{method:"POST",body:JSON.stringify(data)}); $("addSource").onclick=()=>{const panel=$("sourceWizard");panel.hidden=false;panel.innerHTML=`<h3>Add New Source</h3><div class="field"><label>Website URL</label><input id="newSourceUrl" placeholder="https://example.com"></div><div class="field"><label>Example search title</label><input id="newSourceQuery" placeholder="Example title"></div><button class="btn" id="newSourceSearch">1. Detect and Test Search</button><div id="newSourceResult" class="pending-note"></div>`; $("newSourceSearch").onclick=async()=>{const out=$("newSourceResult");out.textContent="Checking search…";try{const r=await request("wizard/search",{siteUrl:$("newSourceUrl").value,query:$("newSourceQuery").value});out.innerHTML=`<strong>2. Select a verified result</strong><br>${(r.candidates||[]).map((x,i)=>`<button class="btn secondary wizard-result" data-i="${i}">${escapeHtml(x.title)}</button>`).join("")||"No verified results."}`;out.querySelectorAll(".wizard-result").forEach(b=>b.onclick=async()=>{const item=r.candidates[Number(b.dataset.i)];out.textContent="Testing link workflow…";const a=await request("wizard/analyze",{siteUrl:$("newSourceUrl").value,query:$("newSourceQuery").value,candidate:item});out.innerHTML=`<strong>3. Result summary</strong><br>Search: ${a.report?.search_test_successful?"Verified":"Needs review"}<br>Link workflow: ${a.report?.final_link_detected?"Verified":"No final link verified"}<br><button class="btn" id="saveNewSource">Save and Enable Source</button>`;$("saveNewSource").onclick=async()=>{await api("/api/adapters/save",{method:"POST",body:JSON.stringify({adapter:a.adapter,saveMode:"new"})});renderSources();};});}catch(e){out.textContent=e.message}};}; libraryViewEl.querySelectorAll(".source-toggle,.source-delete,.source-test").forEach(b=>b.onclick=async()=>{if(b.classList.contains("source-delete")&&!confirm("Delete this source?"))return;await request(b.classList.contains("source-toggle")?"toggle":b.classList.contains("source-delete")?"delete":"test",{id:b.dataset.id,kind:b.dataset.kind,enabled:b.dataset.enabled==="1"});renderSources();}); libraryViewEl.querySelectorAll(".source-edit").forEach(b=>b.onclick=()=>{setStatus("Edit uses the Add New Source guided flow; existing runtime settings are preserved until saved.");}); libraryViewEl.querySelectorAll(".source-advanced").forEach(b=>b.onclick=()=>{const panel=$("sourceWizard");panel.hidden=false;panel.innerHTML=`<h3>Advanced Diagnostics</h3><p class="pending-note">Enter a page URL to run a read-only workflow check for this source.</p><div class="field"><input id="diagPage" placeholder="https://example.com/title"></div><button class="btn" id="diagRun">Run diagnostics</button><pre id="diagOutput"></pre>`;$("diagRun").onclick=async()=>{const page=$("diagPage").value;const row=rows.find(x=>x.id===b.dataset.id&&x.kind===b.dataset.kind);const r=await api("/api/admin/workflow-analyzer",{method:"POST",body:JSON.stringify({siteUrl:`https://${row.domain}`,movieUrl:page})});$("diagOutput").textContent=JSON.stringify(r,null,2);};}); } catch(error) { libraryError(error); } }
    // Sources deliberately replaces the old overlapping setup views.  Keep
    // workflow detail in this admin-only panel and make the save gate visible.
    renderSources=async function(){try{const body=await api("/api/admin/sources"),rows=body.sources||[];
      const card=row=>`<article class="source-card"><div><div class="source-title"><strong>${escapeHtml(row.name)}</strong><span class="source-state ${row.enabled?"":"off"}">${row.enabled?"Enabled":"Disabled"}</span></div><div class="source-details"><span>${escapeHtml(row.domain)}</span><span>Search: ${escapeHtml(row.search_status)}</span><span>Resolver: ${escapeHtml(row.resolver_status)}</span><span>Last test: ${escapeHtml(row.last_tested_at?displayTime(row.last_tested_at):"Never")}</span></div></div><div class="source-actions"><button class="btn secondary source-test" aria-label="Test ${escapeHtml(row.name)}" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Test</button><button class="btn secondary source-edit" aria-label="Edit ${escapeHtml(row.name)}" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Edit</button><button class="btn secondary source-toggle" aria-label="${row.enabled?"Disable":"Enable"} ${escapeHtml(row.name)}" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}" data-enabled="${row.enabled?"0":"1"}">${row.enabled?"Disable":"Enable"}</button><button class="btn secondary source-advanced" aria-label="Run advanced diagnostics for ${escapeHtml(row.name)}" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Diagnostics</button><button class="btn secondary source-delete" aria-label="Delete ${escapeHtml(row.name)}" data-id="${escapeHtml(row.id)}" data-kind="${escapeHtml(row.kind)}">Delete</button></div></article>`;
      libraryViewEl.innerHTML=`<div class="library-toolbar"><h2>Sources</h2><button class="btn" id="addSource">Add New Source</button></div><div class="pending-note">Configured sources and saved adapters are managed together.</div><div class="source-list">${rows.map(card).join("")||"<div class='pending-note'>No sources configured.</div>"}</div><section class="admin-panel" id="sourceWizard" hidden></section>`;
      const request=(action,data)=>api(`/api/admin/sources/${action}`,{method:"POST",body:JSON.stringify(data)}), panel=()=>$("sourceWizard");
      $("addSource").onclick=()=>{const box=panel();box.hidden=false;box.innerHTML=`<h3>Add New Source</h3><div class="field"><label>Website URL</label><input id="newSourceUrl" placeholder="https://example.com"></div><div class="field"><label>Example search title</label><input id="newSourceQuery" placeholder="Example title"></div><button class="btn" id="newSourceSearch">1. Detect and Test Search</button><div id="newSourceResult" class="pending-note"></div>`;
        $("newSourceSearch").onclick=async()=>{const out=$("newSourceResult");out.textContent="Checking search…";try{const found=await request("wizard/search",{siteUrl:$("newSourceUrl").value,query:$("newSourceQuery").value});out.innerHTML=`<strong>2. Select a verified result</strong><br>${(found.candidates||[]).map((item,index)=>`<button class="btn secondary wizard-result" data-index="${index}">${escapeHtml(item.title)}</button>`).join("")||"No verified results."}`;
          out.querySelectorAll(".wizard-result").forEach(button=>button.onclick=async()=>{const candidate=found.candidates[Number(button.dataset.index)];out.textContent="Opening movie page and testing every quality branch…";try{const analyzed=await request("wizard/analyze",{siteUrl:$("newSourceUrl").value,query:$("newSourceQuery").value,candidate});const workflow=analyzed.workflow||{},steps=workflow.workflow_steps||[];const visual=[{label:"Search",state:"passed"},...steps].map(step=>`${step.state==="passed"?"✓":"✗"} ${escapeHtml(step.label)}`).join("<br>↓<br>");const verified=Boolean(analyzed.report?.ready_to_save);out.innerHTML=`<strong>3. Result summary</strong><br>Search: Verified<br>Link workflow: ${verified?"Verified final file":"No final link verified"}<div class="pending-note" style="margin-top:.75rem">${visual}</div><div class="pending-note">${escapeHtml(workflow.message||"")}</div><button class="btn" id="saveNewSource" ${verified?"":"disabled"}>Save and Enable Source</button>${verified?"":"<div class='pending-note'>The source was not saved: no real downloadable response was verified.</div>"}`;if(verified)$("saveNewSource").onclick=async()=>{await api("/api/adapters/save",{method:"POST",body:JSON.stringify({adapter:analyzed.adapter,saveMode:"new"})});renderSources();};}catch(error){out.textContent=error.message;}});}catch(error){out.textContent=error.message;}};};
      libraryViewEl.querySelectorAll(".source-toggle,.source-delete,.source-test").forEach(button=>button.onclick=async()=>{if(button.classList.contains("source-delete")&&!confirm("Delete this source?"))return;await request(button.classList.contains("source-toggle")?"toggle":button.classList.contains("source-delete")?"delete":"test",{id:button.dataset.id,kind:button.dataset.kind,enabled:button.dataset.enabled==="1"});renderSources();});
      libraryViewEl.querySelectorAll(".source-edit").forEach(button=>button.onclick=()=>setStatus("Edit uses the Add New Source guided flow; existing runtime settings are preserved until saved."));
      libraryViewEl.querySelectorAll(".source-advanced").forEach(button=>button.onclick=()=>{const box=panel(),row=rows.find(item=>item.id===button.dataset.id&&item.kind===button.dataset.kind);box.hidden=false;box.innerHTML=`<h3>Advanced Diagnostics</h3><p class="pending-note">Enter a page URL to run a read-only workflow check.</p><div class="field"><input id="diagPage" placeholder="https://example.com/title"></div><button class="btn" id="diagRun">Run diagnostics</button><pre id="diagOutput"></pre>`;$("diagRun").onclick=async()=>{$("diagOutput").textContent=JSON.stringify(await api("/api/admin/workflow-analyzer",{method:"POST",body:JSON.stringify({siteUrl:`https://${row.domain}`,movieUrl:$("diagPage").value})}),null,2);};});
    }catch(error){libraryError(error);}};
    const adminState = { unlocked:false, section:"overview" };
    const adminSections = [["overview","Overview"],["sources","Sources"],["library","Library Management"],["integrations","Integrations"],["settings","Settings"]];
    const adminTabs = () => `<div class="admin-tabs" role="tablist">${adminSections.map(([id,label])=>`<button role="tab" class="${adminState.section===id?"active":""}" data-admin-section="${id}">${label}</button>`).join("")}</div>`;
    function bindAdminTabs() { libraryViewEl.querySelectorAll("[data-admin-section]").forEach(button=>button.onclick=()=>{adminState.section=button.dataset.adminSection;history.replaceState({view:"admin"},"",`${basePrefix()||"/index"}/admin${adminState.section==="sources"?"/sources":""}`);renderAdminWorkspace();}); }
    async function renderRootFolders() {
      const body=await api("/api/admin/library/roots"), rows=body.items||[];
      libraryViewEl.innerHTML=`${adminTabs()}<section class="admin-panel"><div class="library-toolbar"><h2>Library Management</h2><button class="btn secondary" id="scanLibrary">Scan all folders</button></div><h3>Root Folders</h3><p class="pending-note">Only folders mounted inside this Docker container can be selected. This changes library configuration only; it never deletes folders or files.</p><div class="root-list">${rows.map(row=>`<div class="root-row"><span><strong>${escapeHtml(row.path)}</strong><small>${row.mediaType==="movie"?"Movies":"TV Shows"} · ${row.exists?row.readable?"Exists and readable":"Exists but inaccessible":"Missing"}</small></span><span class="episode-row-actions"><button class="btn secondary root-scan" data-path="${escapeHtml(row.path)}">Scan</button><button class="btn secondary root-remove" data-path="${escapeHtml(row.path)}" data-type="${row.mediaType}">Remove from library configuration</button></span></div>`).join("")||'<div class="pending-note">No root folders are configured.</div>'}</div><div class="folder-actions"><button class="btn" id="addRootFolder">Add Root Folder</button></div></section><div class="folder-picker" id="folderPicker" hidden></div>`;
      $("scanLibrary").onclick=startLibraryScan;
      libraryViewEl.querySelectorAll(".root-scan").forEach(button=>button.onclick=startLibraryScan);
      libraryViewEl.querySelectorAll(".root-remove").forEach(button=>button.onclick=async()=>{if(!confirm("Remove from library configuration? Files will not be deleted."))return;await api("/api/admin/library/roots/remove",{method:"POST",body:JSON.stringify({path:button.dataset.path,mediaType:button.dataset.type})});renderRootFolders();});
      $("addRootFolder").onclick=()=>openFolderPicker();
    }
    async function openFolderPicker(path="") {
      const dialog=$("folderPicker"); if(!dialog)return;
      dialog.hidden=false; dialog.innerHTML='<div class="folder-picker-sheet"><h2>Add Root Folder</h2><div class="pending-note">Loading mounted folders…</div></div>';
      try { const body=await api(`/api/admin/library/folders${path?`?path=${encodeURIComponent(path)}`:""}`); if(body.empty){dialog.innerHTML='<div class="folder-picker-sheet"><h2>Add Root Folder</h2><p>No mounted media folders are available. Add a Docker volume mount first.</p><button class="btn secondary" id="folderCancel">Cancel</button></div>'; $("folderCancel").onclick=()=>dialog.hidden=true;return;}
        const crumbs=(body.breadcrumbs||[]).map(item=>`<button class="btn secondary folder-crumb" data-path="${escapeHtml(item.path)}">${escapeHtml(item.name)}</button>`).join("");
        dialog.innerHTML=`<div class="folder-picker-sheet"><h2>Add Root Folder</h2><div class="folder-breadcrumbs">${crumbs}</div><div class="folder-path"><code>${escapeHtml(body.path)}</code></div><div class="folder-actions">${body.parent?`<button class="btn secondary" id="folderParent">Parent folder</button>`:""}</div><div class="folder-rows">${(body.directories||[]).map(item=>`<button class="folder-row folder-open" data-path="${escapeHtml(item.path)}">📁 ${escapeHtml(item.name)}</button>`).join("")||'<div class="pending-note">No subfolders.</div>'}</div><div class="field"><label>Library type</label><select id="rootMediaType"><option value="movie">Movies</option><option value="tv">TV Shows</option></select></div><div class="folder-actions"><button class="btn" id="folderUse">Use This Folder</button><button class="btn secondary" id="folderCancel">Cancel</button></div></div>`;
        dialog.querySelectorAll(".folder-open,.folder-crumb").forEach(button=>button.onclick=()=>openFolderPicker(button.dataset.path)); $("folderParent")?.addEventListener("click",()=>openFolderPicker(body.parent)); $("folderCancel").onclick=()=>dialog.hidden=true;
        $("folderUse").onclick=async()=>{const type=$("rootMediaType").value; await api("/api/admin/library/roots/add",{method:"POST",body:JSON.stringify({path:body.path,mediaType:type})}); dialog.hidden=true; renderRootFolders();};
      } catch(error) { dialog.innerHTML=`<div class="folder-picker-sheet"><h2>Add Root Folder</h2><p>${escapeHtml(error.message)}</p><button class="btn secondary" id="folderCancel">Cancel</button></div>`; $("folderCancel").onclick=()=>dialog.hidden=true; }
    }
    const renderAdminOverview = renderAdmin;
    async function renderAdminWorkspace() {
      if (!adminState.unlocked) { libraryViewEl.innerHTML=`<section class="admin-lock"><h2>Admin locked</h2><p>Enter the admin password to access maintenance and configuration tools.</p><div class="field"><label for="adminUnlockPassword">Admin password</label><input id="adminUnlockPassword" type="password" autocomplete="current-password"></div><button class="btn" id="unlockAdmin">Unlock Admin</button><div class="admin-error" id="adminUnlockError"></div></section>`; $("unlockAdmin").onclick=async()=>{const password=$("adminUnlockPassword").value;adminPassword=password;try{await api("/api/admin/library/dashboard");adminState.unlocked=true;renderAdminWorkspace();}catch(_){adminPassword="";$("adminUnlockError").textContent="Incorrect password";}};return; }
      if(adminState.section==="sources") { await renderSources(); libraryViewEl.insertAdjacentHTML("afterbegin",adminTabs()+`<div class="library-toolbar"><span class="library-stat">Admin → Sources</span><button class="btn secondary" id="lockAdmin">Lock Admin</button></div>`); bindAdminTabs(); $("lockAdmin").onclick=()=>{adminPassword="";adminState.unlocked=false;renderAdminWorkspace();}; return; }
      if(adminState.section==="library") { await renderRootFolders(); bindAdminTabs(); return; }
      if(adminState.section==="integrations"||adminState.section==="settings") { await renderSetup(); libraryViewEl.insertAdjacentHTML("afterbegin",adminTabs()); bindAdminTabs(); return; }
      await renderAdminOverview(); libraryViewEl.insertAdjacentHTML("afterbegin",adminTabs()+`<div class="library-toolbar"><span class="library-stat">Admin unlocked</span><button class="btn secondary" id="lockAdmin">Lock Admin</button></div>`); bindAdminTabs(); $("lockAdmin").onclick=()=>{adminPassword="";adminState.unlocked=false;renderAdminWorkspace();};
    }
    renderAdmin = renderAdminWorkspace;
    const linesValue=(value)=>Array.isArray(value)?value.join("\\n"):String(value||"");
    const splitLines=(value)=>String(value||"").split(/\\n|,/).map(x=>x.trim()).filter(Boolean);
    async function renderSetup() {
      try {
        const body=await api("/api/admin/setup"), setup=body.setup||{};
        const sources=setup.sources||[];
        setTimeout(()=>{const grid=libraryViewEl.querySelector('.admin-grid');if(!grid||$('setupAdminPassword'))return;grid.insertAdjacentHTML('afterbegin',`<section class='admin-panel'><h3>Admin access</h3><div class='panel-body'><div class='field'><label>Admin password</label><input id='setupAdminPassword' type='password' placeholder='${setup.adminPasswordConfigured?"Enter a new password to replace it":"Create a password (minimum 10 characters)"}'></div><button class='btn secondary' id='saveAdminPassword'>Save admin password</button><div class='pending-note'>The password is stored as a secure hash and protects future setup changes.</div></div></section>`);$('saveAdminPassword').onclick=async()=>{const password=$('setupAdminPassword').value;try{await api('/api/admin/setup/security',{method:'POST',body:JSON.stringify({password})});adminPassword=password;showToast('Admin password saved');renderSetup();}catch(e){setStatus(e.message,true);}};},0);
        const sourceRows=sources.map(s=>`<div class="file-row"><span><b>${escapeHtml(s.name)}</b><small>${escapeHtml(s.base_url)} · ${escapeHtml(s.last_status||"unknown")}</small></span><span class="episode-row-actions"><button class="btn secondary source-test" data-id="${escapeHtml(s.id)}">Test</button><button class="btn secondary source-toggle" data-id="${escapeHtml(s.id)}" data-enabled="${s.enabled?"0":"1"}">${s.enabled?"Disable":"Enable"}</button><button class="btn secondary source-delete" data-id="${escapeHtml(s.id)}">Remove</button></span></div>`).join("")||'<div class="pending-note">No sources configured yet.</div>';
        libraryViewEl.innerHTML=`<div class="library-toolbar"><h2>Admin Setup</h2><span class="library-stat">Changes apply immediately</span></div><div class="admin-grid"><section class="admin-panel"><h3>1. Jellyfin connection</h3><div class="panel-body"><div class="field"><label>Jellyfin URL</label><input id="setupJellyfinUrl" value="${escapeHtml(setup.jellyfinUrl||"")}" placeholder="http://server:8096"></div><div class="field"><label>Jellyfin API key</label><input id="setupJellyfinKey" type="password" placeholder="${setup.jellyfinApiKeyConfigured?"Configured — enter only to replace":"Paste API key"}"></div><div class="actions"><button class="btn secondary" id="testJellyfin">Test connection</button><button class="btn secondary" id="loadJellyfinLibraries">Load libraries</button></div><div id="jellyfinSetupResult" class="pending-note"></div><div id="jellyfinLibraries"></div></div></section><section class="admin-panel"><h3>2. Local library paths</h3><div class="panel-body"><div class="field"><label>Movie folders — one per line</label><textarea id="setupMoviePaths" rows="4">${escapeHtml(linesValue(setup.moviePaths))}</textarea></div><div class="field"><label>TV / Anime folders — one per line</label><textarea id="setupTvPaths" rows="4">${escapeHtml(linesValue(setup.tvPaths))}</textarea></div><div class="field"><label>Minimum video file size (MB)</label><input id="setupMinSize" type="number" min="0" value="${escapeHtml(setup.minFileSizeMb||30)}"></div><button class="btn secondary" id="validatePaths">Validate paths</button><div id="pathResult" class="pending-note"></div></div></section><section class="admin-panel"><h3>3. Metadata & sync</h3><div class="panel-body"><div class="field"><label>TMDB API key</label><input id="setupTmdbKey" type="password" placeholder="${setup.tmdbApiKeyConfigured?"Configured — enter only to replace":"Optional, for posters and metadata"}"></div><div class="field"><label>Automatic sync interval (minutes, 0 = manual)</label><input id="setupAutoSync" type="number" min="0" max="10080" value="${escapeHtml(setup.autoSyncMinutes||0)}"></div><button class="btn" id="saveSetup">Save setup</button><div class="pending-note">Saving does not expose stored API keys in this browser.</div></div></section><section class="admin-panel"><h3>4. Content sources</h3><div class="panel-body"><div id="sourceRows">${sourceRows}</div><div class="field"><label>Source name</label><input id="sourceName" placeholder="My compatible source"></div><div class="field"><label>Source URL</label><input id="sourceUrl" placeholder="https://example.com"></div><div class="field"><label>Priority (lower runs first)</label><input id="sourcePriority" type="number" value="100"></div><button class="btn secondary" id="saveSource">Add source</button><div class="pending-note">Only sources using the compatible search layout work without a custom adapter.</div></div></section></div>`;
        const renderLibraryChoices=(items)=>{const selected=new Set(setup.jellyfinLibraryIds||[]); const mappings=setup.pathMappings||[]; $("jellyfinLibraries").innerHTML=items.length?`<div class="episode-list">${items.map(i=>{const mapped=mappings.find(m=>m.libraryId===i.id)||{}; const type=/movie/i.test(i.type||"")?"movie":"tv"; return `<div class="file-row"><span><label><input type="checkbox" class="jellyfin-library-choice" value="${escapeHtml(i.id)}" ${selected.has(i.id)?"checked":""}> <b>${escapeHtml(i.name)}</b></label><small>${escapeHtml(i.type||"other")} · ${(i.paths||[]).map(escapeHtml).join(", ")}</small><input class="path-mapping" data-library-id="${escapeHtml(i.id)}" data-jellyfin-path="${escapeHtml((i.paths||[])[0]||"")}" data-media-type="${type}" value="${escapeHtml(mapped.localPath||"")}" placeholder="App/server path for this library"></span></div>`;}).join("")}</div>`:'<div class="pending-note">No selectable Jellyfin libraries found.</div>';};
        $("testJellyfin").onclick=async()=>{const target=$("jellyfinSetupResult");target.textContent="Testing…";try{const r=await api("/api/admin/setup/test-jellyfin",{method:"POST",body:JSON.stringify({url:$("setupJellyfinUrl").value,apiKey:$("setupJellyfinKey").value})});target.textContent=`Connected: ${r.server}${r.version?` · ${r.version}`:""}`;}catch(e){target.textContent=e.message;}};
        $("loadJellyfinLibraries").onclick=async()=>{const target=$("jellyfinSetupResult");target.textContent="Loading libraries…";try{const key=$("setupJellyfinKey").value;const r=key?await api("/api/admin/setup/load-jellyfin-libraries",{method:"POST",body:JSON.stringify({url:$("setupJellyfinUrl").value,apiKey:key})}):await api("/api/admin/setup/jellyfin/libraries");renderLibraryChoices(r.items||[]);target.textContent="Select libraries and enter each app/server path, then Save setup.";}catch(e){target.textContent=e.message;}};
        $("validatePaths").onclick=async()=>{const target=$("pathResult");target.textContent="Checking…";try{const r=await api("/api/admin/setup/validate-paths",{method:"POST",body:JSON.stringify({paths:[...splitLines($("setupMoviePaths").value),...splitLines($("setupTvPaths").value)]})});target.innerHTML=(r.items||[]).map(x=>`${escapeHtml(x.path)} — ${x.readable?"ready":"not accessible"}`).join("<br>");}catch(e){target.textContent=e.message;}};
        $("saveSetup").onclick=async()=>{const selected=[...document.querySelectorAll(".jellyfin-library-choice:checked")].map(x=>x.value);const pathMappings=[...document.querySelectorAll(".path-mapping")].map(x=>({libraryId:x.dataset.libraryId,jellyfinPath:x.dataset.jellyfinPath,localPath:x.value,mediaType:x.dataset.mediaType})).filter(x=>x.localPath.trim());try{await api("/api/admin/setup/save",{method:"POST",body:JSON.stringify({jellyfinUrl:$("setupJellyfinUrl").value,jellyfinApiKey:$("setupJellyfinKey").value,tmdbApiKey:$("setupTmdbKey").value,moviePaths:splitLines($("setupMoviePaths").value),tvPaths:splitLines($("setupTvPaths").value),jellyfinLibraryIds:selected,minFileSizeMb:$("setupMinSize").value,autoSyncMinutes:$("setupAutoSync").value,pathMappings})});showToast("Setup saved. Run Scan Library to sync now.");renderSetup();}catch(e){setStatus(e.message,true);}};
        $("saveSource").onclick=async()=>{try{await api("/api/admin/setup/sources/save",{method:"POST",body:JSON.stringify({name:$("sourceName").value,baseUrl:$("sourceUrl").value,priority:$("sourcePriority").value,enabled:true})});showToast("Source saved");renderSetup();}catch(e){setStatus(e.message,true);}};
        libraryViewEl.querySelectorAll(".source-test").forEach(b=>b.onclick=async()=>{b.disabled=true;b.textContent="Testing…";try{const r=await api("/api/admin/setup/sources/test",{method:"POST",body:JSON.stringify({id:b.dataset.id})});showToast(`Source ${r.status||"Working"}`);const panel=$("customPreview");if(panel&&r.diagnostics)panel.textContent=JSON.stringify({status:r.status,diagnostics:r.diagnostics},null,2);b.textContent=r.status||"Test";b.disabled=false;}catch(e){setStatus(e.message,true);b.disabled=false;b.textContent="Test";}});
        libraryViewEl.querySelectorAll(".source-toggle").forEach(b=>b.onclick=async()=>{const source=sources.find(s=>s.id===b.dataset.id);if(!source)return;try{await api("/api/admin/setup/sources/save",{method:"POST",body:JSON.stringify({id:source.id,name:source.name,baseUrl:source.base_url,priority:source.priority,enabled:b.dataset.enabled==="1"})});renderSetup();}catch(e){setStatus(e.message,true);}});
        libraryViewEl.querySelectorAll(".source-delete").forEach(b=>b.onclick=async()=>{try{await api("/api/admin/setup/sources/delete",{method:"POST",body:JSON.stringify({id:b.dataset.id})});renderSetup();}catch(e){setStatus(e.message,true);}});
      } catch(error) { libraryError(error); }
    }
    async function renderAdapterMaker() { libraryViewEl.innerHTML=`<div class="library-toolbar"><h2>Adapter Maker</h2><span class="library-stat">Simple guided setup</span></div><div class="admin-grid"><section class="admin-panel"><div class="panel-body"><div class="field"><label>Site name</label><input id="adapterName" placeholder="Example Site"></div><div class="field"><label>Main site URL</label><input id="adapterMain" type="url" placeholder="https://example.com"></div><div class="field"><label>Example content/page URL</label><input id="adapterPage" type="url" placeholder="https://example.com/title/example"></div><div class="field"><label>Optional search query</label><input id="adapterQuery" placeholder="Example title"></div><div class="field"><label>Optional expected quality</label><select id="adapterQuality"><option value="">Any quality</option><option>480p</option><option>720p</option><option>1080p</option><option value="2160p">4K / 2160p</option></select></div><div class="field"><label>Optional example final URL</label><input id="adapterFinal" type="url" placeholder="https://host.example/file"></div><div class="actions"><button class="btn" id="adapterAnalyze">Analyze Site</button><button class="btn secondary" id="adapterTest" disabled>Test Adapter</button><button class="btn secondary" id="adapterSave" disabled>Save Adapter</button></div><label class="pending-note" id="adapterOverrideWrap" hidden><input id="adapterOverride" type="checkbox"> I understand this adapter needs review, but save it anyway.</label><div id="adapterResult" class="pending-note">Enter the two website URLs, then choose Analyze Site.</div></div></section><section class="admin-panel"><h3>Adapter result</h3><div id="adapterCards" class="admin-list">The status cards will appear here.</div><details class="pending-note"><summary>Advanced Debug</summary><pre id="adapterDebug"></pre></details><details class="pending-note"><summary>Generated adapter JSON</summary><pre id="adapterPreview"></pre></details></section></div>`;let result=null;const payload=()=>({siteName:$("adapterName").value,mainSiteUrl:$("adapterMain").value,examplePageUrl:$("adapterPage").value,searchQuery:$("adapterQuery").value,expectedQuality:$("adapterQuality").value,exampleFinalUrl:$("adapterFinal").value});const scoreLabel=n=>n>=95?"🟢 Excellent":n>=80?"🟢 Good":n>=60?"🟡 Needs Review":"🔴 Failed";const simpleReason=(checks,js)=>js?"❌ This site needs a browser-based adapter.":!checks.search_working?"❌ Search not detected":!checks.quality_detected?"❌ Quality not found":!checks.download_button_detected?"❌ Download button not found":!checks.redirect_chain_working?"❌ Redirect chain not working":!checks.final_link_detected?"❌ Final link could not be identified":"❌ Adapter needs review";const show=r=>{const report=r.report||{},checks=report.simple_checks||{};const names={main_site_reachable:"Main site reachable",search_working:"Search working",example_page_valid:"Example page valid",quality_detected:"Quality detected",download_button_detected:"Download button detected",redirect_chain_working:"Redirect chain working",final_link_detected:"Final link detected"};$("adapterCards").innerHTML=Object.entries(names).map(([key,label])=>`<div class="admin-row"><strong>${checks[key]?"🟢":"🔴"} ${label}</strong><small>${checks[key]?"Working":"Not found"}</small></div>`).join("");const ready=Boolean(report.ready_to_save);$("adapterResult").innerHTML=`<strong>${ready?"✅ READY TO USE":"❌ NOT READY"}</strong><br>${ready?"Your adapter passed all automatic checks.":simpleReason(checks,report.javascript_required)}<br><br>Adapter Confidence: <strong>${Number(report.adapter_confidence||0)}% — ${scoreLabel(Number(report.adapter_confidence||0))}</strong>`;$("adapterPreview").textContent=JSON.stringify(r.adapter,null,2);$("adapterDebug").textContent=JSON.stringify({report:r.report,selector_candidates:r.selector_candidates,debug:r.debug},null,2);$("adapterTest").disabled=false;$("adapterOverrideWrap").hidden=ready;$("adapterSave").disabled=!ready&&!$("adapterOverride").checked;};$("adapterOverride").onchange=()=>{$("adapterSave").disabled=!result||!(result.report?.ready_to_save||$("adapterOverride").checked)};$("adapterAnalyze").onclick=async()=>{const b=$("adapterAnalyze");b.disabled=true;$("adapterResult").textContent="Checking the website…";try{result=await api("/api/adapters/analyze",{method:"POST",body:JSON.stringify(payload())});show(result)}catch(e){$("adapterResult").textContent=`❌ ${e.message}`}finally{b.disabled=false}};$("adapterTest").onclick=async()=>{if(!result)return;$("adapterResult").textContent="Testing the adapter…";try{result=await api("/api/adapters/test",{method:"POST",body:JSON.stringify({adapter:result.adapter,examplePageUrl:$("adapterPage").value,expectedQuality:$("adapterQuality").value})});show(result)}catch(e){$("adapterResult").textContent=`❌ ${e.message}`}};$("adapterSave").onclick=async()=>{if(!result)return;try{const r=await api("/api/adapters/save",{method:"POST",body:JSON.stringify({adapter:result.adapter})});showToast(`Adapter ${r.adapter.id} saved`)}catch(e){$("adapterResult").textContent=`❌ ${e.message}`}}; }
    async function enhanceAdminAdapters(){try{const body=await api("/api/adapters");const grid=libraryViewEl.querySelector(".admin-grid");if(!grid||$("savedAdapters"))return;grid.insertAdjacentHTML("beforeend",`<section class="admin-panel" id="savedAdapters"><h3>Adapters</h3><div class="admin-list">${(body.adapters||[]).map(a=>`<div class="admin-row"><strong>${escapeHtml(a.name)} · ${a.enabled?(a.health?.status==="Working"?"🟢 Working":"🟡 Needs retest"):"⚪ Disabled"}</strong><small>${escapeHtml(a.health?.last_tested_at||"Never tested")}</small><span class="episode-row-actions"><button class="btn secondary adapter-toggle" data-id="${escapeHtml(a.id)}" data-enabled="${a.enabled?"0":"1"}">${a.enabled?"Disable":"Enable"}</button><button class="btn secondary adapter-retest" data-id="${escapeHtml(a.id)}">Retest</button><button class="btn secondary adapter-delete" data-id="${escapeHtml(a.id)}">Delete</button></span></div>`).join("")||"No saved adapters."}</div></section>`);grid.querySelectorAll(".adapter-toggle").forEach(b=>b.onclick=async()=>{await api("/api/adapters/toggle",{method:"POST",body:JSON.stringify({adapterId:b.dataset.id,enabled:b.dataset.enabled==="1"})});renderAdmin()});grid.querySelectorAll(".adapter-retest").forEach(b=>b.onclick=async()=>{const a=(body.adapters||[]).find(x=>x.id===b.dataset.id);if(!a)return;await api("/api/adapters/retest",{method:"POST",body:JSON.stringify({adapterId:a.id,adapter:a,examplePageUrl:`https://${a.domains[0]}`})});renderAdmin()});grid.querySelectorAll(".adapter-delete").forEach(b=>b.onclick=async()=>{if(!confirm("Delete this adapter?"))return;await api("/api/adapters/delete",{method:"POST",body:JSON.stringify({adapterId:b.dataset.id})});renderAdmin()});}catch(_){}}
    function enhanceAdapterMaker(){const wrap=$("adapterOverrideWrap"),save=$("adapterSave");if(!wrap||!save||$("adapterUseInSearch"))return;wrap.insertAdjacentHTML("beforebegin",'<label class="pending-note"><input id="adapterUseInSearch" type="checkbox" checked> Use this adapter in main search</label>');save.addEventListener("click",async event=>{event.stopImmediatePropagation();const preview=$("adapterPreview"),result=$("adapterResult");try{const adapter=JSON.parse(preview.textContent);adapter.enabled=$("adapterUseInSearch").checked;let mode="";for(;;){try{const body=await api("/api/adapters/save",{method:"POST",body:JSON.stringify({adapter,saveMode:mode})});result.innerHTML=`<strong>✅ Adapter saved successfully</strong><br>Name: ${escapeHtml(body.adapter.name)}<br>File: ${escapeHtml(body.storage_location)}<br>Main search: ${body.main_search_enabled?"Enabled":"Disabled — retest needed"}`;showToast(`Adapter ${body.adapter.name} saved`);break;}catch(error){if(!/already exists/i.test(error.message||""))throw error;const choice=window.prompt("An adapter with this ID already exists. Type UPDATE to replace it, NEW to save a separate copy, or leave blank to cancel.","");if(!choice)break;mode=/^update$/i.test(choice)?"update":/^new$/i.test(choice)?"new":"";if(!mode){result.textContent="Save cancelled. Type UPDATE or NEW when asked.";break;}}}}catch(error){result.textContent=`❌ ${error.message}`;}},true);const edit=sessionStorage.getItem("adapter-edit");if(edit){try{const a=JSON.parse(edit);$("adapterName").value=a.name||"";$("adapterMain").value=`https://${(a.domains||[])[0]||""}`;$("adapterPage").value=a.maker?.example_page_url||"";$("adapterQuery").value=a.maker?.search_query||"";$("adapterQuality").value=a.maker?.expected_quality||"";$("adapterUseInSearch").checked=Boolean(a.enabled);$("adapterPreview").textContent=JSON.stringify(a,null,2);$("adapterResult").textContent="Editing saved adapter. Click Analyze Site to retest it before saving.";sessionStorage.removeItem("adapter-edit");}catch(_){}}}
    async function renderSavedAdapters(){try{const body=await api("/api/adapters"),summary=body.summary||{},adapters=body.adapters||[],invalid=body.invalid_files||[];const grid=libraryViewEl.querySelector(".admin-grid");if(!grid||$("savedAdapters"))return;const statusIcon=s=>({Working:"🟢",Failed:"🔴",Disabled:"⚪","Needs retest":"🟡"}[s]||"🟡");grid.insertAdjacentHTML("beforeend",`<section class="admin-panel" id="savedAdapters"><div class="library-toolbar"><h3>Saved Adapters</h3><button class="btn secondary" id="refreshAdapters">Refresh List</button></div><div class="admin-kpi"><span>Total Saved<b>${Number(summary.total||0)}</b></span><span>Enabled in Search<b>${Number(summary.enabled||0)}</b></span><span>Working<b>${Number(summary.working||0)}</b></span><span>Failed<b>${Number(summary.failed||0)}</b></span><span>Disabled<b>${Number(summary.disabled||0)}</b></span></div><div class="pending-note">Adapter storage: <strong>${escapeHtml(body.storage_directory||"adapters/")}</strong></div><div class="row"><div class="field"><label>Find adapter</label><input id="adapterFilter" placeholder="Name or domain"></div><div class="field"><label>Status</label><select id="adapterStatus"><option value="">All</option><option>Working</option><option>Needs retest</option><option>Failed</option><option>Disabled</option><option>Enabled</option></select></div></div><div class="admin-list" id="savedAdapterRows"></div></section>`);const rows=$("savedAdapterRows");const draw=()=>{const term=$("adapterFilter").value.toLowerCase(),filter=$("adapterStatus").value;const visible=adapters.filter(a=>{const text=`${a.name} ${(a.domains||[]).join(" ")}`.toLowerCase();return (!term||text.includes(term))&&(!filter||(filter==="Enabled"?a.enabled:a.display_status===filter));});rows.innerHTML=[...visible.map(a=>`<div class="admin-row"><strong>${statusIcon(a.display_status)} ${escapeHtml(a.name)}</strong><small>ID: ${escapeHtml(a.id)} · Domain: ${escapeHtml((a.domains||[])[0]||"—")}<br>Status: ${escapeHtml(a.display_status)} · Main Search: ${a.enabled?"Enabled":"No"}<br>Last tested: ${escapeHtml(a.health?.last_tested_at?displayTime(a.health.last_tested_at):"Never")} · ${escapeHtml(a.health?.last_test_status||"Not tested")}<br>File: ${escapeHtml(a.storage_location||a.file_name||"")}</small><span class="episode-row-actions"><button class="btn secondary saved-retest" data-id="${escapeHtml(a.id)}">Test</button><button class="btn secondary saved-toggle" data-id="${escapeHtml(a.id)}" data-enabled="${a.enabled?"0":"1"}">${a.enabled?"Disable":"Enable"}</button><button class="btn secondary saved-edit" data-id="${escapeHtml(a.id)}">Edit</button><details><summary>View details</summary><pre>${escapeHtml(JSON.stringify(a,null,2))}</pre></details><button class="btn secondary saved-delete" data-id="${escapeHtml(a.id)}">Delete</button></span></div>`),...invalid.map(f=>`<div class="admin-row"><strong>🔴 Invalid adapter file</strong><small>${escapeHtml(f.storage_location)} · ${escapeHtml(f.error||"Invalid JSON")}</small></div>`)].join("")||'<div class="pending-note">No saved adapters match this filter.</div>';rows.querySelectorAll(".saved-toggle").forEach(b=>b.onclick=async()=>{await api("/api/adapters/toggle",{method:"POST",body:JSON.stringify({adapterId:b.dataset.id,enabled:b.dataset.enabled==="1"})});renderAdmin();});rows.querySelectorAll(".saved-retest").forEach(b=>b.onclick=async()=>{const a=adapters.find(x=>x.id===b.dataset.id);if(!a)return;b.disabled=true;b.textContent="Testing…";try{await api("/api/adapters/retest",{method:"POST",body:JSON.stringify({adapterId:a.id,adapter:a,examplePageUrl:a.maker?.example_page_url||`https://${a.domains[0]}`})});renderAdmin();}catch(e){setStatus(e.message,true);b.disabled=false;b.textContent="Test";}});rows.querySelectorAll(".saved-edit").forEach(b=>b.onclick=()=>{const a=adapters.find(x=>x.id===b.dataset.id);if(a){sessionStorage.setItem("adapter-edit",JSON.stringify(a));libraryState.view="adapters";history.pushState({view:"adapters"},"",libraryRoute("adapters"));renderLibrary();}});rows.querySelectorAll(".saved-delete").forEach(b=>b.onclick=async()=>{if(!confirm("Delete this adapter file?"))return;await api("/api/adapters/delete",{method:"POST",body:JSON.stringify({adapterId:b.dataset.id})});renderAdmin();});};$("adapterFilter").oninput=draw;$("adapterStatus").onchange=draw;$("refreshAdapters").onclick=renderAdmin;draw();}catch(error){setStatus(error.message||"Saved Adapters unavailable",true);}}
    async function renderLibrary(request=beginLibraryRender()) {
      if(libraryState.view==="movies") return renderCollection("movie",request);
      if(libraryState.view==="tv") return renderCollection("tv",request);
      if(libraryState.view==="missing") return renderMissing(request);
      if(libraryState.view==="admin") {
        return renderAdmin();
      }
      return renderRecent(request);
    }
    async function startLibraryScan() { try { const body=await api("/api/admin/library/scan",{method:"POST",body:JSON.stringify({kind:"full"})}); const jellyfin=body.jellyfin||{}; const jellyfinNote=jellyfin.started?" + Jellyfin refresh started":(jellyfin.configured?" (Jellyfin refresh unavailable)":" (Jellyfin not configured)"); setStatus(`Library scan started${jellyfinNote}`); const timer=setInterval(async()=>{try{const state=await api(`/api/library/scan/status/${body.jobId}`); const p=state.job?.progress||{}; setStatus(`Scanning local library${jellyfin.started?" + Jellyfin":""} • ${p.filesChecked||0} files • ${p.matchingItems||0} matched`); if(state.job?.status!=="running"){clearInterval(timer); setStatus(`Local scan ${state.job?.status||"completed"}${jellyfin.started?"; Jellyfin is refreshing in background":""}`); renderLibrary();}}catch(_){clearInterval(timer)}},1500);}catch(e){setStatus(e.message,true)} }
    function libraryLinkRows(links) {
      if (!links.length) return '<div class="pending-note">Direct link nahi mila. Source par show/season page available ho sakta hai.</div>';
      return `<div class="library-link-list">${links.map((link, index) => {
        const pending=Boolean(link.pending), key=link.resolve_url||link.url||"";
        const data=`data-url="${escapeHtml(link.url||"")}" data-resolve="${escapeHtml(link.resolve_url||"")}" data-pending="${pending?"1":"0"}" data-key="${escapeHtml(key)}" data-kind="${escapeHtml(link.kind||"")}"`;
        return `<div class="file-row library-link-row"><span><b class="link-quality">${index+1}. ${escapeHtml(link.quality_label||link.quality||"Link")}</b>${link.variant?` · ${escapeHtml(link.variant)}`:""}<small>${escapeHtml(link.size||"")}</small></span><span class="episode-row-actions"><button class="btn secondary library-copy" ${data}>${pending?"Get Link":"Copy"}</button><button class="btn secondary library-open" ${data}>Open</button><button class="btn secondary library-telegram icon-btn" ${data} aria-label="Copy Telegram message and open bot" title="Copy Telegram message and open bot">${telegramIconSvg()}</button></span></div>`;
      }).join("")}</div>`;
    }
    async function resolveLibraryLink(button) {
      let url=button.dataset.url||"";
      if (button.dataset.pending !== "1") return url;
      const resolveUrl=button.dataset.resolve||"";
      if (!resolveUrl) throw new Error("Direct link source missing");
      button.disabled=true; button.textContent="Getting…";
      try {
        const body=await api("/api/resolve",{method:"POST",body:JSON.stringify({url:resolveUrl})});
        url=body.url||"";
        if (!url) throw new Error("Direct link not found");
        const row=button.closest(".library-link-row");
        row?.querySelectorAll("[data-resolve]").forEach(action=>{action.dataset.url=url;action.dataset.pending="0"});
        button.textContent="Copy";
        return url;
      } finally { button.disabled=false; }
    }
    function bindLibraryLinks(panel) {
      panel.querySelectorAll(".library-copy").forEach(button=>button.onclick=async()=>{try {const url=await resolveLibraryLink(button);if(!url) return;const copied=await copyText(url);button.textContent=copied?"Copied":"Select";setTimeout(()=>button.textContent="Copy",1200);}catch(error){setStatus(error.message,true);}});
      panel.querySelectorAll(".library-open").forEach(button=>button.onclick=async()=>{const popup=button.dataset.pending==="1"?window.open("","_blank"):null;try {const url=await resolveLibraryLink(button);if(!url) throw new Error("Direct link not found");if(popup) popup.location.href=url;else window.open(url,"_blank");}catch(error){popup?.close();setStatus(error.message,true);}});
      panel.querySelectorAll(".library-telegram").forEach(button=>button.onclick=async()=>{try {const url=await resolveLibraryLink(button);if(!url) return;const message=button.dataset.kind==="Season Zip"?`/m ${url} -e -up rcl`:`/m ${url} -up rcl`;const copied=await copyText(message);if(!copied) throw new Error("Telegram message copy nahi hua");setStatus("Telegram message copied");showToast("Message copied. Paste it in Telegram and press Send.");window.open("https://t.me/HEROKU8267BOT","_blank");}catch(error){setStatus(error.message||"Telegram action failed",true);}});
    }
    async function findFromLibrary(item, episode=null, targetPanel=null, season=null) {
      const panel=targetPanel || $("libraryLinkResults");
      if (!panel) return;
      const suffix=episode?` S${String(episode.seasonNumber||0).padStart(2,"0")}E${String(episode.episodeNumber||0).padStart(2,"0")} ${episode.quality||""} ${(episode.languages||[]).join(" ")}`:"";
      const query=`${item.title}${item.year?` ${item.year}`:""}${suffix}`.trim();
      // Series indexes frequently omit the year. A season ZIP lookup should
      // start with the canonical show title, while episode search keeps its
      // existing fallback-aware query path.
      const searchQuery=season ? item.title : query;
      const lookupLabel=episode?`Finding direct link for S${String(episode.seasonNumber).padStart(2,"0")}E${String(episode.episodeNumber).padStart(2,"0")}…`:season?`Finding Season ${season} ZIP links…`:"Finding links…";
      panel.innerHTML=`<div class="pending-note">${lookupLabel}</div>`;
      try {
        const searchResult=await api(`/api/search?q=${encodeURIComponent(searchQuery)}`);
        const candidates=searchResult.candidates||[];
        // Search indexes often put an older season ahead of the show page.
        // Never hand a clearly different season to the resolver just because it
        // happens to be the first result. Prefer the requested season, then an
        // unqualified show page; reject a results page made only of other seasons.
        const seasonValue=(candidate)=>`${candidate?.title||""} ${candidate?.url||""}`;
        const explicitSeason=(candidate)=>{
          const match=seasonValue(candidate).match(/\b(?:season\s*|s)0*(\d{1,2})\b/i);
          return match?Number(match[1]):null;
        };
        const candidate=season?candidates.find(value=>explicitSeason(value)===Number(season)) || candidates.find(value=>explicitSeason(value)===null):candidates[0];
        if (!candidate) throw new Error("Source par title nahi mila.");
        if (season && explicitSeason(candidate)!==null && explicitSeason(candidate)!==Number(season)) {
          throw new Error(`Source par Season ${season} ka result nahi mila; doosre season ke links hide kar diye gaye.`);
        }
        const result=await api("/api/find",{method:"POST",body:JSON.stringify({query:searchQuery,candidate,quality:state.quality,episodeTarget:episode?{season:Number(episode.seasonNumber),episode:Number(episode.episodeNumber)}:null,seasonTarget:season?Number(season):null})});
        const target=episode?`<div class="pending-note">${result.episodeFallback?"Exact episode nahi mila — season/show fallback shown.":`Direct episode result: S${String(episode.seasonNumber).padStart(2,"0")}E${String(episode.episodeNumber).padStart(2,"0")}`}</div>`:season?`<div class="pending-note">Season ${season} ZIP links only</div>`:"";
        panel.innerHTML=target+libraryLinkRows(result.links||[]);
        bindLibraryLinks(panel);
      } catch(error) { panel.innerHTML=`<div class="pending-note">${escapeHtml(error.message||"Link lookup failed.")}</div>`; setStatus(error.message||"Link lookup failed",true); }
    }
    function libraryImportPanel(item) { if (!item.needsMatch && !item.tmdb_id) return ""; const match= item.needsMatch ? `<p class="import-match-copy">Search TMDB, choose the correct title, then preview the exact folder and filenames before any change is made.</p><div class="match-search"><input id="tmdbQuery" aria-label="Search TMDB" value="${escapeHtml(item.title)}"><button class="btn secondary" id="tmdbSearch">Search TMDB</button></div><div class="tmdb-results" id="tmdbResults" aria-live="polite"></div>` : `<p class="import-match-copy">Matched to TMDB. File renaming is optional and always shows a preview first.</p><button class="btn secondary" id="renamePreview">Preview safe rename</button><div id="renameReview" aria-live="polite"></div>`; return `<section class="detail-section import-match" id="libraryImport"><h3>${item.needsMatch?"Identify this title":"Organize local files"}</h3>${match}</section>`; }
    function bindLibraryImport(item, kind, id) {
      $("tmdbSearch")?.addEventListener("click", async () => {
        const output=$("tmdbResults"), query=$("tmdbQuery").value.trim();
        if (!query) return;
        output.textContent="Searching TMDB…";
        try {
          const body=await api("/api/admin/library/tmdb-search", {method:"POST",body:JSON.stringify({type:kind,query})});
          const rows=body.items||[];
          output.innerHTML=rows.length ? rows.map(row => {
            const poster=row.posterPath ? libraryImage(`/api/tmdb-image?path=w92${row.posterPath}`) : "";
            return `<button class="tmdb-choice" data-id="${Number(row.id)||0}">${poster?`<img src="${escapeHtml(poster)}" alt="">`:'<span class="tmdb-poster-placeholder" aria-hidden="true"></span>'}<span><strong>${escapeHtml(row.title||"Untitled")}</strong><br><small>${escapeHtml(row.year||"Year unknown")}</small></span><span>Match</span></button>`;
          }).join("") : '<div class="pending-note">No TMDB results. Try a shorter title or add the year.</div>';
          output.querySelectorAll(".tmdb-choice").forEach(button => button.onclick=async () => {
            button.disabled=true; button.lastElementChild.textContent="Matching…";
            try {
              await api("/api/admin/library/manual-match", {method:"POST",body:JSON.stringify({itemId:item.id,tmdbId:Number(button.dataset.id)})});
              showToast("TMDB match saved — review the rename preview when ready");
              await openLibraryDetail(kind,id,{push:false,season:libraryState.detail?.season});
            } catch(error) { button.disabled=false; button.lastElementChild.textContent="Match"; showToast(error.message||"TMDB match failed"); }
          });
        } catch(error) { output.innerHTML=`<div class="pending-note">${escapeHtml(error.message||"TMDB search failed.")}</div>`; }
      });
      $("renamePreview")?.addEventListener("click", async () => {
        const review=$("renameReview"), button=$("renamePreview");
        button.disabled=true; button.textContent="Building preview…";
        try {
          const body=await api("/api/admin/library/rename-preview", {method:"POST",body:JSON.stringify({itemId:item.id})});
          const plan=body.plan, moves=plan.moves||[];
          review.innerHTML=`<div class="rename-preview"><strong>${plan.writable?"Nothing has been renamed yet. Review the planned changes:":"This media folder is read-only; preview only:"}</strong>${moves.map(move=>`<div class="rename-move"><span>${escapeHtml(move.from)}</span><b>→</b><span>${escapeHtml(move.to)}</span></div>`).join("")}${plan.writable?'<label class="rename-confirm"><input type="checkbox" id="renameConfirm">I checked this preview. Rename these local files now.</label><button class="btn" id="applyRename" disabled>Rename files</button>':"<div class='pending-note'>Enable write access to the media folder before applying this preview.</div>"}</div>`;
          $("renameConfirm")?.addEventListener("change", event => { $("applyRename").disabled=!event.target.checked; });
          $("applyRename")?.addEventListener("click", async () => {
            const apply=$("applyRename"); apply.disabled=true; apply.textContent="Renaming…";
            try {
              const result=await api("/api/admin/library/rename", {method:"POST",body:JSON.stringify({itemId:item.id,confirmed:true})});
              showToast(`${result.renamed||0} file(s) renamed`);
              await openLibraryDetail(kind,id,{push:false,season:libraryState.detail?.season});
            } catch(error) { apply.disabled=false; apply.textContent="Rename files"; showToast(error.message||"Rename failed"); }
          });
        } catch(error) { review.innerHTML=`<div class="pending-note">${escapeHtml(error.message||"Could not prepare rename preview.")}</div>`; }
        finally { button.disabled=false; button.textContent="Preview safe rename"; }
      });
    }
    async function openLibraryDetail(kind,id,options={}) { try { const {push=true,season=null}=options; if(push){ saveLibraryScroll(); history.pushState({view:kind==="movie"?"movies":"tv",detail:{kind,id,season},scrollY:window.scrollY},"",libraryDetailUrl(kind,id,season)); } libraryState.detail={kind,id,season}; const body=await api(`/api/library/${kind==="movie"?"movies":"tv"}/${id}`), item=body.item; if(!item) throw new Error("Item unavailable"); let seasons=[]; if(kind==="tv") seasons=(await api(`/api/library/tv/${id}/seasons`)).items||[]; const poster=libraryImage(item.posterUrl), backdrop=libraryImage(item.backdropUrl); const files=(item.files||[]).slice(0,12).map(f=>`<div class="file-row"><span>${escapeHtml(f.filename)}</span><span>${escapeHtml(f.resolution||"")} · ${bytes(f.size)}</span></div>`).join(""); const seasonHtml=seasons.map(s=>`<details class="season-accordion" data-season="${s.seasonNumber}" ${Number(season)===Number(s.seasonNumber)?"open":""}><summary>Season ${s.seasonNumber} · ${s.availableEpisodes}/${s.totalEpisodes||"?"} ${statusBadge(s.status)}</summary><div class="episode-list">${(s.episodes||[]).map(e=>{const state=e.available?"available":"missing"; const label=e.available?(e.quality||"Available"):"Missing"; return `<div class="episode-entry"><div class="episode-row ${state}" data-available="${e.available?"true":"false"}"><span>E${String(e.episodeNumber||0).padStart(2,"0")} · ${escapeHtml(e.title||e.quality||"Episode")} · ${escapeHtml(label)}</span><span class="episode-row-actions"><button class="btn secondary episode-find" data-season="${s.seasonNumber}" data-episode="${e.episodeNumber}" data-quality="${escapeHtml(e.quality||"")}" data-lang="${escapeHtml((e.languages||[]).join(" "))}">Find Link</button></span></div><div class="episode-link-result" aria-live="polite"></div></div>`}).join("")||'<div class="pending-note">No local episode files.</div>'}</div></details>`).join(""); libraryDetailEl.innerHTML=`<div class="detail-sheet"><div class="detail-hero" style="background-image:${backdrop?`url('${escapeHtml(backdrop)}')`:"none"}">${poster?`<img class="detail-poster" src="${escapeHtml(poster)}" alt="">`:""}<div><h2 class="detail-title">${escapeHtml(item.title)}</h2><div class="library-card-meta">${escapeHtml(item.year||"")} · ${escapeHtml(item.originalTitle||item.original_language||"Unknown")} · ${escapeHtml((item.genres||[]).join(", "))} ${item.runtime?`· ${escapeHtml(item.runtime)} min`:""} ${item.rating?`· ★ ${Number(item.rating).toFixed(1)}`:""}</div><p class="detail-overview">${escapeHtml(item.overview||"No overview available.")}</p><div class="detail-actions">${kind==="movie"?'<button class="btn" id="detailFind">Find Links</button>':""}<button class="btn secondary" id="detailClose">Close</button><button class="btn secondary" id="detailRefresh">Refresh Library</button></div></div></div><div class="detail-body"><section class="detail-section"><h3>Local availability</h3><div class="library-card-meta">${statusBadge(item.needsMatch?"NEEDS MATCH":item.available?"AVAILABLE":"MISSING")} <span>${item.total_files||0} files</span><span>${bytes(item.total_size)}</span><span>${escapeHtml((item.qualities||[]).join(" · ")||"Unknown quality")}</span></div></section>${libraryImportPanel(item)}${kind==="movie"?'<section class="detail-section" id="libraryLinkResults"></section>':""}${kind==="tv"?`<section class="detail-section"><h3>Seasons</h3>${seasonHtml||'<div class="pending-note">Season metadata will appear after matching.</div>'}</section>`:`<section class="detail-section"><h3>Files</h3><div class="file-list">${files||'<div class="pending-note">No active local files.</div>'}</div></section>`}</div></div>`; libraryDetailEl.classList.add("open"); bindLibraryImport(item,kind,id); $("detailClose").onclick=closeLibraryDetail; $("detailFind")?.addEventListener("click",()=>findFromLibrary(item)); $("detailRefresh").onclick=async()=>{const button=$("detailRefresh"); button.disabled=true; button.textContent="Checking files…"; try { const scan=await api(`/api/admin/library/refresh/${item.id}`,{method:"POST",body:"{}"}); const wait=async()=>{const state=await api(`/api/library/scan/status/${scan.jobId}`); if(state.job?.status==="running") return setTimeout(wait,500); if(state.job?.status!=="completed") throw new Error(state.job?.error||"Library refresh finished with warnings"); await openLibraryDetail(kind,id,{push:false,season:libraryState.detail?.season}); showToast("Library refreshed — episode availability updated"); }; await wait(); } catch(error) { button.disabled=false; button.textContent="Refresh Library"; showToast(error.message||"Library refresh failed"); }}; libraryDetailEl.querySelectorAll(".season-accordion").forEach(detail=>detail.addEventListener("toggle",()=>{if(!detail.open)return; libraryState.detail={kind,id,season:Number(detail.dataset.season)}; history.replaceState({...history.state,detail:libraryState.detail},"",libraryDetailUrl(kind,id,libraryState.detail.season));})); libraryDetailEl.querySelectorAll(".episode-find").forEach(b=>b.onclick=()=>{libraryDetailEl.querySelectorAll(".episode-link-result").forEach(panel=>{if(panel!==b.closest(".episode-entry")?.querySelector(".episode-link-result")) panel.innerHTML="";});findFromLibrary(item,{seasonNumber:b.dataset.season,episodeNumber:b.dataset.episode,quality:b.dataset.quality,languages:b.dataset.lang.split(" ")},b.closest(".episode-entry")?.querySelector(".episode-link-result"));}); } catch(e){setStatus(e.message,true)} }
    function attachSeasonZipActions() {
      libraryDetailEl.querySelectorAll(".season-accordion").forEach(detail => {
        if (detail.dataset.seasonZipBound === "1") return;
        const seasonNumber=Number(detail.dataset.season), episodeList=detail.querySelector(".episode-list");
        if (!seasonNumber || !episodeList) return;
        detail.dataset.seasonZipBound="1";
        const tools=document.createElement("div");
        tools.className="season-zip-tools";
        tools.innerHTML=`<button class="btn secondary season-zip-find">Find Season ${seasonNumber} ZIP Links</button><div class="season-zip-result" aria-live="polite"></div>`;
        episodeList.before(tools);
        tools.querySelector(".season-zip-find").onclick=async()=>{
          const current=libraryState.detail;
          if (!current?.id) return;
          try {
            const body=await api(`/api/library/tv/${current.id}`), item=body.item;
            if (!item) throw new Error("Show unavailable");
            findFromLibrary(item,null,tools.querySelector(".season-zip-result"),seasonNumber);
          } catch(error) {
            tools.querySelector(".season-zip-result").innerHTML=`<div class="pending-note">${escapeHtml(error.message||"Season ZIP lookup failed.")}</div>`;
          }
        };
      });
    }
    new MutationObserver(attachSeasonZipActions).observe(libraryDetailEl,{childList:true,subtree:true});
    function closeLibraryDetail(){ const wasDeepLink=Boolean(libraryDetailFromUrl()); libraryDetailEl.classList.remove("open");libraryDetailEl.innerHTML="";libraryState.detail=null; if(wasDeepLink){ history.replaceState({view:libraryState.view},"",libraryRoute(libraryState.view)); restoreLibraryScroll(); } }
    document.querySelectorAll("#appNav [data-view],#bottomNav [data-view],#mobileMoreMenu [data-view]").forEach(button=>button.addEventListener("click",()=>navigate(button.dataset.view)));
    $("mobileMoreBtn")?.addEventListener("click",()=>{const menu=$("mobileMoreMenu"),button=$("mobileMoreBtn"),open=menu.hidden;menu.hidden=!open;button.setAttribute("aria-expanded",String(open));});
    document.addEventListener("keydown",event=>{if(event.key==="Escape")closeMobileMore();});
    document.addEventListener("pointerdown",event=>{const menu=$("mobileMoreMenu"),button=$("mobileMoreBtn");if(menu&&!menu.hidden&&!menu.contains(event.target)&&!button?.contains(event.target))closeMobileMore();});
    window.addEventListener("popstate",async()=>{const view=libraryViewFromPath(), detail=libraryDetailFromUrl(); await navigate(view,false); if(detail) openLibraryDetail(detail.kind,detail.id,{push:false,season:detail.season}); else {closeLibraryDetail();restoreLibraryScroll();}}); libraryDetailEl.addEventListener("click",e=>{if(e.target===libraryDetailEl)closeLibraryDetail()}); window.addEventListener("scroll",()=>backToTopEl.classList.toggle("visible",window.scrollY>700)); backToTopEl.onclick=()=>window.scrollTo({top:0,behavior:"smooth"});
    if(isLibraryRoute()) { const detail=libraryDetailFromUrl(); navigate(libraryViewFromPath(),false).then(()=>{ if(detail) openLibraryDetail(detail.kind,detail.id,{push:false,season:detail.season}); else restoreLibraryScroll(); }); }
    loadWallpapers();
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
    if episode_number:
        return {"season": season, "kind": f"Episode {int(episode_number):02d}"}
    if filename.lower().endswith(ARCHIVE_EXTENSIONS) or re.search(r"\b(?:season\s*(?:zip|pack)|complete\s+season|batch|pack)\b", lower):
        return {"season": season, "kind": "Season Zip" if season else "Archive"}
    return {"season": season, "kind": "Video file"}


def enrich_delivery_link(item: dict[str, Any]) -> dict[str, Any]:
    """Make delivery cards consistent regardless of which source resolved them."""
    result = dict(item)
    filename = delivery_filename(str(result.get("filename") or "")) or delivery_filename(str(result.get("url") or ""))
    metadata_fields = tuple(str(result.get(key) or "") for key in ("filename", "variant", "page_url", "url"))
    inferred = delivery_kind_metadata(*metadata_fields)
    result["filename"] = filename
    result["season"] = str(result.get("season") or inferred["season"])
    result["kind"] = str(result.get("kind") or inferred["kind"])
    size = str(result.get("size") or "").strip()
    if size.lower() in {"", "verified", "unknown", "size unknown"}:
        header_size = human_size(str(result.get("content_length") or ""))
        result["size"] = header_size if header_size != "size unknown" else "Size unavailable"
    return result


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
    return "fxlinks.rest" in parsed.netloc.lower() and parsed.path.startswith("/elinks/")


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
    if "dl.fastdlserver.site" not in (url or ""):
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
            if "dl.fastdlserver.site" in link.href or is_gdflix_file_url(link.href)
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
            if "dl.fastdlserver.site" not in link.href and not is_gdflix_file_url(link.href):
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

    lower_text = text.lower()
    if episode:
        kind = f"Episode {int(episode):02d}"
    elif "season zip" in lower_text or "season pack" in lower_text or "batch" in lower_text:
        kind = "Season Zip"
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

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route_path = normalized_app_path(parsed.path)
        # Admin setup and adapter setup are intentionally unavailable for now.
        # Redirect old bookmarks to the main index instead of rendering its SPA view.
        if route_path in {"/setup", "/adapters"}:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", f"{APP_BASE_PATH}/")
            self.send_header("cache-control", "no-store")
            self.end_headers()
            return
        if route_path == "/admin/workflow-analyzer":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", f"{APP_BASE_PATH}/admin/sources")
            self.send_header("cache-control", "no-store")
            self.end_headers()
            return
        if route_path in {"/", "/library/movies", "/library/tv", "/library/missing", "/library/recent", "/admin", "/admin/sources"}:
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
        if route_path == "/api/admin/sources":
            if not is_admin(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
            else:
                response(self, HTTPStatus.OK, {"ok": True, "sources": combined_sources()})
            return
        if route_path == "/api/adapters":
            if not is_admin(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
            else:
                inventory = ADAPTERS.inventory()
                records = []
                for item in inventory["adapters"]:
                    adapter = dict(item["adapter"])
                    health = adapter.get("health", {})
                    if not adapter.get("enabled"):
                        status = "Disabled"
                    elif not adapter.get("maker", {}).get("ready_to_save"):
                        # Older adapters may have been saved when a page was
                        # reachable even though the final-link flow was never
                        # verified.  Keep them available for review, but do
                        # not present that as a working download adapter.
                        status = "Needs retest"
                    elif health.get("last_test_status") == "passed" and health.get("status") == "Working":
                        status = "Working"
                    elif health.get("last_test_status") == "failed":
                        status = "Failed"
                    else:
                        status = "Needs retest"
                    adapter.update({"file_name": item["file_name"], "storage_location": item["storage_location"], "display_status": status})
                    records.append(adapter)
                summary = {
                    "total": len(records),
                    "enabled": sum(bool(item.get("enabled")) for item in records),
                    "working": sum(item["display_status"] == "Working" for item in records),
                    "failed": sum(item["display_status"] == "Failed" for item in records) + len(inventory["invalid_files"]),
                    "disabled": sum(item["display_status"] == "Disabled" for item in records),
                }
                response(self, HTTPStatus.OK, {"ok": True, "summary": summary, "adapters": records, "invalid_files": inventory["invalid_files"], "storage_directory": inventory["storage_directory"]})
            return
        if route_path == "/api/wallpapers":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            response(self, HTTPStatus.OK, {"ok": True, "images": tmdb_backdrop_urls()})
            return
        if library_response(self, parsed, route_path):
            return
        if library_admin_dashboard_response(self, parsed, route_path):
            return
        if library_root_folder_response(self, parsed, route_path):
            return
        if admin_setup_get(self, parsed, route_path):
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
        if route_path == "/api/library-details":
            if not is_authorized(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Token required"})
                return
            jellyfin_id = parse_qs(parsed.query).get("id", [""])[0].strip()
            if not re.fullmatch(r"[A-Za-z0-9-]{8,80}", jellyfin_id):
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Jellyfin show"})
                return
            item = jellyfin_library_item_by_id(jellyfin_id)
            if not item or item.get("type") != "Series":
                response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "Jellyfin TV show not found"})
                return
            response(
                self,
                HTTPStatus.OK,
                {"ok": True, "detail": jellyfin_show_availability(jellyfin_id, item.get("tmdb_id", ""))},
            )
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

        if admin_setup_post(self, parsed, route_path, payload):
            return
        if library_admin_post(self, parsed, route_path, payload):
            return
        if route_path.startswith("/api/admin/sources/"):
            if not is_admin(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"}); return
            action = route_path[len("/api/admin/sources/"):]
            try:
                if action == "wizard/search":
                    site_url, query = str(payload.get("siteUrl") or "").strip(), str(payload.get("query") or "").strip()
                    if not site_url or not query: raise ValueError("Website URL and example search title are required")
                    candidates, detail = discover_search_results(site_url, query)
                    print(f"Source onboarding search: site={urlparse(site_url).hostname} query={query!r} status={detail.get('status')} results={len(candidates)} attempts={detail.get('attempts')}")
                    response(self, HTTPStatus.OK, {"ok": True, "candidates": candidates})
                elif action == "wizard/analyze":
                    candidate = payload.get("candidate") or {}
                    result = analyze_adapter({"siteName": urlparse(str(payload.get("siteUrl") or "")).hostname or "New Source", "mainSiteUrl": payload.get("siteUrl"), "examplePageUrl": candidate.get("url"), "searchQuery": payload.get("query") or "", "expectedQuality": ""})
                    workflow = analyze_movie_workflow(str(payload.get("siteUrl") or ""), str(candidate.get("url") or ""))
                    verified_workflow = bool(any(item.get("is_final_file") and item.get("final_url") for item in workflow.get("results", [])))
                    # Onboarding has a stricter contract than the legacy
                    # adapter maker: a new source is saved only after this
                    # exact selected result reached a real file response.
                    result["report"]["final_link_detected"] = verified_workflow
                    result["report"]["ready_to_save"] = bool(result["report"].get("search_test_successful")) and verified_workflow
                    result["adapter"].setdefault("maker", {})["ready_to_save"] = result["report"]["ready_to_save"]
                    result["adapter"]["maker"]["workflow_verified"] = verified_workflow
                    result["adapter"]["maker"]["workflow_status"] = workflow.get("status")
                    # Sources onboarding has already run the workflow engine;
                    # save this explicit opt-in so Find Links can use the same
                    # engine if the normal adapter later finds no final file.
                    if verified_workflow:
                        enable_workflow_fallback_for_verified_onboarding(result["adapter"])
                    print(f"Source onboarding workflow: site={urlparse(str(payload.get('siteUrl') or '')).hostname} candidate={urlparse(str(candidate.get('url') or '')).path} status={workflow.get('status')} results={len(workflow.get('results', []))}")
                    response(self, HTTPStatus.OK, {"ok": True, **result, "workflow": workflow})
                else:
                    source_id, kind = str(payload.get("id") or ""), str(payload.get("kind") or "")
                    if not source_id or kind not in {"runtime", "adapter"}: raise ValueError("Invalid source")
                    if kind == "runtime":
                        source = next((item for item in (LIBRARY.list_sources() if LIBRARY else []) if item["id"] == source_id), None)
                        if not source: raise ValueError("Source not found")
                        if action == "toggle":
                            source["enabled"] = bool(payload.get("enabled")); LIBRARY.save_source(source); apply_persisted_configuration()
                        elif action == "delete": LIBRARY.delete_source(source_id)
                        elif action == "test":
                            try: search_movie_on_site("test", limit=1, timeout=10, max_html_bytes=1_000_000, site=source["base_url"]); LIBRARY.record_source_check(source_id, "Working")
                            except Exception as exc: LIBRARY.record_source_check(source_id, "Failed", str(exc))
                        else: raise ValueError("Unknown source action")
                    else:
                        adapter = next((item for item in ENABLED_ADAPTERS if item["id"] == source_id), None)
                        if not adapter: raise ValueError("Adapter not found")
                        if action == "toggle": adapter["enabled"] = bool(payload.get("enabled")); ADAPTERS.replace(adapter); ENABLED_ADAPTERS[:] = ADAPTERS.list()
                        elif action == "delete": ADAPTERS.delete(source_id); ENABLED_ADAPTERS[:] = ADAPTERS.list()
                        elif action == "test":
                            result = analyze_adapter({"siteName": adapter["name"], "mainSiteUrl": "https://" + adapter["domains"][0], "examplePageUrl": adapter.get("maker", {}).get("example_page_url") or "https://" + adapter["domains"][0], "searchQuery": adapter.get("maker", {}).get("search_query") or "test", "expectedQuality": adapter.get("maker", {}).get("expected_quality") or ""})
                            adapter["health"] = {"status": "Working" if result["report"]["ready_to_save"] else "Needs review", "last_test_status": "passed" if result["report"]["ready_to_save"] else "failed", "last_tested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}; ADAPTERS.replace(adapter); ENABLED_ADAPTERS[:] = ADAPTERS.list()
                        else: raise ValueError("Unknown source action")
                    response(self, HTTPStatus.OK, {"ok": True, "sources": combined_sources()})
            except (ValueError, RuntimeError) as exc:
                print(f"Source onboarding failed: action={action} error={exc}")
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        if route_path == "/api/admin/workflow-analyzer":
            if not is_admin(self, parsed):
                response(self, HTTPStatus.FORBIDDEN, {"ok": False, "error": "Admin authorization required"})
                return
            try:
                site_url = str(payload.get("siteUrl") or "").strip()
                movie_url = str(payload.get("movieUrl") or "").strip()
                quality = str(payload.get("quality") or "").strip() or None
                if not site_url or not movie_url:
                    raise ValueError("Site URL and movie page URL are required")
                response(self, HTTPStatus.OK, analyze_movie_workflow(site_url, movie_url, quality))
            except ValueError as exc:
                response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except Exception:
                # Do not let an analyzer failure crash the production handler
                # or disclose session/transport details to the browser.
                response(self, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "Workflow analysis failed"})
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
            response(self, HTTPStatus.OK, {"ok": True, "url": best, "size": size_label})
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
                    for link in listing_links:
                        listing_options = fxlinks_listing_options(link.href, timeout=8)
                        if not listing_options:
                            listing_options = [
                                {
                                    "url": "",
                                    "listing": link.href,
                                    "label": compact_label(link.section, link.text),
                                    "source": delivery_source_url,
                                    "pending": True,
                                }
                            ]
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
        payload = {
            "ok": True,
            "links": [enrich_delivery_link(item) for item in sort_links(links)],
            "debug": debug,
            "cached": False,
            "episodeTarget": requested_episode,
            "seasonTarget": requested_season,
            "episodeFallback": episode_fallback,
        }
        FIND_RESULT_CACHE[cache_key] = (time.time(), payload)
        response(self, HTTPStatus.OK, payload)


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
