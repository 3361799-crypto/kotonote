"""P0-1: quitting always ends the backend, and never leaves one behind."""
import asyncio
import os
import signal
import subprocess
import sys
import time
import unittest

import _env
from _server import Backend, ServerCase, until
from app.recorder_supervisor import running_recorder_pid


class ShutdownTest(ServerCase):
    async def test_quit_with_page_open(self):
        b = await self.backend(parent=os.getpid())
        async with b.ws() as ws:
            await ws.recv()
            t = time.monotonic()
            await b.acall("/api/shutdown", {})
            self.assertTrue(await until(lambda: b.proc.poll() is not None, 6), "backend still running")
            print(f"\n  quit with page open: exited in {time.monotonic() - t:.1f}s")

    async def test_quit_during_class_saves_everything(self):
        b = await self.backend(parent=os.getpid())
        sid, d, _ = await self.start_class(b)
        await until(lambda: self.samples(d) > 4 * 16000, 10)
        await b.acall("/api/shutdown", {})
        self.assertTrue(await until(lambda: b.proc.poll() is not None, 6))
        self.assertIsNone(running_recorder_pid(d), "recorder must stop with the app")
        self.assertFalse((self.folder / "data/runtime/recording.json").exists())
        total = self.samples(d)
        b2 = await self.backend()
        detail = (await b2.acall(f"/api/sessions/{sid}"))[1]
        self.assertEqual(detail["session"]["status"], "completed")
        self.assertFalse(detail["is_active_recording"])
        covered = sum(g["end_sample"] - g["start_sample"] for g in detail["gaps"])
        # A tail under a quarter of a second is too short to hold speech and is not kept
        self.assertLessEqual(total - covered, 4000, "with no model, all audio must be marked for later")

    async def test_backend_exits_when_app_is_gone(self):
        # sh plays the app: it starts the backend and dies
        b = Backend(self.folder / "data", launcher=("/bin/sh", "-c", 'KOTONOTE_PARENT_PID=$$ "$@" & sleep 4', "sh"))
        self.backends.append(b)
        pid = (await b.ready())["pid"]
        t = time.monotonic()

        def gone():
            return subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode != 0

        try:
            self.assertTrue(await until(gone, 30), "orphaned backend kept running")
            print(f"\n  orphaned idle backend: gone {time.monotonic() - t:.1f}s after start")
        finally:
            if not gone():
                os.kill(pid, signal.SIGKILL)

    async def test_second_backend_is_refused(self):
        b = await self.backend()
        other = subprocess.run(
            [sys.executable, "-c", "from app.runtime import BackendRuntime as R; from pathlib import Path; import sys\n"
             "try: R(Path(sys.argv[1])).acquire()\nexcept RuntimeError: sys.exit(9)", str(self.folder / "data/runtime")],
            cwd=str(_env.ROOT / "backend"), capture_output=True,
        )
        self.assertEqual(other.returncode, 9)
        self.assertIsNone(b.proc.poll(), "the running backend must be left alone")


if __name__ == "__main__":
    unittest.main()
