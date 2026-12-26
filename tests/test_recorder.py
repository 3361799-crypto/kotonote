"""P0-2, P0-3: the recorder never overwrites sound and never depends on whoever reads its output."""
import json
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
import wave
from pathlib import Path

import _env


def manifest(d):
    return json.loads((d / "audio" / "manifest.json").read_text())


def wait_for(check, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if check():
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.02)
    return False


def pcm(path):
    with wave.open(str(path)) as w:
        return w.readframes(w.getnframes())


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="kotonote_rec_"))
        self.long = _env.tone(self.dir / "long.wav", 120)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def start(self, d, wav, *extra, out=subprocess.DEVNULL):
        p = subprocess.Popen([str(_env.RECORDER), "--session-dir", str(d), "--simulate-wav", str(wav), *extra],
                             stdout=out, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def test_restart_appends(self):
        d = self.dir / "s"
        first, second = _env.tone(self.dir / "a.wav", 25), _env.tone(self.dir / "b.wav", 8, 880)
        args = ("--segment-seconds", "10", "--speed", "60")
        self.start(d, first, *args).wait(20)
        before = {p.name: pcm(p) for p in (d / "audio").glob("part_*.wav")}
        self.start(d, second, *args).wait(20)
        after = manifest(d)
        for name, data in before.items():
            self.assertEqual(pcm(d / "audio" / name), data, f"{name} changed")
        self.assertAlmostEqual(after["duration_sec"], 33, delta=0.2)
        everything = b"".join(pcm(p) for p in sorted((d / "audio").glob("part_*.wav")))
        self.assertEqual(everything, (pcm(first) + pcm(second))[: len(everything)])
        self.assertEqual(len(everything) // 2, after["total_samples"])

    def test_kill_loses_almost_nothing_and_leaves_no_empty_parts(self):
        d, kept = self.dir / "s", 0
        for _ in range(4):
            p = self.start(d, self.long)
            self.assertTrue(wait_for(lambda: manifest(d)["total_samples"] >= kept + 16000))
            on_disk = manifest(d)["total_samples"]
            p.send_signal(signal.SIGKILL)
            p.wait()
            self.start(d, self.dir / "missing.wav").wait(10)  # a restart that gets no sound
            files = sorted((d / "audio").glob("part_*.wav"))
            self.assertTrue(all(len(pcm(x)) > 0 for x in files), [x.name for x in files])
            kept = sum(len(pcm(x)) for x in files) // 2
            self.assertGreaterEqual(kept, on_disk, "sound that was already saved is gone")
        p = self.start(d, self.long)
        self.assertTrue(wait_for(lambda: manifest(d)["total_samples"] >= kept + 16000))
        p.send_signal(signal.SIGTERM)
        p.wait(10)
        files = sorted((d / "audio").glob("part_*.wav"))
        self.assertEqual(sum(len(pcm(x)) for x in files) // 2, manifest(d)["total_samples"])
        self.assertEqual(len(files), 5)
        self.assertEqual(len(manifest(d)["interruptions"]), 4)

    def test_reader_goes_away(self):
        d = self.dir / "s"
        p = self.start(d, self.long, out=subprocess.PIPE)
        self.assertTrue(wait_for(lambda: manifest(d)["duration_sec"] > 1))
        p.stdout.close()
        at_close = manifest(d)["duration_sec"]
        self.assertTrue(wait_for(lambda: manifest(d)["duration_sec"] > at_close + 3), "recording stopped with its reader")
        self.assertIsNone(p.poll())

    def test_reader_stops_reading(self):
        # The old recorder froze at 40 s, when the pipe was full. Faster playback gets there sooner.
        d = self.dir / "s"
        self.start(d, self.long, "--speed", "6", out=subprocess.PIPE)
        self.assertTrue(wait_for(lambda: manifest(d)["duration_sec"] > 75, 40), manifest(d)["duration_sec"])

    def test_second_recorder_is_refused(self):
        d = self.dir / "s"
        self.start(d, self.long)
        self.assertTrue(wait_for(lambda: manifest(d)["total_samples"] > 0))
        self.assertNotEqual(self.start(d, self.long).wait(5), 0)
        self.assertIsNone(self.procs[0].poll())


if __name__ == "__main__":
    unittest.main()
