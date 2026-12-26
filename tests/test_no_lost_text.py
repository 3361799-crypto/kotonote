"""P0-5: every second of speech ends up in the transcript exactly once, whatever fails on the way.

Each second of audio has its own loudness, and the fake model "hears" that number. After the class and its
backfill, every spoken second must therefore appear once: missing means lost text, twice means duplicates.
"""
import asyncio
import json
import random
import re
import tempfile
import unittest
import wave
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np

import _env  # noqa: F401
from app.asr_engine import LocalQwen3ASREngine
from app.config import SettingsStore
from app.session_manager import SessionManager
from app.storage import SessionIndexDB

SR = 16000
QUIET = {40, 41, 42, 90, 91, 92}


def hear(pcm):
    vals = np.rint(np.abs(pcm) * 32768.0).astype(np.int32)
    tags = vals[(vals >= 1007) & ((vals - 1000) % 20 == 7)]
    out = ""
    for v in tags.tolist():
        sec = (v - 1007) // 20
        out += f"<{sec}>" + ("。" if sec % 7 == 0 else "")
    return out


class FakeSession:
    """Behaves like mlx-qwen3-asr clean-final transcribe() with injectable phase failures."""

    def __init__(self, fail, get_phase):
        self.fail = fail
        self.get_phase = get_phase

    def transcribe(self, audio, **_):
        self.fail(self.get_phase())
        return SimpleNamespace(text=hear(audio[0]))


class FakeEngine(LocalQwen3ASREngine):
    def __init__(self, fail):
        super().__init__()
        self._fail_fn = fail
        self._phase = "feed"

    def _load_sync(self, model_id):
        if self._loaded_model_id != model_id:
            self._finish_window_before_switch()
            self._session = FakeSession(self._fail_fn, lambda: self._phase)
            self._loaded_model_id = model_id
        return {"ok": True}

    def _decode_step(self, *args, **kwargs):
        prev = self._phase
        self._phase = "feed"
        try:
            return super()._decode_step(*args, **kwargs)
        finally:
            self._phase = prev

    def _flush_window(self, *args, **kwargs):
        prev = self._phase
        self._phase = "finish"
        try:
            return super()._flush_window(*args, **kwargs)
        finally:
            self._phase = prev

    def _offline_sync(self, *args, **kwargs):
        prev = self._phase
        self._phase = "offline"
        try:
            return super()._offline_sync(*args, **kwargs)
        finally:
            self._phase = prev


def write_recording(sdir: Path, seconds: int):
    audio = sdir / "audio"
    audio.mkdir(parents=True, exist_ok=True)
    # 400 Hz square wave passes the 120 Hz HPF cleanly; midpoint sample carries a unique +7 tag
    sign = np.where((np.arange(SR) // 20) % 2 == 0, 1, -1).astype(np.int32)
    chunks = []
    for s in range(seconds):
        if s in QUIET:
            chunks.append(np.zeros(SR, dtype="<i2"))
        else:
            amp = 1000 + 20 * s
            buf = (sign * amp).astype("<i2")
            buf[SR // 2] = amp + 7
            chunks.append(buf)
    with wave.open(str(audio / "part_0000.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(SR)
        w.writeframes(np.concatenate(chunks).tobytes())
    part = {"index": 0, "filename": "part_0000.wav", "start_sample": 0, "num_samples": seconds * SR}
    (audio / "manifest.json").write_text(
        json.dumps({"sample_rate": SR, "total_samples": seconds * SR, "parts": [part], "recording": False})
    )


class NoLostTextTest(unittest.IsolatedAsyncioTestCase):
    async def run_class(self, seconds=150, fail=lambda _: None, stopping=True, on_turn=None, abandon_after=None):
        tmp = Path(tempfile.mkdtemp())
        settings = SettingsStore(tmp)
        settings.current.asr.enable_realtime_proofread = False
        m = SessionManager(settings, SessionIndexDB(tmp), _env.RECORDER)
        m.local_asr = FakeEngine(fail)
        self.alerts = []

        async def alert(message, *, critical=False):
            self.alerts.append(message)

        m.alert = alert
        meta = m.index_db.create_session(title="t")
        write_recording(Path(meta["dir_path"]), seconds)
        m._activate_session(meta, start_sample=0)
        m._stopping = stopping
        self.m, sid, storage, audio = m, meta["id"], m._active_storage, m._active_audio
        turns = 0
        while True:
            turns += 1
            if on_turn:
                on_turn(turns, m)
            if abandon_after and turns == abandon_after:  # backend killed: only the disk survives
                resume, tail = storage.get_resume_point()
                m.local_asr = FakeEngine(fail)
                m._activate_session(meta, start_sample=resume, held_tail=tail)
                m._stopping = stopping
            if await m._asr_loop_turn(sid, storage, audio):
                break
        await m._finish_transcription(sid, storage, audio, timeout=5)
        await m._backfill_pending_gaps(sid, storage, audio)
        self.assertEqual([g for g in storage.list_gaps() if g["status"] != "done"], [])
        heard = Counter(int(x) for s in storage.get_segments() for x in re.findall(r"<(\d+)>", s["text"]))
        spoken = set(range(seconds)) - QUIET
        self.assertEqual(sorted(spoken - set(heard)), [], "lost seconds")
        self.assertEqual({k: n for k, n in heard.items() if n > 1}, {}, "duplicated seconds")
        for s in storage.get_segments():  # playback starts 1.5 s early and must include the first word
            for x in re.findall(r"<(\d+)>", s["text"])[:1]:
                self.assertLess(s["start_sec"] - 1.5, int(x) + 1)
        return storage

    @staticmethod
    def fail_on(kind, *calls):
        n = 0

        def fail(what):
            nonlocal n
            if what == kind:
                n += 1
                if n in calls:
                    raise RuntimeError(f"injected {kind} failure")

        return fail

    async def test_clean_run(self):
        storage = await self.run_class()
        self.assertEqual(storage.list_gaps(), [])

    async def test_decode_crash_mid_window(self):
        await self.run_class(fail=self.fail_on("feed", 8, 30))

    async def test_crash_while_finishing_window(self):
        await self.run_class(fail=self.fail_on("finish", 1, 2))

    async def test_failed_backfill_is_retried(self):
        fail_feed, fail_offline = self.fail_on("feed", 8), self.fail_on("offline", 1, 2)
        await self.run_class(fail=lambda k: (fail_feed(k), fail_offline(k)))

    async def test_model_switch_keeps_open_window_and_settings(self):
        def switch(turn, m):
            if turn == 9:
                m._model_override = "Qwen/Qwen3-ASR-0.6B"

        storage = await self.run_class(on_turn=switch)
        self.assertEqual(storage.list_gaps(), [])
        self.assertIn("1.7B", self.m.settings_store.current.asr.local_model)

    async def test_model_switch_with_failing_old_model(self):
        def switch(turn, m):
            if turn == 9:
                m._model_override = "Qwen/Qwen3-ASR-0.6B"

        await self.run_class(on_turn=switch, fail=self.fail_on("finish", 1))

    async def test_falling_behind(self):
        await self.run_class(stopping=False)
        self.assertTrue(any("落后" in a for a in self.alerts))

    async def test_backend_killed_mid_window(self):
        for turn in range(2, 74, 3):
            with self.subTest(turn=turn):
                await self.run_class(abandon_after=turn)

    async def test_disk_write_fails_after_recognition(self):
        real, calls = None, 0

        def break_storage(turn, m):
            nonlocal real
            if turn == 1:
                real = m._active_storage.add_segment

                def flaky(**kw):
                    nonlocal calls
                    calls += 1
                    if calls in (2, 3, 6):
                        raise OSError(28, "No space left on device")
                    return real(**kw)

                m._active_storage.add_segment = flaky
                turn_fn = m._asr_loop_turn

                async def retrying(*a):  # what _asr_processing_loop does, without the pause
                    while True:
                        try:
                            return await turn_fn(*a)
                        except OSError:
                            continue

                m._asr_loop_turn = retrying

        await self.run_class(on_turn=break_storage)

    async def test_random_failures(self):
        for seed in range(60):
            with self.subTest(seed=seed):
                rng = random.Random(seed)

                def fail(kind):
                    if kind != "offline" and rng.random() < 0.12:
                        raise RuntimeError("injected")

                def chaos(turn, m):
                    if rng.random() < 0.05:
                        m._model_override = rng.choice(["", "Qwen/Qwen3-ASR-0.6B"])

                await self.run_class(fail=fail, on_turn=chaos, abandon_after=rng.randrange(5, 60))


if __name__ == "__main__":
    import logging

    logging.disable(logging.CRITICAL)
    unittest.main()
