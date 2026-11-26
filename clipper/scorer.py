from collections import deque
from dataclasses import dataclass
from typing import Optional
import numpy as np

from .config import Config


@dataclass
class Window:
    t0: float
    dur: float
    audio_db: float
    chat: Optional[int] = None   # messages during this window, None if no chat source


@dataclass
class ClipRange:
    start: float
    end: float
    score: float
    peak: float = 0.0              # centre of the strongest window (stream seconds)
    reason: str = ""               # why this range was flagged (e.g. "loud moment", "chat spike")


def _robust_z(hist, v, floor):
    arr = np.fromiter(hist, dtype=float)
    med = np.median(arr)
    mad = np.median(np.abs(arr - med)) * 1.4826
    return (v - med) / max(mad, floor)


class StreamScorer:
    """Scores windows against a rolling baseline and merges hits into clip ranges."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.audio_hist = deque(maxlen=cfg.baseline_windows)
        self.chat_hist = deque(maxlen=cfg.baseline_windows)
        self.pending: Optional[ClipRange] = None
        self.last_end = 0.0
        self.seen = 0
        self.best = 0.0          # strongest score seen after warm-up (for the end-of-job summary)
        self.total = 0.0         # seconds analysed

    def _score_parts(self, w: Window):
        c = self.cfg
        z_a = _robust_z(self.audio_hist, w.audio_db, floor=1.5) if self.audio_hist else 0.0
        a_part = c.audio_weight * max(z_a, 0.0)
        c_part = 0.0
        if w.chat is not None and self.chat_hist:
            z_c = _robust_z(self.chat_hist, np.log1p(w.chat), floor=0.3)
            c_part = c.chat_weight * max(z_c, 0.0)
        return a_part, c_part

    def score(self, w: Window) -> float:
        a_part, c_part = self._score_parts(w)
        return a_part + c_part

    def _reason(self, a_part: float, c_part: float) -> str:
        if a_part >= 1.0 and c_part >= 1.0:
            return "loud moment + chat spike"
        if c_part > a_part:
            return "chat spike"
        return "loud moment"

    def feed(self, w: Window):
        """Feed windows in order. Returns finished ClipRanges (usually 0 or 1)."""
        c = self.cfg
        done = []
        if self.seen >= c.warmup_windows:
            a_part, c_part = self._score_parts(w)
            s = a_part + c_part
        else:
            a_part, c_part, s = 0.0, 0.0, 0.0
        self.best = max(self.best, s)
        self.total += w.dur
        # baseline only learns from non-hit windows so a long hype stretch doesn't normalise itself
        if s < c.threshold:
            self.audio_hist.append(w.audio_db)
            if w.chat is not None:
                self.chat_hist.append(float(np.log1p(w.chat)))
        self.seen += 1

        if s >= c.threshold:
            start = max(w.t0 - c.pre_roll, self.last_end, 0.0)
            end = w.t0 + w.dur + c.post_roll
            reason = self._reason(a_part, c_part)
            p = self.pending
            if p and start <= p.end:
                p.end = min(max(p.end, end), p.start + c.max_clip_len)
                if s > p.score:
                    p.score, p.peak, p.reason = s, w.t0 + w.dur / 2, reason
            else:
                if p:
                    done.append(self._finish(p))
                self.pending = ClipRange(start, end, s, w.t0 + w.dur / 2, reason)

        p = self.pending
        if p and (w.t0 + w.dur) >= p.end + c.seg_seconds:
            done.append(self._finish(p))
        return [d for d in done if d is not None]

    def flush(self):
        if self.pending:
            r = self._finish(self.pending)
            return [r] if r else []
        return []

    def _finish(self, p):
        if p is self.pending:
            self.pending = None
        self.last_end = max(self.last_end, p.end)
        if p.end - p.start < self.cfg.min_clip_len:
            return None
        return p
