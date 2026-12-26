#!/usr/bin/env python3
"""Sandboxed unit + integration test for recorder, rolling WAV AudioStore, SQLite, and FastAPI."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

# Point data/support dirs to temp during unit test
TMP = Path(tempfile.mkdtemp(prefix="kotonote_test_"))
os.environ["KOTONOTE_DATA_DIR"] = str(TMP / "data")
os.environ["KOTONOTE_SUPPORT_DIR"] = str(TMP / "support")
os.environ["KOTONOTE_TOKEN"] = "test-secret-token"

from fastapi.testclient import TestClient

from app.audio_store import AudioStore
from app.server import app
from app.storage import SessionStorage


def make_sine_wav(path: Path, seconds: float = 25.0, sr: int = 16000) -> np.ndarray:
    t = np.arange(int(seconds * sr), dtype=np.float64) / sr
    # Distinct frequencies per 10s segment so we can verify cross-part read accuracy
    sig = np.where(t < 10.0, np.sin(2 * np.pi * 440.0 * t), np.sin(2 * np.pi * 880.0 * t))
    pcm = (sig * 12000.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return pcm


def test_recorder_rolling_parts() -> None:
    src_wav = TMP / "src_25s.wav"
    orig_pcm = make_sine_wav(src_wav, seconds=25.0)
    sess_dir = TMP / "rec_session"

    recorder_bin = ROOT / "build/kotonote-recorder"
    proc = subprocess.run(
        [
            str(recorder_bin),
            "--session-dir",
            str(sess_dir),
            "--segment-seconds",
            "10",
            "--sample-rate",
            "16000",
            "--simulate-wav",
            str(src_wav),
            "--speed",
            "50.0",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"recorder failed: {proc.stdout}\n{proc.stderr}"

    store = AudioStore(sess_dir)
    manifest = store.read_manifest()
    assert manifest is not None
    assert len(manifest["parts"]) >= 3, f"expected >=3 rolling parts, got {manifest['parts']}"
    assert manifest["total_samples"] >= 24 * 16000

    # Cross-boundary read spanning part_0000 and part_0001 (9.0s -> 12.0s)
    cross = store.read_int16_range(9 * 16000, 12 * 16000)
    assert cross.size == 3 * 16000
    assert np.allclose(cross, orig_pcm[9 * 16000 : 12 * 16000], atol=2)

    # Extract playback clip across boundary
    clip_bytes = store.extract_clip_wav_bytes(start_sec=10.5, duration_sec=6.0, pre_roll_sec=1.5)
    assert clip_bytes[:4] == b"RIFF" and len(clip_bytes) > 100000

    # Verify virtual full-session WAV stream byte-level exactness across part boundary
    total_bytes, total_samples, sr = store.stream_wav_metadata()
    assert total_bytes == 44 + total_samples * 2 and sr == 16000
    hdr = store.read_virtual_wav_bytes(0, 43)
    assert hdr[:4] == b"RIFF" and hdr[8:12] == b"WAVE"
    # Byte range corresponding to samples [9*16000, 12*16000) across part_0000 -> part_0001
    b0 = 44 + 9 * 16000 * 2
    b1 = 44 + 12 * 16000 * 2 - 1
    stream_slice = store.read_virtual_wav_bytes(b0, b1)
    assert len(stream_slice) == 3 * 16000 * 2
    assert np.array_equal(np.frombuffer(stream_slice, dtype="<i2"), cross)

    # Merge export
    merged = store.export_merged_audio()
    assert len(merged) == 1 and merged[0].exists()
    print("✅ test_recorder_rolling_parts passed (3 rolling parts, cross-boundary exact match, clip & merge)")


def test_storage_and_api() -> None:
    headers = {"X-KotoNote-Token": "test-secret-token"}
    with TestClient(app) as client:
        # Unauthenticated rejected
        r_unauth = client.get("/api/bootstrap")
        assert r_unauth.status_code == 401

        r = client.get("/api/health")
        assert r.status_code == 200 and r.json()["ok"] is True

        # Demo session creation
        r = client.post("/api/session/demo", headers=headers)
        assert r.status_code == 200
        sid = r.json()["session"]["id"]

        # Fetch session detail
        r = client.get(f"/api/sessions/{sid}", headers=headers)
        assert r.status_code == 200
        detail = r.json()
        assert len(detail["segments"]) == 5
        seg2 = detail["segments"][1]
        assert "貸してくれました" in seg2["text"]

        # Edit segment inline
        r = client.patch(
            f"/api/sessions/{sid}/segments/{seg2['id']}",
            headers=headers,
            json={"edited_text": "田中さんが傘を貸してくれました。（校对）"},
        )
        assert r.status_code == 200
        assert "校对" in r.json()["edited_text"]

        # Check settings & cost estimation
        r = client.get("/api/settings", headers=headers)
        assert r.status_code == 200
        assert r.json()["cost"]["estimated_audio_disk_mb"] == 460

        # Check transcript.md mirror on disk
        sdir = Path(detail["session"]["dir_path"])
        md_text = (sdir / "transcript.md").read_text(encoding="utf-8")
        assert "01:12:10" in md_text and "校对" in md_text

    print("✅ test_storage_and_api passed (auth, demo session, inline edit, transcript.md sync, cost calc)")


if __name__ == "__main__":
    test_recorder_rolling_parts()
    test_storage_and_api()
    print("🎉 All sandboxed unit/integration tests passed!")
