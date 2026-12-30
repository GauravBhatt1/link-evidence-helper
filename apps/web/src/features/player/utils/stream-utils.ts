export const HLS_PROXY_ENDPOINT = "/api/proxy/hls";

export type HlsProxyOptions = {
  referer?: string;
  origin?: string;
  proxyBase?: string;
};

/**
 * Route an upstream HLS manifest or disguised playlist URL through the Go
 * `/api/proxy/hls` endpoint so Referer/Origin headers and CORS stay consistent.
 */
export function buildHlsProxyUrl(rawUrl: string, options: HlsProxyOptions = {}): string {
  const safe = safeHttpUrl(rawUrl);
  if (!safe) return "";
  const base = options.proxyBase || HLS_PROXY_ENDPOINT;
  if (safe.includes(`${base}?`)) return safe;
  const params = new URLSearchParams();
  params.set("url", safe);
  if (options.referer) {
    const safeReferer = safeHttpUrl(options.referer);
    if (safeReferer) params.set("referer", safeReferer);
  }
  if (options.origin) {
    const safeOrigin = safeHttpUrl(options.origin);
    if (safeOrigin) params.set("origin", safeOrigin);
  }
  return `${base}?${params.toString()}`;
}

export function safeHttpUrl(value: string): string | null {
  try {
    const parsed = new URL(value.trim());
    if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || parsed.username || parsed.password) {
      return null;
    }
    return parsed.toString();
  } catch {
    return null;
  }
}

export function isDirectMkvUrl(url: string, filename = ""): boolean {
  const combined = `${filename} ${url}`.toLowerCase();
  return /\.mkv(?:$|[?#\s])/u.test(combined);
}

export function isDirectVideoFileUrl(url: string, filename = ""): boolean {
  const combined = `${filename} ${url}`.toLowerCase();
  return /\.(?:mkv|mp4|webm|avi|mov|m4v)(?:$|[?#\s])/u.test(combined);
}

export function buildVlcUrl(rawUrl: string): string | null {
  const safe = safeHttpUrl(rawUrl);
  if (!safe) return null;
  return `vlc://${safe}`;
}

export function buildMxPlayerUrl(rawUrl: string): string | null {
  const safe = safeHttpUrl(rawUrl);
  if (!safe) return null;
  const parsed = new URL(safe);
  const scheme = parsed.protocol.replace(":", "");
  const withoutScheme = safe.slice(`${scheme}://`.length);
  return `intent://${withoutScheme}#Intent;package=com.mxtech.videoplayer.ad;scheme=${scheme};type=video/*;end`;
}

/**
 * Convert SubRip (.srt) subtitles into WebVTT (.vtt) text for HTML5 `<track>`.
 */
export function convertSrtToVtt(srtInput: string): string {
  const normalized = srtInput
    .replace(/^\uFEFF/u, "")
    .replace(/\r\n/gu, "\n")
    .replace(/\r/gu, "\n")
    .trim();

  if (!normalized) {
    return "WEBVTT\n";
  }
  if (/^WEBVTT(?:\s|$)/u.test(normalized)) {
    return `${normalized}\n`;
  }

  const converted = normalized.replace(
    /(\d{1,2}:\d{2}:\d{2}),(\d{3})(\s*-->\s*\d{1,2}:\d{2}:\d{2}),(\d{3})/gu,
    "$1.$2$3.$4",
  );
  return `WEBVTT\n\n${converted}\n`;
}

export function formatTime(totalSeconds: number): string {
  if (!Number.isFinite(totalSeconds) || totalSeconds < 0) return "0:00";
  const rounded = Math.floor(totalSeconds);
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const seconds = rounded % 60;
  const pad = (value: number) => String(value).padStart(2, "0");
  return hours > 0 ? `${hours}:${pad(minutes)}:${pad(seconds)}` : `${minutes}:${pad(seconds)}`;
}
