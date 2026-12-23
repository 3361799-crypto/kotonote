#!/usr/bin/env python3
"""Compare Gemini audio transcription models & verify Gemini OpenAI-compat chat endpoint."""
from __future__ import annotations

import asyncio
import base64
import sys
import time
import wave
from pathlib import Path

import httpx
import numpy as np

ROOT = Path("/Users/yukio/.gemini/antigravity/scratch/kotonote")
sys.path.insert(0, str(ROOT / "backend"))

from app.asr_engine import pcm_float32_to_wav_bytes
from app.config import SettingsStore


async def main() -> None:
    store = SettingsStore()
    key = store.keychain.get("gemini")
    wav_path = ROOT / "tests/audio/mixed_lecture_test.wav"
    with wave.open(str(wav_path), "rb") as wf:
        raw = wf.readframes(16000 * 8)
    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    b64 = base64.b64encode(pcm_float32_to_wav_bytes(pcm, 16000)).decode("ascii")

    prompt = (
        "请原样逐字转写这段日语课录音（中文和日语混讲）。"
        "严格保留原文与假名（不要在中文或日语字词间插入多余空格，不要漏掉て/を/が等助词），"
        "不要翻译、不要解释，只输出转写文本。常见词：てくれる,てもらう,貸す,借りる。"
    )

    async with httpx.AsyncClient(timeout=25.0) as client:
        for model in ("gemini-transcribe-1", "gemini-3.5-transcribe", "gemini-3.5-flash", "gemini-3.8-flash"):
            t0 = time.time()
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            payload = {
                "contents": [
                    {"parts": [{"text": prompt}, {"inline_data": {"mime_type": "audio/wav", "data": b64}}]}
                ]
            }
            r = await client.post(url, json=payload)
            dt = time.time() - t0
            if r.status_code == 200:
                cands = r.json().get("candidates") or []
                txt = "".join(p.get("text", "") for p in cands[0]["content"]["parts"]).strip() if cands else ""
                print(f"[{model}] OK ({dt:.2f}s): {txt}")
            else:
                print(f"[{model}] HTTP {r.status_code} ({dt:.2f}s): {r.text[:220]}")

        # Verify OpenAI-compat chat endpoint with gemini-3.5-flash
        t0 = time.time()
        r2 = await client.post(
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "model": "gemini-3.5-flash",
                "messages": [{"role": "user", "content": "请简短解释日语「貸してくれました」的读音和意思（20字以内）"}],
            },
        )
        print(f"[OpenAI-compat chat gemini-3.5-flash] HTTP {r2.status_code} ({time.time()-t0:.2f}s):", r2.text[:240])


if __name__ == "__main__":
    asyncio.run(main())
