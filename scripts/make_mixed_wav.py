#!/usr/bin/env python3
"""Concatenate AIFF clips from macOS `say` into a single 16 kHz 16-bit mono mixed zh/ja lecture WAV."""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path

ROOT = Path("/Users/yukio/.gemini/antigravity/scratch/kotonote")
AUDIO_DIR = ROOT / "tests/audio"
AUDIO_DIR.mkdir(parents=True, exist_ok=True)

CLIPS = [
    ("01", "Tingting", "今天比较一下", 0.08),
    ("02", "Kyoko", "てくれる", 0.08),
    ("03", "Tingting", "和", 0.08),
    ("04", "Kyoko", "てもらう", 0.9),
    ("05", "Kyoko", "田中さんが傘を貸してくれました。", 1.1),
    ("06", "Tingting", "这里是田中先生把伞借给我。换成我的视角，要怎么说？", 1.1),
    ("07", "Kyoko", "私は田中さんに傘を貸してもらいました。", 1.2),
    ("08", "Tingting", "如果是否定形式，注意句尾变化。", 0.2),
    ("09", "Kyoko", "田中さんは傘を貸してくれませんでした。", 1.0),
]


def main() -> None:
    out_wav = AUDIO_DIR / "mixed_lecture_test.wav"
    sr = 16000
    frames: list[bytes] = []

    for cid, voice, text, pause_sec in CLIPS:
        aiff = AUDIO_DIR / f"clip_{cid}.aiff"
        wav_tmp = AUDIO_DIR / f"clip_{cid}.wav"
        subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(aiff), text], check=True)
        subprocess.run(
            [
                "/usr/bin/afconvert",
                "-f",
                "WAVE",
                "-d",
                f"LEI16@{sr}",
                "-c",
                "1",
                str(aiff),
                str(wav_tmp),
            ],
            check=True,
        )
        with wave.open(str(wav_tmp), "rb") as wf:
            pcm = wf.readframes(wf.getnframes())
            assert len(pcm) > 0, f"Empty audio generated for clip {cid}"
            frames.append(pcm)
        silence = b"\x00\x00" * int(sr * pause_sec)
        frames.append(silence)

    with wave.open(str(out_wav), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sr)
        for chunk in frames:
            out.writeframes(chunk)

    total_sec = sum(len(c) for c in frames) / 2 / sr
    print(f"✅ Generated {out_wav} ({total_sec:.2f}s, 16kHz 16-bit mono)")


if __name__ == "__main__":
    main()
