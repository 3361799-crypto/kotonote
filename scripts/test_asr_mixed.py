#!/usr/bin/env python3
"""
Step-1 Verification Script:
Tests mlx-qwen3-asr (1.7B / 0.6B) real-time streaming latency and Chinese-Japanese
code-switching retention on Apple Silicon Metal GPU.
"""
from __future__ import annotations

import os
import sys
import time
import wave
from pathlib import Path

if not os.environ.get("HF_ENDPOINT"):
    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

import numpy as np

ROOT = Path("/Users/yukio/.gemini/antigravity/scratch/kotonote")
sys.path.insert(0, str(ROOT / "backend"))

from app.asr_engine import LocalQwen3ASREngine
from app.config import ASRSettings


def load_wav_f32(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 16000, (
            f"Expected 16kHz 16-bit mono WAV, got {wf.getnchannels()}ch {wf.getsampwidth()*8}bit {wf.getframerate()}Hz"
        )
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


async def benchmark_model(model_id: str, wav_path: Path) -> None:
    print(f"\n==================== Testing {model_id} ====================")
    audio = load_wav_f32(wav_path)
    sr = 16000
    print(f"Audio duration: {audio.size / sr:.2f}s ({audio.size} samples)")

    eng = LocalQwen3ASREngine()
    warm = await eng.warmup(model_id)
    print("Warmup:", warm)
    if not warm.get("ok"):
        return

    cfg = ASRSettings(
        local_model=model_id,
        chunk_interval_sec=2.0,
        reset_lang_interval_sec=12.0,
        vad_rms_threshold=0.005,
        vad_silence_commit_sec=0.9,
    )

    chunk_samples = 2 * sr
    first_text_latency = None
    pos = 0
    chunk_idx = 0
    final_segments: list[str] = []

    while pos < audio.size:
        nxt = min(audio.size, pos + chunk_samples)
        chunk = audio[pos:nxt]
        t0 = time.time()
        out = await eng.step(chunk, pos, nxt, cfg)
        dt = time.time() - t0
        chunk_idx += 1

        if (out.draft_text or out.committed_texts) and first_text_latency is None:
            first_text_latency = (nxt / sr) + dt
            print(f"  [FIRST TEXT] chunk #{chunk_idx} @ audio={nxt/sr:.1f}s, infer={dt:.2f}s -> total~{first_text_latency:.2f}s")

        for s0, s1, txt in out.committed_texts:
            final_segments.append(txt)
            print(f"  [FINAL {s0/sr:5.1f}s-{s1/sr:5.1f}s] ({dt:.2f}s) {txt}")
        if out.draft_text:
            print(f"  [DRAFT {out.draft_start_sample/sr:5.1f}s-{out.draft_end_sample/sr:5.1f}s] ({dt:.2f}s) {out.draft_text}")
        pos = nxt

    flushed = await eng.flush(cfg)
    for s0, s1, txt in flushed.committed_texts:
        final_segments.append(txt)
        print(f"  [FLUSH {s0/sr:5.1f}s-{s1/sr:5.1f}s] {txt}")

    joined = " ".join(final_segments)
    print(f"\nCombined transcript ({model_id}):\n{joined}")
    for kw in ["てくれる", "てもらう", "傘", "貸してくれました", "貸してもらいました", "貸してくれませんでした"]:
        hit = "OK" if kw in joined else "MISS"
        print(f"  Keyword [{kw}]: {hit}")


if __name__ == "__main__":
    import asyncio

    wav = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tests/audio/mixed_lecture_test.wav"
    models = sys.argv[2:] or ["Qwen/Qwen3-ASR-0.6B", "Qwen/Qwen3-ASR-1.7B"]
    for m in models:
        asyncio.run(benchmark_model(m, wav))
