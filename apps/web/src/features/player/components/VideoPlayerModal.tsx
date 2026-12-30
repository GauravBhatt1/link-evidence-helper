import { VideoPlayer, type VideoPlayerProps } from "./VideoPlayer";
import "../styles/player.css";

export type VideoPlayerModalProps = VideoPlayerProps & {
  open: boolean;
  onClose: () => void;
};

export function VideoPlayerModal({ open, onClose, ...playerProps }: VideoPlayerModalProps) {
  if (!open) return null;

  return (
    <div
      className="player-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={`Playing ${playerProps.title || "stream"}`}
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
    >
      <div className="player-modal-sheet">
        <VideoPlayer {...playerProps} onClose={onClose} />
      </div>
    </div>
  );
}
