"""Import first: isolates every test from the user's real recordings, settings and models."""
import atexit
import os
import shutil
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="kotonote_test_"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ.setdefault("KOTONOTE_DATA_DIR", str(TMP / "data"))
os.environ.setdefault("KOTONOTE_SUPPORT_DIR", str(TMP / "support"))
os.environ.setdefault("KOTONOTE_TOKEN", "mac-token")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
sys.path.insert(0, str(ROOT / "backend"))

RECORDER = Path(os.environ.get("KOTONOTE_RECORDER_BIN", ROOT / "build" / "kotonote-recorder"))
PYTHON = str(ROOT / "backend" / ".venv" / "bin" / "python")


def tone(path: Path, seconds: float, hz: float = 440.0) -> Path:
    t = np.arange(int(seconds * 16000)) / 16000
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((np.sin(2 * np.pi * hz * t) * 9000).astype("<i2").tobytes())
    return path
