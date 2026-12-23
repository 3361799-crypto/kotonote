from __future__ import annotations

import io
import json
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any, Optional

import numpy as np

WAV_HEADER_BYTES = 44


class AudioStore:
    """Zero-race reader over kotonote-recorder's 16 kHz rolling WAV parts."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = Path(session_dir)
        self.audio_dir = self.session_dir / "audio"
        self.manifest_path = self.audio_dir / "manifest.json"

    def read_manifest(self) -> Optional[dict[str, Any]]:
        if not self.manifest_path.exists():
            return None
        try:
            return json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def total_samples(self) -> int:
        m = self.read_manifest()
        if not m:
            return 0
        return int(m.get("total_samples", 0))

    def sample_rate(self) -> int:
        m = self.read_manifest()
        if not m:
            return 16000
        return int(m.get("sample_rate", 16000))

    def read_int16_range(self, start_sample: int, end_sample: int) -> np.ndarray:
        """Read exact PCM Int16 samples [start_sample, end_sample) across 10-min WAV parts."""
        m = self.read_manifest()
        if not m:
            return np.zeros(0, dtype=np.int16)

        avail = int(m.get("total_samples", 0))
        start = max(0, int(start_sample))
        end = min(avail, int(end_sample))
        if end <= start:
            return np.zeros(0, dtype=np.int16)

        parts = m.get("parts") or []
        chunks: list[np.ndarray] = []

        for part in parts:
            p_start = int(part["start_sample"])
            p_num = int(part["num_samples"])
            p_end = p_start + p_num
            if p_end <= start:
                continue
            if p_start >= end:
                break

            local_start = max(0, start - p_start)
            local_end = min(p_num, end - p_start)
            count = local_end - local_start
            if count <= 0:
                continue

            wav_path = self.audio_dir / part["filename"]
            if not wav_path.exists():
                chunks.append(np.zeros(count, dtype=np.int16))
                continue

            byte_offset = WAV_HEADER_BYTES + local_start * 2
            byte_len = count * 2
            try:
                with open(wav_path, "rb") as f:
                    f.seek(byte_offset)
                    raw = f.read(byte_len)
                got_samples = len(raw) // 2
                if got_samples > 0:
                    arr = np.frombuffer(raw[: got_samples * 2], dtype="<i2")
                    chunks.append(arr.copy())
                if got_samples < count:
                    chunks.append(np.zeros(count - got_samples, dtype=np.int16))
            except Exception:
                chunks.append(np.zeros(count, dtype=np.int16))

        if not chunks:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(chunks)

    def read_float32_range(self, start_sample: int, end_sample: int) -> np.ndarray:
        pcm = self.read_int16_range(start_sample, end_sample)
        if pcm.size == 0:
            return np.zeros(0, dtype=np.float32)
        return pcm.astype(np.float32) / 32768.0

    def extract_clip_wav_bytes(
        self,
        start_sec: float,
        duration_sec: float = 18.0,
        pre_roll_sec: float = 1.5,
    ) -> bytes:
        sr = self.sample_rate()
        s0 = max(0, int((max(0.0, start_sec) - pre_roll_sec) * sr))
        s1 = int((max(0.0, start_sec) + max(1.0, duration_sec)) * sr)
        pcm = self.read_int16_range(s0, s1)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())
        return buf.getvalue()

    def export_merged_audio(self) -> list[Path]:
        """Merge parts into a single WAV if <= 3.5 GB (4h @ 16kHz is ~460 MB), else per-hour WAVs."""
        m = self.read_manifest()
        if not m:
            return []
        sr = int(m.get("sample_rate", 16000))
        total = int(m.get("total_samples", 0))
        if total <= 0:
            return []

        max_bytes_per_file = int(3.5 * 1024 * 1024 * 1024)
        total_bytes = total * 2
        outputs: list[Path] = []

        if total_bytes <= max_bytes_per_file:
            out_path = self.session_dir / "lecture_full.wav"
            self._write_range_to_wav(out_path, 0, total, sr)
            outputs.append(out_path)
        else:
            hour_samples = sr * 3600
            idx = 0
            pos = 0
            while pos < total:
                end = min(total, pos + hour_samples)
                out_path = self.session_dir / f"lecture_hour_{idx:02d}.wav"
                self._write_range_to_wav(out_path, pos, end, sr)
                outputs.append(out_path)
                pos = end
                idx += 1
        return outputs

    def _write_range_to_wav(self, out_path: Path, start_sample: int, end_sample: int, sr: int) -> None:
        tmp = out_path.with_suffix(".wav.tmp")
        chunk_samples = sr * 60  # 1-minute streaming copy to keep RAM tiny
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            pos = start_sample
            while pos < end_sample:
                nxt = min(end_sample, pos + chunk_samples)
                arr = self.read_int16_range(pos, nxt)
                if arr.size > 0:
                    wf.writeframes(arr.tobytes())
                pos = nxt
        tmp.replace(out_path)

    def export_compressed_m4a(self, out_m4a_path: Path) -> Optional[Path]:
        """Compress 16 kHz mono WAV parts into a single ~48kbps AAC .m4a (~5.6x smaller, ~80MB / 4h)."""
        m = self.read_manifest()
        if not m or int(m.get("total_samples", 0)) <= 0:
            return None
        sr = int(m.get("sample_rate", 16000))
        total = int(m.get("total_samples", 0))
        out_m4a_path.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tmp_wav = Path(tf.name)
        tmp_m4a = out_m4a_path.with_suffix(".m4a.tmp")
        try:
            self._write_range_to_wav(tmp_wav, 0, total, sr)
            proc = subprocess.run(
                [
                    "/usr/bin/afconvert",
                    "-f",
                    "m4af",
                    "-d",
                    "aac",
                    "-b",
                    "48000",
                    str(tmp_wav),
                    str(tmp_m4a),
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode != 0 or not tmp_m4a.exists():
                raise RuntimeError(f"AAC 压缩失败：{proc.stderr.strip() or proc.stdout.strip()}")
            tmp_m4a.replace(out_m4a_path)
            return out_m4a_path
        finally:
            try:
                tmp_wav.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                tmp_m4a.unlink(missing_ok=True)
            except Exception:
                pass

    def clear_local_audio(self) -> float:
        """Delete local raw WAV files while keeping lightweight text/SQLite data; returns freed MB."""
        freed_bytes = 0
        if self.audio_dir.exists():
            for p in list(self.audio_dir.glob("*.wav")):
                try:
                    freed_bytes += p.stat().st_size
                    p.unlink()
                except Exception:
                    pass
            try:
                self.manifest_path.unlink(missing_ok=True)
            except Exception:
                pass
        for extra in list(self.session_dir.glob("lecture_*.wav")):
            try:
                freed_bytes += extra.stat().st_size
                extra.unlink()
            except Exception:
                pass
        return round(freed_bytes / (1024 * 1024), 2)


def compute_rms(audio_f32: np.ndarray) -> float:
    if audio_f32.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(audio_f32, dtype=np.float64))))
