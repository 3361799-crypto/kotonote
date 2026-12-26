from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Optional

import numpy as np


@dataclass(frozen=True)
class SegmentPiece:
    """One non-overlapping segment tiling the audio timeline."""

    kind: Literal["silence", "speech"]
    start_sample: int
    end_sample: int

    @property
    def duration_sec(self) -> float:
        return max(0, self.end_sample - self.start_sample) / 16000.0


@dataclass
class SegmenterTuning:
    pause_ms: int = 550
    long_pause_ms: int = 320
    long_after_ms: int = 8000
    max_ms: int = 20_000
    lead_ms: int = 250
    tail_ms: int = 200
    min_voiced_ms: int = 120
    # Optional manual floor in dBFS (default -58 dB adaptive; user's manual VAD only raises floor if noticeably louder)
    min_start_db: float = -58.0
    min_stay_db: float = -61.0


class AdaptiveSegmenter:
    """10ms-frame adaptive-floor high-pass VAD with quietest-point long-utterance cutting.

    Ported and adapted from RiyuSuitang's Segmenter:
    - 1st-order ~120 Hz high-pass filter removes AC hum, fan rumble, and desk bumps.
    - 25-second rolling dB histogram dynamically tracks ambient noise floor (12.5th percentile).
    - Hysteresis thresholds (start = floor + 9 dB, stay = floor + 5.5 dB) adapt automatically to
      quiet rooms, noisy classrooms, and varying system-audio volumes without manual VAD tuning.
    - Tightens pause threshold from 550ms -> 320ms once an utterance exceeds 8s.
    - At 20s continuous speech without a pause, splits at the quietest 120ms valley in the final third.
    - Pads 250ms lead-in and 200ms tail so initial syllables and trailing Japanese particles are preserved.
    """

    def __init__(
        self,
        start_sample: int = 0,
        sample_rate: int = 16000,
        tuning: Optional[SegmenterTuning] = None,
    ) -> None:
        self.sr = int(sample_rate)
        self.frame_samples = max(1, self.sr // 100)  # 10ms = 160 samples @ 16kHz
        self.t = tuning or SegmenterTuning()

        self._carry = np.zeros(0, dtype=np.float64)
        self._frame: int = int(start_sample) // self.frame_samples
        self._tiled: int = self._frame
        self._levels_start: int = self._frame

        # 120 Hz first-order high-pass filter state (on Int16-equivalent scale)
        self._hp_x: float = 0.0
        self._hp_y: float = 0.0

        self._smooth: list[float] = []
        self._levels: list[float] = []
        self._histogram: list[int] = [0] * 101
        self._window: list[int] = []
        self._window_at: int = 0
        # Seed a gentle -60 dB ambient prior so starting recording mid-speech never inflates the initial floor
        for _ in range(30):
            self._remember(-60.0)

        self._onset: int = 0
        self._voiced: int = 0
        self._last_voiced: int = self._frame
        self._speech_start: Optional[int] = None

    @property
    def open_range(self) -> Optional[tuple[int, int]]:
        if self._speech_start is None:
            return None
        return (self._speech_start * self.frame_samples, self._frame * self.frame_samples)

    @property
    def tiled_sample(self) -> int:
        return self._tiled * self.frame_samples

    @property
    def position_sample(self) -> int:
        return self._frame * self.frame_samples

    @property
    def noise_floor_db(self) -> float:
        if not self._window:
            return -60.0
        left = max(1, len(self._window) // 8)
        for db_idx, cnt in enumerate(self._histogram):
            left -= cnt
            if left <= 0:
                return float(db_idx - 100)
        return -60.0

    def _remember(self, db: float) -> None:
        b = max(0, min(100, int(db + 100.0)))
        if len(self._window) < 2500:
            self._window.append(b)
        else:
            old = self._window[self._window_at]
            self._histogram[old] -= 1
            self._window[self._window_at] = b
            self._window_at = (self._window_at + 1) % 2500
        self._histogram[b] += 1

    def push(self, pcm_f32: np.ndarray) -> list[SegmentPiece]:
        """Feed float32 audio in [-1, 1] and return all newly finalized silence/speech pieces."""
        if pcm_f32.size == 0:
            return []
        scaled = pcm_f32.astype(np.float64, copy=False) * 32768.0
        if self._carry.size > 0:
            buf = np.concatenate((self._carry, scaled))
        else:
            buf = scaled

        fs = self.frame_samples
        n_frames = buf.size // fs
        if n_frames == 0:
            self._carry = buf.copy()
            return []

        usable = buf[: n_frames * fs]
        self._carry = buf[n_frames * fs :].copy()

        # Vectorized difference followed by fast 1st-order IIR loop over frames
        # y[n] = 0.954 * (y[n-1] + x[n] - x[n-1])
        alpha = 0.954
        out_pieces: list[SegmentPiece] = []
        hp_x = self._hp_x
        hp_y = self._hp_y
        inv_norm = 1.0 / (32768.0 * 32768.0)

        # Compute frame energies efficiently
        usable_list = usable.tolist()
        idx = 0
        for _ in range(n_frames):
            sum_sq = 0.0
            end_i = idx + fs
            while idx < end_i:
                x = usable_list[idx]
                hp_y = alpha * (hp_y + x - hp_x)
                hp_x = x
                sum_sq += hp_y * hp_y
                idx += 1
            mean_sq = sum_sq / fs
            raw_db = 10.0 * math.log10(max(mean_sq, 1e-3) * inv_norm)
            self._step(raw_db, out_pieces)

        self._hp_x = hp_x
        self._hp_y = hp_y
        return out_pieces

    def _step(self, raw_db: float, out: list[SegmentPiece]) -> None:
        self._smooth.append(raw_db)
        if len(self._smooth) > 3:
            self._smooth.pop(0)
        db = sum(self._smooth) / len(self._smooth)

        base = max(-72.0, min(self.noise_floor_db, -36.0))
        start_th = max(base + 9.0, self.t.min_start_db)
        stay_th = max(base + 5.5, self.t.min_stay_db)
        # Update ambient noise floor during idle/quiet frames so continuous speech never drags the floor upward
        if self._speech_start is None or raw_db <= stay_th:
            self._remember(raw_db)

        self._frame += 1
        self._levels.append(db)

        if self._speech_start is not None:
            if db > stay_th:
                self._last_voiced = self._frame
                self._voiced += 1
            length_ms = (self._frame - self._speech_start) * 10
            quiet_ms = (self._frame - self._last_voiced) * 10
            need_pause = self.t.long_pause_ms if length_ms > self.t.long_after_ms else self.t.pause_ms
            if quiet_ms >= need_pause:
                self._close(min(self._frame, self._last_voiced + self.t.tail_ms // 10), out)
            elif length_ms >= self.t.max_ms:
                self._cut_at_quietest(out)
        else:
            self._onset = (self._onset + 1) if db > start_th else max(0, self._onset - 2)
            if self._onset >= 6:
                s = max(self._tiled, self._frame - self._onset - self.t.lead_ms // 10)
                if s > self._tiled:
                    out.append(
                        SegmentPiece("silence", self._tiled * self.frame_samples, s * self.frame_samples)
                    )
                    self._tiled = s
                self._speech_start = s
                self._voiced = self._onset
                self._last_voiced = self._frame
                self._onset = 0
            keep = 100
            if len(self._levels) > keep * 4:
                drop = len(self._levels) - keep
                del self._levels[:drop]
                self._levels_start = self._frame - keep

    def _close(self, end_frame: int, out: list[SegmentPiece]) -> None:
        if self._speech_start is None:
            return
        s = self._speech_start
        kind: Literal["speech", "silence"] = (
            "speech" if (self._voiced * 10) >= self.t.min_voiced_ms else "silence"
        )
        if end_frame > s:
            out.append(SegmentPiece(kind, s * self.frame_samples, end_frame * self.frame_samples))
        self._tiled = max(self._tiled, end_frame)
        self._speech_start = None
        self._voiced = 0
        self._onset = 0
        self._levels.clear()
        self._levels_start = self._frame

    def _cut_at_quietest(self, out: list[SegmentPiece]) -> None:
        """Split a max-length uninterrupted speech segment at the quietest 120ms valley in its final third."""
        if self._speech_start is None:
            return
        w = 12  # 120ms window
        lo = max(self._frame - self.t.max_ms // 30, self._levels_start)
        hi = self._frame - 30
        best = self._frame
        low = float("inf")
        n_levels = len(self._levels)
        for f in range(lo, hi, 2):
            i = f - self._levels_start
            if i < 0 or i + w > n_levels:
                continue
            peak_in_win = max(self._levels[i : i + w])
            if peak_in_win < low:
                low = peak_in_win
                best = f + w // 2

        s = self._speech_start
        if best <= s:
            best = self._frame
        out.append(SegmentPiece("speech", s * self.frame_samples, best * self.frame_samples))
        self._tiled = best
        self._speech_start = best
        self._voiced = max(0, self._frame - best)
        self._last_voiced = max(self._last_voiced, best)
        drop = min(len(self._levels), max(0, best - self._levels_start))
        if drop > 0:
            del self._levels[:drop]
        self._levels_start = best

    def finish(self, end_sample: Optional[int] = None) -> list[SegmentPiece]:
        """Flush any open utterance or trailing silence up to end_sample."""
        out: list[SegmentPiece] = []
        end_frame = max(
            self._tiled,
            (int(end_sample) // self.frame_samples) if end_sample is not None else self._frame,
        )
        if self._speech_start is not None:
            self._close(min(end_frame, max(self._frame, self._tiled)), out)
        if end_frame > self._tiled:
            out.append(
                SegmentPiece(
                    "silence",
                    self._tiled * self.frame_samples,
                    end_sample if end_sample is not None else end_frame * self.frame_samples,
                )
            )
            self._tiled = end_frame
        return out
