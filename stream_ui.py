"""Dedicated dark-cinema UI (#0a0a0c) for the /stream route (hdplay4u.net)."""

STREAM_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="dark">
  <title>Stream · hdplay4u.net</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0a0a0c;
      --surface: rgba(18, 19, 24, 0.78);
      --surface-strong: rgba(24, 26, 33, 0.92);
      --border: rgba(255, 255, 255, 0.11);
      --border-strong: rgba(255, 255, 255, 0.22);
      --text: #f5f6f8;
      --muted: #9aa0ae;
      --accent: #e11d48;
      --accent-soft: rgba(225, 29, 72, 0.18);
      --gold: #f5c518;
      --radius: 16px;
    }

    *, *::before, *::after { box-sizing: border-box; }

    html, body {
      margin: 0;
      min-height: 100vh;
      background:
        radial-gradient(ellipse 70% 45% at 50% -10%, rgba(225, 29, 72, 0.18), transparent 60%),
        radial-gradient(ellipse 50% 40% at 95% 20%, rgba(56, 189, 248, 0.08), transparent 55%),
        var(--bg);
      color: var(--text);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }

    .topbar {
      position: sticky;
      top: 0;
      z-index: 40;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 22px;
      background: rgba(10, 10, 12, 0.78);
      border-bottom: 1px solid var(--border);
      backdrop-filter: blur(18px);
      -webkit-backdrop-filter: blur(18px);
    }

    .brand-group {
      display: flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
    }

    .brand-dot {
      width: 34px;
      height: 34px;
      flex: 0 0 34px;
      display: grid;
      place-items: center;
      border-radius: 10px;
      background: linear-gradient(135deg, #e11d48, #9f1239);
      box-shadow: 0 8px 24px rgba(225, 29, 72, 0.35);
      color: #fff;
    }

    .brand-title {
      font-size: 14px;
      font-weight: 800;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      white-space: nowrap;
    }

    .source-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      border: 1px solid rgba(225, 29, 72, 0.38);
      background: var(--accent-soft);
      color: #fecdd3;
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
    }

    .nav-links {
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .nav-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      min-height: 34px;
      padding: 6px 13px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      text-decoration: none;
      font-size: 12.5px;
      font-weight: 650;
      transition: background 0.16s ease, border-color 0.16s ease;
    }

    .nav-pill:hover {
      background: rgba(255, 255, 255, 0.12);
      border-color: var(--border-strong);
    }

    .nav-pill.active {
      border-color: rgba(225, 29, 72, 0.55);
      background: var(--accent-soft);
      color: #ffe4e6;
    }

    .container {
      width: min(1240px, 100%);
      margin: 0 auto;
      padding: 24px 20px 64px;
      display: grid;
      gap: 22px;
    }

    .hero-card {
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 20px;
      background: var(--surface);
      backdrop-filter: blur(18px);
      -webkit-backdrop-filter: blur(18px);
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.45);
      display: grid;
      gap: 14px;
    }

    .mode-tabs {
      display: inline-flex;
      width: fit-content;
      padding: 4px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: rgba(10, 10, 12, 0.65);
      gap: 4px;
    }

    .mode-tab {
      border: 0;
      border-radius: 9px;
      padding: 7px 14px;
      background: transparent;
      color: var(--muted);
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
    }

    .mode-tab.active {
      background: rgba(255, 255, 255, 0.12);
      color: var(--text);
    }

    .input-row {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 10px;
    }

    .text-input {
      width: 100%;
      min-height: 46px;
      padding: 10px 15px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: rgba(10, 10, 12, 0.72);
      color: var(--text);
      font-size: 14px;
      outline: none;
    }

    .text-input:focus {
      border-color: rgba(225, 29, 72, 0.7);
      box-shadow: 0 0 0 3px rgba(225, 29, 72, 0.18);
    }

    .headers-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }

    .cta-btn {
      min-height: 46px;
      padding: 0 20px;
      border: 0;
      border-radius: 12px;
      background: linear-gradient(135deg, #e11d48, #be123c);
      color: #fff;
      font-size: 13.5px;
      font-weight: 750;
      cursor: pointer;
      white-space: nowrap;
      transition: transform 0.12s ease, opacity 0.16s ease;
    }

    .cta-btn:hover { opacity: 0.94; }
    .cta-btn:active { transform: translateY(1px); }
    .cta-btn:disabled { opacity: 0.55; cursor: not-allowed; }

    .status-line {
      margin: 0;
      font-size: 13px;
      color: var(--muted);
      min-height: 18px;
    }

    .status-line.error { color: #fca5a5; }
    .status-line.ok { color: #86efac; }

    /* Cinema Player */
    .player-shell {
      position: relative;
      border-radius: 20px;
      overflow: hidden;
      border: 1px solid var(--border);
      background: #0a0a0c;
      box-shadow: 0 30px 90px rgba(0, 0, 0, 0.7);
      display: none;
    }

    .player-shell.active { display: block; }

    .player-stage {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 9;
      background: #0a0a0c;
      user-select: none;
      -webkit-tap-highlight-color: transparent;
    }

    .player-video {
      width: 100%;
      height: 100%;
      display: block;
      background: #0a0a0c;
    }

    .player-topbar {
      position: absolute;
      inset: 0 0 auto 0;
      z-index: 4;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 16px;
      background: linear-gradient(180deg, rgba(10, 10, 12, 0.88), transparent);
      transition: opacity 0.22s ease;
    }

    .player-title {
      font-size: 14px;
      font-weight: 700;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .player-controls {
      position: absolute;
      inset: auto 0 0 0;
      z-index: 4;
      padding: 16px 16px 14px;
      background: linear-gradient(0deg, rgba(10, 10, 12, 0.94), rgba(10, 10, 12, 0.52) 65%, transparent);
      transition: opacity 0.22s ease;
    }

    .player-shell.controls-hidden .player-topbar,
    .player-shell.controls-hidden .player-controls {
      opacity: 0;
      pointer-events: none;
    }

    .seek-bar {
      width: 100%;
      height: 6px;
      margin-bottom: 10px;
      accent-color: var(--accent);
      cursor: pointer;
    }

    .ctrl-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    .ctrl-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }

    .ctrl-btn, .ctrl-select {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      height: 34px;
      padding: 0 10px;
      border-radius: 10px;
      border: 1px solid rgba(255, 255, 255, 0.16);
      background: rgba(18, 19, 24, 0.72);
      color: var(--text);
      font-size: 12px;
      font-weight: 650;
      cursor: pointer;
      backdrop-filter: blur(10px);
      text-decoration: none;
    }

    .ctrl-btn:hover, .ctrl-select:hover {
      background: rgba(255, 255, 255, 0.14);
    }

    .ctrl-btn.dl-btn {
      border-color: rgba(245, 197, 24, 0.45);
      background: rgba(245, 197, 24, 0.14);
      color: #fde68a;
    }

    .vol-bar { width: 72px; accent-color: var(--accent); }
    .time-label { font-size: 12px; color: rgba(245, 246, 248, 0.85); font-variant-numeric: tabular-nums; margin-left: 4px; }
    .file-input { display: none; }

    .tap-zone {
      position: absolute;
      top: 56px;
      bottom: 84px;
      width: 34%;
      z-index: 2;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .tap-zone.left { left: 0; }
    .tap-zone.right { right: 0; }

    .tap-badge {
      opacity: 0;
      padding: 8px 14px;
      border-radius: 999px;
      border: 1px solid var(--border-strong);
      background: rgba(10, 10, 12, 0.8);
      font-size: 12.5px;
      font-weight: 750;
      transition: opacity 0.18s ease;
    }
    .tap-badge.show { opacity: 1; }

    .player-footer {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 12px 16px;
      border-top: 1px solid var(--border);
      background: rgba(13, 14, 18, 0.94);
    }

    .manifest-meta {
      font-size: 11.5px;
      color: var(--muted);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 100%;
    }

    .results-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(170px, 1fr));
      gap: 14px;
    }

    .stream-card {
      display: flex;
      flex-direction: column;
      border: 1px solid var(--border);
      border-radius: 14px;
      overflow: hidden;
      background: var(--surface);
      cursor: pointer;
      text-align: left;
      color: inherit;
      padding: 0;
      transition: transform 0.16s ease, border-color 0.16s ease;
    }

    .stream-card:hover {
      transform: translateY(-2px);
      border-color: rgba(225, 29, 72, 0.55);
    }

    .stream-poster {
      width: 100%;
      aspect-ratio: 2 / 3;
      background: rgba(255, 255, 255, 0.04);
      display: grid;
      place-items: center;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      overflow: hidden;
    }

    .stream-poster img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }

    .stream-card-body {
      padding: 10px 11px 12px;
      display: grid;
      gap: 4px;
    }

    .stream-card-title {
      font-size: 12.5px;
      font-weight: 700;
      line-height: 1.35;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }

    .stream-card-year {
      font-size: 11px;
      color: var(--muted);
    }

    .is-hidden { display: none !important; }

    .fallback-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: -4px;
    }

    .fallback-actions.is-hidden { display: none !important; }

    @media (max-width: 680px) {
      .topbar { padding: 10px 14px; }
      .source-pill { display: none; }
      .container { padding: 16px 12px 48px; }
      .mode-tabs { width: 100%; display: grid; grid-template-columns: 1fr 1fr; }
      .mode-tab { padding: 9px 10px; font-size: 12px; white-space: nowrap; }
      .input-row { grid-template-columns: 1fr; }
      .headers-grid { grid-template-columns: 1fr; }
      .results-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
      .vol-bar { width: 52px; }
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="brand-group">
      <div class="brand-dot" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>
      </div>
      <span class="brand-title">Cinema Stream</span>
      <span class="source-pill">hdplay4u.net</span>
    </div>
    <nav class="nav-links" aria-label="Primary navigation">
      <a class="nav-pill" href="/">← Index</a>
      <a class="nav-pill active" href="/stream" aria-current="page">Stream</a>
    </nav>
  </header>

  <main class="container">
    <section class="hero-card">
      <div class="mode-tabs" role="tablist" aria-label="Stream input mode">
        <button type="button" class="mode-tab active" data-mode="search" role="tab" aria-selected="true">Search</button>
        <button type="button" class="mode-tab" data-mode="direct" role="tab" aria-selected="false">Paste Manifest URL</button>
      </div>

      <form id="searchForm" class="input-row">
        <input id="searchInput" class="text-input" type="search" placeholder="Search movies or episodes on hdplay4u.net…" autocomplete="off" aria-label="Search hdplay4u.net">
        <button type="submit" class="cta-btn" id="searchSubmitBtn">Search</button>
      </form>

      <form id="directForm" class="is-hidden" style="display:grid; gap:10px;">
        <div class="input-row">
          <input id="directUrlInput" class="text-input" type="url" placeholder="Paste hdplay4u.net movie/episode URL or disguised .html #EXTM3U URL…" aria-label="Direct page or manifest URL">
          <button type="submit" class="cta-btn" id="captureSubmitBtn">Capture &amp; Play</button>
        </div>
        <div class="headers-grid">
          <input id="refererInput" class="text-input" type="url" value="https://hdplay4u.net/" placeholder="Referer header (default: https://hdplay4u.net/)" aria-label="Referer header">
          <input id="originInput" class="text-input" type="url" value="https://hdplay4u.net" placeholder="Origin header (default: https://hdplay4u.net)" aria-label="Origin header">
        </div>
      </form>

      <p class="status-line" id="statusLine" role="status" aria-live="polite">Ready — search hdplay4u.net or paste a page / disguised #EXTM3U URL.</p>
      <div class="fallback-actions is-hidden" id="fallbackActions">
        <a class="ctrl-btn" id="openSourceBtn" href="https://hdplay4u.net/" target="_blank" rel="noopener noreferrer">Open on hdplay4u.net ↗</a>
        <button type="button" class="ctrl-btn dl-btn" id="switchPasteBtn">Paste Manifest URL</button>
      </div>
    </section>

    <section class="player-shell" id="playerShell" aria-label="HLS Video Player">
      <div class="player-stage" id="playerStage">
        <video class="player-video" id="playerVideo" playsinline crossorigin="anonymous"></video>
        <div class="tap-zone left" id="tapLeft"><span class="tap-badge" id="badgeLeft">−10s</span></div>
        <div class="tap-zone right" id="tapRight"><span class="tap-badge" id="badgeRight">+10s</span></div>
        <div class="player-topbar">
          <div class="player-title" id="playerTitle">Stream Player</div>
          <span class="source-pill">Force HLS Mode</span>
        </div>
        <div class="player-controls">
          <input type="range" class="seek-bar" id="seekBar" min="0" max="0" step="0.1" value="0" aria-label="Seek timeline">
          <div class="ctrl-bar">
            <div class="ctrl-group">
              <button type="button" class="ctrl-btn" id="playBtn">Play</button>
              <button type="button" class="ctrl-btn" id="backBtn">−10s</button>
              <button type="button" class="ctrl-btn" id="fwdBtn">+10s</button>
              <button type="button" class="ctrl-btn" id="muteBtn">Mute</button>
              <input type="range" class="vol-bar" id="volBar" min="0" max="1" step="0.05" value="1" aria-label="Volume">
              <span class="time-label" id="timeLabel">0:00 / 0:00</span>
            </div>
            <div class="ctrl-group">
              <select class="ctrl-select" id="audioSel" aria-label="Audio track" style="display:none;"></select>
              <select class="ctrl-select" id="subSel" aria-label="Subtitle track">
                <option value="-1">Sub: Off</option>
              </select>
              <label class="ctrl-btn" for="subFile" title="Upload .srt or .vtt subtitle">CC+</label>
              <input type="file" class="file-input" id="subFile" accept=".srt,.vtt,text/vtt">
              <select class="ctrl-select" id="speedSel" aria-label="Playback speed">
                <option value="0.5">0.5x</option>
                <option value="0.75">0.75x</option>
                <option value="1" selected>1x</option>
                <option value="1.25">1.25x</option>
                <option value="1.5">1.5x</option>
                <option value="2">2x</option>
              </select>
              <button type="button" class="ctrl-btn" id="pipBtn">PiP</button>
              <button type="button" class="ctrl-btn" id="fsBtn">Full</button>
            </div>
          </div>
        </div>
      </div>
      <div class="player-footer">
        <div class="manifest-meta" id="manifestMeta">No stream loaded.</div>
        <div class="ctrl-group">
          <a class="ctrl-btn dl-btn" id="downloadMp4Btn" href="#">Download MP4</a>
          <a class="ctrl-btn" id="vlcBtn" href="#">Open in VLC</a>
          <a class="ctrl-btn" id="mxBtn" href="#">Open in MX Player</a>
        </div>
      </div>
    </section>

    <section aria-label="Search results">
      <div class="results-grid" id="resultsGrid"></div>
    </section>
  </main>

  <script>
    (() => {
      const HLS_JS_CDN = "https://cdn.jsdelivr.net/npm/hls.js@1.6.15/dist/hls.min.js";
      const $ = (id) => document.getElementById(id);

      const statusLine = $("statusLine");
      const searchForm = $("searchForm");
      const searchInput = $("searchInput");
      const searchSubmitBtn = $("searchSubmitBtn");
      const directForm = $("directForm");
      const directUrlInput = $("directUrlInput");
      const captureSubmitBtn = $("captureSubmitBtn");
      const refererInput = $("refererInput");
      const originInput = $("originInput");
      const resultsGrid = $("resultsGrid");

      const playerShell = $("playerShell");
      const playerStage = $("playerStage");
      const video = $("playerVideo");
      const playerTitle = $("playerTitle");
      const seekBar = $("seekBar");
      const playBtn = $("playBtn");
      const backBtn = $("backBtn");
      const fwdBtn = $("fwdBtn");
      const muteBtn = $("muteBtn");
      const volBar = $("volBar");
      const timeLabel = $("timeLabel");
      const audioSel = $("audioSel");
      const subSel = $("subSel");
      const subFile = $("subFile");
      const speedSel = $("speedSel");
      const pipBtn = $("pipBtn");
      const fsBtn = $("fsBtn");
      const downloadMp4Btn = $("downloadMp4Btn");
      const vlcBtn = $("vlcBtn");
      const mxBtn = $("mxBtn");
      const manifestMeta = $("manifestMeta");
      const tapLeft = $("tapLeft");
      const tapRight = $("tapRight");
      const badgeLeft = $("badgeLeft");
      const badgeRight = $("badgeRight");

      let hlsInstance = null;
      let hlsLoader = null;
      let hideTimer = null;
      let localTrackUrl = "";
      let lastTapLeft = 0;
      let lastTapRight = 0;

      function setStatus(msg, kind = "") {
        statusLine.textContent = msg;
        statusLine.className = `status-line${kind ? ` ${kind}` : ""}`;
      }

      function esc(val) {
        return String(val || "")
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;");
      }

      function safeHttp(url) {
        try {
          const parsed = new URL(String(url || "").trim());
          if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || parsed.username || parsed.password) return "";
          return parsed.toString();
        } catch (_) { return ""; }
      }

      function buildProxyUrl(url, referer, origin) {
        const params = new URLSearchParams({ url });
        if (referer && safeHttp(referer)) params.set("referer", safeHttp(referer));
        if (origin && safeHttp(origin)) params.set("origin", safeHttp(origin));
        return `/api/proxy/hls?${params.toString()}`;
      }

      function buildDownloadUrl(url, referer, origin, title) {
        const params = new URLSearchParams({ url, title: title || "stream" });
        if (referer && safeHttp(referer)) params.set("referer", safeHttp(referer));
        if (origin && safeHttp(origin)) params.set("origin", safeHttp(origin));
        return `/api/stream/download?${params.toString()}`;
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

      function formatClock(sec) {
        if (!Number.isFinite(sec) || sec < 0) return "0:00";
        const s = Math.floor(sec);
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        const r = s % 60;
        const p = (v) => String(v).padStart(2, "0");
        return h > 0 ? `${h}:${p(m)}:${p(r)}` : `${m}:${p(r)}`;
      }

      function srtToVtt(text) {
        const clean = String(text || "").replace(/^\uFEFF/, "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
        if (!clean) return "WEBVTT\n";
        if (/^WEBVTT(?:\s|$)/.test(clean)) return `${clean}\n`;
        return `WEBVTT\n\n${clean.replace(/(\d{1,2}:\d{2}:\d{2}),(\d{3})(\s*-->\s*\d{1,2}:\d{2}:\d{2}),(\d{3})/g, "$1.$2$3.$4")}\n`;
      }

      function bumpControls() {
        playerShell.classList.remove("controls-hidden");
        clearTimeout(hideTimer);
        if (!video.paused) {
          hideTimer = setTimeout(() => playerShell.classList.add("controls-hidden"), 3000);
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
            `<option value="${i}" ${i === hlsInstance.audioTrack ? "selected" : ""}>${esc(t.name || t.lang || `Audio ${i + 1}`)}</option>`
          ).join("");
        } else {
          audioSel.style.display = "none";
        }
        const opts = ['<option value="-1">Sub: Off</option>'];
        if (hlsInstance && Array.isArray(hlsInstance.subtitleTracks)) {
          hlsInstance.subtitleTracks.forEach((t, i) => {
            opts.push(`<option value="${i}" ${i === hlsInstance.subtitleTrack ? "selected" : ""}>${esc(t.name || t.lang || `Sub ${i + 1}`)}</option>`);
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

      async function playCapturedStream(data, title = "Stream") {
        const manifestUrl = safeHttp(data.manifest_url);
        if (!manifestUrl) {
          setStatus("Captured manifest URL is invalid.", "error");
          return;
        }
        const referer = safeHttp(data.referer) || "https://hdplay4u.net/";
        const origin = safeHttp(data.origin) || "https://hdplay4u.net";
        const proxied = buildProxyUrl(manifestUrl, referer, origin);

        clearTimeout(hideTimer);
        if (hlsInstance) { hlsInstance.destroy(); hlsInstance = null; }
        video.pause();
        video.removeAttribute("src");
        video.querySelectorAll("track[data-local-sub]").forEach((t) => t.remove());
        if (localTrackUrl) { URL.revokeObjectURL(localTrackUrl); localTrackUrl = ""; }

        playerShell.classList.add("active");
        playerShell.classList.remove("controls-hidden");
        playerTitle.textContent = title;
        manifestMeta.textContent = `Manifest: ${manifestUrl} · Referer: ${referer}`;
        downloadMp4Btn.href = buildDownloadUrl(manifestUrl, referer, origin, title);
        vlcBtn.href = vlcUri(manifestUrl);
        mxBtn.href = mxUri(manifestUrl);
        playerShell.scrollIntoView({ behavior: "smooth", block: "start" });

        try {
          const HlsLib = await loadHlsJs();
          if (HlsLib.isSupported()) {
            hlsInstance = new HlsLib({ enableWorker: true, lowLatencyMode: false });
            hlsInstance.loadSource(proxied);
            hlsInstance.attachMedia(video);
            hlsInstance.on(HlsLib.Events.MANIFEST_PARSED, () => {
              updateTrackSelectors();
              setStatus(`Playing stream (${data.mode || "hls"})`, "ok");
              video.play().catch(() => {});
            });
            hlsInstance.on(HlsLib.Events.AUDIO_TRACKS_UPDATED, updateTrackSelectors);
            hlsInstance.on(HlsLib.Events.SUBTITLE_TRACKS_UPDATED, updateTrackSelectors);
            hlsInstance.on(HlsLib.Events.ERROR, (_, err) => {
              if (!err || !err.fatal) return;
              setStatus("HLS playback error — try Download MP4, VLC, or MX Player.", "error");
            });
            return;
          }
        } catch (_) {}

        if (video.canPlayType("application/vnd.apple.mpegurl")) {
          video.src = proxied;
          video.play().catch(() => {});
        } else {
          setStatus("Browser does not support HLS playback; use Download MP4 or VLC.", "error");
        }
      }

      const fallbackActions = $("fallbackActions");
      const openSourceBtn = $("openSourceBtn");
      const switchPasteBtn = $("switchPasteBtn");

      function switchMode(mode) {
        document.querySelectorAll(".mode-tab").forEach((t) => {
          const active = t.dataset.mode === mode;
          t.classList.toggle("active", active);
          t.setAttribute("aria-selected", active ? "true" : "false");
        });
        searchForm.classList.toggle("is-hidden", mode !== "search");
        directForm.classList.toggle("is-hidden", mode !== "direct");
      }

      if (switchPasteBtn) {
        switchPasteBtn.addEventListener("click", () => {
          switchMode("direct");
          directUrlInput.focus();
        });
      }

      async function captureAndPlay(targetUrl, title, referer, origin) {
        setStatus("Capturing #EXTM3U stream manifest…");
        if (fallbackActions) fallbackActions.classList.add("is-hidden");
        captureSubmitBtn.disabled = true;
        try {
          const resp = await fetch("/api/stream/capture", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              url: targetUrl,
              referer: referer || "https://hdplay4u.net/",
              origin: origin || "https://hdplay4u.net",
            }),
          });
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            throw new Error(data.error || "Stream capture failed.");
          }
          await playCapturedStream(data, title || "hdplay4u.net Stream");
        } catch (err) {
          setStatus(err.message || "Could not capture stream manifest.", "error");
          const safeTarget = safeHttp(targetUrl);
          if (fallbackActions && safeTarget) {
            if (openSourceBtn) openSourceBtn.href = safeTarget;
            if (refererInput && referer) refererInput.value = referer;
            if (originInput && origin) originInput.value = origin;
            fallbackActions.classList.remove("is-hidden");
          }
        } finally {
          captureSubmitBtn.disabled = false;
        }
      }

      function renderResults(items) {
        if (!items.length) {
          resultsGrid.innerHTML = '<p class="status-line">No results found on hdplay4u.net.</p>';
          return;
        }
        resultsGrid.innerHTML = items.map((item) => `
          <button type="button" class="stream-card" data-url="${esc(item.url)}" data-title="${esc(item.title)}">
            <div class="stream-poster">
              ${item.poster ? `<img src="${esc(item.poster)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : "hdplay4u.net"}
            </div>
            <div class="stream-card-body">
              <div class="stream-card-title">${esc(item.title)}</div>
              ${(item.year || item.quality || item.languages) ? `<div class="stream-card-year">${esc([item.year, item.quality, item.languages].filter(Boolean).join(" · "))}</div>` : ""}
            </div>
          </button>
        `).join("");
        resultsGrid.querySelectorAll(".stream-card").forEach((card) => {
          card.addEventListener("click", () => {
            captureAndPlay(card.dataset.url, card.dataset.title, "https://hdplay4u.net/", "https://hdplay4u.net");
          });
        });
      }

      document.querySelectorAll(".mode-tab").forEach((tab) => {
        tab.addEventListener("click", () => switchMode(tab.dataset.mode));
      });

      searchForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const q = searchInput.value.trim();
        if (!q) return;
        if (fallbackActions) fallbackActions.classList.add("is-hidden");
        searchSubmitBtn.disabled = true;
        setStatus(`Searching hdplay4u.net for "${q}"…`);
        try {
          const resp = await fetch(`/api/stream/search?q=${encodeURIComponent(q)}`);
          const data = await resp.json();
          if (!resp.ok || !data.ok) throw new Error(data.error || "Search failed.");
          renderResults(data.results || []);
          setStatus(`Found ${(data.results || []).length} result(s) on hdplay4u.net.`, "ok");
        } catch (err) {
          resultsGrid.innerHTML = "";
          setStatus(err.message || "Could not search hdplay4u.net.", "error");
        } finally {
          searchSubmitBtn.disabled = false;
        }
      });

      directForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const url = directUrlInput.value.trim();
        if (!url) return;
        captureAndPlay(url, url.split("/").pop() || "Direct Stream", refererInput.value.trim(), originInput.value.trim());
      });

      playBtn.addEventListener("click", () => video.paused ? video.play().catch(() => {}) : video.pause());
      backBtn.addEventListener("click", () => { video.currentTime = Math.max(0, video.currentTime - 10); bumpControls(); });
      fwdBtn.addEventListener("click", () => { video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 10); bumpControls(); });
      muteBtn.addEventListener("click", () => { video.muted = !video.muted; muteBtn.textContent = video.muted ? "Unmute" : "Mute"; });
      volBar.addEventListener("input", () => { video.volume = Number(volBar.value); video.muted = video.volume === 0; muteBtn.textContent = video.muted ? "Unmute" : "Mute"; });
      seekBar.addEventListener("input", () => { video.currentTime = Number(seekBar.value); });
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
        else playerShell.requestFullscreen?.().catch(() => {});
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

      playerStage.addEventListener("mousemove", bumpControls);
      playerStage.addEventListener("click", (e) => {
        if (e.target === video) video.paused ? video.play().catch(() => {}) : video.pause();
        bumpControls();
      });
      video.addEventListener("play", () => { playBtn.textContent = "Pause"; bumpControls(); });
      video.addEventListener("pause", () => { playBtn.textContent = "Play"; clearTimeout(hideTimer); playerShell.classList.remove("controls-hidden"); });
      video.addEventListener("timeupdate", () => {
        if (Number.isFinite(video.duration) && video.duration > 0) {
          seekBar.max = String(video.duration);
          seekBar.value = String(video.currentTime);
        }
        timeLabel.textContent = `${formatClock(video.currentTime)} / ${formatClock(video.duration)}`;
      });

      document.addEventListener("keydown", (e) => {
        if (!playerShell.classList.contains("active")) return;
        const tag = (e.target?.tagName || "").toLowerCase();
        if (tag === "input" || tag === "select" || tag === "textarea") return;
        if (e.key === " ") { e.preventDefault(); video.paused ? video.play().catch(() => {}) : video.pause(); }
        else if (e.key === "ArrowLeft") { video.currentTime = Math.max(0, video.currentTime - 10); flashBadge(badgeLeft); }
        else if (e.key === "ArrowRight") { video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 10); flashBadge(badgeRight); }
        else if (e.key === "ArrowUp") { e.preventDefault(); video.volume = Math.min(1, video.volume + 0.1); volBar.value = String(video.volume); }
        else if (e.key === "ArrowDown") { e.preventDefault(); video.volume = Math.max(0, video.volume - 0.1); volBar.value = String(video.volume); }
        else if (e.key.toLowerCase() === "m") { video.muted = !video.muted; muteBtn.textContent = video.muted ? "Unmute" : "Mute"; }
        else if (e.key.toLowerCase() === "f") { document.fullscreenElement ? document.exitFullscreen().catch(() => {}) : playerShell.requestFullscreen?.().catch(() => {}); }
        bumpControls();
      });
    })();
  </script>
</body>
</html>
"""
