import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

type EventHandler = (...args: unknown[]) => void;

const mockHlsInstance = {
  audioTracks: [
    { name: "Hindi", lang: "hi" },
    { name: "English", lang: "en" },
  ],
  subtitleTracks: [{ name: "English SDH", lang: "en" }],
  audioTrack: 0,
  subtitleTrack: -1,
  handlers: new Map<string, EventHandler[]>(),
  on(event: string, handler: EventHandler) {
    const existing = this.handlers.get(event) ?? [];
    existing.push(handler);
    this.handlers.set(event, existing);
  },
  emit(event: string, payload?: unknown) {
    for (const handler of this.handlers.get(event) ?? []) {
      handler(event, payload);
    }
  },
  loadSource: vi.fn(),
  attachMedia: vi.fn(),
  destroy: vi.fn(),
  recoverMediaError: vi.fn(),
};

vi.mock("hls.js", () => {
  class MockHls {
    static isSupported = vi.fn(() => true);
    static Events = {
      MANIFEST_PARSED: "hlsManifestParsed",
      AUDIO_TRACKS_UPDATED: "hlsAudioTracksUpdated",
      AUDIO_TRACK_SWITCHED: "hlsAudioTrackSwitched",
      SUBTITLE_TRACKS_UPDATED: "hlsSubtitleTracksUpdated",
      SUBTITLE_TRACK_SWITCH: "hlsSubtitleTrackSwitch",
      ERROR: "hlsError",
    };
    static ErrorTypes = {
      NETWORK_ERROR: "networkError",
      MEDIA_ERROR: "mediaError",
    };

    constructor() {
      return mockHlsInstance;
    }
  }
  return { default: MockHls };
});

import { VideoPlayer } from "./VideoPlayer";

describe("VideoPlayer", () => {
  beforeEach(() => {
    mockHlsInstance.handlers.clear();
    mockHlsInstance.audioTrack = 0;
    mockHlsInstance.subtitleTrack = -1;
    mockHlsInstance.loadSource.mockClear();
    mockHlsInstance.attachMedia.mockClear();
    mockHlsInstance.destroy.mockClear();
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      value: vi.fn(() => "blob:local-subtitle"),
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      value: vi.fn(),
    });
  });

  it("forces proxied hls.js loading for disguised .html URLs and switches audio tracks", async () => {
    const user = userEvent.setup();
    render(
      <VideoPlayer
        streamUrl="https://cdn.example/range/master.html"
        referer="https://player.example/embed/1"
        title="Disguised Stream"
      />,
    );

    expect(mockHlsInstance.loadSource).toHaveBeenCalledTimes(1);
    const loadedUrl = mockHlsInstance.loadSource.mock.calls[0]?.[0] as string;
    expect(loadedUrl).toContain("/api/proxy/hls?");
    expect(loadedUrl).toContain(encodeURIComponent("https://cdn.example/range/master.html"));
    expect(loadedUrl).toContain(encodeURIComponent("https://player.example/embed/1"));

    mockHlsInstance.emit(
      "hlsManifestParsed",
    );

    const audioSelect = await screen.findByLabelText("Audio track");
    expect(audioSelect).toHaveValue("0");
    await user.selectOptions(audioSelect, "1");
    expect(mockHlsInstance.audioTrack).toBe(1);
  });

  it("supports playback speed, keyboard mute/seek, and VLC / MX Player fallback links", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const { container } = render(
      <VideoPlayer
        streamUrl="https://cdn.example/range/stream.html"
        title="Test Movie"
        onClose={onClose}
      />,
    );

    const video = container.querySelector("video") as HTMLVideoElement;
    Object.defineProperty(video, "duration", { configurable: true, value: 120 });
    video.currentTime = 20;

    await user.selectOptions(screen.getByLabelText("Playback speed"), "1.5");
    expect(video.playbackRate).toBe(1.5);

    const region = screen.getByRole("region", { name: "Video player: Test Movie" });
    fireEvent.keyDown(region, { key: "ArrowRight" });
    expect(video.currentTime).toBe(30);

    fireEvent.keyDown(region, { key: "m" });
    expect(video.muted).toBe(true);

    fireEvent.keyDown(region, { key: "Escape" });
    expect(onClose).toHaveBeenCalledOnce();

    expect(screen.getByTitle("Open in VLC")).toHaveAttribute("href", "vlc://https://cdn.example/range/stream.html");
    expect(screen.getByTitle("Open in MX Player")).toHaveAttribute(
      "href",
      expect.stringContaining("package=com.mxtech.videoplayer.ad"),
    );
  });

  it("uploads and converts local SRT subtitles into a WebVTT track", async () => {
    const { container } = render(
      <VideoPlayer streamUrl="https://cdn.example/range/stream.html" title="Sub Test" />,
    );
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    const srtFile = new File(["1\n00:00:01,000 --> 00:00:03,000\nNamaste\n"], "movie.srt", {
      type: "application/x-subrip",
    });

    fireEvent.change(input, { target: { files: [srtFile] } });

    await waitFor(() => {
      expect(screen.getByLabelText("Subtitle track")).toHaveValue("local");
    });
    expect(container.querySelector("track")).toHaveAttribute("src", "blob:local-subtitle");
  });

  it("shows external player recommendation for direct MKV links without calling hls.js", () => {
    render(
      <VideoPlayer
        streamUrl="https://cdn.example/movie.1080p.mkv"
        title="Sample.Movie.1080p.mkv"
      />,
    );

    expect(mockHlsInstance.loadSource).not.toHaveBeenCalled();
    expect(screen.getByText("External Player Recommended")).toBeVisible();
    expect(screen.getByRole("link", { name: "Open in VLC" })).toHaveAttribute(
      "href",
      "vlc://https://cdn.example/movie.1080p.mkv",
    );
  });
});
