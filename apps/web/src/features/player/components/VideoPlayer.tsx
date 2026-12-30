import Hls from "hls.js";
import {
  Captions,
  ExternalLink,
  Maximize,
  Minimize,
  Pause,
  PictureInPicture2,
  Play,
  RotateCcw,
  Upload,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import {
  type ChangeEvent,
  type KeyboardEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import {
  buildHlsProxyUrl,
  buildMxPlayerUrl,
  buildVlcUrl,
  convertSrtToVtt,
  formatTime,
  isDirectMkvUrl,
  safeHttpUrl,
} from "../utils/stream-utils";
import "../styles/player.css";

const PLAYBACK_SPEEDS = [0.5, 0.75, 1, 1.25, 1.5, 2] as const;
const CONTROLS_IDLE_MS = 3_000;
const DOUBLE_TAP_WINDOW_MS = 280;

export type TrackOption = {
  id: number;
  label: string;
  lang?: string;
};

export type LocalSubtitleTrack = {
  url: string;
  label: string;
};

export type VideoPlayerProps = {
  streamUrl: string;
  title?: string;
  referer?: string;
  origin?: string;
  /** Route HLS playlist and disguised segments through /api/proxy/hls by default. */
  useProxy?: boolean;
  proxyBase?: string;
  autoPlay?: boolean;
  onClose?: () => void;
};

export function VideoPlayer({
  streamUrl,
  title = "Stream Player",
  referer,
  origin,
  useProxy = true,
  proxyBase,
  autoPlay = false,
  onClose,
}: VideoPlayerProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const hlsRef = useRef<Hls | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const hideTimerRef = useRef<number | null>(null);
  const lastTapRef = useRef<{ side: "left" | "right"; at: number } | null>(null);
  const seekFeedbackTimerRef = useRef<number | null>(null);

  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(false);
  const [volume, setVolume] = useState(1);
  const [currentTime, setCurrentTime] = useState(0);
  const [duration, setDuration] = useState(0);
  const [speed, setSpeed] = useState(1);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [controlsVisible, setControlsVisible] = useState(true);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [seekFeedback, setSeekFeedback] = useState<"left" | "right" | null>(null);

  const [audioTracks, setAudioTracks] = useState<TrackOption[]>([]);
  const [activeAudioTrack, setActiveAudioTrack] = useState(-1);
  const [subtitleTracks, setSubtitleTracks] = useState<TrackOption[]>([]);
  const [activeSubtitle, setActiveSubtitle] = useState<string>("off");
  const [localSubtitle, setLocalSubtitle] = useState<LocalSubtitleTrack | null>(null);

  const directMkv = useMemo(() => isDirectMkvUrl(streamUrl, title), [streamUrl, title]);
  const safeDirectUrl = useMemo(() => safeHttpUrl(streamUrl), [streamUrl]);
  const vlcUrl = useMemo(() => (safeDirectUrl ? buildVlcUrl(safeDirectUrl) : null), [safeDirectUrl]);
  const mxUrl = useMemo(() => (safeDirectUrl ? buildMxPlayerUrl(safeDirectUrl) : null), [safeDirectUrl]);

  const playbackUrl = useMemo(() => {
    if (!safeDirectUrl) return "";
    if (directMkv) return safeDirectUrl;
    if (!useProxy) return safeDirectUrl;
    return buildHlsProxyUrl(safeDirectUrl, { referer, origin, proxyBase });
  }, [safeDirectUrl, directMkv, useProxy, referer, origin, proxyBase]);

  const pipSupported = typeof document !== "undefined" && Boolean(document.pictureInPictureEnabled);

  const scheduleControlsHide = useCallback(() => {
    if (hideTimerRef.current !== null) {
      window.clearTimeout(hideTimerRef.current);
      hideTimerRef.current = null;
    }
    setControlsVisible(true);
    if (!playing) return;
    hideTimerRef.current = window.setTimeout(() => {
      setControlsVisible(false);
    }, CONTROLS_IDLE_MS);
  }, [playing]);

  useEffect(() => {
    scheduleControlsHide();
    return () => {
      if (hideTimerRef.current !== null) {
        window.clearTimeout(hideTimerRef.current);
      }
    };
  }, [playing, scheduleControlsHide]);

  // Clean up local Blob URL when replaced or unmounted.
  useEffect(() => {
    return () => {
      if (localSubtitle?.url) {
        URL.revokeObjectURL(localSubtitle.url);
      }
    };
  }, [localSubtitle]);

  // Sync fullscreen indicator with browser state.
  useEffect(() => {
    const onFullscreenChange = () => {
      setIsFullscreen(Boolean(document.fullscreenElement));
    };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    return () => document.removeEventListener("fullscreenchange", onFullscreenChange);
  }, []);

  // Initialize hls.js unconditionally for non-MKV streams so disguised .html playlists play smoothly.
  useEffect(() => {
    const video = videoRef.current;
    if (!video || !playbackUrl) {
      if (!safeDirectUrl) {
        setErrorMessage("Invalid or unsupported stream URL.");
      }
      return;
    }

    setErrorMessage(null);
    setAudioTracks([]);
    setActiveAudioTrack(-1);
    setSubtitleTracks([]);
    setActiveSubtitle((prev) => (prev === "local" ? prev : "off"));

    if (hlsRef.current) {
      hlsRef.current.destroy();
      hlsRef.current = null;
    }

    if (directMkv) {
      setErrorMessage("MKV files may not decode natively in all browsers. Use VLC or MX Player for smooth playback.");
      return;
    }

    if (Hls.isSupported()) {
      const hls = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
      });
      hlsRef.current = hls;

      const syncAudioTracks = () => {
        const tracks = (hls.audioTracks || []).map((track, idx) => ({
          id: idx,
          label: track.name || track.lang || `Audio ${idx + 1}`,
          lang: track.lang,
        }));
        setAudioTracks(tracks);
        if (typeof hls.audioTrack === "number") {
          setActiveAudioTrack(hls.audioTrack);
        }
      };

      const syncSubtitleTracks = () => {
        const tracks = (hls.subtitleTracks || []).map((track, idx) => ({
          id: idx,
          label: track.name || track.lang || `Subtitle ${idx + 1}`,
          lang: track.lang,
        }));
        setSubtitleTracks(tracks);
      };

      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        syncAudioTracks();
        syncSubtitleTracks();
        if (autoPlay) {
          void video.play().catch(() => undefined);
        }
      });

      hls.on(Hls.Events.AUDIO_TRACKS_UPDATED, syncAudioTracks);
      hls.on(Hls.Events.AUDIO_TRACK_SWITCHED, (_event, data) => {
        if (typeof data?.id === "number") {
          setActiveAudioTrack(data.id);
        }
      });

      hls.on(Hls.Events.SUBTITLE_TRACKS_UPDATED, syncSubtitleTracks);
      hls.on(Hls.Events.SUBTITLE_TRACK_SWITCH, (_event, data) => {
        if (typeof data?.id === "number" && data.id >= 0) {
          setActiveSubtitle(String(data.id));
        }
      });

      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data?.fatal) return;
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
          setErrorMessage("Stream network error. Retry or open the link in VLC / MX Player.");
        } else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
          hls.recoverMediaError();
        } else {
          setErrorMessage("Playback failed for this stream. Try VLC or MX Player.");
          hls.destroy();
          hlsRef.current = null;
        }
      });

      hls.loadSource(playbackUrl);
      hls.attachMedia(video);

      return () => {
        hls.destroy();
        if (hlsRef.current === hls) {
          hlsRef.current = null;
        }
      };
    }

    if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = playbackUrl;
      if (autoPlay) {
        void video.play().catch(() => undefined);
      }
      return;
    }

    setErrorMessage("HLS playback is not supported in this browser. Use VLC or MX Player.");
  }, [playbackUrl, directMkv, safeDirectUrl, autoPlay, reloadNonce]);

  // Apply native HTML5 subtitle track visibility when switching between off, HLS, or local tracks.
  useEffect(() => {
    const video = videoRef.current;
    const hls = hlsRef.current;
    if (hls) {
      if (activeSubtitle === "off" || activeSubtitle === "local") {
        hls.subtitleTrack = -1;
      } else {
        const trackIndex = Number.parseInt(activeSubtitle, 10);
        if (Number.isInteger(trackIndex)) {
          hls.subtitleTrack = trackIndex;
        }
      }
    }
    if (video?.textTracks) {
      for (let i = 0; i < video.textTracks.length; i += 1) {
        const track = video.textTracks[i];
        if (!track) continue;
        if (activeSubtitle === "local" && track.label === localSubtitle?.label) {
          track.mode = "showing";
        } else {
          track.mode = "disabled";
        }
      }
    }
  }, [activeSubtitle, localSubtitle]);

  const togglePlay = useCallback(() => {
    const video = videoRef.current;
    if (!video) return;
    if (video.paused || video.ended) {
      void video.play().catch(() => {
        setErrorMessage("Unable to start playback. Try retrying or open in VLC / MX Player.");
      });
    } else {
      video.pause();
    }
    scheduleControlsHide();
  }, [scheduleControlsHide]);

  const seekBy = useCallback((deltaSeconds: number) => {
    const video = videoRef.current;
    if (!video) return;
    const maxTime = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : Number.MAX_SAFE_INTEGER;
    const nextTime = Math.max(0, Math.min(maxTime, video.currentTime + deltaSeconds));
    video.currentTime = nextTime;
    setCurrentTime(nextTime);
    scheduleControlsHide();
  }, [scheduleControlsHide]);

  const changeVolumeBy = useCallback((delta: number) => {
    const video = videoRef.current;
    if (!video) return;
    const next = Math.max(0, Math.min(1, Number((video.volume + delta).toFixed(2))));
    video.volume = next;
    video.muted = next === 0;
    setVolume(next);
    setMuted(next === 0);
    scheduleControlsHide();
  }, [scheduleControlsHide]);

  const toggleMute = useCallback(() => {
    const video = videoRef.current;
    if (!video) return;
    video.muted = !video.muted;
    setMuted(video.muted);
    scheduleControlsHide();
  }, [scheduleControlsHide]);

  const toggleFullscreen = useCallback(async () => {
    const container = containerRef.current;
    if (!container) return;
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else {
        await container.requestFullscreen();
      }
    } catch {
      // Ignore browser fullscreen permission errors.
    }
    scheduleControlsHide();
  }, [scheduleControlsHide]);

  const togglePiP = useCallback(async () => {
    const video = videoRef.current;
    if (!video || !pipSupported) return;
    try {
      if (document.pictureInPictureElement) {
        await document.exitPictureInPicture();
      } else {
        await video.requestPictureInPicture();
      }
    } catch {
      // Ignore PiP restrictions.
    }
  }, [pipSupported]);

  const handleAudioTrackChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const index = Number.parseInt(event.target.value, 10);
    if (!Number.isInteger(index) || !hlsRef.current) return;
    hlsRef.current.audioTrack = index;
    setActiveAudioTrack(index);
  };

  const handleSubtitleChange = (event: ChangeEvent<HTMLSelectElement>) => {
    setActiveSubtitle(event.target.value);
  };

  const handleSpeedChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const nextSpeed = Number.parseFloat(event.target.value);
    if (!Number.isFinite(nextSpeed)) return;
    setSpeed(nextSpeed);
    if (videoRef.current) {
      videoRef.current.playbackRate = nextSpeed;
    }
  };

  const handleLocalSubtitleUpload = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    const raw = await file.text();
    const isSrt = file.name.toLowerCase().endsWith(".srt") || !raw.trimStart().startsWith("WEBVTT");
    const vttContent = isSrt ? convertSrtToVtt(raw) : raw;
    const blob = new Blob([vttContent], { type: "text/vtt" });
    const blobUrl = URL.createObjectURL(blob);
    setLocalSubtitle({ url: blobUrl, label: file.name });
    setActiveSubtitle("local");
  };

  const showSeekFlash = (side: "left" | "right") => {
    setSeekFeedback(side);
    if (seekFeedbackTimerRef.current !== null) {
      window.clearTimeout(seekFeedbackTimerRef.current);
    }
    seekFeedbackTimerRef.current = window.setTimeout(() => {
      setSeekFeedback(null);
    }, 550);
  };

  const handleZoneTap = (side: "left" | "right") => {
    const now = Date.now();
    const previous = lastTapRef.current;
    if (previous && previous.side === side && now - previous.at < DOUBLE_TAP_WINDOW_MS) {
      lastTapRef.current = null;
      seekBy(side === "left" ? -10 : 10);
      showSeekFlash(side);
      return;
    }
    lastTapRef.current = { side, at: now };
    togglePlay();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape" && onClose) {
      event.preventDefault();
      onClose();
      return;
    }
    const target = event.target as HTMLElement | null;
    if (target && (target.matches("input, select, textarea") || target.isContentEditable)) {
      return;
    }
    switch (event.key) {
      case " ":
        event.preventDefault();
        togglePlay();
        break;
      case "ArrowLeft":
        event.preventDefault();
        seekBy(-10);
        showSeekFlash("left");
        break;
      case "ArrowRight":
        event.preventDefault();
        seekBy(10);
        showSeekFlash("right");
        break;
      case "ArrowUp":
        event.preventDefault();
        changeVolumeBy(0.1);
        break;
      case "ArrowDown":
        event.preventDefault();
        changeVolumeBy(-0.1);
        break;
      case "f":
      case "F":
        event.preventDefault();
        void toggleFullscreen();
        break;
      case "m":
      case "M":
        event.preventDefault();
        toggleMute();
        break;
      default:
        break;
    }
  };

  return (
    <div
      ref={containerRef}
      className="cinema-player"
      tabIndex={0}
      role="region"
      aria-label={`Video player: ${title}`}
      onKeyDown={handleKeyDown}
      onMouseMove={scheduleControlsHide}
      onFocus={scheduleControlsHide}
    >
      <video
        ref={videoRef}
        className="cinema-player-video"
        playsInline
        crossOrigin="anonymous"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onTimeUpdate={(event) => setCurrentTime(event.currentTarget.currentTime)}
        onDurationChange={(event) => setDuration(event.currentTarget.duration || 0)}
        onVolumeChange={(event) => {
          setVolume(event.currentTarget.volume);
          setMuted(event.currentTarget.muted);
        }}
      >
        {localSubtitle && (
          <track
            kind="subtitles"
            src={localSubtitle.url}
            label={localSubtitle.label}
            default
          />
        )}
      </video>

      <div className="cinema-tap-layer" aria-hidden="true">
        <button
          type="button"
          tabIndex={-1}
          className="cinema-tap-zone"
          aria-label="Seek back 10 seconds on double tap"
          onClick={() => handleZoneTap("left")}
        />
        <button
          type="button"
          tabIndex={-1}
          className="cinema-tap-zone"
          aria-label="Seek forward 10 seconds on double tap"
          onClick={() => handleZoneTap("right")}
        />
      </div>

      {seekFeedback && (
        <div className={`cinema-seek-indicator ${seekFeedback}`} role="status" aria-live="polite">
          {seekFeedback === "left" ? "−10s" : "+10s"}
        </div>
      )}

      {!playing && !errorMessage && (
        <button
          type="button"
          className="cinema-center-play"
          aria-label="Play stream"
          onClick={togglePlay}
        >
          <Play size={28} fill="currentColor" />
        </button>
      )}

      <div className={`cinema-overlay cinema-top-bar ${controlsVisible || !playing ? "" : "hidden"}`}>
        <div className="cinema-title-group">
          <h3 className="cinema-title">{title}</h3>
          <span className="cinema-subtitle-meta">
            {directMkv ? "Direct MKV · External Player Recommended" : useProxy ? "Proxied HLS Stream" : "Direct HLS Stream"}
          </span>
        </div>
        <div className="cinema-top-actions">
          {vlcUrl && (
            <a className="cinema-external-link" href={vlcUrl} title="Open in VLC">
              <ExternalLink size={14} />
              <span className="cinema-external-label">VLC</span>
            </a>
          )}
          {mxUrl && (
            <a className="cinema-external-link" href={mxUrl} title="Open in MX Player">
              <ExternalLink size={14} />
              <span className="cinema-external-label">MX Player</span>
            </a>
          )}
          {onClose && (
            <button type="button" className="cinema-btn cinema-icon-btn" aria-label="Close player" onClick={onClose}>
              <X size={16} />
            </button>
          )}
        </div>
      </div>

      <div className={`cinema-overlay cinema-bottom-bar ${controlsVisible || !playing ? "" : "hidden"}`}>
        <div className="cinema-seek-row">
          <span>{formatTime(currentTime)}</span>
          <input
            type="range"
            className="cinema-seek-slider"
            aria-label="Seek timeline"
            min={0}
            max={duration > 0 ? duration : 0}
            step={0.5}
            value={Math.min(currentTime, duration > 0 ? duration : 0)}
            onChange={(event) => {
              const next = Number.parseFloat(event.target.value);
              if (videoRef.current && Number.isFinite(next)) {
                videoRef.current.currentTime = next;
                setCurrentTime(next);
              }
            }}
          />
          <span>{formatTime(duration)}</span>
        </div>

        <div className="cinema-controls-row">
          <div className="cinema-controls-group">
            <button
              type="button"
              className="cinema-btn cinema-icon-btn"
              aria-label={playing ? "Pause" : "Play"}
              onClick={togglePlay}
            >
              {playing ? <Pause size={16} /> : <Play size={16} />}
            </button>

            <div className="cinema-volume-wrap">
              <button
                type="button"
                className="cinema-btn cinema-icon-btn"
                aria-label={muted || volume === 0 ? "Unmute" : "Mute"}
                onClick={toggleMute}
              >
                {muted || volume === 0 ? <VolumeX size={16} /> : <Volume2 size={16} />}
              </button>
              <input
                type="range"
                className="cinema-volume-slider"
                aria-label="Volume"
                min={0}
                max={1}
                step={0.05}
                value={muted ? 0 : volume}
                onChange={(event) => {
                  const next = Number.parseFloat(event.target.value);
                  if (videoRef.current && Number.isFinite(next)) {
                    videoRef.current.volume = next;
                    videoRef.current.muted = next === 0;
                    setVolume(next);
                    setMuted(next === 0);
                  }
                }}
              />
            </div>

            {audioTracks.length > 0 && (
              <select
                className="cinema-select"
                aria-label="Audio track"
                value={String(activeAudioTrack)}
                onChange={handleAudioTrackChange}
              >
                {audioTracks.map((track) => (
                  <option key={track.id} value={String(track.id)}>
                    {track.label}
                  </option>
                ))}
              </select>
            )}

            <select
              className="cinema-select"
              aria-label="Subtitle track"
              value={activeSubtitle}
              onChange={handleSubtitleChange}
            >
              <option value="off">Subtitles: Off</option>
              {subtitleTracks.map((track) => (
                <option key={track.id} value={String(track.id)}>
                  {track.label}
                </option>
              ))}
              {localSubtitle && <option value="local">Local: {localSubtitle.label}</option>}
            </select>

            <button
              type="button"
              className="cinema-btn"
              aria-label="Upload local subtitle file"
              onClick={() => fileInputRef.current?.click()}
            >
              <Upload size={13} />
              <Captions size={13} />
              <span>SRT/VTT</span>
            </button>
            <input
              ref={fileInputRef}
              className="cinema-file-input"
              type="file"
              accept=".srt,.vtt,text/vtt,application/x-subrip"
              onChange={(event) => void handleLocalSubtitleUpload(event)}
            />
          </div>

          <div className="cinema-controls-group">
            <select
              className="cinema-select"
              aria-label="Playback speed"
              value={String(speed)}
              onChange={handleSpeedChange}
            >
              {PLAYBACK_SPEEDS.map((value) => (
                <option key={value} value={String(value)}>
                  {value}x
                </option>
              ))}
            </select>

            {pipSupported && (
              <button
                type="button"
                className="cinema-btn cinema-icon-btn"
                aria-label="Toggle Picture-in-Picture"
                onClick={() => void togglePiP()}
              >
                <PictureInPicture2 size={15} />
              </button>
            )}

            <button
              type="button"
              className="cinema-btn cinema-icon-btn"
              aria-label={isFullscreen ? "Exit fullscreen" : "Enter fullscreen"}
              onClick={() => void toggleFullscreen()}
            >
              {isFullscreen ? <Minimize size={15} /> : <Maximize size={15} />}
            </button>
          </div>
        </div>
      </div>

      {errorMessage && (
        <div className="cinema-error-overlay" role="alert">
          <h4>{directMkv ? "External Player Recommended" : "Stream Playback Issue"}</h4>
          <p>{errorMessage}</p>
          <div className="cinema-error-actions">
            {!directMkv && (
              <button
                type="button"
                className="cinema-btn"
                onClick={() => setReloadNonce((n) => n + 1)}
              >
                <RotateCcw size={14} />
                Retry Stream
              </button>
            )}
            {vlcUrl && (
              <a className="cinema-external-link primary" href={vlcUrl}>
                Open in VLC
              </a>
            )}
            {mxUrl && (
              <a className="cinema-external-link" href={mxUrl}>
                Open in MX Player
              </a>
            )}
            {onClose && (
              <button type="button" className="cinema-btn" onClick={onClose}>
                Close
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
