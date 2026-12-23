"""P0-4: a recorder that is alive but captures nothing is noticed, reported and replaced."""
import asyncio
import os
import signal
import time
import unittest

from _server import ServerCase, until
from test_recording_survives import collect
from app.recorder_supervisor import running_recorder_pid


class StuckRecorderTest(ServerCase):
    async def test_frozen_recorder(self):
        b = await self.backend()
        _, d, pid = await self.start_class(b)
        await until(lambda: self.samples(d) > 2 * 16000, 10)
        events = []
        async with b.ws() as ws:
            reader = asyncio.create_task(collect(ws, events))
            t = time.monotonic()
            os.kill(pid, signal.SIGSTOP)
            await until(lambda: any(e.get("critical") for _, e in events), 8)
            first = next((at - t for at, e in events if e.get("critical")), None)
            self.assertIsNotNone(first)
            self.assertLess(first, 6)
            self.assertTrue((await b.acall("/api/health"))[1]["recorder_problem"])
            new = await until(lambda: (lambda p: p if p and p != pid else None)(running_recorder_pid(d)), 30)
            self.assertTrue(new, "frozen recorder was not replaced")
            print(f"\n  frozen recorder: alert after {first:.1f}s, replaced after {time.monotonic() - t:.1f}s")
            reader.cancel()


if __name__ == "__main__":
    unittest.main()
