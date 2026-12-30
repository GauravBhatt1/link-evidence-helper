import { describe, expect, it } from "vitest";

import {
  buildHlsProxyUrl,
  buildMxPlayerUrl,
  buildVlcUrl,
  convertSrtToVtt,
  formatTime,
  isDirectMkvUrl,
  safeHttpUrl,
} from "./stream-utils";

describe("stream-utils", () => {
  it("builds proxied HLS URLs with optional referer and origin", () => {
    const proxied = buildHlsProxyUrl("https://cdn.example/range/master.html", {
      referer: "https://player.example/embed/1",
      origin: "https://player.example",
    });
    const parsed = new URL(proxied, "http://localhost");
    expect(parsed.pathname).toBe("/api/proxy/hls");
    expect(parsed.searchParams.get("url")).toBe("https://cdn.example/range/master.html");
    expect(parsed.searchParams.get("referer")).toBe("https://player.example/embed/1");
    expect(parsed.searchParams.get("origin")).toBe("https://player.example/");
    // Avoid double-proxying already proxied URLs.
    expect(buildHlsProxyUrl(`http://localhost${proxied}`)).toBe(`http://localhost${proxied}`);
  });

  it("rejects non-HTTP and credentialed URLs", () => {
    expect(safeHttpUrl("javascript:alert(1)")).toBeNull();
    expect(safeHttpUrl("https://user:pass@cdn.example/stream.html")).toBeNull();
    expect(buildHlsProxyUrl("file:///etc/passwd")).toBe("");
    expect(buildVlcUrl("javascript:alert(1)")).toBeNull();
    expect(buildMxPlayerUrl("ftp://cdn.example/movie.mkv")).toBeNull();
  });

  it("detects MKV links and creates VLC / MX Player fallback URLs", () => {
    expect(isDirectMkvUrl("https://cdn.example/movie.mkv?token=1")).toBe(true);
    expect(isDirectMkvUrl("https://cdn.example/opaque", "Sample.Movie.1080p.mkv")).toBe(true);
    expect(isDirectMkvUrl("https://cdn.example/range/playlist.html")).toBe(false);

    expect(buildVlcUrl("https://cdn.example/movie.mkv")).toBe("vlc://https://cdn.example/movie.mkv");
    expect(buildMxPlayerUrl("https://cdn.example/movie.mkv")).toBe(
      "intent://cdn.example/movie.mkv#Intent;package=com.mxtech.videoplayer.ad;scheme=https;type=video/*;end",
    );
  });

  it("converts SRT subtitles to valid WebVTT", () => {
    const srt = "\uFEFF1\r\n00:00:01,500 --> 00:00:04,200\r\nHello world\r\n\r\n2\r\n00:00:05,000 --> 00:00:07,050\r\nSecond line\r\n";
    const vtt = convertSrtToVtt(srt);
    expect(vtt.startsWith("WEBVTT\n\n")).toBe(true);
    expect(vtt).toContain("00:00:01.500 --> 00:00:04.200");
    expect(vtt).toContain("00:00:05.000 --> 00:00:07.050");
    expect(vtt).toContain("Hello world");
    expect(convertSrtToVtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAlready VTT")).toContain("Already VTT");
  });

  it("formats playback timestamps cleanly", () => {
    expect(formatTime(0)).toBe("0:00");
    expect(formatTime(65)).toBe("1:05");
    expect(formatTime(3661)).toBe("1:01:01");
    expect(formatTime(Number.NaN)).toBe("0:00");
  });
});
